#!/usr/bin/env python3
"""Дозагрузка API-снимков с учётом обязательных query-параметров."""
from __future__ import annotations

import json
import time
from pathlib import Path

from crawl import API, ROOT, fetch, slug

MANIFEST_PATH = ROOT / "meta" / "api-manifest.json"
TOKENS = json.loads((ROOT / "meta" / "demo-tokens.json").read_text())

PATHS = [
    "/api/chat/conversation",
    "/api/raffles/capability",
    "/api/raffles/vk/status",
    "/api/price-compare/capability",
    "/api/osago/capability",
    "/api/customer/partner-chats?mode=partner&offset=0",
    "/api/customer/partner-chats?mode=client&offset=0",
    "/api/posts?limit=2",
    "/api/posts?limit=10",
    "/api/garage/tree/models?manufacturer_id=901003",
    "/api/garage/tree/models?manufacturer_id=901002",
    "/api/garage/tree/models?manufacturer_id=901001",
    "/api/garage/oil-questions?vehicle_id=2",
    "/api/notifications/unread-count",
    "/api/loyalty",
    "/api/orders",
    "/api/purchases",
    "/api/price-compare",
    "/api/admin/dashboard",
    "/api/admin/stores",
    "/api/admin/customers",
    "/api/admin/staff-tasks",
    "/api/admin/car-catalog",
    "/api/admin/loyalty",
    "/api/admin/loyalty/settings?store_id=1",
    "/api/admin/loyalty/promo?store_id=1",
    "/api/admin/loyalty/occasions?store_id=1",
    "/api/admin/loyalty/occasions/makes?store_id=1",
    "/api/admin/price-watch",
    "/api/admin/osago-workspace",
    "/api/admin/raffles",
    "/api/admin/call-log?store_id=1",
    "/api/admin/modules",
    "/api/admin/directors/counts",
    "/api/admin/support/counts",
    "/api/staff/desk",
    "/api/staff/modules",
    "/api/staff/tasks",
    "/api/staff/shift",
    "/api/staff/receiving",
    "/api/staff/warehouse-picking",
    "/api/staff/customers?limit=20",
    "/api/staff/customers/list?limit=20",
    "/api/staff/orders/list?filter=ready&page=1",
    "/api/staff/orders/list?filter=all&page=1",
    "/api/staff/attention?scope=mine",
    "/api/staff/attention?scope=store",
    "/api/staff/incidents/counts",
    "/api/staff/leads/counts",
    "/api/staff/support/counts",
    "/api/staff/customer-claims/counts",
    "/api/staff/conversations/unread-count",
    "/api/staff/telephony/incoming",
    "/api/staff/telephony/incoming-demo",
    "/api/staff/loyalty",
    "/api/staff/price-watch",
    "/api/staff/car-catalog",
    "/api/staff/osago",
]


def main() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text())
    got = 0
    for role, info in TOKENS.items():
        tok = info["access_token"]
        for path in PATHS:
            key = f"{role} GET {path}"
            if manifest.get(key, {}).get("status") == 200:
                continue
            time.sleep(0.15)
            st, data = fetch(path, token=tok, tries=2, timeout=12)
            if st == 200 and data.startswith((b"{", b"[", b'"')):
                fname = slug(path)
                target = API / role / fname
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                manifest[key] = {"status": 200, "file": str(target.relative_to(ROOT)),
                                 "path": path, "role": role}
                got += 1
                print(f"  NEW {role:9s} {path} ({len(data)}B)", flush=True)
            elif key not in manifest:
                manifest[key] = {"status": st, "path": path, "role": role,
                                 "error": data.decode("utf-8", "replace")[:150]}
            MANIFEST_PATH.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
    print(f"Добавлено снимков: {got}; всего 200: {sum(1 for v in manifest.values() if v['status']==200)}", flush=True)


if __name__ == "__main__":
    main()
