# -*- coding: utf-8 -*-
"""Самотест волны 4C: три дефекта (Авито-регион, TokenDead, товары без цены).

Без сети: avito_api._relay_dom / все *_api.search подменяются monkeypatch.
Трассу пишет сам в wave4C_selftest_trace.txt (UTF-8, без BOM).
"""
import asyncio
import io
import logging
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import avito_api
import cross
import ozon_api
import store
import token_daemon
import verdict
import wb_api
import yandex_api

TRACE: list[str] = []
RESULTS: list[tuple[str, bool, str]] = []


def say(msg: str) -> None:
    TRACE.append(msg)
    print(msg)


def check(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append((name, cond, detail))
    say(f"[{'OK' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


# ---------------- общие заглушки ----------------

_store_cache_get = store.cache_get
_store_cache_set = store.cache_set
store.cache_get = lambda *a, **k: None
store.cache_set = lambda *a, **k: None

TITLE = "Смартфон Samsung Galaxy S24 Ultra 256 ГБ"


def _ozon_items():
    # Реальная выдача — разные тайтлы (дедуп _finish режет только дубли
    # одного товара по номеру в URL / нормализованному тайтлу).
    return [
        {"sku": "1", "title": TITLE, "price_u": 10_000_000, "url": "https://ozon.ru/1"},
        {"sku": "2", "title": TITLE + " (чек и гарантия)", "price_u": 20_000_000, "url": "https://ozon.ru/2"},
        {"sku": "3", "title": TITLE + " (доставка от продавца)", "price_u": None, "url": "https://ozon.ru/3"},
    ]


async def _empty_wb(q, force=False):
    return [], {}


async def _empty_ozon(q, limit=30, force=False):
    return []


async def _empty_avito(q, limit=30, force=False, region="moskva"):
    return []


async def _empty_yandex(q, limit=30, force=False):
    return []


# ---------------- кейс 1: регион Авито ----------------

async def case_avito_region():
    say("== кейс 1: регион Авито из url / фолбэк / мусор ==")
    captured: list[str] = []

    async def fake_relay(url, js, timeout):
        # url = f"{AVITO_BASE}/{region}?q=..." — достаем регион из пути
        part = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
        captured.append(part)
        return "[]"

    orig_relay = avito_api._relay_dom
    avito_api._relay_dom = fake_relay
    wb_api.search = _empty_wb
    ozon_api.search = _empty_ozon
    yandex_api.search = _empty_yandex
    try:
        # 1а: источник — карточка Авито с url → регион из ссылки
        captured.clear()
        await cross.offers(TITLE, source={
            "platform": "avito", "price_u": 5_000_000,
            "url": "https://www.avito.ru/sankt-peterburg/tovary/phone_123",
            "title": TITLE, "params": ""})
        check("1а источник-Авито: регион из url", captured == ["sankt-peterburg"],
              f"получено {captured}")

        # 1б: источник не Авито / без url → явный фолбэк moskva
        captured.clear()
        await cross.offers(TITLE, source={
            "platform": "wb", "price_u": 5_000_000,
            "url": "https://www.wildberries.ru/catalog/1/detail.aspx",
            "title": TITLE, "params": ""})
        check("1б без авито-url: фолбэк moskva", captured == ["moskva"],
              f"получено {captured}")

        # 1в: мусор в городе пользователя → валидация avito_api.search чистит до moskva
        captured.clear()
        try:
            await cross.offers(TITLE, city="Москва тест!!! город")
        except cross.Refusal:
            pass  # пустые заглушки всех площадок → честный отказ; регион уже захвачен
        check("1в мусор в городе: очищено до moskva", captured == ["moskva"],
              f"получено {captured}")

        # 1г: валидный слаг города проходит как есть
        captured.clear()
        try:
            await cross.offers(TITLE, city="sankt-peterburg")
        except cross.Refusal:
            pass
        check("1г валидный слаг города: проходит", captured == ["sankt-peterburg"],
              f"получено {captured}")
    finally:
        avito_api._relay_dom = orig_relay


# ---------------- кейс 2: TokenDead ----------------

async def case_token_dead():
    say("== кейс 2: TokenDead не летит наружу, пишет warning и алерт ==")
    alerts: list[str] = []

    async def dead_wb(q, force=False):
        raise wb_api.TokenDead("токен мёртв (HTTP 401)")

    async def one_item_ozon(q, limit=30, force=False):
        return _ozon_items()[:1]

    async def one_item_avito(q, limit=30, force=False, region="moskva"):
        return [{"title": TITLE, "price_u": 9_000_000, "url": "https://avito.ru/x_1"}]

    orig = (wb_api.search, ozon_api.search, avito_api.search,
            yandex_api.search, token_daemon.alert_admin)
    wb_api.search = dead_wb
    ozon_api.search = one_item_ozon
    avito_api.search = one_item_avito
    yandex_api.search = _empty_yandex
    token_daemon.alert_admin = lambda text: _collect(alerts, text)

    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    cross.log.addHandler(h)
    cross.log.setLevel(logging.WARNING)
    raised: BaseException | None = None
    try:
        out = await cross.offers(TITLE)
    except BaseException as e:  # наружу лететь не должно
        raised = e
        out = []
    finally:
        cross.log.removeHandler(h)
        (wb_api.search, ozon_api.search, avito_api.search,
         yandex_api.search, token_daemon.alert_admin) = orig

    check("2а исключение наружу не летит", raised is None, repr(raised))
    logtext = buf.getvalue()
    check("2б warning в логе про мёртвый токен",
          "токен WB мёртв" in logtext and "401" in logtext, logtext.strip()[:120])
    check("2в алерт админу — один вызов", len(alerts) == 1, str(alerts))
    plats = {o["platform"] for o in out}
    check("2г другие площадки отработали", {"ozon", "avito"} <= plats, str(plats))


def _collect(lst: list, text: str):
    async def _aw(t):
        lst.append(t)
    # alert_admin вызывается с одним аргументом и должен быть awaitable
    return _aw(text)


# ---------------- кейс 3: офферы без цены ----------------

async def case_no_price():
    say("== кейс 3: Ozon 3 оффера, один без цены ==")
    wb_api.search = _empty_wb
    avito_api.search = _empty_avito
    yandex_api.search = _empty_yandex

    async def three_ozon(q, limit=30, force=False):
        return _ozon_items()

    ozon_api.search = three_ozon
    out = await cross.offers(TITLE)
    oz = next((o for o in out if o["platform"] == "ozon"), None)
    check("3а ozon-площадка в выдаче", oz is not None)
    if not oz:
        return
    check("3б count по всем офферам = 3", oz["count"] == 3, str(oz["count"]))
    check("3в count_priced = 2", oz.get("count_priced") == 2, str(oz.get("count_priced")))
    check("3г медиана только по ценам = 15 000 000",
          oz["median_u"] == 15_000_000, str(oz["median_u"]))
    check("3д минимум по ценам = 10 000 000",
          oz["price_u"] == 10_000_000, str(oz["price_u"]))
    noprice = [t for t in oz["top"] if t["price_u"] is None]
    check("3е оффер без цены в top с price_u=None", len(noprice) == 1
          and noprice[0].get("no_price") is True, str(oz["top"]))
    check("3ж цены в top первыми, None в конце",
          [t["price_u"] for t in oz["top"]] ==
          sorted([t["price_u"] for t in oz["top"]],
                 key=lambda p: (p is None, p or 0)))
    # ни одного падения на int(None): сортировка площадок, итог, форматтер
    try:
        sorted(out, key=lambda o: (o["price_u"] is None, o["price_u"] or 0))
        verdict.compare_summary(TITLE, out, 12_000_000)
        verdict.money(None)
        ok = True
        err = ""
    except Exception as e:
        ok = False
        err = repr(e)
    check("3ж int(None)-падений нет (сортировка/итог/money)", ok, err)


async def main():
    await case_avito_region()
    await case_token_dead()
    await case_no_price()
    store.cache_get = _store_cache_get
    store.cache_set = _store_cache_set
    n_ok = sum(1 for _, c, _ in RESULTS if c)
    say(f"\nИТОГ: {n_ok}/{len(RESULTS)} кейсов зелёных")
    (HERE / "wave4C_selftest_trace.txt").write_text(
        "\n".join(TRACE) + "\n", encoding="utf-8")


asyncio.run(main())
sys.exit(0 if all(c for _, c, _ in RESULTS) else 1)
