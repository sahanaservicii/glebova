#!/usr/bin/env python3
"""Дозагрузка всех клиентских маршрутов Next.js (HTML + RSC-пейлоады) и их ассетов."""
from __future__ import annotations

import concurrent.futures
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WWW = ROOT / "www"
BASE = "https://demo.portfort.ru"

# Маршруты, встречающиеся в клиентском коде как href / router.push / destination
ROUTES = """
/ /login /orders /orders/points /garage /chat /settings /notifications /news /mileage
/partners /purchases /points /to-kits /osago /raffles /part-request /podbor
/service-chats /compare-price /onboarding /install /organization /site/landing
/site/vozmozhnosti /vozmozhnosti /admin /admin/login /admin/achievements
/admin/automations /admin/baza-znaniy /admin/billing /admin/brand-subscriptions
/admin/branding /admin/calendar /admin/calls /admin/car-catalog /admin/cashbox
/admin/channels /admin/chat /admin/chat-control /admin/chat-helper /admin/crm
/admin/customer-claims /admin/customers /admin/desk /admin/directors /admin/garage
/admin/hermes /admin/inbound-channels /admin/inbound-channels/overview /admin/incidents
/admin/invites /admin/leads /admin/legacy-orders /admin/loyalty /admin/modules
/admin/notifications /admin/notifications-log /admin/orders /admin/osago
/admin/osago/requests /admin/pipeline /admin/post-approvals /admin/posts
/admin/price-watch /admin/profile /admin/raffles /admin/restock /admin/staff
/admin/stages /admin/stores /admin/support-platform /admin/tasks /admin/telephony
/admin/to-kits /admin/warranty /admin/widget /staff /staff/login /staff/calls
/staff/car-catalog /staff/cashbox /staff/chat /staff/customer-claims
/staff/customers /staff/deals /staff/desk /staff/incidents /staff/leads
/staff/legacy-orders /staff/manager-view /staff/orders /staff/osago
/staff/price-watch /staff/profile /staff/restock /staff/support-platform
/staff/tasks /staff/to-kits /staff/warehouse
""".split()

ASSET_RE = re.compile(r"/(?:_next/static|fonts|icons|registration)/[A-Za-z0-9_./-]+\.(?:js|css|woff2|png|svg|json)")


def fetch(path: str, tries: int = 3, timeout: int = 15) -> tuple[int, bytes]:
    for attempt in range(tries):
        try:
            req = urllib.request.Request(BASE + path, headers={"User-Agent": "offline-replica/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, b""
        except Exception:
            if attempt == tries - 1:
                return 0, b""
            time.sleep(0.8 * (attempt + 1))
    return 0, b""


def save(rel: str, data: bytes) -> None:
    target = WWW / rel.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def main() -> None:
    refs: set[str] = set()
    ok: list[str] = []
    bad: list[str] = []

    def load_route(path: str):
        st, data = fetch(path)
        if st == 200 and b"__next_f" in data:
            target = "index.html" if path == "/" else path.strip("/") + "/index.html"
            save(target, data)
            html = data.decode("utf-8", "replace")
            found = set(ASSET_RE.findall(html))
            return path, True, found
        return path, False, set()

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        for path, good, found in ex.map(load_route, ROUTES):
            (ok if good else bad).append(path)
            refs.update(found)
            print(f"  {'OK  ' if good else 'MISS'} {path}", flush=True)

    # Собрать все ссылки на ассеты из уже сохранённых HTML и JS
    for f in list(WWW.rglob("*.html")) + list(WWW.rglob("*.js")):
        refs.update(ASSET_RE.findall(f.read_text(encoding="utf-8", errors="replace")))

    missing = sorted(r for r in refs if not (WWW / r.lstrip("/")).is_file())
    print(f"Маршруты: {len(ok)} OK, {len(bad)} пропущено; ассетов не хватает: {len(missing)}", flush=True)

    def load_asset(path: str):
        st, data = fetch(path)
        if st == 200 and data:
            save(path, data)
            return path, True
        return path, False

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        for path, good in ex.map(load_asset, missing):
            print(f"  ASSET {'OK ' if good else 'ERR'} {path}", flush=True)

    (ROOT / "meta" / "routes.json").write_text(
        json.dumps({"ok": sorted(ok), "missing": sorted(bad)}, ensure_ascii=False, indent=2)
    )
    print(f"Готово: HTML={len(list(WWW.rglob('index.html')))}, файлов={sum(1 for _ in WWW.rglob('*') if _.is_file())}", flush=True)


if __name__ == "__main__":
    main()
