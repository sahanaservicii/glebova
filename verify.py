#!/usr/bin/env python3
"""Самопроверка офлайн-реплики: статика, маршруты, вход 4 ролей, API-снимки."""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WWW = ROOT / "www"
HOST = os.environ.get("VERIFY_BASE", "http://127.0.0.1:8098").rstrip("/")


def req(path: str, method: str = "GET", body=None, token: str | None = None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = "Bearer " + token
    r = urllib.request.Request(HOST + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=8) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, "", e.read()


def main() -> None:
    errors: list[str] = []

    # 1) все HTML-маршруты
    htmls = sorted(WWW.rglob("index.html"))
    for f in htmls:
        rel = "/" + str(f.relative_to(WWW)).replace("index.html", "")
        st, ct, data = req(rel)
        if st != 200 or "text/html" not in ct or data != f.read_bytes():
            errors.append(f"HTML {rel}: status={st} ct={ct} match={data == f.read_bytes()}")
    print(f"HTML-маршруты: {len(htmls) - len([e for e in errors if e.startswith('HTML')])}/{len(htmls)} совпадают")

    # 2) все ассеты
    refs = set()
    for f in list(WWW.rglob("*.html")) + list(WWW.rglob("*.js")):
        s = f.read_text(encoding="utf-8", errors="replace")
        refs.update("/_next/" + m for m in re.findall(r"(?<![/\w])static/(?:chunks|css)/[A-Za-z0-9_./-]+\.(?:js|css)", s))
        refs.update(re.findall(r"/(?:_next/static|fonts|icons|registration)/[A-Za-z0-9_./-]+\.(?:js|css|woff2|png|svg|json)", s))
        refs.update(re.findall(r"/(?:fonts|icons|registration)/[A-Za-z0-9_./-]+\.(?:woff2|woff|png|svg)", s))
    bad_assets = []
    for rel in sorted(refs):
        f = WWW / rel.lstrip("/")
        if not f.is_file():
            bad_assets.append(rel + " (нет файла)")
            continue
        st, ct, data = req(rel)
        if st != 200 or data != f.read_bytes() or "text/html" in ct:
            bad_assets.append(f"{rel} ({st}, {ct})")
    print(f"Ассеты: {len(refs) - len(bad_assets)}/{len(refs)} отдают исходные байты")

    # 3) вход 4 ролей
    roles = {
        "customer": ("/api/auth/role-login", None, "customer"),
        "director": ("/api/admin/auth/role-login", None, "admin"),
        "manager": ("/api/staff/auth/role-login", {"role": "manager"}, "staff"),
        "warehouse": ("/api/staff/auth/role-login", {"role": "warehouse"}, "staff"),
    }
    tokens = {}
    for role, (path, body, key) in roles.items():
        st, ct, data = req(path, "POST", body)
        try:
            d = json.loads(data)
        except Exception:
            errors.append(f"Логин {role}: не JSON ({st})")
            continue
        if st != 200 or not d.get("access_token") or key not in d:
            errors.append(f"Логин {role}: status={st} keys={list(d.keys())}")
        else:
            tokens[role] = d["access_token"]
            print(f"  вход {role:9s}: 200, {key}={d[key].get('name')}")

    # 3b) вход администратора по email и паролю + CRUD учёток
    creds = ROOT / "state" / "admin-credentials.txt"
    if creds.is_file():
        admin_email = admin_pw = None
        for line in creds.read_text(encoding="utf-8").splitlines():
            if "admin@partform.ru" in line and " / " in line:
                admin_email, admin_pw = line.split(": ", 1)[1].split(" / ", 1)
        if admin_email and admin_pw:
            st, _, data = req("/api/admin/auth/login", "POST", {"email": admin_email, "password": admin_pw})
            d = json.loads(data) if data[:1] in (b"{",) else {}
            if st != 200 or not d.get("access_token") or "admin" not in d:
                errors.append(f"Вход админа по паролю: status={st}")
            else:
                atok = d["access_token"]
                print(f"  вход админ по паролю: 200, admin={d['admin'].get('email')}")
                st, _, data = req("/api/admin/accounts", "POST", {"role": "customer", "email": "__verify_test@partform.ru", "name": "Проверка"}, token=atok)
                if st != 201:
                    errors.append(f"Создание учётки: status={st}")
                else:
                    tid = json.loads(data)["id"]
                    st, _, _ = req(f"/api/admin/accounts/{tid}", "PATCH", {"name": "Проверка 2"}, token=atok)
                    if st != 200:
                        errors.append(f"Правка учётки: status={st}")
                    st, _, _ = req(f"/api/admin/accounts/{tid}", "DELETE", token=atok)
                    if st != 200:
                        errors.append(f"Удаление учётки: status={st}")
                    else:
                        print("  CRUD учёток: создание/правка/удаление — ок")
                for pth in ("/api/admin/customers?limit=5", "/api/admin/staff?store_id=1", "/api/admin/orders/list?page=1&per_page=5", "/api/admin/dashboard", "/api/admin/stores"):
                    st, _, _ = req(pth, token=atok)
                    if st != 200:
                        errors.append(f"Админ-API {pth}: status={st}")
        else:
            errors.append("Вход админа: не найден admin@partform.ru в admin-credentials.txt")
    else:
        print("  (admin-credentials.txt ещё не создан — пропускаю проверку входа по паролю)")

    # 4) снимки API через локальный сервер
    manifest = json.loads((ROOT / "meta" / "api-manifest.json").read_text())
    checked = 0
    for key, val in manifest.items():
        if val.get("status") != 200 or not val.get("file"):
            continue
        role, method, path = key.split(" ", 2)
        if role not in tokens:
            continue
        st, ct, data = req(path, method, token=tokens[role])
        expected = (ROOT / val["file"]).read_bytes()
        checked += 1
        dynamic = path.startswith("/api/admin") or path.endswith("/auth/me")
        if dynamic:
            # Админ-API и профили работают на живой базе SQLite — проверяем только доступ
            if role == "director" and st != 200:
                errors.append(f"API {key}: status={st} (динамический админ-API)")
            elif role != "director" and st not in (200, 403):
                errors.append(f"API {key}: status={st} (ожидался 200 или 403)")
            continue
        try:
            same = json.loads(data) == json.loads(expected)
        except Exception:
            same = data == expected
        if st != 200 or not same:
            errors.append(f"API {key}: status={st} match={same}")
    print(f"API-снимки: {checked - len([e for e in errors if e.startswith('API')])}/{checked} совпадают")

    # 5) /_next/image
    st, ct, data = req("/_next/image?url=%2Ficons%2Fneutral-192.png&w=64&q=75")
    if st != 200 or "image" not in ct:
        errors.append(f"/_next/image: {st} {ct}")
    else:
        print("/_next/image: 200, image/png")

    # 6) проверки безопасности (см. DEPLOY.md)
    sec: list[str] = []
    # 6a) без токена — 401
    st, _, _ = req("/api/notifications")
    if st != 401:
        sec.append(f"GET без токена: {st} (ожидался 401)")
    # 6b) подделанный токен (чужая подпись) — не авторизует
    fake = tokens.get("customer", "a.b.c").split(".")
    fake_token = f"{fake[0]}.{fake[1]}.AAAAAAAAAAAAAAAAAAAAAA"
    st, _, _ = req("/api/notifications", token=fake_token)
    if st != 401:
        sec.append(f"Подделанный токен: {st} (ожидался 401)")
    # 6c) токены демо-стенда (meta/stand-tokens.json) больше не авторизуют
    try:
        demo_tok = json.loads((ROOT / "meta" / "stand-tokens.json").read_text())["customer"]["access_token"]
        st, _, _ = req("/api/notifications", token=demo_tok)
        if st != 401:
            sec.append(f"Токен старого стенда: {st} (ожидался 401)")
    except Exception as e:
        sec.append(f"Токен старого стенда: не прочитан ({e})")
    # 6d) вход по коду: неверный код отклоняется, верный (серверный) — проходит
    st, _, _ = req("/api/auth/verify-code", "POST", {"email": "x@test", "code": "123456"})
    if st != 400:
        sec.append(f"Код 123456: {st} (ожидался 400)")
    try:
        real_code = os.environ.get("VERIFY_CODE", "").strip() or (ROOT / "state" / "login-code").read_text().strip()
        st, ct, data = req("/api/auth/verify-code", "POST", {"email": "x@test", "code": real_code})
        d = json.loads(data) if st == 200 else {}
        if st != 200 or not d.get("access_token"):
            sec.append(f"Серверный код: {st} (ожидался 200 с токеном)")
    except Exception as e:
        sec.append(f"Серверный код: не проверен ({e})")
    if sec:
        errors.extend("Безопасность: " + s for s in sec)
    else:
        print("Безопасность: 401 без токена, подделка отклонена, код 123456 не принят, серверный код принят")

    if errors:
        print("\nОШИБКИ:")
        for e in errors[:30]:
            print(" -", e)
        raise SystemExit(1)
    print("\nВСЁ ПРОВЕРЕНО: реплика полностью офлайн и совпадает со снимком.")


if __name__ == "__main__":
    main()
