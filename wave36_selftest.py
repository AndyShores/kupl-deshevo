# -*- coding: utf-8 -*-
"""Wave 36 (26.12.2026): метрики качества/скорости в админке + runtime-ручки.

Офлайн: временная SQLite, заглушки таймингов/релея. Покрывает:
  1) rtsettings: новые волна-36 ручки зарегистрированы, принуждение типов,
     применение без перезапуска, отказ некорректного/неизвестного ключа;
  2) webadmin «Качество и скорость»: /api/quality отдаёт timings/relay/
     golden/empty_names; метрики релея — через HTTP-stub-сервер (контракт
     волны 39: _relay_health() делает GET config.RELAY_URL + "/stats",
     in-process import relay удалён);
  3) релей недоступен (мёртвый порт) → relay=None («нет данных» на клиенте);
  4) match_golden_baseline.json отсутствует → golden=None ( gracefully);
  5) счётчик подписок без имени через store (read-only);
  6) разбор _run_match_golden и ошибка при отсутствии раннера;
  7) маршруты зарегистрированы, страница рендерит якоря.
"""
import asyncio
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import aiohttp.test_utils
from aiohttp import web

import config  # noqa: E402
import rtsettings  # noqa: E402
import store  # noqa: E402
import webadmin  # noqa: E402

CHECKS = 0
FAILS = []


def check(name, ok, detail=""):
    global CHECKS
    CHECKS += 1
    if ok:
        print("OK   " + name)
    else:
        FAILS.append(name)
        print("FAIL " + name + (" :: " + str(detail) if detail else ""))


def run(coro):
    return asyncio.run(coro)


class _StubRelay:
    """HTTP-stub релея (/stats) на своём потоке+event loop, ephemeral port.

    Отдельный поток нужен, потому что _relay_health() ходит блокирующим
    urllib из основного цикла — он бы сам заблокировал loop stub-сервера.
    """

    def __init__(self, payload):
        self.payload = payload
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.thread = None
        self.runner = None
        self.port = None

    def __enter__(self):
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()
        if not self.ready.wait(10):
            raise RuntimeError("stub-релей не стартовал")
        return self

    def _serve(self):
        asyncio.set_event_loop(self.loop)

        async def handle(request):
            return web.json_response(self.payload)

        app = web.Application()
        app.router.add_get("/stats", handle)

        async def _start():
            self.runner = web.AppRunner(app)
            await self.runner.setup()
            site = web.TCPSite(self.runner, "127.0.0.1", 0)
            await site.start()
            self.port = site._server.sockets[0].getsockname()[1]
            self.ready.set()

        self.loop.run_until_complete(_start())
        self.loop.run_forever()

    def __exit__(self, *_):
        async def _cleanup():
            await self.runner.cleanup()

        try:
            # сначала дожидаемся cleanup (он гасит site/accept-таски),
            # иначе loop.stop() оставит pending-таски → stderr-шум
            asyncio.run_coroutine_threadsafe(_cleanup(), self.loop).result(5)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        if self.thread:
            self.thread.join(5)
        self.loop.close()


