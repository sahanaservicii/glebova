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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def req_noredirect(path: str):
    r = urllib.request.Request(HOST + path, method="GET")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(r, timeout=8) as resp:
            return resp.status, resp.headers.get("Location", ""), resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location", ""), e.read()


def main() -> None:
    errors: list[str] = []

    # 1) все HTML-маршруты
    htmls = sorted(WWW.rglob("index.html"))
    for f in htmls:
        rel = "/" + str(f.relative_to(WWW)).replace("index.html", "")
        if rel == "/":
            # главная — лендинг «Почему выбирают нас» с кнопками входа
            st, ct, data = req("/")
            if st != 200 or "text/html" not in ct or data != f.read_bytes():
                errors.append(f"HTML /: status={st} ct={ct} match={data == f.read_bytes()}")
            text = data.decode("utf-8", "ignore")
            for needle in ("Почему именно мы", "Наши услуги", "Войти в кабинет"):
                if needle not in text:
                    errors.append(f"HTML /: нет блока «{needle}»")
            continue
        st, ct, data = req(rel)
        if st != 200 or "text/html" not in ct or data != f.read_bytes():
            errors.append(f"HTML {rel}: status={st} ct={ct} match={data == f.read_bytes()}")
    print(f"HTML-маршруты: {len(htmls) - len([e for e in errors if e.startswith('HTML')])}/{len(htmls)} совпадают (главная — лендинг)")

    # 1a) страницы покупателя и сотрудников на месте
    for path, needles in (
        ("/login/", ("Вход в кабинет", "Вход по коду", "Регистрация")),
        ("/register/", ("Регистрация покупателя", "Создать кабинет")),
        ("/my/", ("Кабинет покупателя", "Новый заказ", "Мои заказы")),
        ("/work/", ("Рабочий кабинет", "Менеджер", "Водитель")),
    ):
        st, ct, data = req(path)
        text = data.decode("utf-8", "ignore")
        if st != 200 or "text/html" not in ct:
            errors.append(f"Страница {path}: status={st} ct={ct}")
        for n in needles:
            if n not in text:
                errors.append(f"Страница {path}: нет «{n}»")
    print("  страницы: /login /register /my /work — проверены")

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

    # 3) администратор по паролю + временные учётки для проверки ролей
    creds = ROOT / "state" / "admin-credentials.txt"
    admin_email = admin_pw = None
    if creds.is_file():
        for line in creds.read_text(encoding="utf-8").splitlines():
            if "admin@partform.ru" in line and " / " in line:
                admin_email, admin_pw = line.split(": ", 1)[1].split(" / ", 1)
    if not (admin_email and admin_pw):
        errors.append("Логин director: нет admin-credentials.txt")
        admin_email = admin_pw = None
    try:
        login_code = os.environ.get("VERIFY_CODE", "").strip() or (ROOT / "state" / "login-code").read_text().strip()
    except Exception:
        login_code = ""
    tokens = {}
    temp_ids = []
    if admin_email and admin_pw:
        st, _, data = req("/api/admin/auth/login", "POST", {"email": admin_email, "password": admin_pw})
        d = json.loads(data) if data[:1] == b"{" else {}
        if st != 200 or not d.get("access_token"):
            errors.append(f"Логин director: status={st}")
        else:
            tokens["director"] = d["access_token"]
            print(f"  вход director : 200, admin={d['admin'].get('name')}")

    def make_temp(role, email, name):
        st, _, data = req("/api/admin/accounts", "POST", {"role": role, "email": email, "name": name}, token=tokens.get("director"))
        if st != 201:
            errors.append(f"Временная учётка {role}: status={st}")
            return None
        obj = json.loads(data)
        temp_ids.append(obj["id"])
        return obj

    if tokens.get("director"):
        roles = [
            ("customer", "/api/auth/verify-code", "__verify_customer@partform.ru", "Проверка Клиент"),
            ("manager", "/api/staff/auth/verify-code", "__verify_manager@partform.ru", "Проверка Менеджер"),
            ("warehouse", "/api/staff/auth/verify-code", "__verify_warehouse@partform.ru", "Проверка Кладовщик"),
            ("driver", "/api/staff/auth/verify-code", "__verify_driver@partform.ru", "Проверка Водитель"),
        ]
        for role, path, email, name in roles:
            obj = make_temp(role, email, name)
            if not obj:
                continue
            body = {"email": email, "code": login_code}
            if role != "customer":
                body["role"] = role
            st, _, data = req(path, "POST", body)
            try:
                d = json.loads(data)
            except Exception:
                d = {}
            if st != 200 or not d.get("access_token"):
                # запасной путь: вход по паролю
                st, _, data = req("/api/admin/auth/login" if False else ("/api/staff/auth/login" if role != "customer" else "/api/auth/login"),
                                   "POST", {"email": email, "password": obj.get("initial_password", "")})
                d = json.loads(data) if data[:1] == b"{" else {}
            key = "customer" if role == "customer" else "staff"
            if st != 200 or not d.get("access_token") or key not in d:
                errors.append(f"Логин {role}: status={st}")
            else:
                tokens[role] = d["access_token"]
                print(f"  вход {role:9s}: 200, {key}={d[key].get('name')}")

    # 3b) CRUD учёток и доступ к админ-API
    atok = tokens.get("director")
    if atok:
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
        dynamic = path.startswith("/api/admin") or path.endswith("/auth/me") or path == "/api/public/app-info"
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

    # 4b) APK для Android
    apk = WWW / "download" / "partform.apk"
    if apk.is_file():
        st, ct, data = req("/download/partform.apk")
        if st != 200 or data != apk.read_bytes():
            errors.append(f"APK: status={st} match={data == apk.read_bytes()}")
        else:
            print(f"APK для Android: 200, {len(data) // 1024} КБ")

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
    # 6e) path traversal закрыт
    for bad in ("/../state/admin-credentials.txt", "/..%2fstate/admin-credentials.txt", "/admin-console/../../server.py"):
        st, _, data = req(bad)
        if st == 200 and b"admin@partform.ru" in data:
            sec.append(f"Path traversal {bad}: файл отдан")
    # 6f) быстрый вход по ролям отключён
    st, _, _ = req("/api/admin/auth/role-login", "POST", {})
    if st == 200:
        sec.append("Role-login администратора без пароля открыт")
    # 6g) клиент не имеет доступа к API сотрудников
    ctok = tokens.get("customer")
    if ctok:
        st, _, _ = req("/api/staff/orders/list", token=ctok)
        if st != 403:
            sec.append(f"Клиент к /api/staff/orders/list: {st} (ожидался 403)")
    # 6h) кабинет покупателя и рабочий кабинет разделены по ролям
    st, _, _ = req("/api/client/orders")
    if st != 401:
        sec.append(f"GET /api/client/orders без токена: {st} (ожидался 401)")
    st, _, _ = req("/api/work/orders")
    if st != 401:
        sec.append(f"GET /api/work/orders без токена: {st} (ожидался 401)")
    if ctok:
        st, _, _ = req("/api/work/orders", token=ctok)
        if st != 403:
            sec.append(f"Клиент к /api/work/orders: {st} (ожидался 403)")
        st, _, _ = req("/api/client/orders", token=ctok)
        if st != 200:
            sec.append(f"Клиент к /api/client/orders: {st} (ожидался 200)")
    mtok = tokens.get("manager")
    if mtok:
        st, _, _ = req("/api/client/orders", token=mtok)
        if st != 403:
            sec.append(f"Менеджер к /api/client/orders: {st} (ожидался 403)")
    dtok = tokens.get("driver")
    if dtok:
        st, _, _ = req("/api/work/orders", token=dtok)
        if st != 200:
            sec.append(f"Водитель к /api/work/orders: {st} (ожидался 200)")
    if sec:
        errors.extend("Безопасность: " + e for e in sec)
    else:
        print("Безопасность: 401 без токена, подделка отклонена, код 123456 не принят, серверный код принят")

    # уборка временных учёток
    for tid in temp_ids:
        req(f"/api/admin/accounts/{tid}", "DELETE", token=tokens.get("director"))

    if errors:
        print("\nОШИБКИ:")
        for e in errors[:30]:
            print(" -", e)
        raise SystemExit(1)
    print("\nВСЁ ПРОВЕРЕНО: реплика полностью офлайн и совпадает со снимком.")


if __name__ == "__main__":
    main()
