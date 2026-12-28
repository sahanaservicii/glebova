#!/usr/bin/env python3
"""Локальный сервер реплики «Партфорт Автозапчасти» (Python stdlib).

Сервит зеркало Next.js и эмулирует JSON API по снимкам ответов демо-стенда.
Данные вымышленные; изменения хранятся в SQLite (state/data.db).

Безопасность (см. DEPLOY.md):
- токены подписываются HMAC-SHA256 случайным секретом (state/secret.key),
  подпись и срок жизни проверяются при каждом запросе;
- вход по коду: серверный код (state/login-code / REPLICA_LOGIN_CODE),
  хардкод 123456 не принимается;
- rate-limit и журнал попыток входа (state/auth.log);
- demo-токены демо-стенда (meta/stand-tokens.json) не авторизуют запросы.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import socket
import sqlite3
import struct
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WWW = ROOT / "www"
API = ROOT / "api"
META = ROOT / "meta"
STATE = ROOT / "state"
STATE.mkdir(exist_ok=True)

MANIFEST: dict = {}
TOKENS: dict = {}
_MTIMES: dict[str, float] = {}

# --- секреты и код входа (файлы создаются при первом запуске, не в git) ---
SECRET_FILE = STATE / "secret.key"
CODE_FILE = STATE / "login-code"
AUTH_LOG = STATE / "auth.log"
TOKEN_TTL = 12 * 3600  # 12 часов; фронт обновляет токен через /api/auth/refresh


def load_secret() -> bytes:
    if SECRET_FILE.exists():
        return bytes.fromhex(SECRET_FILE.read_text().strip())
    secret = uuid.uuid4().bytes + uuid.uuid4().bytes
    SECRET_FILE.write_text(secret.hex())
    try:
        os.chmod(SECRET_FILE, 0o600)
    except OSError:
        pass
    return secret


def load_login_code() -> str:
    env = os.environ.get("REPLICA_LOGIN_CODE", "").strip()
    if env:
        return env
    if CODE_FILE.exists():
        return CODE_FILE.read_text().strip()
    code = f"{uuid.uuid4().int % 1_000_000:06d}"
    CODE_FILE.write_text(code + "\n")
    try:
        os.chmod(CODE_FILE, 0o600)
    except OSError:
        pass
    return code


SECRET = load_secret()
LOGIN_CODE = load_login_code()
DEMO_LOGIN = os.environ.get("REPLICA_DEMO_LOGIN", "0").lower() not in ("0", "off", "no")


def reload_data() -> None:
    """Подхватывает новые снимки API без перезапуска сервера."""
    global MANIFEST, TOKENS
    token_src = "profiles.json" if (META / "profiles.json").exists() else "stand-tokens.json"
    for name, target in (("manifest", "api-manifest.json"), ("tokens", token_src)):
        p = META / target
        mtime = p.stat().st_mtime if p.exists() else 0.0
        if _MTIMES.get(name) == mtime:
            continue
        _MTIMES[name] = mtime
        data = json.loads(p.read_text()) if p.exists() else {}
        if name == "manifest":
            MANIFEST = data
        else:
            TOKENS = data  # только данные профилей; токены стенда НЕ авторизуют запросы


reload_data()

MUTATIONS_FILE = STATE / "mutations.jsonl"
LOCAL_FILE = STATE / "local.json"  # только для миграции в SQLite
LOCK = threading.Lock()
RL_LOCK = threading.Lock()

# --- SQLite-хранилище -------------------------------------------------------

DB = sqlite3.connect(str(STATE / "data.db"), check_same_thread=False)
DB.execute("PRAGMA journal_mode=WAL")
DB.executescript(
    """
    CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, path TEXT,
        role TEXT, msg_id TEXT, text TEXT, author TEXT, created_at TEXT);
    CREATE TABLE IF NOT EXISTS mutations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, role TEXT,
        method TEXT, path TEXT, body TEXT);
    """
)
DB.commit()


def _migrate_local_json() -> None:
    """Переносит старые state/local.json в SQLite (один раз)."""
    if not LOCAL_FILE.exists():
        return
    try:
        data = json.loads(LOCAL_FILE.read_text())
    except Exception:
        return
    cur = DB.execute("SELECT count(*) FROM kv").fetchone()[0]
    n_msg = DB.execute("SELECT count(*) FROM messages").fetchone()[0]
    if cur or n_msg:
        return
    if "read_notifications" in data:
        DB.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)",
                   ("read_notifications", json.dumps(data["read_notifications"])))
    for m in data.get("messages", []):
        DB.execute("INSERT INTO messages (ts,path,role,msg_id,text,author,created_at) VALUES (?,?,?,?,?,?,?)",
                   (time.time(), m.get("path", ""), m.get("author", ""), str(m.get("id", "")),
                    m.get("text", ""), m.get("author", ""), m.get("created_at", "")))
    for m in data.get("mutations", []):
        DB.execute("INSERT INTO mutations (ts,role,method,path,body) VALUES (?,?,?,?,?)",
                   (float(m.get("ts", 0)), m.get("role"), m.get("method"), m.get("path"),
                    json.dumps(m.get("body", {}), ensure_ascii=False)))
    DB.commit()
    LOCAL_FILE.rename(STATE / "local.json.migrated")


_migrate_local_json()

DB.executescript(
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        role TEXT NOT NULL,
        email TEXT NOT NULL UNIQUE COLLATE NOCASE,
        name TEXT NOT NULL,
        phone TEXT,
        password_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        store_id INTEGER NOT NULL DEFAULT 1,
        color TEXT DEFAULT '#46971E',
        position TEXT,
        work_schedule TEXT,
        avatar_url TEXT,
        must_change_password INTEGER DEFAULT 0,
        is_email_verified INTEGER DEFAULT 0,
        push_subscriptions_count INTEGER DEFAULT 0,
        created_at TEXT NOT NULL,
        last_seen_at TEXT
    );
    CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_number TEXT,
        customer_id INTEGER,
        store_id INTEGER DEFAULT 1,
        stage_name TEXT DEFAULT 'Новый',
        stage_color TEXT DEFAULT '#46971E',
        positions_count INTEGER DEFAULT 0,
        total_amount REAL DEFAULT 0,
        created_at TEXT,
        status TEXT DEFAULT 'new'
    );
    """
)
DB.commit()


def _migrate_schema() -> None:
    """Доп. поля заказов: состав, адрес, водитель, история статусов."""
    cols = [r[1] for r in DB.execute("PRAGMA table_info(orders)")]
    extra = {
        "items": "TEXT DEFAULT '[]'",
        "comment": "TEXT",
        "address": "TEXT",
        "customer_phone": "TEXT",
        "updated_at": "TEXT",
        "manager_id": "INTEGER",
        "warehouse_id": "INTEGER",
        "driver_id": "INTEGER",
        "history": "TEXT DEFAULT '[]'",
    }
    for name, ddl in extra.items():
        if name not in cols:
            DB.execute(f"ALTER TABLE orders ADD COLUMN {name} {ddl}")
    DB.commit()


_migrate_schema()

CRED_FILE = STATE / "admin-credentials.txt"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 120_000)
    return f"pbkdf2$120000${salt}${dk.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt, digest = stored.split("$")
        if algo != "pbkdf2":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iters))
        return hmac.compare_digest(dk.hex(), digest)
    except Exception:
        return False


def gen_password() -> str:
    return "Pf-" + secrets.token_urlsafe(9)


def acc_dict(row: sqlite3.Row | tuple | None) -> dict | None:
    if row is None:
        return None
    cols = ["id", "role", "email", "name", "phone", "password_hash", "status", "store_id",
            "color", "position", "work_schedule", "avatar_url", "must_change_password",
            "is_email_verified", "push_subscriptions_count", "created_at", "last_seen_at"]
    d = dict(zip(cols, row))
    ws = d.get("work_schedule")
    if isinstance(ws, str) and ws:
        try:
            d["work_schedule"] = json.loads(ws)
        except Exception:
            d["work_schedule"] = None
    return d


def get_account(aid: int | str | None) -> dict | None:
    if aid is None:
        return None
    try:
        row = DB.execute("SELECT * FROM accounts WHERE id=?", (int(aid),)).fetchone()
    except Exception:
        return None
    return acc_dict(row)


def account_by_email(email: str, roles: tuple[str, ...] | None = None) -> dict | None:
    email = (email or "").strip().lower()
    if not email:
        return None
    row = DB.execute("SELECT * FROM accounts WHERE lower(email)=?", (email,)).fetchone()
    if not row:
        return None
    acc = acc_dict(row)
    if roles and acc["role"] not in roles:
        return None
    return acc


def first_account(role: str) -> dict | None:
    row = DB.execute(
        "SELECT * FROM accounts WHERE role=? AND status='active' ORDER BY id LIMIT 1", (role,)
    ).fetchone()
    return acc_dict(row)


def admin_obj(acc: dict) -> dict:
    return {
        "id": acc["id"],
        "email": acc["email"],
        "name": acc["name"],
        "phone": acc.get("phone"),
        "must_change_password": bool(acc.get("must_change_password")),
        "role": "superadmin" if acc["id"] == 1 else "director",
        "store_id": acc.get("store_id") or 1,
        "color": acc.get("color") or "#46971E",
        "avatar_url": acc.get("avatar_url"),
        "status": acc.get("status") or "active",
    }


def staff_obj(acc: dict) -> dict:
    return {
        "id": acc["id"],
        "store_id": acc.get("store_id") or 1,
        "email": acc["email"],
        "name": acc["name"],
        "phone": acc.get("phone"),
        "color": acc.get("color") or "#46971E",
        "role": acc["role"],
        "is_active": acc.get("status") == "active",
        "status": acc.get("status") or "active",
        "work_schedule": acc.get("work_schedule"),
        "avatar_url": acc.get("avatar_url"),
        "store_name": "Партфорт Автозапчасти",
        "presence_status": "off_shift",
        "away_until": None,
        "presence_updated_at": None,
        "admin_user_id": None,
        "created_at": acc.get("created_at"),
        "last_seen_at": acc.get("last_seen_at"),
    }


