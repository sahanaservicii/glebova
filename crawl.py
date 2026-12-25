#!/usr/bin/env python3
"""Офлайн-снимок демо-стенда demo.sparesapp.ru (только публичный демо-режим).

Скачивает HTML страниц, всю статику Next.js и ответы API для четырёх демо-ролей.
Работает на Python stdlib, без внешних зависимостей. Повторный запуск дозагружает
только отсутствующие файлы (кэш не перезаписывается).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://demo.portfort.ru"
ROOT = Path(__file__).resolve().parent
WWW = ROOT / "www"
API = ROOT / "api"
META = ROOT / "meta"
PAGES = ["/login", "/", "/admin", "/staff/desk", "/staff/warehouse"]
BID = "CetZ-Dv5X7kLSu4zuF4IT"

ROLES = {
    "customer": ("POST", "/api/auth/demo-login", None),
    "director": ("POST", "/api/admin/auth/demo-login", None),
    "manager": ("POST", "/api/staff/auth/demo-login", {"role": "manager"}),
    "warehouse": ("POST", "/api/staff/auth/demo-login", {"role": "warehouse"}),
}

# Все GET-пути, встречающиеся в клиентском коде (с разумными демо-параметрами).
GET_PATHS = [
    "/api/public/app-info", "/api/auth/me", "/api/admin/auth/me", "/api/staff/auth/me",
    "/api/customer/modules", "/api/customer/capabilities", "/api/customer/partner-chats",
    "/api/customer/to-kits", "/api/customer/onboarding/poll",
    "/api/garage", "/api/garage/tree/manufacturers", "/api/garage/oil-questions",
    "/api/loyalty", "/api/notifications", "/api/notifications/unread-count",
    "/api/orders", "/api/posts?limit=10", "/api/price-compare",
    "/api/purchases", "/api/purchases/vehicles", "/api/raffles", "/api/raffles/capability",
    "/api/osago/capability", "/api/osago/addresses", "/api/osago/vehicles", "/api/osago/requests",
    "/api/admin", "/api/admin/dashboard", "/api/admin/modules", "/api/admin/stores",
    "/api/admin/customers", "/api/admin/directors/counts", "/api/admin/support/counts",
    "/api/admin/staff-tasks", "/api/admin/call-log", "/api/admin/car-catalog",
    "/api/admin/loyalty", "/api/admin/loyalty/settings", "/api/admin/loyalty/promo",
    "/api/admin/loyalty/occasions", "/api/admin/loyalty/occasions/makes?store_id=1",
    "/api/admin/loyalty/imports?store_id=1", "/api/admin/price-watch",
    "/api/admin/osago-workspace", "/api/admin/raffles", "/api/admin/push/vapid-key",
    "/api/staff", "/api/staff/desk", "/api/staff/modules", "/api/staff/tasks",
    "/api/staff/shift", "/api/staff/presence", "/api/staff/receiving",
    "/api/staff/warehouse-picking", "/api/staff/customers", "/api/staff/customers/list",
    "/api/staff/orders/list", "/api/staff/attention?scope=all",
    "/api/staff/incidents/counts", "/api/staff/leads/counts", "/api/staff/support/counts",
    "/api/staff/customer-claims/counts", "/api/staff/conversations/unread-count",
    "/api/staff/telephony/incoming", "/api/staff/loyalty", "/api/staff/price-watch",
    "/api/staff/car-catalog", "/api/staff/osago",
    "/api/garage/tree/models?manufacturer_id=1",
]

ASYNC_CHUNKS = [
    "/_next/static/chunks/590.6057df29ff9efe84.js",
    "/_next/static/chunks/896.9d6e8ac4c5363ec1.js",
    "/_next/static/chunks/6523.9ffb3b956d2e10a6.js",
    "/_next/static/chunks/7621.f8b526776416ef10.js",
    "/_next/static/chunks/8072.129c46bce166c464.js",
    "/_next/static/chunks/8209.c8d3de7d7b657ec8.js",
]

EXTRA_ASSETS = [
    "/manifest.json", "/icons/neutral-512.png", "/icons/neutral-maskable-512.png",
    "/icons/favicon-messenger-v1.png", "/icons/favicon-messenger-v1.svg",
    "/icons/favicon-staff-v1.png", "/icons/favicon-staff-v1.svg",
    "/icons/icon-192.png", "/icons/avapt-holiday-header-2026.png",
    "/registration/email.svg", "/registration/new.svg", "/registration/recovery.svg",
    "/registration/ready.svg", "/registration/intro.svg",
    f"/_next/static/{BID}/_buildManifest.js", f"/_next/static/{BID}/_ssgManifest.js",
]


def fetch(path: str, method: str = "GET", data=None, token: str | None = None,
          tries: int = 2, timeout: int = 12) -> tuple[int, bytes]:
    body = json.dumps(data).encode() if data is not None else None
    for attempt in range(tries):
        headers = {"User-Agent": "Mozilla/5.0 (offline-replica/1.0)"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = "Bearer " + token
        req = urllib.request.Request(BASE + path, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except Exception as e:
            if attempt == tries - 1:
                print(f"  FAIL {method} {path}: {e}", flush=True)
                return 0, b""
            time.sleep(1.0 * (attempt + 1))
    return 0, b""


def save_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def mirror_static() -> list[str]:
    assets: set[str] = set(ASYNC_CHUNKS) | set(EXTRA_ASSETS)
    for page in PAGES:
        st, data = fetch(page)
        if st == 200:
            save_bytes(WWW / page.lstrip("/") / "index.html", data)
            html = data.decode("utf-8", "replace")
            assets.update(re.findall(r"/(?:_next/static|fonts|icons|registration)/[A-Za-z0-9_./-]+", html))
    # Дозагружаем ассеты, найденные в скачанных JS-чанках
    queue = sorted(assets)
    seen: set[str] = set()
    while queue:
        a = queue.pop()
        if a in seen:
            continue
        seen.add(a)
        target = WWW / a.lstrip("/")
        if target.is_file() and target.stat().st_size > 0:
            continue
        st, data = fetch(a)
        if st != 200:
            continue
        save_bytes(WWW / a.lstrip("/"), data)
        if a.endswith(".js"):
            s = data.decode("utf-8", "replace")
            for ref in re.findall(r"/_next/static/chunks/[A-Za-z0-9_./-]+\.js", s):
                if ref not in seen and ref not in queue:
                    queue.append(ref)
            for ref in re.findall(r'/(?:registration|icons)/[A-Za-z0-9_./-]+\.(?:svg|png)', s):
                if ref not in seen and ref not in queue:
                    queue.append(ref)
    return sorted(seen)


def slug(path: str) -> str:
    h = hashlib.sha1(path.encode()).hexdigest()[:14]
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", path).strip("_")
    return f"{clean[:110]}_{h}.json"


def capture_api() -> dict:
    META.mkdir(parents=True, exist_ok=True)
    tokens_path = META / "demo-tokens.json"
    tokens = json.loads(tokens_path.read_text()) if tokens_path.exists() else {}
    for role, (method, path, body) in ROLES.items():
        if role not in tokens:
            st, data = fetch(path, method, body)
            if st == 200:
                d = json.loads(data)
                tokens[role] = {"access_token": d["access_token"], "payload": d}
                save_bytes(tokens_path, json.dumps(tokens, ensure_ascii=False, indent=2).encode())
            else:
                print(f"  LOGIN FAIL {role} status={st}", flush=True)

    manifest: dict[str, dict] = {}
    manifest_path = META / "api-manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())

    for role, info in tokens.items():
        tok = info["access_token"]
        role_dir = API / role
        for path in GET_PATHS:
            key = f"{role} GET {path}"
            if key in manifest and manifest[key].get("status") == 200 and (ROOT / manifest[key].get("file", "")).exists():
                continue
            time.sleep(0.25)
            st, data = fetch(path, token=tok)
            if st == 200:
                fname = slug(path)
                save_bytes(role_dir / fname, data)
                manifest[key] = {"status": st, "file": str((role_dir / fname).relative_to(ROOT)),
                                 "path": path, "role": role}
            else:
                manifest[key] = {"status": st, "path": path, "role": role,
                                 "error": data.decode("utf-8", "replace")[:200]}
            save_bytes(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2).encode())
            print(f"  {role:9s} {st:3d} {path}", flush=True)
    return manifest


def main() -> None:
    print("1) Статика и страницы...", flush=True)
    assets = mirror_static()
    print(f"   ассетов: {len(assets)}", flush=True)
    print("2) API-снимки...", flush=True)
    manifest = capture_api()
    ok = sum(1 for v in manifest.values() if v["status"] == 200)
    print(f"   API 200: {ok}/{len(manifest)}", flush=True)


if __name__ == "__main__":
    main()
