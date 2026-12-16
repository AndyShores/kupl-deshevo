# -*- coding: utf-8 -*-
r"""Самотест волны 5A: куки ЯМ из файла, пустая выдача не кэшируется,
троттлированный warning о недоступном ЯМ. Без сети: *_api.search,
yandex_api._relay_dom и aiohttp подменяются; кэш БД не трогается.

Запуск: python wave5A_selftest.py   (в корне проекта)
"""
import asyncio
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import avito_api          # noqa: E402
import config             # noqa: E402
import cross              # noqa: E402
import store              # noqa: E402
import wb_api             # noqa: E402
import yandex_api         # noqa: E402
import ozon_api           # noqa: E402

# Кэш БД не трогаем (в тестовой среде таблицы могут не существовать)
_noop_get = lambda *a, **k: None
_noop_set = lambda *a, **k: None
store.cache_get = _noop_get
store.cache_set = _noop_set

ORIG_COOKIES_FILE = config.YANDEX_COOKIES_FILE
TEMP_DIR = tempfile.mkdtemp(prefix="wave5A_")
TITLE = "Honor MagicBook X16"
FAILS: list[str] = []
TRACE: list[str] = []


def say(line: str = "") -> None:
    TRACE.append(line)
    print(line)


def check(name: str, ok: bool, detail: str = "") -> None:
    say(f"[{'OK' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


def write_cookie_file(name: str, content) -> str:
    p = os.path.join(TEMP_DIR, name)
    mode = "wb" if isinstance(content, bytes) else "w"
    with open(p, mode, **({} if isinstance(content, bytes)
                          else {"encoding": "utf-8"})) as f:
        f.write(content)
    return p


# ---------------- кейс 1: куки-файла нет ----------------

async def case_no_cookie_file():
    say("== кейс 1: куки-файла нет → {} и search не падает ==")

    async def fake_relay(url, js, wait_ms=9000):
        return "{}"

    orig_relay = yandex_api._relay_dom
    config.YANDEX_COOKIES_FILE = os.path.join(TEMP_DIR, "нет-такого-файла.txt")
    yandex_api._relay_dom = fake_relay
    try:
        check("_cookies() == {} когда файла нет", yandex_api._cookies() == {},
              str(yandex_api._cookies()))
        items = await yandex_api.search("тест", force=True)
        check("search не падает без куки-файла", items == [], repr(items))
    except Exception as e:
        check("search не падает без куки-файла", False, repr(e))
    finally:
        config.YANDEX_COOKIES_FILE = ORIG_COOKIES_FILE
        yandex_api._relay_dom = orig_relay


# ---------------- кейс 2: HTTP-заголовок «a=1; b=2» ----------------

def case_cookie_header():
    say("== кейс 2: HTTP-заголовок «a=1; b=2» → dict ==")
    p = write_cookie_file("cookies-header.txt", "a=1; b=2")
    config.YANDEX_COOKIES_FILE = p
    try:
        got = yandex_api._cookies()
        check("«a=1; b=2» → {'a':'1','b':'2'}", got == {"a": "1", "b": "2"},
              str(got))
        got2 = yandex_api._cookies()
        check("повторный вызов отдаёт тот же результат (кэш)",
              got2 == {"a": "1", "b": "2"}, str(got2))
    finally:
        config.YANDEX_COOKIES_FILE = ORIG_COOKIES_FILE


# ---------------- кейс 3: Netscape cookies.txt ----------------

def case_cookie_netscape():
    say("== кейс 3: Netscape cookies.txt (таб-разделка, 7 колонок) ==")
    content = (
        "# Netscape HTTP Cookie File\n"
        "# https://market.yandex.ru/\n"
        ".market.yandex.ru\tTRUE\t/\tFALSE\t2147483647\tyandexuid\t123456789012\n"
        ".market.yandex.ru\tTRUE\t/\tTRUE\t2147483647\tsession_id\tabc123XYZ\n"
    )
    p = write_cookie_file("cookies-netscape.txt", content)
    config.YANDEX_COOKIES_FILE = p
    try:
        got = yandex_api._cookies()
        check("yandexuid распарсен", got.get("yandexuid") == "123456789012",
              str(got))
        check("session_id распарсен", got.get("session_id") == "abc123XYZ",
              str(got))
        check("лишних ключей нет", set(got) == {"yandexuid", "session_id"},
              str(set(got)))
    finally:
        config.YANDEX_COOKIES_FILE = ORIG_COOKIES_FILE


# ---------------- кейс 4: битый файл (двоичные байты) ----------------

def case_cookie_broken():
    say("== кейс 4: битый файл (двоичные байты) → {} без исключения ==")
    p = write_cookie_file("cookies-broken.bin", bytes(range(256)))
    config.YANDEX_COOKIES_FILE = p
    try:
        got = yandex_api._cookies()
        check("бинарный мусор → {} без исключения", got == {}, str(got)[:120])
    except Exception as e:
        check("бинарный мусор → {} без исключения", False, repr(e))
    finally:
        config.YANDEX_COOKIES_FILE = ORIG_COOKIES_FILE


# ---------------- кейс 5: пустая выдача не кэшируется ----------------

async def case_search_cache():
    say("== кейс 5: пустая выдача НЕ кэшируется, непустая кэшируется ==")
    calls: list[tuple] = []
    orig_relay = yandex_api._relay_dom
    store.cache_set = lambda *a, **k: calls.append((a, k))
    try:
        async def empty_relay(url, js, wait_ms=9000):
            return json.dumps({"captcha": False, "items": []})

        yandex_api._relay_dom = empty_relay
        items = await yandex_api.search("пустый запрос", force=True)
        check("пустая выдача → []", items == [], str(items))
        check("пустая выдача НЕ пишется в кэш", len(calls) == 0, str(calls))

        async def noprice_relay(url, js, wait_ms=9000):
            return json.dumps({"captcha": False, "items": [
                {"id": "1", "href": "/product--x/1234567890123",
                 "title": "Без цены", "price": ""}]})

        yandex_api._relay_dom = noprice_relay
        items = await yandex_api.search("без цен", force=True)
        check("выдача без цен → [] и без записи в кэш",
              items == [] and len(calls) == 0, str((items, calls)))

        async def ok_relay(url, js, wait_ms=9000):
            return json.dumps({"captcha": False, "items": [
                {"id": "1", "href": "/product--x/1234567890123",
                 "title": "Ноутбук", "price": "50 000 ₽"}]})

        yandex_api._relay_dom = ok_relay
        items = await yandex_api.search("ноутбук", force=True)
        check("непустая выдача → 1 товар с ценой",
              len(items) == 1 and items[0]["price_u"] == 5_000_000,
              str(items))
        check("непустая выдача пишется в кэш (ровно 1 запись)",
              len(calls) == 1, str(len(calls)))
        if calls:
            args, _kw = calls[0]
            check("кэш: таблица yandex_search_cache",
                  args[0] == "yandex_search_cache", str(args[0]))
            payload = args[3] if len(args) > 3 else {}
            check("кэш: payload содержит items с товаром",
                  isinstance(payload, dict)
                  and len(payload.get("items", [])) == 1,
                  str(payload)[:120])
    finally:
        store.cache_set = _noop_set
        yandex_api._relay_dom = orig_relay


# ---------------- кейс 6: троттлинг warning о недоступном ЯМ ----------------

async def _dead_wb(q, force=False):
    raise wb_api.WbError("тест")


async def _empty_ozon(q, limit=30, force=False):
    return []


async def _empty_avito(q, limit=30, force=False, region="moskva"):
    return []


async def _empty_yandex(q, limit=30, force=False):
    return []


async def _err_yandex(q, limit=30, force=False):
    raise yandex_api.YandexError("капча SmartCaptcha")


async def case_alert_throttle():
    say("== кейс 6: warning «ЯМ: нет выдачи» троттлится ==")
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    cross.log.addHandler(h)
    orig_level = cross.log.level
    cross.log.setLevel(logging.WARNING)
    orig_searches = (wb_api.search, ozon_api.search, avito_api.search,
                     yandex_api.search)
    try:
        # 6a: прямой двойной вызов — одно сообщение
        cross._last_ym_alert = (time.monotonic()
                                - config.YANDEX_STALE_ALERT_S - 5)
        buf.truncate(0)
        buf.seek(0)
        cross._ym_unavailable_alert()
        cross._ym_unavailable_alert()
        check("два вызова подряд → одно сообщение",
              buf.getvalue().count("ЯМ: нет выдачи") == 1,
              str(buf.getvalue().count("ЯМ: нет выдачи")))
        check("текст warning точный",
              "ЯМ: нет выдачи (проверь куки/релей)" in buf.getvalue(),
              buf.getvalue().strip()[:120])

        # 6b: после интервала — снова пишется
        cross._last_ym_alert = (time.monotonic()
                                - config.YANDEX_STALE_ALERT_S - 5)
        buf.truncate(0)
        buf.seek(0)
        cross._ym_unavailable_alert()
        check("после интервала warning снова пишется",
              buf.getvalue().count("ЯМ: нет выдачи") == 1,
              str(buf.getvalue().count("ЯМ: нет выдачи")))
        check("интервал берётся из конфига",
              config.YANDEX_STALE_ALERT_S > 0,
              str(config.YANDEX_STALE_ALERT_S))

        # 6c: интеграция — пустая выдача ЯМ в cross.offers
        wb_api.search = _dead_wb
        ozon_api.search = _empty_ozon
        avito_api.search = _empty_avito
        yandex_api.search = _empty_yandex
        cross._last_ym_alert = (time.monotonic()
                                - config.YANDEX_STALE_ALERT_S - 5)
        buf.truncate(0)
        buf.seek(0)
        out1 = await cross.offers(TITLE)
        out2 = await cross.offers(TITLE)
        check("offers с пустым ЯМ не падает, список",
              isinstance(out1, list) and isinstance(out2, list),
              f"{type(out1).__name__}, {type(out2).__name__}")
        check("два offers с пустой выдачей → одно предупреждение",
              buf.getvalue().count("ЯМ: нет выдачи") == 1,
              str(buf.getvalue().count("ЯМ: нет выдачи")))

        # 6d: интеграция — YandexError тоже даёт троттллированный warning
        yandex_api.search = _err_yandex
        cross._last_ym_alert = (time.monotonic()
                                - config.YANDEX_STALE_ALERT_S - 5)
        buf.truncate(0)
        buf.seek(0)
        await cross.offers(TITLE)
        await cross.offers(TITLE)
        check("YandexError → предупреждение тоже троттлится",
              buf.getvalue().count("ЯМ: нет выдачи") == 1,
              str(buf.getvalue().count("ЯМ: нет выдачи")))
    finally:
        cross.log.removeHandler(h)
        cross.log.setLevel(orig_level)
        (wb_api.search, ozon_api.search, avito_api.search,
         yandex_api.search) = orig_searches


# ---------------- кейс 7: регрессия — куки выключены =================

class _FakeResp:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return {"ok": True, "value": "{}"}


class _FakeSession:
    def __init__(self, sink):
        self._sink = sink

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, json=None, timeout=None):
        self._sink.append(json)
        return _FakeResp()