def customer_obj(acc: dict, orders_count: int | None = None) -> dict:
    if orders_count is None:
        orders_count = DB.execute(
            "SELECT COUNT(*) FROM orders WHERE customer_id=?", (acc["id"],)
        ).fetchone()[0]
    return {
        "id": acc["id"],
        "store_id": acc.get("store_id") or 1,
        "store_name": "Партфорт Автозапчасти",
        "email": acc["email"],
        "name": acc["name"],
        "phone": acc.get("phone"),
        "status": acc.get("status") or "active",
        "is_email_verified": bool(acc.get("is_email_verified")),
        "last_seen_at": acc.get("last_seen_at"),
        "created_at": acc.get("created_at"),
        "orders_count": orders_count,
        "push_subscriptions_count": acc.get("push_subscriptions_count") or 0,
    }


def customer_profile(acc: dict) -> dict:
    return {
        "token_type": "bearer",
        "access_token": make_token("customer", acc["id"]),
        "customer": {
            "id": acc["id"],
            "email": acc["email"],
            "name": acc["name"],
            "phone": acc.get("phone"),
            "status": acc.get("status") or "active",
        },
    }


def staff_profile(acc: dict) -> dict:
    return {"token_type": "bearer", "access_token": make_token(acc["role"], acc["id"]),
            "staff": staff_obj(acc)}


def admin_profile(acc: dict) -> dict:
    return {"token_type": "bearer", "access_token": make_token("director", acc["id"]),
            "admin": admin_obj(acc)}


def account_view(acc: dict) -> dict:
    d = {k: acc.get(k) for k in ("id", "role", "email", "name", "phone", "status", "store_id",
                                 "color", "position", "created_at", "last_seen_at")}
    if acc.get("role") == "customer":
        d["orders_count"] = DB.execute(
            "SELECT COUNT(*) FROM orders WHERE customer_id=?", (acc["id"],)
        ).fetchone()[0]
    return d


def order_item(row: tuple) -> dict:
    cols = ["id", "order_number", "customer_id", "store_id", "stage_name", "stage_color",
            "positions_count", "total_amount", "created_at", "status"]
    o = dict(zip(cols, row))
    cust = get_account(o.get("customer_id")) or {}
    store = get_store()
    return {
        "id": o["id"],
        "order_number": o["order_number"] or ("№%s" % o["id"]),
        "created_at": o["created_at"],
        "customer": {"id": cust.get("id"), "name": cust.get("name") or "Клиент",
                     "phone": cust.get("phone"), "email": cust.get("email")},
        "store": {"id": store.get("id", 1), "name": store.get("name") or "Партфорт Автозапчасти"},
        "stage": {"name": o["stage_name"] or "Новый", "color": o["stage_color"] or "#46971E"},
        "positions_count": o["positions_count"] or 0,
        "total_amount": float(o["total_amount"] or 0),
        "status": o["status"] or "new",
    }


ORDER_COLS = ["id", "order_number", "customer_id", "store_id", "stage_name", "stage_color",
               "positions_count", "total_amount", "created_at", "status", "items", "comment",
               "address", "customer_phone", "updated_at", "manager_id", "warehouse_id",
               "driver_id", "history"]

ORDER_STAGES = {
    "new": ("Новый", "#46971E"),
    "confirmed": ("Подтверждён", "#0057FF"),
    "packing": ("Собирается", "#9A6700"),
    "packed": ("Собран", "#0a3890"),
    "delivering": ("В доставке", "#7A3CFF"),
    "delivered": ("Доставлен", "#1E7F3C"),
    "cancelled": ("Отменён", "#b3261e"),
}


def _order_dict(row: tuple) -> dict:
    vals = list(row)
    if len(vals) < len(ORDER_COLS):
        vals += [None] * (len(ORDER_COLS) - len(vals))
    return dict(zip(ORDER_COLS, vals[:len(ORDER_COLS)]))


def _json_list(raw, default=None):
    try:
        val = json.loads(raw) if raw else (default if default is not None else [])
        return val if isinstance(val, list) else (default if default is not None else [])
    except Exception:
        return default if default is not None else []


def order_detail(row: tuple) -> dict:
    o = _order_dict(row)
    base = order_item(tuple(row[:10]))
    cust = get_account(o.get("customer_id")) or {}
    drv = get_account(o.get("driver_id")) if o.get("driver_id") else None
    base.update({
        "status": o.get("status") or "new",
        "items": _json_list(o.get("items"), []),
        "comment": o.get("comment"),
        "address": o.get("address"),
        "customer_phone": o.get("customer_phone") or cust.get("phone"),
        "updated_at": o.get("updated_at") or o.get("created_at"),
        "driver": ({"id": drv["id"], "name": drv["name"], "phone": drv.get("phone")} if drv else None),
        "history": _json_list(o.get("history"), []),
        "customer": {"id": cust.get("id"), "name": cust.get("name") or "Клиент",
                     "phone": o.get("customer_phone") or cust.get("phone"),
                     "email": cust.get("email")},
    })
    return base


def seed_accounts() -> None:
    if DB.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]:
        return
    created: list[tuple[str, str, str]] = []
    admin_pw = gen_password()
    DB.execute(
        "INSERT INTO accounts (role,email,name,password_hash,status,store_id,color,is_email_verified,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("director", "admin@partform.ru", "Администратор", hash_password(admin_pw), "active", 1,
         "#46971E", 1, now_iso()),
    )
    created.append(("Администратор", "admin@partform.ru", admin_pw))
    manager_pw = gen_password()
    DB.execute(
        "INSERT INTO accounts (role,email,name,phone,password_hash,status,store_id,color,position,is_email_verified,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("manager", "manager@partform.ru", "Петров Пётр Петрович", "+7 900 100-10-01", hash_password(manager_pw),
         "active", 1, "#46971E", "Менеджер", 1, now_iso()),
    )
    created.append(("Менеджер", "manager@partform.ru", manager_pw))
    wh_pw = gen_password()
    DB.execute(
        "INSERT INTO accounts (role,email,name,phone,password_hash,status,store_id,color,position,is_email_verified,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("warehouse", "warehouse@partform.ru", "Смирнов Алексей Алексеевич", "+7 900 100-10-02",
         hash_password(wh_pw), "active", 1, "#0a3890", "Кладовщик", 1, now_iso()),
    )
    created.append(("Кладовщик", "warehouse@partform.ru", wh_pw))

    customers = [
        ("client@partform.ru", "Петров Пётр Петрович", "+7 900 200-20-01"),
        ("novikov@mail.ru", "Новиков Егор Дмитриевич", "+7 900 200-20-28"),
        ("kozlov@mail.ru", "Козлов Максим Сергеевич", "+7 900 200-20-27"),
        ("lebedev@mail.ru", "Лебедев Николай Алексеевич", "+7 900 200-20-26"),
        ("popov@mail.ru", "Попов Андрей Петрович", "+7 900 200-20-25"),
        ("sokolov@mail.ru", "Соколов Дмитрий Иванович", "+7 900 200-20-24"),
        ("morozov@mail.ru", "Морозов Сергей Олегович", "+7 900 200-20-23"),
        ("volkov@mail.ru", "Волков Иван Андреевич", "+7 900 200-20-22"),
    ]
    for i, (email, name, phone) in enumerate(customers):
        pw = gen_password()
        DB.execute(
            "INSERT INTO accounts (role,email,name,phone,password_hash,status,store_id,color,is_email_verified,created_at,last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("customer", email, name, phone, hash_password(pw), "active", 1, "#46971E",
             1 if i == 0 else 0, now_iso(), now_iso() if i == 0 else None),
        )
        created.append(("Клиент", email, pw))
    DB.commit()

    # Стартовые заказы из снимка клиентских заказов (с нейтральными номерами)
    if DB.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0:
        first_customer = first_account("customer")
        for v in MANIFEST.values():
            f = ROOT / (v.get("file") or "")
            if not f.is_file() or not str(v.get("file", "")).startswith("api/customer/") or "orders_" not in f.name:
                continue
            try:
                data = json.loads(f.read_text())
            except Exception:
                continue
            orders = data.get("orders") if isinstance(data, dict) else None
            if not isinstance(orders, list):
                continue
            for o in orders:
                if not isinstance(o, dict):
                    continue
                num = str(o.get("order_number") or ("№%s" % o.get("id", "")))
                for a, b in (("ДЕМО-", "ПФ-"), ("DEMO-", "PF-")):
                    num = num.replace(a, b)
                stage = o.get("stage") or {}
                total = o.get("total_amount")
                try:
                    total = float(str(total)) if total not in (None, "") else 0.0
                except Exception:
                    total = 0.0
                DB.execute(
                    "INSERT INTO orders (order_number,customer_id,store_id,stage_name,stage_color,positions_count,total_amount,created_at,status) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (num, o.get("customer_id") or (first_customer["id"] if first_customer else None),
                     1, stage.get("name") or "Новый", stage.get("color") or "#46971E",
                     int(o.get("positions_count") or 0), total, o.get("created_at") or now_iso(), "new"),
                )
            break
        DB.commit()

    try:
        CRED_FILE.write_text(
            "Партфорт Автозапчасти — стартовые учётные записи\n"
            + "\n".join(f"{label}: {email} / {pw}" for label, email, pw in created) + "\n",
            encoding="utf-8",
        )
        os.chmod(CRED_FILE, 0o600)
    except OSError:
        pass


def default_store() -> dict:
    for k, v in MANIFEST.items():
        if k == "director GET /api/admin/stores" and v.get("status") == 200:
            p = ROOT / v["file"]
            if p.is_file():
                try:
                    arr = json.loads(p.read_text())
                    if isinstance(arr, list) and arr:
                        return arr[0]
                except Exception:
                    pass
    return {"id": 1, "name": "Партфорт Автозапчасти", "city": "Москва", "address": "ул. Центральная, 13",
            "phone": "+7 900 000-00-01", "timezone": "Europe/Moscow", "is_active": True,
            "brand_primary_color": "#46971E", "brand_accent_color": "#abffae"}


def get_store() -> dict:
    raw = kv_get("store")
    if raw:
        try:
            return json.loads(raw)
        except Exception:
            pass
    st = default_store()
    kv_set("store", json.dumps(st, ensure_ascii=False))
    return st


seed_accounts()


def kv_get(key: str) -> str | None:
    row = DB.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def kv_set(key: str, value: str) -> None:
    DB.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (key, value))
    DB.commit()


def get_read_notifications():
    v = kv_get("read_notifications")
    if v is None:
        return []
    try:
        return json.loads(v)
    except Exception:
        return []


