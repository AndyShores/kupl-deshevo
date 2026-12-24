# -*- coding: utf-8 -*-
"""Wave 14 (17.12.2026): веб-панель администратора (webadmin/rtsettings).

Проверяет: favicon (ICO/PNG/SVG), вход по паролю и cookie, аналитику,
настройки времени выполнения (скаляры, сброс, валидация), провайдеров LLM
(правка/маска ключа/добавление/удаление/сброс), очередь моделей и
сохранение переопределений между перезапусками (apply_overrides).
"""
import asyncio
import copy
import io
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

import config
import rtsettings
import store
import verdict
import webadmin

fails = 0
passed = 0


def check(name, got, want):
    global fails, passed
    ok = got == want
    if ok:
        passed += 1
        print("OK  ", name)
    else:
        fails += 1
        print("FAIL", name, "got=%r want=%r" % (got, want))


TMP = Path(tempfile.mkdtemp(prefix="kupl_wave14_"))
ORIG_DB = config.DB_FILE
ORIG_PWFILE = config.WEBADMIN_PASSWORD_FILE
ORIG_PW = config.WEBADMIN_PASSWORD
ORIG_SECRET = config.WEBADMIN_SECRET


async def run():
    config.DB_FILE = TMP / "cache.db"
    config.WEBADMIN_PASSWORD_FILE = TMP / ".webadmin_password"
    config.WEBADMIN_PASSWORD = ""
    config.WEBADMIN_SECRET = ""
    store.init_db()
    rtsettings.apply_overrides()

    # --- favicon артефакты ---
    check("favicon: SVG валиден", webadmin._FAVICON_SVG.startswith(b"<svg")
          and b"</svg>" in webadmin._FAVICON_SVG, True)
    check("favicon: ICO заголовок", webadmin._FAVICON_ICO[:4], b"\x00\x00\x01\x00")
    check("favicon: PNG сигнатура 32", webadmin._FAVICON_PNG32[:8],
          b"\x89PNG\r\n\x1a\n")
    check("favicon: PNG 180 для apple", webadmin._FAVICON_PNG180[16:20],
          (180).to_bytes(4, "big"))

    app = webadmin.make_app()
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        r = await client.get("/favicon.ico")
        check("GET /favicon.ico 200", r.status, 200)
        check("favicon.ico content-type", r.headers.get("Content-Type"),
              "image/x-icon")
        body = await r.read()
        check("favicon.ico size", len(body) > 100, True)
        r = await client.get("/favicon.svg")
        check("GET /favicon.svg 200", r.status, 200)
        check("favicon.svg content-type", r.headers.get("Content-Type"),
              "image/svg+xml")
        r = await client.get("/favicon-32.png")
        check("GET /favicon-32.png 200", r.status, 200)
        r = await client.get("/health")
        check("GET /health 200", r.status, 200)
        j = await r.json()
        check("health ok", j.get("ok"), True)

        # --- без входа доступа нет ---
        r = await client.get("/", allow_redirects=False)
        check("GET / без входа → 303 на /login", (r.status, r.headers.get("Location")),
              (302, "/login"))
        r = await client.get("/api/overview", allow_redirects=False)
        check("GET /api без входа → 401", r.status, 401)
        r = await client.get("/login")
        check("GET /login 200", r.status, 200)
        check("login: favicon в head", "/favicon.svg" in await r.text(), True)

        # --- пароль сгенерирован при первом старте ---
        stored = store.setting_get("webadmin_password")
        check("пароль: хеш в БД создан", bool(stored) and "$" in str(stored), True)
        check("пароль: файл .webadmin_password создан",
              config.WEBADMIN_PASSWORD_FILE.exists(), True)
        pw = config.WEBADMIN_PASSWORD_FILE.read_text(encoding="utf-8")
        check("пароль: в файле не пусто", len(pw) >= 12, True)
        check("пароль: в БД не открытым текстом", pw not in str(stored), True)

        r = await client.post("/login", data={"password": "wrong"},
                              allow_redirects=False)
        check("POST /login неверный → 401", r.status, 401)
        r = await client.post("/login", data={"password": pw},
                              allow_redirects=False)
        check("POST /login верный → 302", r.status, 302)
        check("cookie сессии установлена",
              any(c.key == webadmin.COOKIE for c in client.session.cookie_jar),
              True)

        r = await client.get("/")
        check("GET / после входа 200", r.status, 200)
        html_text = await r.text()
        check("дашборд: заголовок и favicon",
              ("Аналитика" in html_text, "/favicon.svg" in html_text), (True, True))
        r = await client.get("/providers")
        check("GET /providers 200", r.status, 200)
        check("providers: есть раздел очереди", "Очередь моделей" in await r.text(),
              True)
        r = await client.get("/settings")
        check("GET /settings 200", r.status, 200)
        check("settings: есть семантика", "Семантический слой" in await r.text(),
              True)

        # --- аналитика ---
        store.event_log(1, "start", platform="wb", city="Москва")
        store.event_log(1, "compare", platform="wb", city="Москва")
        store.event_log(2, "compare", platform="ozon", city="Санкт-Петербург")
        store.event_log(2, "watch_add", platform="ozon")
        r = await client.get("/api/overview?days=7")
        check("GET /api/overview 200", r.status, 200)
        j = await r.json()
        check("analytics: события периода", j["totals"]["events"], 4)
        check("analytics: пользователи периода", j["totals"]["users"], 2)
        check("analytics: серия по дням ≥7", len(j["series"]) >= 7, True)
        check("analytics: воронка start", j["funnel"]["start"], 1)
        check("analytics: площадка wb", j["platforms"]["wb"]["events"], 2)
        check("analytics: город Москва", ["Москва", 1] in j["cities"], True)
        check("analytics: recent непустой", len(j["recent"]), 4)
        check("analytics: ключи semantic/caches/watches",
              all(k in j for k in ("semantic", "caches", "watches", "db_size")),
              True)

        # --- скаляры: сохранение, валидация, сброс ---
        r = await client.post("/api/settings", json={
            "scalars": {"LLM_TOTAL_TIMEOUT": "90", "SEMANTIC_TIMEOUT": 15,
                        "LLM_REVIEW": "0"}})
        check("POST /api/settings 200", r.status, 200)
        check("scalar: LLM_TOTAL_TIMEOUT применён", config.LLM_TOTAL_TIMEOUT, 90.0)
        check("scalar: SEMANTIC_TIMEOUT применён", config.SEMANTIC_TIMEOUT, 15.0)
        check("scalar: bool LLM_REVIEW", config.LLM_REVIEW, False)
        check("scalar: в БД", store.setting_get("s.LLM_TOTAL_TIMEOUT"), 90.0)
        r = await client.post("/api/settings", json={
            "scalars": {"LLM_TOTAL_TIMEOUT": "99999"}})
        check("scalar: вне диапазона → 400", r.status, 400)
        check("scalar: значение не изменено", config.LLM_TOTAL_TIMEOUT, 90.0)
        r = await client.post("/api/settings", json={
            "scalars": {"NOT_A_SETTING": 1}})
        check("scalar: неизвестный ключ → 400", r.status, 400)
        r = await client.post("/api/settings", json={"reset": ["SEMANTIC_TIMEOUT"]})
        check("reset scalar 200", r.status, 200)
        check("reset scalar применён", config.SEMANTIC_TIMEOUT != 15.0, True)
        check("reset scalar: дефолт из импорта", config.SEMANTIC_TIMEOUT,
              float(rtsettings._IMPORT_DEFAULTS["SEMANTIC_TIMEOUT"]))

        # --- провайдеры: правка, маска ключа, сброс ---
        def_eps = copy.deepcopy(config.LLM_DEFAULT_ENDPOINTS)
        def_chain = list(config.LLM_DEFAULT_CHAIN)
        r = await client.post("/api/providers/fevm", json={
            "model": "test-model-x", "effort": "high", "queue_wait": "5",
            "api_key": "sk-secret-should-not-leak"})
        check("POST /api/providers/fevm 200", r.status, 200)
        ep = config.LLM_ENDPOINTS["fevm"]
        check("provider: модель применена", ep["model"], "test-model-x")
        check("provider: effort применён", ep["effort"], "high")
        check("provider: queue_wait применён", ep["queue_wait"], 5.0)
        check("provider: ключ применён",
              ep["api_key"], "sk-secret-should-not-leak")
        r = await client.get("/api/providers")
        raw = await r.text()
        check("provider: ключ НЕ возвращается в API", "sk-secret-should-not-leak"
              not in raw, True)
        j = await r.json()
        fe = [p for p in j["providers"] if p["name"] == "fevm"][0]
        check("provider: has_api_key", fe["has_api_key"], True)
        check("provider: маска ключа есть", "…" in fe["api_key_masked"], True)
        r = await client.post("/api/providers/fevm", json={"api_key": ""})
        check("provider: пустой ключ = не менять",
              config.LLM_ENDPOINTS["fevm"]["api_key"],
              "sk-secret-should-not-leak")
        r = await client.post("/api/providers/fevm", json={"base_url": "ftp://x"})
        check("provider: битый base_url → 400", r.status, 400)
        r = await client.post("/api/providers/fevm/reset", json={})
        check("provider: reset 200", r.status, 200)
        check("provider: reset вернул модель .env",
              config.LLM_ENDPOINTS["fevm"]["model"], def_eps["fevm"]["model"])
        check("provider: reset вернул ключ .env",
              config.LLM_ENDPOINTS["fevm"]["api_key"], def_eps["fevm"]["api_key"])

        # --- добавление/очередь/удаление провайдера ---
        r = await client.post("/api/providers", json={
            "name": "custom1", "model": "m1", "base_url": "http://10.0.0.1:9000/v1",
            "api_key": "k12345678", "effort": "low", "queue_wait": 1.5,
            "busy_when": "any", "status_url": "",
            "slots_urls": "http://10.0.0.1:9000/slots"})
        check("POST /api/providers (новый) 200", r.status, 200)
        check("provider: добавлен в endpoints", "custom1" in config.LLM_ENDPOINTS,
              True)
        check("provider: добавлен в конец цепочки", config.LLM_CHAIN[-1], "custom1")
        check("provider: slots_urls разобраны",
              config.LLM_ENDPOINTS["custom1"]["slots_urls"],
              ["http://10.0.0.1:9000/slots"])
        r = await client.post("/api/providers", json={
            "name": "custom1", "model": "m", "base_url": "http://x.ru/v1"})
        check("provider: дубль имени → 400", r.status, 400)
        r = await client.post("/api/providers", json={
            "name": "nourl", "model": "m"})
        check("provider: без base_url → 400", r.status, 400)
        r = await client.post("/api/queue", json={
            "chain": ["custom1"] + [n for n in def_chain if n != "custom1"]})
        check("POST /api/queue 200", r.status, 200)
        check("queue: порядок изменён", config.LLM_CHAIN[0], "custom1")
        r = await client.post("/api/queue", json={"chain": []})
        check("queue: пустая цепочка → 400", r.status, 400)
        r = await client.post("/api/queue", json={"chain": ["nope"]})
        check("queue: неизвестный провайдер → 400", r.status, 400)
        r = await client.post("/api/providers/custom1", json={"enabled": False})
        check("provider: отключение убирает из очереди",
              "custom1" in config.LLM_CHAIN, False)
        r = await client.post("/api/providers/custom1", json={"enabled": True})
        check("provider: включение возвращает в очередь",
              "custom1" in config.LLM_CHAIN, True)
        r = await client.delete("/api/providers/fevm")
        check("provider: встроенный удалить нельзя → 400", r.status, 400)
        r = await client.delete("/api/providers/custom1")
        check("provider: удаление добавленного 200", r.status, 200)
        check("provider: удалён из endpoints",
              "custom1" in config.LLM_ENDPOINTS, False)
        check("provider: удалён из очереди", "custom1" in config.LLM_CHAIN, False)
        r = await client.post("/api/queue/reset", json={})
        check("queue reset 200", r.status, 200)
        check("queue reset вернул порядок", config.LLM_CHAIN, def_chain)

        # --- переопределения переживают перезапуск ---
        r = await client.post("/api/settings", json={
            "scalars": {"LLM_TOTAL_TIMEOUT": "77"}})
        r = await client.post("/api/providers/tesla4070", json={"model": "4070-x"})
        check("подготовка к рестарту 200", r.status, 200)
        config.LLM_TOTAL_TIMEOUT = 150.0
        config.LLM_ENDPOINTS = copy.deepcopy(def_eps)
        config.LLM_CHAIN = list(def_chain)
        rtsettings.apply_overrides()
        check("рестарт: скаляр восстановлен", config.LLM_TOTAL_TIMEOUT, 77.0)
        check("рестарт: провайдер восстановлен",
              config.LLM_ENDPOINTS["tesla4070"]["model"], "4070-x")
        check("рестарт: цепочка на месте", config.LLM_CHAIN, def_chain)

        # --- статус провайдеров (мок: без сети → просто 200 и структура) ---
        r = await client.get("/api/providers/status")
        check("GET /api/providers/status 200", r.status, 200)
        j = await r.json()
        check("status: все провайдеры в ответе",
              set(j["status"].keys()), set(config.LLM_ENDPOINTS.keys()))

        # --- смена пароля ---
        r = await client.post("/api/password", json={
            "old": "wrong-old", "new": "newpassword1"})
        check("password: неверный старый → 400", r.status, 400)
        r = await client.post("/api/password", json={
            "old": pw, "new": "short"})
        check("password: короткий новый → 400", r.status, 400)
        r = await client.post("/api/password", json={
            "old": pw, "new": "newpassword1"})
        check("password: смена 200", r.status, 200)
        check("password: новый работает",
              webadmin._check_password("newpassword1"), True)
        check("password: старый не работает",
              webadmin._check_password(pw), False)
        check("password: файл обновлён",
              config.WEBADMIN_PASSWORD_FILE.read_text(encoding="utf-8"),
              "newpassword1")

        r = await client.get("/logout", allow_redirects=False)
        check("logout → 302", r.status, 302)
        r = await client.get("/", allow_redirects=False)
        check("после logout доступа нет", r.status, 302)

        # --- reset всех скаляров возвращает дефолты ---
        rtsettings.reset_scalars()
        check("reset_scalars: LLM_TOTAL_TIMEOUT", config.LLM_TOTAL_TIMEOUT,
              float(rtsettings._IMPORT_DEFAULTS["LLM_TOTAL_TIMEOUT"]))
        check("reset_scalars: LLM_REVIEW", config.LLM_REVIEW,
              bool(rtsettings._IMPORT_DEFAULTS["LLM_REVIEW"]))
    finally:
        await client.close()


try:
    asyncio.run(run())
finally:
    config.DB_FILE = ORIG_DB
    config.WEBADMIN_PASSWORD_FILE = ORIG_PWFILE
    config.WEBADMIN_PASSWORD = ORIG_PW
    config.WEBADMIN_SECRET = ORIG_SECRET
    try:
        shutil.rmtree(TMP, ignore_errors=True)
    except OSError:
        pass

print("PASSED=%d FAILS=%d" % (passed, fails))
