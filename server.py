#!/usr/bin/env python3
"""Локальный сервер реплики «Партформ Автозапчасти» (Python stdlib).

Сервит зеркало Next.js и эмулирует JSON API по снимкам ответов демо-стенда.
Данные вымышленные; изменения хранятся в SQLite (state/data.db).

Безопасность (см. DEPLOY.md):
- токены подписываются HMAC-SHA256 случайным секретом (state/secret.key),
  подпись и срок жизни проверяются при каждом запросе;
- вход по коду: серверный код (state/login-code / REPLICA_LOGIN_CODE),
  хардкод 123456 не принимается;
- rate-limit и журнал попыток входа (state/auth.log);
- demo-токены демо-стенда (meta/demo-tokens.json) не авторизуют запросы.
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
DEMO_LOGIN = os.environ.get("REPLICA_DEMO_LOGIN", "1").lower() not in ("0", "off", "no")


def reload_data() -> None:
    """Подхватывает новые снимки API без перезапуска сервера."""
    global MANIFEST, TOKENS
    token_src = "demo-profiles.json" if (META / "demo-profiles.json").exists() else "demo-tokens.json"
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


def make_token(role: str) -> str:
    now = int(time.time())
    sub = "2" if role == "warehouse" else "1"
    if role == "customer":
        payload = {"sub": sub, "rv": 1, "iat": now, "exp": now + TOKEN_TTL}
    elif role == "director":
        payload = {"sub": sub, "rv": 1, "type": "admin", "iat": now, "exp": now + TOKEN_TTL}
    else:
        payload = {"sub": sub, "rv": 1, "type": "staff", "sid": 1, "iat": now, "exp": now + TOKEN_TTL}
    head = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(payload, separators=(",", ":")).encode())
    return f"{head}.{body}.{sign(f'{head}.{body}')}"


def role_from_token(token: str | None) -> str | None:
    """Валидирует подпись и срок жизни; чужие/подделанные токены отклоняются."""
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
    if int(payload.get("exp", 0)) < time.time():
        return None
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
    server_version = "SparesReplica/2.0"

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
                src = (WWW / img.lstrip("/")).resolve()
                if str(src).startswith(str(WWW.resolve())) and src.is_file():
                    ctype = mimetypes.guess_type(src.name)[0] or "image/png"
                    self._send(200, b"" if head else src.read_bytes(), ctype)
                    return
            self._send(400, b"Bad image", "text/plain")
            return
        rel = path.lstrip("/")
        if not rel or rel.endswith("/"):
            rel = rel + "index.html"
        target = (WWW / rel).resolve()
        if str(target).startswith(str(WWW.resolve())) and target.is_dir():
            target = target / "index.html"
        if not str(target).startswith(str(WWW.resolve())) or not target.is_file():
            # Для динамических путей (/orders/123) отдаём ближайший родительский маршрут
            cur = target.parent
            root = WWW.resolve()
            while str(cur).startswith(str(root)):
                cand = cur / "index.html"
                if cand.is_file():
                    target = cand
                    break
                if cur == root:
                    break
                cur = cur.parent
            if not target.is_file():
                target = WWW / "index.html"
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
        elif target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        self._send(200, b"" if head else target.read_bytes(), ctype)

    # --- аутентификация -----------------------------------------------------

    def _profile_payload(self, role: str) -> dict:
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
        # --- вход по кнопке роли (демо-режим; выключается REPLICA_DEMO_LOGIN=off) ---
        if path in ("/api/auth/demo-login", "/api/admin/auth/demo-login", "/api/staff/auth/demo-login"):
            route = "demo-login"
            if not self._login_allowed(ip, route):
                return True
            if not DEMO_LOGIN:
                auth_log({"event": "login", "route": route, "ip": ip, "result": "disabled"})
                self._json(403, {"detail": "Вход по кнопке отключён. Войдите по коду."})
                return True
            role = ("customer" if path == "/api/auth/demo-login"
                    else "director" if "admin" in path
                    else ("warehouse" if body.get("role") == "warehouse" else "manager"))
            LIMITER.success(f"{ip} {route}")
            auth_log({"event": "login", "route": route, "ip": ip, "role": role, "result": "ok"})
            self._json(200, self._profile_payload(role))
            return True

        # --- вход по коду (серверный код, не 123456) ---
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
                role = "warehouse" if body.get("role") == "warehouse" else "manager"
            else:
                role = "customer"
            LIMITER.success(f"{ip} {route}")
            auth_log({"event": "login", "route": route, "ip": ip, "role": role, "result": "ok"})
            self._json(200, self._profile_payload(role))
            return True

        if path == "/api/auth/magic-link":
            # Не раскрываем код в ответе: письма всё равно не отправляются
            self._json(200, {"ok": True, "detail": "Если адрес зарегистрирован, код отправлен."})
            return True

        # --- сессия/обновление: только с валидным токеном ---
        if path in ("/api/auth/session", "/api/auth/refresh", "/api/auth/me"):
            auth = self.headers.get("Authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else ""
            role = role_from_token(token)
            if not role:
                auth_log({"event": "refresh", "ip": ip, "result": "invalid_token"})
                self._json(401, {"detail": "Требуется вход"})
                return True
            if path == "/api/auth/refresh" and role not in ("manager", "warehouse"):
                role = "warehouse" if '"sub":"2"' in str(token) else "manager"
            self._json(200, self._profile_payload(role))
            return True

        if path in ("/api/auth/logout", "/api/admin/auth/logout", "/api/staff/auth/logout"):
            self._json(200, {})
            return True

        return False

    def _serve_api(self, parsed):
        reload_data()
        path = parsed.path
        full = parsed.path + (("?" + parsed.query) if parsed.query else "")
        method = self.command
        body = self._body() if method in ("POST", "PATCH", "PUT") else {}
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        role = role_from_token(token)
        ip = self.client_address[0]

        # --- auth-эндпоинты ---
        if self._serve_auth(path, body, ip):
            return

        # --- всё остальное /api/* требует валидный токен ---
        if not role and not path.startswith(PUBLIC_API):
            self._json(401, {"detail": "Требуется вход"})
            return

        if path == "/api/customer/onboarding/poll":
            self._json(200, {"status": "ready"})
            return

        if path == "/api/public/app-info":
            fx = fixture("customer", "/api/public/app-info")
            self._json(200, fx[1] if fx else {
                "app_name": "Партформ Автозапчасти", "app_subtitle": "— магазин автозапчастей",
                "support_phone": None, "website_url": "https://example.test",
                "demo_mode": True})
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
            self._ws_send(json.dumps({"type": "ready"}))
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
                    else:
                        try:
                            msg = json.loads(text)
                        except Exception:
                            msg = {}
                        if isinstance(msg, dict) and msg.get("type") == "auth":
                            self._ws_send(json.dumps({"type": "auth_ok"}))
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
    ap = argparse.ArgumentParser(description="Сервер «Партформ Автозапчасти»")
    ap.add_argument("--port", type=int, default=8098)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Партформ Автозапчасти: http://{args.host}:{args.port}/login  (API-снимков: {len(MANIFEST)})", flush=True)
    print(f"Код входа по кнопке «по коду»: {LOGIN_CODE}  (файл state/login-code; REPLICA_LOGIN_CODE=... задать вручную)",
          flush=True)
    print(f"Кнопки демо-входа: {'включены' if DEMO_LOGIN else 'отключены'} (REPLICA_DEMO_LOGIN=off — отключить)",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