def mark_read(nid: str) -> None:
    cur = get_read_notifications()
    if cur != "all" and nid not in cur:
        cur.append(nid)
        kv_set("read_notifications", json.dumps(cur))


# --- rate-limit и журнал входа ---------------------------------------------

class RateLimiter:
    """Неудачные попытки входа: > MAX_FAILS за WINDOW -> блок на BLOCK сек."""

    def __init__(self, max_fails: int = 5, window: int = 600, block: int = 600):
        self.max_fails, self.window, self.block = max_fails, window, block
        self.fails: dict[str, list[float]] = {}
        self.blocks: dict[str, float] = {}

    def allowed(self, key: str) -> bool:
        now = time.time()
        with RL_LOCK:
            until = self.blocks.get(key, 0)
            if until > now:
                return False
            self.fails[key] = [t for t in self.fails.get(key, []) if now - t < self.window]
            return True

    def fail(self, key: str) -> None:
        now = time.time()
        with RL_LOCK:
            ts = [t for t in self.fails.get(key, []) if now - t < self.window] + [now]
            self.fails[key] = ts
            if len(ts) >= self.max_fails:
                self.blocks[key] = now + self.block
                self.fails.pop(key, None)

    def success(self, key: str) -> None:
        with RL_LOCK:
            self.fails.pop(key, None)
            self.blocks.pop(key, None)


LIMITER = RateLimiter()


def auth_log(entry: dict) -> None:
    entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), **entry}
    try:
        with AUTH_LOG.open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# --- токены -----------------------------------------------------------------

def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def sign(data: str) -> str:
    return b64u(hmac.new(SECRET, data.encode(), hashlib.sha256).digest()[:16])


def make_token(role: str, uid: int | None = None) -> str:
    now = int(time.time())
    if uid is None:
        uid = 2 if role == "warehouse" else 1
    payload = {"sub": str(uid), "role": role, "rv": 1, "iat": now, "exp": now + TOKEN_TTL}
    if role == "director":
        payload["type"] = "admin"
    elif role in ("manager", "warehouse", "driver"):
        payload["type"] = "staff"
        payload["sid"] = uid
    head = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(payload, separators=(",", ":")).encode())
    return f"{head}.{body}.{sign(f'{head}.{body}')}"


def token_payload(token: str | None) -> dict | None:
    """Проверяет подпись/срок и возвращает payload токена."""
    if not token or token.count(".") != 2:
        return None
    head, body, sig = token.split(".")
    if not hmac.compare_digest(sig, sign(f"{head}.{body}")):
        return None
    try:
        raw = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(raw))
    except Exception:
        return None
    if not isinstance(payload, dict) or int(payload.get("exp", 0)) < time.time():
        return None
    return payload


def role_from_token(token: str | None) -> str | None:
    """Возвращает роль из валидного токена; чужие/подделанные отклоняются."""
    payload = token_payload(token)
    if not payload:
        return None
    role = payload.get("role")
    if role in ("customer", "director", "manager", "warehouse", "driver"):
        return role
    if payload.get("type") == "admin":
        return "director"
    if payload.get("type") == "staff":
        return "warehouse" if str(payload.get("sub")) == "2" else "manager"
    if payload.get("sub"):
        return "customer"
    return None


def fixture(role: str | None, path: str, method: str = "GET") -> tuple[int, object] | None:
    clean = path.split("?", 1)[0]
    key = f"{role} {method} {path}"
    if key in MANIFEST and MANIFEST[key].get("status") == 200:
        p = ROOT / MANIFEST[key]["file"]
        if p.exists():
            try:
                return 200, json.loads(p.read_text())
            except Exception:
                pass
    # точный путь без query для любой роли
    for r in ([role] if role else []) + ["customer", "director", "manager", "warehouse"]:
        k = f"{r} {method} {clean}"
        if k in MANIFEST and MANIFEST[k].get("status") == 200:
            p = ROOT / MANIFEST[k]["file"]
            if p.exists():
                try:
                    return 200, json.loads(p.read_text())
                except Exception:
                    pass
    # поиск по совпадению начала пути (например /api/orders/123 -> /api/orders)
    for k, v in MANIFEST.items():
        if v.get("status") != 200:
            continue
        kmethod, kpath = k.split(" ", 2)[1], k.split(" ", 2)[2].split("?", 1)[0]
        if kmethod == method and (clean == kpath or clean.startswith(kpath.rstrip("/") + "/")):
            p = ROOT / v["file"]
            if p.exists():
                try:
                    return 200, json.loads(p.read_text())
                except Exception:
                    pass
    return None


DEFAULT_SETTINGS = {
    "actions": [
        {"action_code": "order_status", "action_display_name": "Статус заказа", "enabled": True, "customer_can_disable": True},
        {"action_code": "order_ready", "action_display_name": "Заказ готов к выдаче", "enabled": True, "customer_can_disable": True},
    ],
    "chat_enabled": True,
    "email_enabled": False,
    "push_enabled": False,
}


def fallback_get(path: str) -> object:
    clean = path.split("?", 1)[0].rstrip("/")
    if "unread-count" in path or "counts" in path:
        return {"unread_count": 0, "count": 0}
    if clean == "/api/settings":
        return json.loads(json.dumps(DEFAULT_SETTINGS))
    if clean == "/api/settings/profile":
        return {"name": "Петров Пётр Петрович", "birth_date": None, "avatar_url": None}
    if clean.startswith("/api/chat/messages"):
        return {"items": [], "total": 0, "has_more": False}
    if clean == "/api/chat/attachments/customer":
        return {"items": []}
    if clean.startswith("/api/brand-subscriptions"):
        return {"items": []}
    if clean == "/api/app-cart":
        return {"items": [], "version": 0, "total": 0, "count": 0, "updated_at": None}
    if clean.startswith("/api/app-cart/"):
        return {"items": [], "version": 0, "total": 0, "count": 0}
    if clean == "/api/referrals":
        return {"active": False, "invited_count": 0, "orders_count": 0, "registered_at": None, "link": None}
    if clean == "/api/osago/policies":
        return {"items": []}
    if clean == "/api/osago/reminder-settings":
        return {"enabled": False, "days_before": None, "company_days_before": [30, 14, 7, 3, 1]}
    if clean.startswith("/api/achievements"):
        return {"earned": [], "available": [], "total": 0, "unseen": 0}
    if clean.startswith("/api/customer/partner-requests"):
        return {"items": [], "total": 0, "offset": 0}
    if clean == "/api/customer/partner-request-events":
        return {"items": []}
    if clean.startswith("/api/part-requests"):
        return {"items": [], "total": 0}
    if clean == "/api/public/partner-requests/availability":
        return {"available": False, "items": []}
    if "/notifications" in path:
        return {"items": [], "total": 0}
    if "/orders" in path:
        return {"items": [], "total": 0}
    if "/conversations" in path or "/partner-chats" in path:
        return {"items": [], "total": 0}
    if "?" in path and any(k in path for k in ("/tree/models", "/occasions/makes", "/imports")):
        return {"items": []}
    if "/attention" in path:
        return {"items": [], "total": 0, "counts": {}, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "scope": "mine", "enabled_kinds": []}
    return {}


