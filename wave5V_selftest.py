# -*- coding: utf-8 -*-
"""wave5V_selftest.py — самотест волны 5В: партнёрская подмена ссылок.

Денежная зона. Проверяем четыре вещи:
  1) флаг выключен → ссылка площадки не меняется и API не спрашивается;
  2) включён и товар подтверждён → партнёрская ссылка + маркировка «Реклама»;
  3) товар не подтверждён (другой класс/объём/цена) → обычная ссылка;
  4) покупатель не видит ни дохода, ни «награды»; цену не подменяем.

Сеть не трогается: подменяются takprodam._get и кэш store.
Запуск: python wave5V_selftest.py   (в корне проекта)
"""
import asyncio
import io
import sys

import config
import store
import takprodam

TRACE = io.StringIO()


def say(line: str = "") -> None:
    print(line)
    TRACE.write(line + "\n")


def check(name: str, ok: bool, detail: str = "") -> None:
    say("[OK] " + name if ok else "[FAIL] %s %s" % (name, detail))


CATEGORIES = {"items": [
    {"id": 200, "title": "Одежда", "children": [
        {"id": 201, "title": "Верхняя одежда", "children": []}]}]}

PRODUCTS = {"items": [
    # тот же товар, цена совпадает; legal_text есть
    {"id": "p1", "product_id": 9001,
     "title": "Парка Fjallraven Greenland Winter Parka W женская",
     "sku": "700001", "price": 45990.0, "commission": 2207.52,
     "marketplace_title": "Wildberries", "payment_type": "cpa",
     "tracking_link": "https://tdu.ru/click?a=1", "external_link": "https://wb.ru/1",
     "legal_text": "Реклама. ООО «ТакПродам»"},
    # другой класс изделия (жилет вместо куртки)
    {"id": "p2", "product_id": 9002,
     "title": "Пуховый жилет Fjallraven Greenland Winter",
     "sku": "700002", "price": 45990.0, "commission": 1100.0,
     "marketplace_title": "Wildberries", "tracking_link": "https://tdu.ru/click?a=2",
     "external_link": "https://wb.ru/2", "legal_text": "Реклама"},
    # тот же товар, но другой объём (другой SKU)
    {"id": "p3", "product_id": 9003,
     "title": "Крем Olay Regenerist Micro Sculpting 48 г",
     "sku": "700003", "price": 2990.0, "commission": 300.0,
     "marketplace_title": "Ozon", "tracking_link": "https://tdu.ru/click?a=3",
     "external_link": "https://ozon.ru/3", "legal_text": "Реклама"},
    # тот же товар, но цена втрое выше
    {"id": "p4", "product_id": 9004,
     "title": "Парка Fjallraven Greenland Winter Parka W женская",
     "sku": "700004", "price": 129990.0, "commission": 6000.0,
     "marketplace_title": "Wildberries", "tracking_link": "https://tdu.ru/click?a=4",
     "external_link": "https://wb.ru/4", "legal_text": "Реклама"},
    # legal_text отсутствует → обязательная маркировка из config
    {"id": "p5", "product_id": 9005,
     "title": "Парка Fjallraven Greenland Winter Parka W женская",
     "sku": "700005", "price": 45990.0, "commission": 2200.0,
     "marketplace_title": "Wildberries", "tracking_link": "https://tdu.ru/click?a=5'",
     "external_link": "https://wb.ru/5"},
]}

CACHE: dict = {}


async def fake_get(path: str, params: dict):
    if path.startswith("product-category"):
        return CATEGORIES
    if path.startswith("product/"):
        return PRODUCTS
    return None


def fake_cache_get(table, key_col, key_val, ttl, payload_col="payload_json"):
    import time
    hit = CACHE.get(key_val)
    if hit is None:
        return None
    ts, payload = hit
    return None if time.time() - ts > ttl else (ts, payload)


def fake_cache_set(table, key_col, key_val, payload, extra=None,
                   payload_col="payload_json"):
    import time
    CACHE[key_val] = (time.time(), payload)