orig_db = config.DB_FILE
tmpdir = tempfile.mkdtemp(prefix="wave36_")
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()

    # ---------------- 1. rtsettings: ручки волны 36 ----------------
    need = ("DELIVERY_DISPLAY", "AVITO_USED_BLOCK", "PLATFORM_TIMEOUT_WB",
            "PLATFORM_TIMEOUT_OZON", "PLATFORM_TIMEOUT_AVITO",
            "PLATFORM_TIMEOUT_YANDEX", "VERDICT_CACHE_TTL_S")
    check("rtsettings.SCALARS: ручки волны 36 присутствуют",
          all(k in rtsettings.SCALARS for k in need),
          [k for k in need if k not in rtsettings.SCALARS])
    check("rtsettings.CHOICES: DELIVERY_DISPLAY = separate/merged",
          rtsettings.CHOICES.get("DELIVERY_DISPLAY") == ["separate", "merged"],
          rtsettings.CHOICES.get("DELIVERY_DISPLAY"))
    check("типы: str / bool / float / int",
          rtsettings.SCALARS["DELIVERY_DISPLAY"][0] == "str"
          and rtsettings.SCALARS["AVITO_USED_BLOCK"][0] == "bool"
          and rtsettings.SCALARS["PLATFORM_TIMEOUT_WB"][0] == "float"
          and rtsettings.SCALARS["VERDICT_CACHE_TTL_S"][0] == "int")

    orig = {k: getattr(config, k, None) for k in need}
    try:
        ok_s, err = rtsettings.update_scalars({
            "DELIVERY_DISPLAY": "merged", "AVITO_USED_BLOCK": "0",
            "PLATFORM_TIMEOUT_WB": 30, "VERDICT_CACHE_TTL_S": 600})
        check("rtsettings: ручки применяются без перезапуска",
              ok_s and config.DELIVERY_DISPLAY == "merged"
              and config.AVITO_USED_BLOCK is False
              and config.PLATFORM_TIMEOUT_WB == 30.0
              and config.VERDICT_CACHE_TTL_S == 600, err)
        ok2, err2 = rtsettings.update_scalars({"DELIVERY_DISPLAY": "bogus"})
        check("rtsettings: некорректный DELIVERY_DISPLAY отклонён",
              (not ok2) and "separate" in err2, err2)
        ok3, err3 = rtsettings.update_scalars({"NOT_A_KNOB": 1})
        check("rtsettings: неизвестный ключ отклонён (без изменений)",
              not ok3, err3)
    finally:
        rtsettings.reset_scalars(list(need))
        for k, v in orig.items():
            setattr(config, k, v)

    # ---------------- заглушки телеметрии/релея/авторизации ----------------
    orig_stage = store.stage_stats
    orig_authed = webadmin._authed
    orig_baseline_path = webadmin._GOLDEN_BASELINE
    orig_runner = webadmin._GOLDEN_RUNNER
    orig_run = webadmin._run_match_golden
    orig_relay_url = config.RELAY_URL

    store.stage_stats = lambda days=7: {
        "total": {"n": 2, "p50": 1000.0, "p90": 2000.0, "avg": 1500.0,
                  "max": 2000.0}}
    webadmin._authed = lambda req: True

    try:
        # ---------------- 2. /api/quality со стабами ----------------
        # метрики релея — через HTTP-stub (контракт волны 39: GET /stats,
        # in-process import relay удалён из _relay_health())
        stub_stats = {
            "ozon": {"attempts": 5, "ok": 4, "blocked": 0, "captcha": 1,
                     "timeout": 0, "avg_seconds": 2.5, "tab_waits": 0},
            "_meta": {"max_tabs": 3}}
        with _StubRelay(stub_stats) as stub:
            config.RELAY_URL = f"http://127.0.0.1:{stub.port}"
            try:
                req = aiohttp.test_utils.make_mocked_request(
                    "GET", "/api/quality")
                j = json.loads(run(webadmin.api_quality(req)).text)
            finally:
                config.RELAY_URL = orig_relay_url
        check("api_quality: ok + timings из stage_stats",
              j.get("ok") is True and j["timings"]["total"]["p50"] == 1000.0,
              j)
        check("api_quality: relay из HTTP-stub /stats",
              (j.get("relay") or {}).get("ozon", {}).get("ok") == 4,
              j.get("relay"))
        check("api_quality: golden baseline прочитан",
              (j.get("golden") or {}).get("similar", {}).get("precision")
              is not None, j.get("golden"))
        check("api_quality: empty_names — dict с площадками",
              isinstance(j.get("empty_names"), dict)
              and "wb" in j["empty_names"], j.get("empty_names"))

        # ---------------- 3. релей недоступен → None ----------------
        dead = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        dead.bind(("127.0.0.1", 0))  # bind без listen: connect → refused
        dead_port = dead.getsockname()[1]
        try:
            config.RELAY_URL = f"http://127.0.0.1:{dead_port}"
            req2 = aiohttp.test_utils.make_mocked_request(
                "GET", "/api/quality")
            j2 = json.loads(run(webadmin.api_quality(req2)).text)
            check("api_quality: релей недоступен → relay None",
                  j2.get("relay") is None, j2.get("relay"))
        finally:
            config.RELAY_URL = orig_relay_url
            dead.close()

        # ---------------- 4. baseline нет → None ----------------
        webadmin._GOLDEN_BASELINE = os.path.join(tmpdir, "no_such_baseline.json")
        check("golden baseline отсутствует → None",
              webadmin._golden_baseline() is None)
        req3 = aiohttp.test_utils.make_mocked_request("GET", "/api/quality")
        j3 = json.loads(run(webadmin.api_quality(req3)).text)
        check("api_quality: golden None при отсутствии файла",
              j3.get("golden") is None, j3.get("golden"))
        webadmin._GOLDEN_BASELINE = orig_baseline_path

        # ---------------- 5. счётчик подписок без имени ----------------
        store.watch_add(101, 555, 200000)          # wb, name=''
        store.ozon_watch_add(101, 777, 300000)     # ozon, name=''
        en = webadmin._empty_name_watches()
        check("empty_names: новые безымянные подписки посчитаны",
              isinstance(en, dict) and en.get("wb", 0) >= 1
              and en.get("ozon", 0) >= 1, en)
        store.watch_name_set(101, "wb", 555, "Кроссовки")
        en2 = webadmin._empty_name_watches()
        check("empty_names: именованная подпись уменьшает счётчик",
              en2.get("wb", 99) < en.get("wb", 0), (en, en2))

        # ---------------- 6. разбор метрик и отсутствие раннера ----------------
        sample = ("== target similar (n=333, positive=same) ==\n"
                  "TP=113 FP=20 FN=21 TN=179 Precision=0.8496 "
                  "Recall=0.8433 F0.5=0.8483\n"
                  "== target query_conflict (scored=57, positive=qc_expect) ==\n"
                  "TP=34 FP=0 FN=23 TN=17 Precision=1.0000 "
                  "Recall=0.5965 F0.5=0.8808\n")
        found = webadmin._METRICS_RE.findall(sample)
        check("_run_match_golden: regex разбирает 2 строки метрик",
              len(found) == 2
              and webadmin._mk_metrics(found[0])["precision"] == 0.8496
              and webadmin._mk_metrics(found[1])["f05"] == 0.8808, found)
        webadmin._GOLDEN_RUNNER = os.path.join(tmpdir, "no_such_runner.py")
        try:
            webadmin._run_match_golden()
            check("_run_match_golden: раннер отсутствует → ошибка", False,
                  "не бросило")
        except RuntimeError:
            check("_run_match_golden: раннер отсутствует → ошибка", True)
        webadmin._GOLDEN_RUNNER = orig_runner

        # обработчик запуска с застабленным раннером
        webadmin._run_match_golden = lambda: {
            "similar": {"f05": 0.85}, "query_conflict": {"f05": 0.88}}
        req4 = aiohttp.test_utils.make_mocked_request(
            "POST", "/api/quality/match_golden/run")
        j4 = json.loads(run(webadmin.api_quality_golden_run(req4)).text)
        check("api_quality_golden_run: ok + результат",
              j4.get("ok") is True
              and j4["result"]["similar"]["f05"] == 0.85, j4)
        webadmin._run_match_golden = orig_run

        # ---------------- 7. маршруты и рендер страницы ----------------
        app = webadmin.make_app()
        paths = {r.resource.canonical for r in app.router.routes()
                 if r.resource is not None}
        check("маршруты: /quality, /api/quality, run зарегистрированы",
              {"/quality", "/api/quality",
               "/api/quality/match_golden/run"} <= paths, sorted(paths))
        html = webadmin._layout("Качество и скорость", "quality",
                                webadmin._QUALITY_BODY, webadmin._QUALITY_JS)
        check("страница: заголовок и якоря разделов",
              "Качество и скорость" in html
              and "Скорость стадий" in html
              and "Здоровье площадок" in html
              and "match-golden" in html
              and "Подписки без имени" in html, html[:200])
    finally:
        store.stage_stats = orig_stage
        webadmin._authed = orig_authed
        webadmin._GOLDEN_BASELINE = orig_baseline_path
        webadmin._GOLDEN_RUNNER = orig_runner
        webadmin._run_match_golden = orig_run

finally:
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", FAILS)
sys.exit(1 if FAILS else 0)