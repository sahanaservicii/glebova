#!/usr/bin/env python3
"""Локальный офлайн-сервер реплики demo.portfort.ru (Python stdlib).

Сервит зеркало Next.js и эмулирует JSON API по снимкам ответов демо-стенда.
Все данные вымышленные; записи сохраняются локально в state/local.json.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import re
import socket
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
TOKEN_TO_ROLE: dict[str, str] = {}
_MTIMES: dict[str, float] = {}


def reload_data() -> None:
    """Подхватывает новые снимки API без перезапуска сервера."""
    global MANIFEST, TOKENS, TOKEN_TO_ROLE
    for name, target in (("manifest", "api-manifest.json"), ("tokens", "demo-tokens.json")):
        p = META / target
        mtime = p.stat().st_mtime if p.exists() else 0.0
        if _MTIMES.get(name) == mtime:
            continue
        _MTIMES[name] = mtime
        data = json.loads(p.read_text()) if p.exists() else {}
        if name == "manifest":
            MANIFEST = data
        else:
            TOKENS = data
            TOKEN_TO_ROLE = {v["access_token"]: k for k, v in TOKENS.items() if "access_token" in v}


reload_data()

LOCAL_FILE = STATE / "local.json"
MUTATIONS_FILE = STATE / "mutations.jsonl"
LOCK = threading.Lock()


def load_local() -> dict:
    if LOCAL_FILE.exists():
        try:
            return json.loads(LOCAL_FILE.read_text())
        except Exception:
            pass
    return {"read_notifications": [], "messages": [], "mutations": []}


def save_local(data: dict) -> None:
    LOCAL_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2))


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def make_token(role: str) -> str:
    now = int(time.time())
    sub = "2" if role == "warehouse" else "1"
    if role == "customer":
        payload = {"sub": sub, "rv": 1, "iat": now, "exp": now + 630720000}
    elif role == "director":
        payload = {"sub": sub, "rv": 1, "type": "admin", "iat": now, "exp": now + 630720000}
    else:
        payload = {"sub": sub, "rv": 1, "type": "staff", "sid": 1, "iat": now, "exp": now + 630720000}
    head = b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(payload, separators=(",", ":")).encode())
    sig = b64u(hashlib.sha256(f"{head}.{body}.local-replica".encode()).digest()[:16])
    return f"{head}.{body}.{sig}"


def role_from_token(token: str | None) -> str | None:
    if not token:
        return None
    if token in TOKEN_TO_ROLE:
        return TOKEN_TO_ROLE[token]
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part))
        if payload.get("type") == "admin":
            return "director"
        if payload.get("type") == "staff":
            return "warehouse" if str(payload.get("sub")) == "2" else "manager"
        if payload.get("sub"):
            return "customer"
    except Exception:
        pass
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
    # точный путь без_query для любой роли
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


def fallback_get(path: str) -> object:
    if "unread-count" in path or "counts" in path:
        return {"unread_count": 0, "count": 0}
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


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SparesReplica/1.0"

    def log_message(self, fmt: str, *args) -> None:
        if os.environ.get("REPLICA_QUIET") == "1":
            return
        super().log_message(fmt, *args)

    def _send(self, status: int, data: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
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

    def _serve_api(self, parsed):
        reload_data()
        path = parsed.path
        full = parsed.path + (("?" + parsed.query) if parsed.query else "")
        method = self.command
        body = self._body() if method in ("POST", "PATCH", "PUT") else {}
        auth = self.headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        role = role_from_token(token)

        # --- вход без пароля / код из письма ---
        if path in ("/api/auth/demo-login", "/api/admin/auth/demo-login", "/api/staff/auth/demo-login"):
            r = "customer" if path == "/api/auth/demo-login" else ("director" if "admin" in path else ("warehouse" if body.get("role") == "warehouse" else "manager"))
            saved = TOKENS.get(r, {}).get("payload", {})
            payload = {k: v for k, v in saved.items() if k != "access_token"}
            payload["access_token"] = make_token(r)
            return self._json(200, payload)

        if path == "/api/auth/magic-link":
            return self._json(200, {"ok": True, "detail": "Демо: код 123456"})
        if path == "/api/auth/verify-code":
            if str(body.get("code", "")) == "123456":
                saved = TOKENS.get("customer", {}).get("payload", {})
                payload = {k: v for k, v in saved.items() if k != "access_token"}
                payload["access_token"] = make_token("customer")
                return self._json(200, payload)
            return self._json(400, {"detail": "Неверный код. Проверьте цифры из письма."})
        if path in ("/api/auth/session", "/api/auth/refresh"):
            r = role or "customer"
            if path == "/api/auth/refresh" and r not in ("manager", "warehouse"):
                r = "warehouse" if '"sub":"2"' in str(token) else "manager"
            saved = TOKENS.get(r, {}).get("payload", {})
            payload = {k: v for k, v in saved.items() if k != "access_token"}
            payload["access_token"] = make_token(r)
            return self._json(200, payload)

        if path in ("/api/auth/logout", "/api/admin/auth/logout", "/api/staff/auth/logout"):
            return self._json(200, {})

        if path == "/api/customer/onboarding/poll":
            return self._json(200, {"status": "ready"})

        if path == "/api/public/app-info":
            fx = fixture("customer", "/api/public/app-info")
            return self._json(200, fx[1] if fx else {
                "app_name": "Демо-магазин", "app_subtitle": "— вымышленный пример",
                "support_phone": None, "website_url": "https://example.test",
                "demo_mode": True})

        with LOCK:
            local = load_local()

            # --- локальные изменения состояния ---
            if path == "/api/notifications/read-all" and method == "POST":
                local["read_notifications"] = "all"
                save_local(local)
                return self._json(200, {"ok": True})
            if re.match(r"^/api/notifications/\d+", path) and method in ("POST", "PATCH"):
                nid = re.search(r"\d+", path).group(0)
                if nid not in local["read_notifications"]:
                    local["read_notifications"].append(nid)
                save_local(local)
                return self._json(200, {"ok": True, "id": nid})
            if path == "/api/notifications/unread-count" and local["read_notifications"] == "all":
                return self._json(200, {"unread_count": 0, "count": 0})
            if ("conversations" in path or "partner-chats" in path) and method in ("POST", "PATCH") and body:
                msg = {"id": int(time.time() * 1000), "text": body.get("text") or body.get("body") or "",
                       "author": role or "customer", "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
                local["messages"].append({"path": path, **msg})
                save_local(local)
                return self._json(200, msg)
            if "push/subscribe" in path and method == "POST":
                return self._json(200, {"ok": True})

            # --- чтение снимков ---
            if method == "GET":
                fx = fixture(role, full) or fixture(role, path)
                if fx:
                    data = fx[1]
                    if path == "/api/notifications/unread-count" and local["read_notifications"] == "all":
                        data = {"unread_count": 0, "count": 0}
                    if path == "/api/notifications" and local["read_notifications"] == "all" and isinstance(data, dict):
                        data = dict(data)
                        if isinstance(data.get("items"), list):
                            data["items"] = [dict(i, is_read=True) for i in data["items"]]
                        if isinstance(data.get("notifications"), list):
                            data["notifications"] = [dict(i, is_read=True) for i in data["notifications"]]
                    return self._json(200, data)
                with MUTATIONS_FILE.open("a") as f:
                    f.write(json.dumps({"ts": time.time(), "role": role, "method": method,
                                        "path": full}, ensure_ascii=False) + "\n")
                return self._json(200, fallback_get(path))

            # --- прочие записи: локальный零星 эхо ---
            entry = {"ts": int(time.time()), "role": role, "method": method, "path": path, "body": body}
            local["mutations"].append(entry)
            local["mutations"] = local["mutations"][-200:]
            save_local(local)
            return self._json(200, {"ok": True, "id": int(time.time() * 1000), **(body if isinstance(body, dict) and "id" in body else {})})

    def _upgrade_ws(self):
        # Минимальный WebSocket для /api/chat/ws/partners (чтобы клиент не спамил реконнектами)
        key = self.headers.get("Sec-WebSocket-Key", "")
        if self.path != "/api/chat/ws/partners" or not key:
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
                if not hdr or (hdr[0] & 0x0F) == 8:
                    break
                opcode = hdr[0] & 0x0F
                length = hdr[1] & 0x7F
                if length == 126:
                    length = struct.unpack("!H", self.rfile.read(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self.rfile.read(8))[0]
                if length:
                    self.rfile.read(length)
                if opcode == 9:  # ping -> pong
                    self._ws_send("", opcode=10)
                elif opcode == 1:
                    self._ws_send(json.dumps({"type": "ready"}))
        except Exception:
            pass

    def _ws_send(self, text: str, opcode: int = 1) -> None:
        payload = text.encode()
        mask = uuid.uuid4().bytes  # случайный 8-байтный маск (в WebSocket первые 4 байта используются циклически)
        header = bytes([0x80 | opcode, len(payload) & 0xFF, (len(payload) >> 8) & 0xFF, (len(payload) >> 16) & 0xFF]) + mask
        self.wfile.write(header + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
        self.wfile.flush()


def main() -> None:
    ap = argparse.ArgumentParser(description="Офлайн-реплика демо-магазина")
    ap.add_argument("--port", type=int, default=8098)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Реплика Партформ Автозапчасти: http://{args.host}:{args.port}/login  (API-снимков: {len(MANIFEST)})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