def wire(on: bool) -> None:
    config.TAKPRODAM_ENABLED = on
    config.TAKPRODAM_TOKEN = "test-token" if on else ""
    config.TAKPRODAM_SOURCE_ID = 26514 if on else 0
    takprodam._get = fake_get
    takprodam._last_warm = 0.0
    store.cache_get = fake_cache_get
    store.cache_set = fake_cache_set


OFFER_WB = {"platform": "wb", "label": "Wildberries", "price_u": 4599000,
            "url": "https://www.wildberries.ru/catalog/575/detail.aspx",
            "title": "Куртка Greenland Winter Parka W 575 (Night Sky)"}
TITLE = "Куртка Greenland Winter Parka W 575 (Night Sky)"
OFFER_OZON = {"platform": "ozon", "label": "Ozon", "price_u": 299000,
              "url": "https://www.ozon.ru/product/111",
              "title": "Olay Regenerist Micro Sculpting крем 48 г"}


def case_off():
    say("== кейс 1: выключено по умолчанию ==")
    wire(False)
    check("partner_for при выключенном флаге → None",
          asyncio.run(takprodam.partner_for(OFFER_WB, TITLE)) is None)
    check("та же карточка: ссылка не меняется",
          asyncio.run(takprodam.partner_for(OFFER_WB, TITLE)) is None)

    import bot  # импорт после подмены, чтобы модуль увидел те же патчи
    href, ad = asyncio.run(bot._partner_link(OFFER_WB, TITLE, log_event=True))
    check("bot._partner_link вернул исходную ссылку",
          href == OFFER_WB["url"], href)
    check("маркировки рекламы нет", ad == "", ad)


def case_on():
    say("== кейс 2: включено, товар подтверждён ==")
    wire(True)
    CACHE.clear()
    p = asyncio.run(takprodam.partner_for(OFFER_WB, TITLE))
    check("партнёр найден", bool(p), str(p))
    if p:
        check("ссылка партнёрская", p["tracking_link"].startswith("https://tdu.ru/click"),
              p["tracking_link"])
        check("subid добавлен", "subid=" in p["tracking_link"], p["tracking_link"])
        check("subid содержит площадку и префикс",
              ("subid=" + config.TAKPRODAM_SUBID_PREFIX + "wb_") in p["tracking_link"],
              p["tracking_link"])
        check("legal_text из оффера", p["legal_text"].startswith("Реклама"),
              p["legal_text"])
        check("цена в ответе только для сверки (не подменяется в тексте)",
              p["price_u"] == 4599000, str(p["price_u"]))

    import bot
    store.event_log = lambda *a, **k: None
    href, ad = asyncio.run(bot._partner_link(OFFER_WB, TITLE, log_event=True))
    check("bot: ссылка заменена на партнёрскую", "tdu.ru" in href, href)
    check("bot: маркировка рекламы присутствует", ad.startswith("Реклама"), ad)
    check("bot: слов «награда»/«доход» нет",
          ("наград" not in ad.lower()) and ("доход" not in ad.lower()), ad)
    top = {"price_u": 4599000,
           "url": "https://www.wildberries.ru/catalog/2/detail.aspx",
           "title": "Куртка Greenland Winter Parka W 575"}
    href_t, _ad_t = asyncio.run(bot._partner_link(top, TITLE, platform="wb"))
    check("топ-оффер без своего platform берёт площадку родителя",
          "tdu.ru" in href_t, href_t)

    say("== кейс 3: маркировка-фолбэк, когда в оффере её нет ==")
    CACHE.clear()
    takprodam._last_warm = 0.0
    # оффер без legal_text: подменяем каталог на вариант p5
    async def only_no_legal(path, params):
        if path.startswith("product-category"):
            return CATEGORIES
        return {"items": [PRODUCTS["items"][4]]}
    takprodam._get = only_no_legal
    p2 = asyncio.run(takprodam.partner_for(OFFER_WB, TITLE))
    check("партнёр найден без legal_text", bool(p2), str(p2))
    check("маркировка взята из config",
          p2 and p2["legal_text"] == config.TAKPRODAM_AD_MARK,
          str(p2 and p2["legal_text"]))
    takprodam._get = fake_get