async def case_regression_no_cookies():
    say("== кейс 7: YANDEX_COOKIES_FILE='' — тело запроса как прежде ==")
    bodies: list[dict] = []
    fake = types.SimpleNamespace(
        ClientSession=lambda: _FakeSession(bodies),
        ClientError=Exception,
        ClientTimeout=lambda **kw: None,
    )
    orig_aiohttp = yandex_api.aiohttp
    yandex_api.aiohttp = fake
    try:
        config.YANDEX_COOKIES_FILE = ""
        await yandex_api._relay_dom("https://market.yandex.ru/search?text=x",
                                    "js", 100)
        check("куки выключены → поля «cookies» НЕТ (как прежде)",
              "cookies" not in bodies[-1], str(bodies[-1]))
        check("тело содержит url/js/wait_ms",
              bodies[-1].get("url") and bodies[-1].get("js") == "js"
              and bodies[-1].get("wait_ms") == 100, str(bodies[-1]))

        p = write_cookie_file("cookies-regress.txt", "c=3")
        config.YANDEX_COOKIES_FILE = p
        await yandex_api._relay_dom("https://market.yandex.ru/search?text=x",
                                    "js", 100)
        check("куки заданы → поле «cookies» присутствует",
              bodies[-1].get("cookies") == {"c": "3"}, str(bodies[-1]))
    finally:
        yandex_api.aiohttp = orig_aiohttp
        config.YANDEX_COOKIES_FILE = ORIG_COOKIES_FILE


async def main():
    await case_no_cookie_file()
    case_cookie_header()
    case_cookie_netscape()
    case_cookie_broken()
    await case_search_cache()
    await case_alert_throttle()
    await case_regression_no_cookies()
    shutil.rmtree(TEMP_DIR, ignore_errors=True)
    say()
    say(f"ИТОГ: {len(FAILS)} падений"
        + (": " + ", ".join(FAILS) if FAILS else ""))
    with open("wave5A_selftest_trace.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(TRACE) + "\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))