# Публичные эндпоинты: доступны без токена
PUBLIC_API = ("/api/public/", "/api/auth/", "/api/partner/auth/",
              "/api/admin/auth/", "/api/staff/auth/", "/api/customer/onboarding/poll")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Partform"
    sys_version = ""

    def log_message(self, fmt: str, *args) -> None:
        if os.environ.get("REPLICA_QUIET") == "1":
            return
        super().log_message(fmt, *args)

    def _send(self, status: int, data: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, status: int, obj: object) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n) if n > 0 else b""
            return json.loads(raw) if raw else {}
        except Exception:
            return {}

    def _same_origin(self) -> bool:
        """POST-auth запросы из браузера должны идти с этого же origin."""
        origin = self.headers.get("Origin")
        if not origin:
            return True  # не-браузерный клиент (verify.py, curl) — проверяется rate-limit
        host = self.headers.get("Host", "")
        return origin in (f"http://{host}", f"https://{host}")

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain", {
            "Access-Control-Allow-Methods": "GET,POST,PATCH,PUT,DELETE,OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type,Authorization,X-Session-Request",
        })

    def do_HEAD(self):
        self._serve_static(head=True)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if self.headers.get("Upgrade", "").lower() == "websocket":
            return self._upgrade_ws()
        if parsed.path.startswith("/api/"):
            self._serve_api(parsed)
        else:
            self._serve_static()

    def do_POST(self):
        self._serve_api(urllib.parse.urlparse(self.path))

    def do_PATCH(self):
        self._serve_api(urllib.parse.urlparse(self.path))

    def do_PUT(self):
        self._serve_api(urllib.parse.urlparse(self.path))

    def do_DELETE(self):
        self._serve_api(urllib.parse.urlparse(self.path))

    def _serve_static(self, head: bool = False):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/_next/image":
            # Локальный аналог оптимизатора Next.js: отдаём исходный файл без ресайза
            qs = urllib.parse.parse_qs(parsed.query)
            img = (qs.get("url") or [""])[0]
            if img.startswith("/") and ".." not in img:
                root = WWW.resolve()
                src = (root / img.lstrip("/")).resolve()
                try:
                    src.relative_to(root)
                    inside = True
                except ValueError:
                    inside = False
                if inside and src.is_file():
                    ctype = mimetypes.guess_type(src.name)[0] or "image/png"
                    self._send(200, b"" if head else src.read_bytes(), ctype)
                    return
            self._send(400, b"Bad image", "text/plain")
            return
        rel = path.lstrip("/")
        if not rel or rel.endswith("/"):
            rel = rel + "index.html"
        root = WWW.resolve()
        target = (root / rel).resolve()
        try:
            target.relative_to(root)
            inside = True
        except ValueError:
            inside = False
        if not inside:
            # Любой выход за пределы www (../, %2e%2e) запрещён
            self._send(404, b"Not found", "text/plain")
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            # Для динамических путей (/orders/123) отдаём ближайший родительский маршрут внутри www
            cur = target.parent
            found = False
            while True:
                cand = cur / "index.html"
                if cand.is_file():
                    target = cand
                    found = True
                    break
                if cur == root:
                    break
                cur = cur.parent
            if not found:
                target = root / "index.html"
        if not target.is_file():
            self._send(404, b"Not found", "text/plain")
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".woff2":
            ctype = "font/woff2"
        elif target.suffix == ".svg":
            ctype = "image/svg+xml"
        elif target.suffix == ".apk":
            ctype = "application/vnd.android.package-archive"
        elif target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        self._send(200, b"" if head else target.read_bytes(), ctype)

    # --- аутентификация -----------------------------------------------------

    def _profile_payload(self, role: str, acc: dict | None = None) -> dict:
        if acc is None:
            acc = first_account(role)
        if acc is not None:
            if role == "customer":
                return customer_profile(acc)
            if role == "director":
                return admin_profile(acc)
            return staff_profile(acc)
        saved = TOKENS.get(role, {}).get("payload", {})
        payload = {k: v for k, v in saved.items() if k != "access_token"}
        payload["access_token"] = make_token(role)
        return payload

    def _login_allowed(self, ip: str, route: str) -> bool:
        key = f"{ip} {route}"
        if not self._same_origin():
            auth_log({"event": "login", "route": route, "ip": ip, "result": "foreign_origin"})
            self._json(403, {"detail": "Запрос с чужого origin"})
            return False
        if not LIMITER.allowed(key):
            auth_log({"event": "login", "route": route, "ip": ip, "result": "rate_limited"})
            self._json(429, {"detail": "Слишком много попыток. Попробуйте позже."})
            return False
        return True

    def _serve_auth(self, path: str, body: dict, ip: str) -> bool:
        """Возвращает True, если запрос обслужен как auth-эндпоинт."""
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        payload = token_payload(token)
        tok_role = role_from_token(token)

        # --- регистрация покупателя ---
        if path == "/api/auth/register" and self.command == "POST":
            route = "register"
            if not self._login_allowed(ip, route):
                return True
            email = str(body.get("email") or "").strip().lower()
            name = str(body.get("name") or "").strip()
            phone = str(body.get("phone") or "").strip() or None
            password = str(body.get("password") or "")
            if "@" not in email or "." not in email.split("@")[-1] or len(email) > 120:
                LIMITER.fail(f"{ip} {route}")
                self._json(400, {"detail": "Укажите корректный email"})
                return True
            if len(name) < 2:
                self._json(400, {"detail": "Укажите имя"})
                return True
            if len(password) < 6:
                self._json(400, {"detail": "Пароль должен быть не короче 6 символов"})
                return True
            if account_by_email(email):
                self._json(400, {"detail": "Пользователь с таким email уже зарегистрирован. Войдите."})
                return True
            cur = DB.execute(
                "INSERT INTO accounts (role,email,name,phone,password_hash,status,store_id,color,is_email_verified,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                ("customer", email, name[:120], (phone or None), hash_password(password), "active", 1, "#46971E", 0, now_iso()),
            )
            DB.commit()
            LIMITER.success(f"{ip} {route}")
            acc = get_account(cur.lastrowid)
            auth_log({"event": "register", "ip": ip, "role": "customer", "email": email[:64], "result": "ok"})
            self._json(201, customer_profile(acc))
            return True

        # --- быстрый вход по кнопке роли ---
        if path in ("/api/auth/demo-login", "/api/admin/auth/demo-login", "/api/staff/auth/demo-login",
                    "/api/auth/role-login", "/api/admin/auth/role-login", "/api/staff/auth/role-login"):
            route = "role-login"
            if not self._login_allowed(ip, route):
                return True
            if not DEMO_LOGIN:
                auth_log({"event": "login", "route": route, "ip": ip, "result": "disabled"})
                self._json(403, {"detail": "Вход по кнопке отключён. Войдите по email и паролю."})
                return True
            role = ("customer" if "/api/auth/" in path
                    else "director" if "/api/admin/" in path
                    else ("warehouse" if body.get("role") == "warehouse" else "manager"))
            acc = first_account(role)
            if acc is None:
                LIMITER.fail(f"{ip} {route}")
                auth_log({"event": "login", "route": route, "ip": ip, "role": role, "result": "no_accounts"})
                self._json(400, {"detail": "Нет активной учётной записи для этой роли. Войдите по email и паролю."})
                return True
            LIMITER.success(f"{ip} {route}")
            try:
                DB.execute("UPDATE accounts SET last_seen_at=? WHERE id=?", (now_iso(), acc["id"]))
                DB.commit()
            except Exception:
                pass
            auth_log({"event": "login", "route": route, "ip": ip, "role": role, "result": "ok"})
            self._json(200, self._profile_payload(role, acc))
            return True

        # --- вход по коду (серверный код) ---
        if path in ("/api/auth/verify-code", "/api/partner/auth/verify-code", "/api/staff/auth/verify-code"):
            route = "verify-code"
            if not self._login_allowed(ip, route):
                return True
            code = str(body.get("code", ""))
            if not hmac.compare_digest(code, LOGIN_CODE):
                LIMITER.fail(f"{ip} {route}")
                auth_log({"event": "login", "route": route, "ip": ip, "email": str(body.get("email", ""))[:64],
                          "result": "bad_code"})
                self._json(400, {"detail": "Неверный код. Проверьте цифры."})
                return True
            if "staff" in path:
                email_try = str(body.get("email", "")).strip()
                acc = account_by_email(email_try, ("manager", "warehouse", "driver", "director"))
                if acc is None:
                    role = "warehouse" if body.get("role") == "warehouse" else "manager"
                    acc = first_account(role)
                else:
                    role = acc["role"]
            else:
                role = "customer"
                acc = account_by_email(str(body.get("email", "")), ("customer",)) or first_account("customer")
            if acc is None:
                self._json(400, {"detail": "Нет активной учётной записи. Обратитесь к администратору."})
                return True
            LIMITER.success(f"{ip} {route}")
            try:
                DB.execute("UPDATE accounts SET last_seen_at=? WHERE id=?", (now_iso(), acc["id"]))
                DB.commit()
            except Exception:
                pass
            auth_log({"event": "login", "route": route, "ip": ip, "role": role, "result": "ok"})
            self._json(200, self._profile_payload(role, acc))
            return True

        # --- вход по email и паролю ---
        if path in ("/api/admin/auth/login", "/api/staff/auth/login", "/api/auth/login"):
            route = "password-login"
            if not self._login_allowed(ip, route):
                return True
            email = str(body.get("email", "")).strip()
            password = str(body.get("password", ""))
            if "admin" in path:
                roles = ("director",)
            elif "staff" in path:
                roles = ("manager", "warehouse", "driver", "director")
            else:
                roles = ("customer",)
            acc = account_by_email(email, roles)
            if acc is None or acc.get("status") != "active" or not check_password(password, acc.get("password_hash", "")):
                LIMITER.fail(f"{ip} {route}")
                auth_log({"event": "login", "route": route, "ip": ip, "email": email[:64], "result": "bad_credentials"})
                self._json(401, {"detail": "Неверный email или пароль"})
                return True
            LIMITER.success(f"{ip} {route}")
            try:
                DB.execute("UPDATE accounts SET last_seen_at=? WHERE id=?", (now_iso(), acc["id"]))
                DB.commit()
            except Exception:
                pass
            auth_log({"event": "login", "route": route, "ip": ip, "role": acc["role"], "result": "ok"})
            if acc["role"] == "customer":
                self._json(200, customer_profile(acc))
            elif acc["role"] == "director":
                self._json(200, admin_profile(acc))
            else:
                self._json(200, staff_profile(acc))
            return True

        if path == "/api/auth/magic-link":
            self._json(200, {"ok": True, "detail": "Если адрес зарегистрирован, код отправлен."})
            return True
        if path in ("/api/admin/auth/magic-link", "/api/staff/auth/magic-link"):
            self._json(200, {"ok": True, "detail": "Если адрес зарегистрирован, код отправлен."})
            return True

        # --- текущий профиль по токену ---
        if path == "/api/admin/auth/me":
            if tok_role != "director" or not payload:
                self._json(401, {"detail": "Требуется вход"})
                return True
            acc = get_account(payload.get("sub"))
            if not acc or acc.get("role") != "director" or acc.get("status") != "active":
                self._json(401, {"detail": "Требуется вход"})
                return True
            self._json(200, admin_obj(acc))
            return True
        if path == "/api/staff/auth/me":
            if tok_role not in ("manager", "warehouse", "driver", "director") or not payload:
                self._json(401, {"detail": "Требуется вход"})
                return True
            acc = get_account(payload.get("sub"))
            if not acc or acc.get("role") != tok_role or acc.get("status") != "active":
                self._json(401, {"detail": "Требуется вход"})
                return True
            self._json(200, admin_obj(acc) if tok_role == "director" else staff_obj(acc))
            return True

        # --- сессия/обновление: только с валидным токеном ---
        if path in ("/api/auth/session", "/api/auth/refresh", "/api/auth/me"):
            if not tok_role or not payload:
                auth_log({"event": "refresh", "ip": ip, "result": "invalid_token"})
                self._json(401, {"detail": "Требуется вход"})
                return True
            acc = get_account(payload.get("sub"))
            if not acc or acc.get("status") != "active" or acc.get("role") != tok_role:
                self._json(401, {"detail": "Требуется вход"})
                return True
            self._json(200, self._profile_payload(tok_role, acc))
            return True

        if path in ("/api/auth/logout", "/api/admin/auth/logout", "/api/staff/auth/logout"):
            self._json(200, {})
            return True

        return False

    def _admin_account(self, token: str) -> dict | None:
        payload = token_payload(token) or {}
        acc = get_account(payload.get("sub"))
        if acc and acc["role"] == "director" and acc.get("status") == "active":
            return acc
        return None

    def _serve_admin(self, path: str, query: str, method: str, body: dict, token: str) -> bool:
        """Админ-API на реальных данных SQLite. True — запрос обслужен."""
        acc = self._admin_account(token)
        if acc is None:
            self._json(401, {"detail": "Требуется вход администратора"})
            return True
        qs = urllib.parse.parse_qs(query)
        q1 = lambda k, d="": (qs.get(k) or [d])[0]

        # --- профиль ---
        if path == "/api/admin/profile":
            if method == "GET":
                self._json(200, admin_obj(acc))
                return True
            if method in ("PATCH", "PUT"):
                fields = {}
                for k in ("name", "color", "phone"):
                    if k in body and isinstance(body[k], str):
                        fields[k] = body[k].strip()
                if fields:
                    sets = ", ".join(f"{k}=?" for k in fields)
                    DB.execute(f"UPDATE accounts SET {sets} WHERE id=?", (*fields.values(), acc["id"]))
                    DB.commit()
                    acc = get_account(acc["id"]) or acc
                self._json(200, admin_obj(acc))
                return True
        if path == "/api/admin/profile/avatar":
            if method == "DELETE":
                DB.execute("UPDATE accounts SET avatar_url=NULL WHERE id=?", (acc["id"],))
                DB.commit()
            acc = get_account(acc["id"]) or acc
            self._json(200, admin_obj(acc))
            return True
        if path in ("/api/admin/change-password", "/api/admin/profile/password") and method in ("POST", "PATCH", "PUT"):
            cur = str(body.get("current_password") or body.get("old_password") or "")
            new = str(body.get("new_password") or body.get("password") or "")
            if not check_password(cur, acc.get("password_hash", "")):
                self._json(400, {"detail": "Текущий пароль неверный"})
                return True
            if len(new) < 6:
                self._json(400, {"detail": "Новый пароль должен быть не короче 6 символов"})
                return True
            DB.execute("UPDATE accounts SET password_hash=?, must_change_password=0 WHERE id=?",
                       (hash_password(new), acc["id"]))
            DB.commit()
            auth_log({"event": "password_change", "account": acc["email"], "result": "ok"})
            self._json(200, {"ok": True})
            return True

        # --- все учётные записи (панель администрирования) ---
        if path == "/api/admin/accounts":
            if method == "GET":
                role = q1("role")
                qtext = q1("q").strip().lower()
                rows = DB.execute("SELECT * FROM accounts ORDER BY id").fetchall()
                items = [account_view(acc_dict(r)) for r in rows]
                if role and role != "all":
                    items = [i for i in items if i["role"] == role]
                if qtext:
                    items = [i for i in items if qtext in (i.get("name") or "").lower()
                             or qtext in (i.get("email") or "").lower()
                             or qtext in (i.get("phone") or "").lower()]
                self._json(200, {"items": items, "total": len(items)})
                return True
            if method == "POST":
                role = str(body.get("role") or "customer")
                if role not in ("customer", "manager", "warehouse", "driver", "director"):
                    self._json(400, {"detail": "Неизвестная роль"})
                    return True
                email = str(body.get("email") or "").strip()
                name = str(body.get("name") or "").strip()
                if not email or "@" not in email:
                    self._json(400, {"detail": "Укажите корректный email"})
                    return True
                if not name:
                    self._json(400, {"detail": "Укажите имя"})
                    return True
                if account_by_email(email):
                    self._json(400, {"detail": "Пользователь с таким email уже есть"})
                    return True
                pw = str(body.get("password") or "").strip() or gen_password()
                if len(pw) < 6:
                    self._json(400, {"detail": "Пароль должен быть не короче 6 символов"})
                    return True
                status = "blocked" if str(body.get("status")) == "blocked" else "active"
                cur = DB.execute(
                    "INSERT INTO accounts (role,email,name,phone,password_hash,status,store_id,color,position,is_email_verified,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (role, email, name, str(body.get("phone") or "") or None, hash_password(pw), status,
                     int(body.get("store_id") or 1), str(body.get("color") or "#46971E"),
                     str(body.get("position") or "") or {"manager": "Менеджер", "warehouse": "Кладовщик",
                                                          "director": "Руководитель"}.get(role),
                     1, now_iso()),
                )
                DB.commit()
                created = account_view(get_account(cur.lastrowid))
                created["initial_password"] = pw
                self._json(201, created)
                return True

        if path.startswith("/api/admin/accounts/"):
            aid = path[len("/api/admin/accounts/"):].split("/")[0]
            target = get_account(aid)
            if target is None:
                self._json(404, {"detail": "Учётная запись не найдена"})
                return True
            if method == "GET":
                self._json(200, account_view(target))
                return True
            if method in ("PATCH", "PUT"):
                fields = {}
                for k in ("name", "email", "phone", "role", "color", "position"):
                    if k in body and isinstance(body[k], (str, type(None))):
                        v = body[k]
                        fields[k] = v.strip() if isinstance(v, str) else v
                if "email" in fields:
                    new_email = fields["email"] or ""
                    if "@" not in new_email:
                        self._json(400, {"detail": "Укажите корректный email"})
                        return True
                    other = account_by_email(new_email)
                    if other and other["id"] != target["id"]:
                        self._json(400, {"detail": "Пользователь с таким email уже есть"})
                        return True
                if "role" in fields and fields["role"] not in ("customer", "manager", "warehouse", "driver", "director"):
                    self._json(400, {"detail": "Неизвестная роль"})
                    return True
                if "status" in body:
                    fields["status"] = "blocked" if str(body.get("status")) == "blocked" else "active"
                if "password" in body and str(body.get("password") or "").strip():
                    pw = str(body["password"]).strip()
                    if len(pw) < 6:
                        self._json(400, {"detail": "Пароль должен быть не короче 6 символов"})
                        return True
                    fields["password_hash"] = hash_password(pw)
                if fields:
                    sets = ", ".join(f"{k}=?" for k in fields)
                    DB.execute(f"UPDATE accounts SET {sets} WHERE id=?", (*fields.values(), target["id"]))
                    DB.commit()
                updated = account_view(get_account(target["id"]))
                if "password" in body and str(body.get("password") or "").strip():
                    updated["password_changed"] = True
                self._json(200, updated)
                return True
            if method == "DELETE":
                if target["id"] == acc["id"]:
                    self._json(400, {"detail": "Нельзя удалить свою учётную запись"})
                    return True
                if target["role"] == "director":
                    left = DB.execute("SELECT COUNT(*) FROM accounts WHERE role='director' AND id<>?",
                                      (target["id"],)).fetchone()[0]
                    if left == 0:
                        self._json(400, {"detail": "Нельзя удалить последнего администратора"})
                        return True
                DB.execute("DELETE FROM accounts WHERE id=?", (target["id"],))
                if target["role"] == "customer":
                    DB.execute("DELETE FROM orders WHERE customer_id=?", (target["id"],))
                DB.commit()
                self._json(200, {"ok": True, "id": target["id"]})
                return True

        # --- клиенты ---
        if path == "/api/admin/customers":
            if method == "GET":
                limit = max(1, min(int(q1("limit", "50") or 50), 200))
                offset = max(0, int(q1("offset", "0") or 0))
                only_logged = q1("only_logged_in", "").lower() in ("1", "true", "yes")
                sort_by = q1("sort_by", "last_seen")
                qtext = q1("q", "").strip().lower()
                rows = DB.execute("SELECT * FROM accounts WHERE role='customer' ORDER BY id").fetchall()
                items = [customer_obj(acc_dict(r)) for r in rows]
                if only_logged:
                    items = [i for i in items if i.get("last_seen_at")]
                if qtext:
                    items = [i for i in items if qtext in (i.get("name") or "").lower()
                             or qtext in (i.get("email") or "").lower()
                             or qtext in (i.get("phone") or "").lower()]
                if sort_by == "orders":
                    items.sort(key=lambda i: -int(i.get("orders_count") or 0))
                elif sort_by == "created_at":
                    items.sort(key=lambda i: i.get("created_at") or "", reverse=True)
                else:
                    items.sort(key=lambda i: i.get("last_seen_at") or "", reverse=True)
                total = len(items)
                self._json(200, {"items": items[offset:offset + limit], "total": total})
                return True
            if method == "POST":
                return self._create_customer(body, admin=True)

        if path.startswith("/api/admin/customers/"):
            cid = path[len("/api/admin/customers/"):].split("/")[0]
            target = get_account(cid)
            if target is None or target["role"] != "customer":
                self._json(404, {"detail": "Клиент не найден"})
                return True
            if method == "GET":
                self._json(200, customer_obj(target))
                return True
            if method in ("PATCH", "PUT"):
                fields = {}
                for k in ("name", "email", "phone", "color"):
                    if k in body and isinstance(body[k], (str, type(None))):
                        v = body[k]
                        fields[k] = v.strip() if isinstance(v, str) else v
                if "status" in body:
                    fields["status"] = "blocked" if str(body.get("status")) == "blocked" else "active"
                if "password" in body and str(body.get("password") or "").strip():
                    fields["password_hash"] = hash_password(str(body["password"]).strip())
                if fields:
                    sets = ", ".join(f"{k}=?" for k in fields)
                    DB.execute(f"UPDATE accounts SET {sets} WHERE id=?", (*fields.values(), target["id"]))
                    DB.commit()
                self._json(200, customer_obj(get_account(target["id"])))
                return True
            if method == "DELETE":
                DB.execute("DELETE FROM accounts WHERE id=?", (target["id"],))
                DB.execute("DELETE FROM orders WHERE customer_id=?", (target["id"],))
                DB.commit()
                self._json(200, {"ok": True, "id": target["id"]})
                return True

        # --- сотрудники ---
        if path == "/api/admin/staff":
            if method == "GET":
                store_id = q1("store_id")
                rows = DB.execute("SELECT * FROM accounts WHERE role IN ('manager','warehouse') ORDER BY id").fetchall()
                items = [staff_obj(acc_dict(r)) for r in rows]
                if store_id:
                    items = [i for i in items if str(i.get("store_id")) == store_id]
                self._json(200, items)
                return True
            if method == "POST":
                role = str(body.get("role") or "manager")
                if role not in ("manager", "warehouse"):
                    role = "manager"
                email = str(body.get("email") or "").strip()
                name = str(body.get("name") or "").strip()
                if "@" not in email or not name:
                    self._json(400, {"detail": "Укажите email и имя сотрудника"})
                    return True
                if account_by_email(email):
                    self._json(400, {"detail": "Пользователь с таким email уже есть"})
                    return True
                pw = str(body.get("password") or "").strip() or gen_password()
                cur = DB.execute(
                    "INSERT INTO accounts (role,email,name,password_hash,status,store_id,color,position,work_schedule,is_email_verified,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (role, email, name, hash_password(pw), "active", int(body.get("store_id") or 1),
                     str(body.get("color") or "#46971E"),
                     "Менеджер" if role == "manager" else "Кладовщик",
                     json.dumps(body.get("work_schedule")) if body.get("work_schedule") else None,
                     1, now_iso()),
                )
                DB.commit()
                out = staff_obj(get_account(cur.lastrowid))
                out["initial_password"] = pw
                self._json(201, out)
                return True

        if path.startswith("/api/admin/staff/"):
            rest = path[len("/api/admin/staff/"):]
            if rest.startswith("abcp-mapping"):
                self._json(200, [] if method == "GET" else {"ok": True})
                return True
            if rest.startswith("linkable-admins"):
                rows = DB.execute("SELECT * FROM accounts WHERE role='director' ORDER BY id").fetchall()
                self._json(200, [{"id": a["id"], "name": a["name"], "email": a["email"]} for a in (acc_dict(r) for r in rows)])
                return True
            parts = rest.split("/")
            sid = parts[0]
            target = get_account(sid)
            if target is None or target["role"] not in ("manager", "warehouse"):
                self._json(404, {"detail": "Сотрудник не найден"})
                return True
            if len(parts) > 1 and parts[1] == "send-magic-link":
                self._json(200, {"ok": True, "detail": "Код входа отправлен на " + target["email"]})
                return True
            if method == "GET":
                self._json(200, staff_obj(target))
                return True
            if method in ("PATCH", "PUT"):
                fields = {}
                for k in ("name", "email", "color", "role", "position"):
                    if k in body and isinstance(body[k], (str, type(None))):
                        v = body[k]
                        fields[k] = v.strip() if isinstance(v, str) else v
                if "is_active" in body:
                    fields["status"] = "active" if body.get("is_active") else "blocked"
                if "status" in body:
                    fields["status"] = "blocked" if str(body.get("status")) == "blocked" else "active"
                if "work_schedule" in body:
                    fields["work_schedule"] = json.dumps(body["work_schedule"]) if body["work_schedule"] else None
                if "password" in body and str(body.get("password") or "").strip():
                    fields["password_hash"] = hash_password(str(body["password"]).strip())
                if fields:
                    sets = ", ".join(f"{k}=?" for k in fields)
                    DB.execute(f"UPDATE accounts SET {sets} WHERE id=?", (*fields.values(), target["id"]))
                    DB.commit()
                self._json(200, staff_obj(get_account(target["id"])))
                return True
            if method == "DELETE":
                DB.execute("DELETE FROM accounts WHERE id=?", (target["id"],))
                DB.commit()
                self._json(200, {"ok": True, "id": target["id"]})
                return True

        # --- руководители ---
        if path == "/api/admin/directors":
            if method == "GET":
                rows = DB.execute("SELECT * FROM accounts WHERE role='director' ORDER BY id").fetchall()
                self._json(200, [admin_obj(acc_dict(r)) for r in rows])
                return True
            if method == "POST":
                email = str(body.get("email") or "").strip()
                name = str(body.get("name") or "").strip()
                if "@" not in email or not name:
                    self._json(400, {"detail": "Укажите email и имя"})
                    return True
                if account_by_email(email):
                    self._json(400, {"detail": "Пользователь с таким email уже есть"})
                    return True
                pw = str(body.get("password") or "").strip() or gen_password()
                cur = DB.execute(
                    "INSERT INTO accounts (role,email,name,password_hash,status,store_id,color,is_email_verified,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    ("director", email, name, hash_password(pw), "active", int(body.get("store_id") or 1),
                     "#46971E", 1, now_iso()),
                )
                DB.commit()
                out = admin_obj(get_account(cur.lastrowid))
                out["initial_password"] = pw
                self._json(201, out)
                return True

        if path.startswith("/api/admin/directors/"):
            rest = path[len("/api/admin/directors/"):]
            if rest.startswith("counts"):
                self._json(200, {"assignments": 0, "chat_unread": 0})
                return True
            if rest.startswith("assignments"):
                if method == "GET":
                    self._json(200, [])
                else:
                    self._json(200, {"ok": True})
                return True
            did = rest.split("/")[0]
            target = get_account(did)
            if target is None or target["role"] != "director":
                self._json(404, {"detail": "Руководитель не найден"})
                return True
            if method == "GET":
                self._json(200, admin_obj(target))
                return True
            if method in ("PATCH", "PUT"):
                fields = {}
                for k in ("name", "email", "color", "phone"):
                    if k in body and isinstance(body[k], (str, type(None))):
                        v = body[k]
                        fields[k] = v.strip() if isinstance(v, str) else v
                if "status" in body:
                    fields["status"] = "blocked" if str(body.get("status")) == "blocked" else "active"
                if "password" in body and str(body.get("password") or "").strip():
                    fields["password_hash"] = hash_password(str(body["password"]).strip())
                if fields:
                    sets = ", ".join(f"{k}=?" for k in fields)
                    DB.execute(f"UPDATE accounts SET {sets} WHERE id=?", (*fields.values(), target["id"]))
                    DB.commit()
                self._json(200, admin_obj(get_account(target["id"])))
                return True
            if method == "DELETE":
                if target["id"] == acc["id"]:
                    self._json(400, {"detail": "Нельзя удалить свою учётную запись"})
                    return True
                left = DB.execute("SELECT COUNT(*) FROM accounts WHERE role='director' AND id<>?",
                                  (target["id"],)).fetchone()[0]
                if left == 0:
                    self._json(400, {"detail": "Нельзя удалить последнего администратора"})
                    return True
                DB.execute("DELETE FROM accounts WHERE id=?", (target["id"],))
                DB.commit()
                self._json(200, {"ok": True, "id": target["id"]})
                return True

        # --- магазин ---
        if path == "/api/admin/stores" and method == "GET":
            self._json(200, [get_store()])
            return True
        if path.startswith("/api/admin/stores/"):
            rest = path[len("/api/admin/stores/"):]
            sid = rest.split("/")[0]
            store = get_store()
            if str(store.get("id", 1)) != sid:
                self._json(404, {"detail": "Магазин не найден"})
                return True
            if len(rest.split("/")) > 1:
                sub = rest.split("/")[1]
                if sub == "logo" and method == "DELETE":
                    store["logo_url"] = None
                    kv_set("store", json.dumps(store, ensure_ascii=False))
                    self._json(200, store)
                    return True
                if sub == "customer-watch-stats":
                    self._json(200, {"enabled": False, "checks_today": 0, "watches": 0})
                    return True
                if method == "GET":
                    self._json(200, {})
                    return True
                self._json(200, {"ok": True})
                return True
            if method == "GET":
                self._json(200, store)
                return True
            if method in ("PATCH", "PUT"):
                for k, v in (body or {}).items():
                    if k in ("id",):
                        continue
                    store[k] = v
                kv_set("store", json.dumps(store, ensure_ascii=False))
                self._json(200, store)
                return True

        # --- заказы ---
        if path == "/api/admin/orders/list" or path == "/api/admin/orders":
            if method == "GET":
                page = max(1, int(q1("page", "1") or 1))
                per_page = max(1, min(int(q1("per_page", "50") or 50), 200))
                flt = q1("filter", "all")
                qtext = q1("q", "").strip().lower()
                store_id = q1("store_id")
                sql = "SELECT * FROM orders"
                conds, args = [], []
                if flt == "ready":
                    conds.append("stage_name LIKE ?")
                    args.append("Готов%")
                if store_id:
                    conds.append("store_id=?")
                    args.append(int(store_id))
                if conds:
                    sql += " WHERE " + " AND ".join(conds)
                sql += " ORDER BY id DESC"
                rows = DB.execute(sql, args).fetchall()
                items = [order_item(r) for r in rows]
                if qtext:
                    items = [i for i in items if qtext in str(i["order_number"]).lower()
                             or qtext in (i["customer"].get("name") or "").lower()
                             or qtext in (i["customer"].get("phone") or "").lower()
                             or qtext in (i["customer"].get("email") or "").lower()]
                total = len(items)
                start = (page - 1) * per_page
                self._json(200, {"items": items[start:start + per_page], "total": total,
                                 "page": page, "per_page": per_page})
                return True
            if method == "POST":
                return self._create_order(body)

        if path.startswith("/api/admin/orders/"):
            oid = path[len("/api/admin/orders/"):].split("/")[0]
            row = DB.execute("SELECT * FROM orders WHERE id=?", (int(oid),)).fetchone() if oid.isdigit() else None
            if row is None:
                self._json(404, {"detail": "Заказ не найден"})
                return True
            if method == "GET":
                self._json(200, order_item(row))
                return True
            if method in ("PATCH", "PUT"):
                mapping = {"order_number": "order_number", "total_amount": "total_amount",
                           "positions_count": "positions_count", "stage_name": "stage_name",
                           "stage_color": "stage_color", "status": "status", "customer_id": "customer_id"}
                fields = {}
                for src, col in mapping.items():
                    if src in body:
                        fields[col] = body[src]
                if "stage" in body and isinstance(body["stage"], dict):
                    fields.setdefault("stage_name", body["stage"].get("name"))
                    fields.setdefault("stage_color", body["stage"].get("color"))
                if fields:
                    sets = ", ".join(f"{k}=?" for k in fields)
                    DB.execute(f"UPDATE orders SET {sets} WHERE id=?", (*fields.values(), row[0]))
                    DB.commit()
                row = DB.execute("SELECT * FROM orders WHERE id=?", (row[0],)).fetchone()
                self._json(200, order_item(row))
                return True
            if method == "DELETE":
                DB.execute("DELETE FROM orders WHERE id=?", (row[0],))
                DB.commit()
                self._json(200, {"ok": True, "id": row[0]})
                return True

        # --- сводка ---
        if path == "/api/admin/dashboard" and method == "GET":
            store = get_store()
            customers = DB.execute("SELECT COUNT(*) FROM accounts WHERE role='customer'").fetchone()[0]
            staff_active = DB.execute("SELECT COUNT(*) FROM accounts WHERE role IN ('manager','warehouse') AND status='active'").fetchone()[0]
            orders = DB.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            recent_msgs = DB.execute("SELECT COUNT(*) FROM messages WHERE ts>?", (time.time() - 7 * 86400,)).fetchone()[0]
            onboarding = [
                {"code": "store_connected", "label": "Магазин подключён", "done": True,
                 "detail": "Активных магазинов: 1", "action_href": "/admin/stores"},
                {"code": "stages_configured", "label": "Стадии заказов настроены", "done": True,
                 "detail": "Заказов в базе: %d" % orders, "action_href": "/admin/orders"},
                {"code": "staff_invited", "label": "Хотя бы один сотрудник магазина", "done": staff_active > 0,
                 "detail": "Активных сотрудников: %d" % staff_active, "action_href": "/admin/staff"},
                {"code": "cutoff_set", "label": "Рассылка уведомлений включена", "done": False,
                 "detail": "Не запущено магазинов: 1", "action_href": "/admin/stores"},
            ]
            self._json(200, {
                "kpi": {"period_days": 7, "push_sent": 0, "email_sent": 0, "total_attempts": recent_msgs,
                        "failed_count": 0, "failed_rate_percent": 0.0, "active_customers": customers,
                        "new_messages_from_customers": recent_msgs},
                "alerts": [],
                "onboarding": onboarding,
                "counts": {"stores_active": 1, "customers": customers, "orders": orders,
                           "push_subscriptions": 0, "staff_active": staff_active,
                           "conversations_active": 0, "unread_for_managers": 0, "incidents_open": 0,
                           "incidents_overdue_24h": 0, "customer_claims_pending": 0, "post_approvals_pending": 0},
                "generated_at": now_iso(),
            })
            return True

        return False

    def _create_customer(self, body: dict, admin: bool = False) -> bool:
        email = str(body.get("email") or "").strip()
        name = str(body.get("name") or "").strip()
        if "@" not in email or not name:
            self._json(400, {"detail": "Укажите email и имя клиента"})
            return True
        if account_by_email(email):
            self._json(400, {"detail": "Пользователь с таким email уже есть"})
            return True
        pw = str(body.get("password") or "").strip() or gen_password()
        if len(pw) < 6:
            self._json(400, {"detail": "Пароль должен быть не короче 6 символов"})
            return True
        cur = DB.execute(
            "INSERT INTO accounts (role,email,name,phone,password_hash,status,store_id,color,is_email_verified,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("customer", email, name, str(body.get("phone") or "") or None, hash_password(pw), "active",
             int(body.get("store_id") or 1), "#46971E", 0, now_iso()),
        )
        DB.commit()
        out = customer_obj(get_account(cur.lastrowid))
        out["initial_password"] = pw
        self._json(201, out)
        return True

    def _create_order(self, body: dict) -> bool:
        num = str(body.get("order_number") or "").strip() or ("ПФ-%04d" % int(time.time() % 10000))
        cust = body.get("customer_id")
        if not cust:
            c = first_account("customer")
            cust = c["id"] if c else None
        try:
            total = float(body.get("total_amount") or 0)
        except Exception:
            total = 0.0
        cur = DB.execute(
            "INSERT INTO orders (order_number,customer_id,store_id,stage_name,stage_color,positions_count,total_amount,created_at,status) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (num, cust, int(body.get("store_id") or 1), str(body.get("stage_name") or "Новый"),
             str(body.get("stage_color") or "#46971E"), int(body.get("positions_count") or 0),
             total, now_iso(), "new"),
        )
        DB.commit()
        row = DB.execute("SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone()
        self._json(201, order_item(row))
        return True

    def _serve_api(self, parsed):
        reload_data()
        path = parsed.path
        full = parsed.path + (("?" + parsed.query) if parsed.query else "")
        method = self.command
        body = self._body() if method in ("POST", "PATCH", "PUT") else {}
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        role = role_from_token(token)
        payload = token_payload(token)
        ip = self.client_address[0]

        # --- auth-эндпоинты ---
        if self._serve_auth(path, body, ip):
            return

        # --- токен должен принадлежать активной учётной записи ---
        if role and payload:
            acc = get_account(payload.get("sub"))
            if acc is None or acc.get("status") != "active" or acc.get("role") != role:
                self._json(401, {"detail": "Сессия недействительна. Войдите снова."})
                return

        # --- всё остальное /api/* требует валидный токен ---
        if not role and not path.startswith(PUBLIC_API):
            self._json(401, {"detail": "Требуется вход"})
            return

        # --- админ-API на реальных данных ---
        if path.startswith("/api/admin"):
            if role != "director":
                self._json(403, {"detail": "Доступ только для администратора"})
                return
            if self._serve_admin(path, parsed.query, method, body, token):
                return

        # --- API сотрудников только для сотрудников/администратора ---
        if path.startswith("/api/staff") and role not in ("manager", "warehouse", "driver", "director"):
            self._json(403, {"detail": "Доступ только для сотрудников"})
            return

        # --- кабинет покупателя: реальные заказы ---
        if path == "/api/client/orders" or path.startswith("/api/client/orders/"):
            if role != "customer" or not payload:
                self._json(403, {"detail": "Доступ только для покупателя"})
                return True
            acc = get_account(payload.get("sub"))
            if acc is None:
                self._json(401, {"detail": "Требуется вход"})
                return True
            if path == "/api/client/orders" and method == "GET":
                rows = DB.execute("SELECT * FROM orders WHERE customer_id=? ORDER BY id DESC", (acc["id"],)).fetchall()
                self._json(200, {"items": [order_detail(r) for r in rows]})
                return True
            if path == "/api/client/orders" and method == "POST":
                raw_items = body.get("items")
                clean_items = []
                if isinstance(raw_items, list):
                    for it in raw_items[:50]:
                        if not isinstance(it, dict):
                            continue
                        nm = str(it.get("name") or "").strip()[:200]
                        if not nm:
                            continue
                        try:
                            qty = max(1, min(int(it.get("qty") or 1), 999))
                        except Exception:
                            qty = 1
                        try:
                            price = max(0.0, float(it.get("price") or 0))
                        except Exception:
                            price = 0.0
                        clean_items.append({"name": nm, "qty": qty, "price": round(price, 2)})
                if not clean_items:
                    self._json(400, {"detail": "Добавьте хотя бы одну запчасть в заказ"})
                    return True
                total = round(sum(i["price"] * i["qty"] for i in clean_items), 2)
                positions = sum(i["qty"] for i in clean_items)
                phone = str(body.get("phone") or acc.get("phone") or "").strip()[:40] or None
                address = str(body.get("address") or "").strip()[:300] or None
                comment = str(body.get("comment") or "").strip()[:500] or None
                hist = [{"ts": now_iso(), "role": "customer", "by": acc["name"], "action": "created", "status": "new"}]
                cur = DB.execute(
                    "INSERT INTO orders (order_number,customer_id,store_id,stage_name,stage_color,positions_count,"
                    "total_amount,created_at,status,items,comment,address,customer_phone,updated_at,history) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("", acc["id"], int(acc.get("store_id") or 1), "Новый", "#46971E", positions, total,
                     now_iso(), "new", json.dumps(clean_items, ensure_ascii=False), comment, address, phone,
                     now_iso(), json.dumps(hist, ensure_ascii=False)),
                )
                oid = cur.lastrowid
                DB.execute("UPDATE orders SET order_number=? WHERE id=?", ("ПФ-%05d" % oid, oid))
                if phone and not acc.get("phone"):
                    DB.execute("UPDATE accounts SET phone=? WHERE id=?", (phone, acc["id"]))
                DB.commit()
                row = DB.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
                self._json(201, order_detail(row))
                return True
            parts = path[len("/api/client/orders/"):].split("/")
            oid = parts[0] if parts else ""
            row = DB.execute("SELECT * FROM orders WHERE id=?", (int(oid),)).fetchone() if oid.isdigit() else None
            if row is None or _order_dict(row).get("customer_id") != acc["id"]:
                self._json(404, {"detail": "Заказ не найден"})
                return True
            if len(parts) > 1 and parts[1] == "cancel" and method in ("POST", "PATCH"):
                o = _order_dict(row)
                if o.get("status") in ("delivered", "delivering", "cancelled"):
                    self._json(400, {"detail": "Заказ уже нельзя отменить"})
                    return True
                hist = _json_list(o.get("history"), [])
                hist.append({"ts": now_iso(), "role": "customer", "by": acc["name"], "action": "cancel", "status": "cancelled"})
                DB.execute("UPDATE orders SET status=?, stage_name=?, stage_color=?, updated_at=?, history=? WHERE id=?",
                           ("cancelled", "Отменён", "#b3261e", now_iso(), json.dumps(hist, ensure_ascii=False), o["id"]))
                DB.commit()
                row = DB.execute("SELECT * FROM orders WHERE id=?", (o["id"],)).fetchone()
                self._json(200, order_detail(row))
                return True
            if method == "GET":
                self._json(200, order_detail(row))
                return True
            self._json(405, {"detail": "Метод не поддерживается"})
            return True

        # --- рабочее место сотрудников (менеджер, склад, водитель, директор) ---
        if path.startswith("/api/work/"):
            if role not in ("manager", "warehouse", "driver", "director") or not payload:
                self._json(403, {"detail": "Доступ только для сотрудников"})
                return True
            me = get_account(payload.get("sub"))
            if me is None:
                self._json(401, {"detail": "Требуется вход"})
                return True
            if path == "/api/work/me" and method == "GET":
                self._json(200, admin_obj(me) if role == "director" else staff_obj(me))
                return True
            if path == "/api/work/drivers" and method == "GET":
                if role not in ("manager", "warehouse", "director"):
                    self._json(403, {"detail": "Недоступно"})
                    return True
                rows = DB.execute("SELECT id,name,phone,email FROM accounts WHERE role='driver' AND status='active' ORDER BY name").fetchall()
                self._json(200, {"items": [{"id": r[0], "name": r[1], "phone": r[2], "email": r[3]} for r in rows]})
                return True
            if path == "/api/work/orders" and method == "GET":
                rows = DB.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
                items = [order_detail(r) for r in rows]
                if role == "warehouse":
                    items = [o for o in items if o["status"] in ("confirmed", "packing", "packed")]
                elif role == "driver":
                    my_id = me["id"]
                    items = [o for o in items if o["status"] == "packed"
                             or (o.get("driver") and o["driver"]["id"] == my_id)]
                    items = [o for o in items if o["status"] not in ("new", "cancelled")]
                counts = {k: 0 for k in ORDER_STAGES}
                for o in items:
                    st = o.get("status") or "new"
                    counts[st] = counts.get(st, 0) + 1
                self._json(200, {"items": items, "counts": counts, "role": role})
                return True
            if path.startswith("/api/work/orders/"):
                parts = path[len("/api/work/orders/"):].split("/")
                oid = parts[0] if parts else ""
                row = DB.execute("SELECT * FROM orders WHERE id=?", (int(oid),)).fetchone() if oid.isdigit() else None
                if row is None:
                    self._json(404, {"detail": "Заказ не найден"})
                    return True
                o = _order_dict(row)
                if len(parts) > 1 and parts[1] == "action" and method in ("POST", "PATCH"):
                    action = str(body.get("action") or "").strip()
                    st = o.get("status") or "new"
                    now_ts = now_iso()
                    allowed = False
                    new_status = st
                    new_driver = o.get("driver_id")
                    if action == "confirm" and role in ("manager", "director") and st == "new":
                        new_status = "confirmed"; allowed = True
                    elif action in ("packing", "start_packing") and role in ("manager", "warehouse", "director") and st == "confirmed":
                        new_status = "packing"; allowed = True
                    elif action == "packed" and role in ("warehouse", "director", "manager") and st in ("packing", "confirmed"):
                        new_status = "packed"; allowed = True
                    elif action == "assign" and role in ("manager", "director"):
                        drv = get_account(body.get("driver_id")) if body.get("driver_id") else None
                        if not drv or drv.get("role") != "driver" or drv.get("status") != "active":
                            self._json(400, {"detail": "Выберите активного водителя"})
                            return True
                        new_driver = drv["id"]; allowed = True; new_status = st
                    elif action == "take" and role == "driver" and st == "packed":
                        new_status = "delivering"; new_driver = me["id"]; allowed = True
                    elif action == "delivered" and st == "delivering" and (
                            role == "driver" and o.get("driver_id") == me["id"] or role in ("manager", "director")):
                        new_status = "delivered"; allowed = True
                    elif action == "cancel" and role in ("manager", "director") and st not in ("delivered", "cancelled"):
                        new_status = "cancelled"; allowed = True
                    if not allowed:
                        self._json(400, {"detail": "Действие недоступно для этой роли или статуса заказа"})
                        return True
                    stage_name, stage_color = ORDER_STAGES.get(new_status, (o.get("stage_name") or "Новый", o.get("stage_color") or "#46971E"))
                    hist = _json_list(o.get("history"), [])
                    hist.append({"ts": now_ts, "role": role, "by": me["name"], "action": action, "status": new_status})
                    sets = ["status=?", "stage_name=?", "stage_color=?", "updated_at=?", "history=?", "driver_id=?"]
                    vals = [new_status, stage_name, stage_color, now_ts, json.dumps(hist, ensure_ascii=False), new_driver]
                    if role == "warehouse" or (role in ("manager", "director") and action == "start_packing"):
                        sets.append("warehouse_id=?"); vals.append(me["id"])
                    if role == "manager" or (role == "director" and action == "confirm"):
                        sets.append("manager_id=?"); vals.append(me["id"])
                    vals.append(o["id"])
                    DB.execute("UPDATE orders SET " + ", ".join(sets) + " WHERE id=?", tuple(vals))
                    DB.commit()
                    row = DB.execute("SELECT * FROM orders WHERE id=?", (o["id"],)).fetchone()
                    self._json(200, order_detail(row))
                    return True
                if method == "GET":
                    self._json(200, order_detail(row))
                    return True
                self._json(405, {"detail": "Метод не поддерживается"})
                return True
            if path == "/api/work/orders" and method == "POST":
                self._json(405, {"detail": "Заказы создаёт покупатель"})
                return True
            self._json(404, {"detail": "Не найдено"})
            return True

        # --- создание клиента из кабинета сотрудника ---
        if path == "/api/staff/customers" and method == "POST":
            return self._create_customer(body, admin=False)

        if path == "/api/customer/onboarding/poll":
            self._json(200, {"status": "ready"})
            return

        if path == "/api/public/app-info":
            fx = fixture("customer", "/api/public/app-info")
            info = dict(fx[1]) if fx and isinstance(fx[1], dict) else {
                "app_name": "Партфорт Автозапчасти", "app_subtitle": "— магазин автозапчастей",
                "support_phone": None, "website_url": "https://example.test"}
            info["demo_mode"] = bool(DEMO_LOGIN)
            self._json(200, info)
            return

        # --- локальные изменения состояния (SQLite) ---
        if path == "/api/notifications/read-all" and method == "POST":
            kv_set("read_notifications", '"all"')
            self._json(200, {"ok": True})
            return
        if re.match(r"^/api/notifications/\d+", path) and method in ("POST", "PATCH"):
            nid = re.search(r"\d+", path).group(0)
            mark_read(nid)
            self._json(200, {"ok": True, "id": nid})
            return
        if path == "/api/notifications/unread-count" and get_read_notifications() == "all":
            self._json(200, {"unread_count": 0, "count": 0})
            return
        if ("conversations" in path or "partner-chats" in path) and method in ("POST", "PATCH") and body:
            msg = {"id": int(time.time() * 1000), "text": body.get("text") or body.get("body") or "",
                   "author": role or "customer", "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            DB.execute("INSERT INTO messages (ts,path,role,msg_id,text,author,created_at) VALUES (?,?,?,?,?,?,?)",
                       (time.time(), path, role or "", str(msg["id"]), msg["text"], msg["author"], msg["created_at"]))
            DB.commit()
            self._json(200, msg)
            return
        if "push/subscribe" in path and method == "POST":
            self._json(200, {"ok": True})
            return

        # --- чтение снимков ---
        if method == "GET":
            fx = fixture(role, full) or fixture(role, path)
            if fx:
                data = fx[1]
                if path == "/api/notifications/unread-count" and get_read_notifications() == "all":
                    data = {"unread_count": 0, "count": 0}
                if path == "/api/notifications" and get_read_notifications() == "all" and isinstance(data, dict):
                    data = dict(data)
                    if isinstance(data.get("items"), list):
                        data["items"] = [dict(i, is_read=True) for i in data["items"]]
                    if isinstance(data.get("notifications"), list):
                        data["notifications"] = [dict(i, is_read=True) for i in data["notifications"]]
                self._json(200, data)
                return
            with MUTATIONS_FILE.open("a") as f:
                f.write(json.dumps({"ts": time.time(), "role": role, "method": method,
                                    "path": full}, ensure_ascii=False) + "\n")
            self._json(200, fallback_get(path))
            return

        # --- настройки уведомлений: сохраняем и возвращаем полный объект ---
        if path == "/api/settings" and method in ("PATCH", "PUT"):
            cur = json.loads(json.dumps(DEFAULT_SETTINGS))
            if isinstance(body, dict):
                acts = {a["action_code"]: a for a in cur["actions"]}
                for k, v in body.items():
                    if k == "actions" and isinstance(v, list):
                        for item in v:
                            if isinstance(item, dict) and item.get("action_code") in acts:
                                acts[item["action_code"]]["enabled"] = bool(item.get("enabled"))
                    elif k in cur:
                        cur[k] = v
            self._json(200, cur)
            return

        # --- прочие записи: локальный эхо-ответ ---
        entry = {"ts": int(time.time()), "role": role, "method": method, "path": path, "body": body}
        DB.execute("INSERT INTO mutations (ts,role,method,path,body) VALUES (?,?,?,?,?)",
                   (entry["ts"], role or "", method, path, json.dumps(body, ensure_ascii=False)))
        DB.commit()
        self._json(200, {"ok": True, "id": int(time.time() * 1000),
                         **(body if isinstance(body, dict) and "id" in body else {})})

    def _upgrade_ws(self):
        # Минимальный WebSocket для чата (/api/chat/ws/chat и /api/chat/ws/partners)
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not self.path.startswith("/api/chat/ws/") or not key:
            self._send(400, b"Bad upgrade", "text/plain")
            return
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        try:
            self.connection.settimeout(30)
            self._ws_send(json.dumps({"type": "ready"}))
            authed = False
            while True:
                hdr = self.rfile.read(2)
                if not hdr or len(hdr) < 2:
                    break
                opcode = hdr[0] & 0x0F
                masked = bool(hdr[1] & 0x80)
                length = hdr[1] & 0x7F
                if length == 126:
                    length = struct.unpack("!H", self.rfile.read(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self.rfile.read(8))[0]
                if length > 65536:
                    break
                mask = self.rfile.read(4) if masked else b""
                payload = self.rfile.read(length) if length else b""
                if masked and payload:
                    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
                if opcode == 8:  # close
                    try:
                        self._ws_send("", opcode=8)
                    except Exception:
                        pass
                    break
                if opcode == 9:  # ping -> pong с тем же payload
                    self._ws_send(payload.decode("utf-8", "replace"), opcode=10)
                elif opcode == 1:
                    text = payload.decode("utf-8", "replace")
                    if text.strip() == "ping":
                        self._ws_send("pong")
                        continue
                    try:
                        msg = json.loads(text)
                    except Exception:
                        msg = {}
                    if not isinstance(msg, dict):
                        msg = {}
                    if msg.get("type") in ("auth", "authenticate"):
                        tok = str(msg.get("token") or "")
                        pl = token_payload(tok)
                        acc = get_account(pl.get("sub")) if pl else None
                        if pl and acc and acc.get("status") == "active" and acc.get("role") == role_from_token(tok):
                            authed = True
                            self._ws_send(json.dumps({"type": "auth_ok"}))
                        else:
                            self._ws_send(json.dumps({"type": "auth_error", "detail": "Требуется вход"}))
                            break
                    elif not authed:
                        self._ws_send(json.dumps({"type": "auth_error", "detail": "Требуется вход"}))
                        break
        except Exception:
            pass

    def _ws_send(self, text: str, opcode: int = 1) -> None:
        # Кадры от сервера (RFC 6455) не маскируются
        payload = text.encode()
        n = len(payload)
        b0 = 0x80 | opcode
        if n < 126:
            header = bytes([b0, n])
        elif n < 65536:
            header = bytes([b0, 126]) + struct.pack("!H", n)
        else:
            header = bytes([b0, 127]) + struct.pack("!Q", n)
        self.wfile.write(header + payload)
        self.wfile.flush()


def main() -> None:
    ap = argparse.ArgumentParser(description="Сервер «Партфорт Автозапчасти»")
    ap.add_argument("--port", type=int, default=8098)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Партфорт Автозапчасти: http://{args.host}:{args.port}/login  (API-снимков: {len(MANIFEST)})", flush=True)
    print(f"Код входа по кнопке «по коду»: {LOGIN_CODE}  (файл state/login-code; REPLICA_LOGIN_CODE=... задать вручную)",
          flush=True)
    print(f"Быстрый вход по кнопкам: {'включены' if DEMO_LOGIN else 'отключены'} (REPLICA_DEMO_LOGIN=off — отключить)",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