def case_reject():
    say("== кейс 4: не подтверждён — ссылка обычная ==")
    wire(True)
    CACHE.clear()
    takprodam._get = fake_get
    # (а) другой класс изделия: жилет вместо куртки
    check("жилет ≠ куртка → отказ", takprodam.same_product(TITLE,
          "Пуховый жилет Fjallraven Greenland Winter") is False)
    # (б) разный объём у косметики
    check("48 г ≠ 148 г → отказ", takprodam.same_product(
        "Olay Regenerist Micro Sculpting крем 48 г",
        "Olay Regenerist Micro Sculpting крем 148 г") is False)
    # (в) другая линейка
    check("Regenerist ≠ Retinol24 → отказ", takprodam.same_product(
        "Olay Regenerist Micro Sculpting крем 48 г",
        "Olay Retinol24 крем 48 г") is False)
    # (г) цена вне допуска: p4 в три раза дороже
    CACHE.clear()

    async def pricey(path, params):
        return {"items": [PRODUCTS["items"][3]]}
    takprodam._get = pricey
    check("цена вне допуска → None",
          asyncio.run(takprodam.partner_for(OFFER_WB, TITLE)) is None)
    takprodam._get = fake_get
    # (д) оффер с флагом «другой товар» ссылку не меняет
    import bot
    flagged = dict(OFFER_WB, mismatch=True)
    check("оффер с флагом mismatch не трогаем",
          asyncio.run(bot._partner_link(flagged, TITLE))[0] == OFFER_WB["url"])
    flagged2 = dict(OFFER_WB, is_source=True)
    check("исходную карточку пользователя не трогаем",
          asyncio.run(bot._partner_link(flagged2, TITLE))[0] == OFFER_WB["url"])


def case_degrade():
    say("== кейс 5: сбои не роняют сравнение ==")
    wire(True)
    CACHE.clear()

    async def boom(path, params):
        raise RuntimeError("API упал")
    takprodam._get = boom
    check("API упал → None без исключения",
          asyncio.run(takprodam.partner_for(OFFER_WB, TITLE)) is None)
    takprodam._get = fake_get
    check("не WB/Ozon (Авито) → None", asyncio.run(takprodam.partner_for(
        {"platform": "avito", "price_u": 100, "url": "https://avito.ru/x",
         "title": TITLE}, TITLE)) is None)
    check("пустой оффер → None", asyncio.run(takprodam.partner_for({}, "")) is None)
    check("битый title не бросает", takprodam.same_product("", "") is False)


def case_subid():
    say("== кейс 6: subid и legal-строки ==")
    u = takprodam.with_subid("https://tdu.ru/click?a=1", "kuplwb_abcd1234")
    check("subid добавлен", "subid=kuplwb_abcd1234" in u, u)
    u2 = takprodam.with_subid("https://tdu.ru/click?a=1&subid=own", "x")
    check("существующий subid не перетирается", u2.endswith("subid=own"), u2)
    check("пустой url не ломает", takprodam.with_subid("", "s") == "")
    check("subid детерминирован",
          takprodam._subid("wb", TITLE) == takprodam._subid("wb", TITLE))
    check("subid разный у разных площадок",
          takprodam._subid("wb", TITLE) != takprodam._subid("ozon", TITLE))


def main() -> int:
    store.init_db()
    for fn in (case_off, case_on, case_reject, case_degrade, case_subid):
        fn()
    bad = TRACE.getvalue().count("[FAIL]")
    say("")
    say("ИТОГ: %d падений" % bad)
    with open("wave5V_selftest_trace.txt", "w", encoding="utf-8") as f:
        f.write(TRACE.getvalue())
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())