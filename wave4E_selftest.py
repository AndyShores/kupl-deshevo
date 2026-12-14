# -*- coding: utf-8 -*-
r"""Самотест волны 4E (соло-аудит C+D): город Авито, троттлинг алерта WB,
вывод цены в итоге. Без сети: *_api.search и _relay_dom подменяются.

Запуск: python wave4E_selftest.py   (в корне проекта)
"""
import asyncio
import io
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import avito_api          # noqa: E402
import config             # noqa: E402
import cross              # noqa: E402
import store              # noqa: E402
import token_daemon       # noqa: E402
import verdict            # noqa: E402
import wb_api             # noqa: E402
import yandex_api         # noqa: E402
import ozon_api           # noqa: E402

# Кэш БД не трогаем (в тестовой среде таблицы могут не существовать)
store.cache_get = lambda *a, **k: None
store.cache_set = lambda *a, **k: None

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


# ---------------- кейс 1: city_slug ----------------

def case_city_slug():
    say("== кейс 1: город пользователя → слаг Авито ==")
    cases = [
        ("Казань", "kazan"),
        ("Москва", "moskva"),
        ("Санкт-Петербург", "sankt-peterburg"),
        ("Нижний Новгород", "nizhninovgorod"),
        ("Москва и область", "moskva"),
        ("Уфа", "ufa"),
        ("Ростов-на-Дону", "rostov-na-donu"),
        ("spb", "sankt-peterburg"),
        ("москва тест", ""),
        ("город Мусор", ""),
        ("", ""),
        ("Екатеринбург", "ekaterinburg"),
    ]
    for raw, want in cases:
        got = avito_api.city_slug(raw)
        check(f"city_slug({raw!r}) → {want!r}", got == want, f"получено {got!r}")


# ---------------- кейс 2: search() реально едет по городу ----------------

async def case_search_region():
    say("== кейс 2: avito_api.search подставляет город в URL ==")
    urls: list[str] = []

    async def fake_relay(url, js, timeout):
        urls.append(url)
        return "[]"

    orig = avito_api._relay_dom
    avito_api._relay_dom = fake_relay
    try:
        await avito_api.search("ноутбук", 10, force=True, region="Казань")
        check("Казань → /kazan в URL", urls and "/kazan?q=" in urls[0],
              urls[0][:90] if urls else "нет запроса")
        await avito_api.search("ноутбук", 10, force=True, region="Санкт-Петербург")
        check("Санкт-Петербург → /sankt-peterburg",
              urls and "/sankt-peterburg?q=" in urls[-1],
              urls[-1][:90] if urls else "нет запроса")
        await avito_api.search("ноутбук", 10, force=True, region="город Мусор")
        check("неизвестный город → фолбэк /moskva",
              urls and "/moskva?q=" in urls[-1],
              urls[-1][:90] if urls else "нет запроса")
    finally:
        avito_api._relay_dom = orig


# ---------------- кейс 3: троттлинг алерта о мёртвом токене ----------------

async def _dead_wb(q, force=False):
    raise wb_api.TokenDead("токен мёртв (HTTP 401)")


async def _empty_ozon(q, limit=30, force=False):
    return []


async def _empty_avito(q, limit=30, force=False, region="moskva"):
    return []


async def _empty_yandex(q, limit=30, force=False):
    return []


async def case_alert_throttle():
    say("== кейс 3: алерт о мёртвом токене не спамит ==")
    alerts: list[str] = []

    async def fake_alert(text):
        alerts.append(text)

    orig = (wb_api.search, ozon_api.search, avito_api.search,
            yandex_api.search, token_daemon.alert_admin)
    wb_api.search = _dead_wb
    ozon_api.search = _empty_ozon
    avito_api.search = _empty_avito
    yandex_api.search = _empty_yandex
    token_daemon.alert_admin = fake_alert
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    cross.log.addHandler(h)
    cross.log.setLevel(logging.WARNING)
    try:
        cross._last_token_alert = 0.0
        await cross.offers(TITLE)          # 1-й запрос → алерт должен уйти
        check("первый запрос — алерт ушёл", len(alerts) == 1, str(alerts))
        await cross.offers(TITLE)          # 2-й в том же интервале → молчим
        check("второй запрос в интервале — алерта нет", len(alerts) == 1,
              str(alerts))
        await cross.offers(TITLE)
        check("третий запрос в интервале — алерта нет", len(alerts) == 1,
              str(alerts))
        check("warning пишется на каждый запрос",
              buf.getvalue().count("токен WB мёртв") == 3,
              str(buf.getvalue().count("токен WB мёртв")))
        cross._last_token_alert = 0.0      # интервал истёк
        await cross.offers(TITLE)
        check("после интервала алерт снова уходит", len(alerts) == 2,
              str(alerts))
        check("интервал берётся из конфига",
              config.WB_TOKEN_ALERT_GAP_S > 0,
              str(config.WB_TOKEN_ALERT_GAP_S))
    finally:
        cross.log.removeHandler(h)
        (wb_api.search, ozon_api.search, avito_api.search,
         yandex_api.search, token_daemon.alert_admin) = orig


# ---------------- кейс 4: итог сравнения с оффером без цены ----------------

def case_verdict_no_price():
    say("== кейс 4: verdict.compare_summary с оффером без цены ==")
    offers = [
        {"platform": "ozon", "label": "Ozon", "price_u": None, "count": 2,
         "count_priced": 0},
        {"platform": "wb", "label": "Wildberries", "price_u": 70_000_00,
         "count": 3, "count_priced": 3, "mismatch": True},
        {"platform": "avito", "label": "Авито", "price_u": None, "count": 1,
         "count_priced": 0, "unverified": True},
    ]
    try:
        lines = verdict.compare_summary(TITLE, offers, 80_000_00)
        text = "\n".join(lines)
        check("не падает на price_u=None", True)
    except Exception as e:
        check("не падает на price_u=None", False, repr(e))
        return
    check("нет знака «?» в итоге", "?" not in text, text[:120])
    check("есть «цена не указана»", "цена не указана" in text, text[:160])
    check("лучшим взят оффер с ценой или честный отказ",
          ("70 000" in text) or ("надёжного" in text), text[:160])
    check("price_label(None)", verdict.price_label(None) == "цена не указана")
    check("price_label(1234500)", verdict.price_label(1234500) == "12 345 ₽",
          verdict.price_label(1234500))


async def main():
    case_city_slug()
    await case_search_region()
    await case_alert_throttle()
    case_verdict_no_price()
    say()
    say(f"ИТОГ: {len(FAILS)} падений"
        + (": " + ", ".join(FAILS) if FAILS else ""))
    with open("wave4E_selftest_trace.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(TRACE) + "\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
