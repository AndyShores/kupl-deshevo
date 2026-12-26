# -*- coding: utf-8 -*-
r"""Самотест волны 33: новые поля платформенных API для решений владельца.

Без сети: _relay_dom / _page / _api_get подменяются фикстурами из
tests/fixtures, кэш БД store не трогаем (stub). Проверяем:
  1. новые ключи появляются: avito condition/condition_raw (+seller в поиске),
     ozon seller_name/seller_rating/in_stock/delivery_*, yandex
     delivery_text/delivery_days, wb price_kind/price_source/wallet_price_u;
  2. неизвестное остаётся неизвестным (None/«unknown» — ничего не выдумано);
  3. старые ключи не изменены (snapshot-сравнение набора ключей старой формы);
  4. фиктивная «-3% wallet» цена WB не создаётся (wallet_price_u=None без поля).

Парсинг JS-скриптов (ITEM_JS/SEARCH_JS) офлайн не исполняется — он
фикстурный: проверяются только python-слой и наличие маркеров в JS.
Реальные HTML-форматы Авито/Ozon/Маркета требуют живой проверки (риск в отчёте).

Запуск: python wave33_selftest.py   (в корне проекта)
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import store          # noqa: E402

# Кэш БД не трогаем (в тестовой среде таблицы могут не существовать)
store.cache_get = lambda *a, **k: None
store.cache_set = lambda *a, **k: None

import avito_api      # noqa: E402
import ozon_api       # noqa: E402
import yandex_api     # noqa: E402
import wb_api         # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "tests", "fixtures")
FAILS: list[str] = []
TRACE: list[str] = []

# --- snapshot старой формы (ключи до волны 33) ---
AVITO_ITEM_OLD_KEYS = {
    "title", "price_u", "old_price_u", "discount_pct", "photo", "id", "date",
    "views", "seller", "seller_rating", "seller_reviews", "seller_since",
    "params", "desc", "has_delivery", "url"}
AVITO_SEARCH_OLD_KEYS = {"title", "price_u", "url"}
OZON_CARD_OLD_KEYS = {
    "sku", "name", "brand", "price_u", "card_price_u", "original_price_u",
    "available", "rating", "feedbacks", "photo", "characteristics", "url"}
YANDEX_ITEM_OLD_KEYS = {
    "id", "title", "brand", "price_u", "pay_badge", "old_price_u", "photo",
    "rating", "rating_count", "reviews_text", "seller", "seller_rating",
    "delivery", "specs", "buy_now", "url"}
WB_CARD_FIELDS_OLD_KEYS = {
    "nm", "name", "brand", "supplier", "supplierId", "matchId", "root",
    "rating", "feedbacks", "reviewRating", "weight"}


def say(line: str = "") -> None:
    TRACE.append(line)
    print(line)


def check(name: str, ok: bool, detail: str = "") -> None:
    say(f"[{'OK' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


def load(name: str):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)


# ---------------- кейс 1: python-хелперы состояния и сроков ----------------

def case_helpers():
    say("== кейс 1: хелперы condition/delivery/wallet ==")
    check("avito: «Б/у» → used",
          avito_api._condition_from_raw("Б/у") == "used")
    check("avito: «Бу» → used",
          avito_api._condition_from_raw("Бу") == "used")
    check("avito: «Used» → used",
          avito_api._condition_from_raw("Used") == "used")
    check("avito: «Новое»/«Новый» → new",
          avito_api._condition_from_raw("Новое") == "new"
          and avito_api._condition_from_raw("Новый") == "new")
    check("avito: пусто/прочее → unknown (не угадываем)",
          avito_api._condition_from_raw(None) == "unknown"
          and avito_api._condition_from_raw("") == "unknown"
          and avito_api._condition_from_raw("Не определено") == "unknown")
    check("yandex: «завтра»→1, «послезавтра»→2, «сегодня»→0",
          yandex_api._delivery_days("Доставка завтра") == 1
          and yandex_api._delivery_days("Послезавтра") == 2
          and yandex_api._delivery_days("Сегодня") == 0)
    check("yandex: «3 дня»→3, «3-5 дней»→3 (первое число)",
          yandex_api._delivery_days("3 дня") == 3
          and yandex_api._delivery_days("3-5 дней") == 3)
    check("yandex: нераспознано → None",
          yandex_api._delivery_days("") is None
          and yandex_api._delivery_days(None) is None
          and yandex_api._delivery_days("Курьер") is None)
    check("ozon: «Доставка завтра, бесплатно» → (1, 0)",
          ozon_api._parse_delivery("Доставка завтра, бесплатно") == (1, 0))
    check("ozon: «3-5 дней» → (3, None)",
          ozon_api._parse_delivery("3-5 дней") == (3, None))
    check("ozon: «Доставка 399 ₽» → (None, 39900)",
          ozon_api._parse_delivery("Доставка 399 ₽") == (None, 39900))
    check("ozon: пусто → (None, None)",
          ozon_api._parse_delivery("") == (None, None))
    check("wb: нет wallet-поля → wallet_price_u=None (скидку не выдумываем)",
          wb_api._wallet_price_u({"id": 1}) is None
          and wb_api._wallet_price_u(
              {"sizes": [{"price": {"product": 100}}]}) is None)
    check("wb: walletPrice в sizes → копейки",
          wb_api._wallet_price_u(
              {"sizes": [{"price": {"product": 100, "walletPrice": 95}}]}) == 95)
    check("ensure-хелперы кэша добавляют новые ключи честно",
          "condition" in avito_api._ensure_item_keys({"title": "x"})
          and "seller_rating" in avito_api._ensure_search_keys({"title": "x"})
          and "in_stock" in ozon_api._ensure_card_keys({"name": "x"})
          and "delivery_days" in yandex_api._ensure_item_keys({"id": "1"})
          and "price_kind" in wb_api._ensure_price_keys({"id": 1}))


# ---------------- кейс 2: маркеры в JS-скриптах (офлайн-фикстуры) ----------------

def case_js_markers():
    say("== кейс 2: JS-скрипты содержат новые маркеры (фикстурно) ==")
    check("avito ITEM_JS: condition_raw + «Состояние»",
          "condition_raw" in avito_api.ITEM_JS
          and "Состояние" in avito_api.ITEM_JS)
    check("avito SEARCH_JS: condition + seller_rating + seller_reviews",
          "condition" in avito_api.SEARCH_JS
          and "seller_rating" in avito_api.SEARCH_JS
          and "seller_reviews" in avito_api.SEARCH_JS)


# ---------------- кейс 3: avito item/search ----------------

async def case_avito():
    say("== кейс 3: avito_api.item/search по фикстурам ==")
    orig = avito_api._relay_dom

    async def relay_used(url, js, wait_ms=8000):
        return json.dumps(load("avito_item_used.json"), ensure_ascii=False)

    async def relay_new(url, js, wait_ms=8000):
        return json.dumps(load("avito_item_new.json"), ensure_ascii=False)

    async def relay_nocond(url, js, wait_ms=8000):
        return json.dumps(load("avito_item_nocond.json"), ensure_ascii=False)

    async def relay_search(url, js, wait_ms=8000):
        return json.dumps(load("avito_search.json"), ensure_ascii=False)

    avito_api._relay_dom = relay_used
    try:
        data = await avito_api.item(
            "https://www.avito.ru/moskva/naushniki_123456789", force=True)
        check("avito item(б/у): condition=used", data.get("condition") == "used",
              str(data.get("condition")))
        check("avito item(б/у): condition_raw='Б/у'",
              data.get("condition_raw") == "Б/у", str(data.get("condition_raw")))
        check("avito item: старые ключи на месте (snapshot)",
              AVITO_ITEM_OLD_KEYS <= set(data),
              str(sorted(AVITO_ITEM_OLD_KEYS - set(data))))
        check("avito item: новые ключи ровно condition+condition_raw",
              set(data) - AVITO_ITEM_OLD_KEYS == {"condition", "condition_raw"},
              str(sorted(set(data) - AVITO_ITEM_OLD_KEYS)))
        check("avito item: старые значения не изменились (цена/продавец)",
              data.get("price_u") == 150000 and data.get("seller_rating") == 4.8,
              f"{data.get('price_u')}/{data.get('seller_rating')}")
    finally:
        avito_api._relay_dom = relay_new
    try:
        data = await avito_api.item(
            "https://www.avito.ru/moskva/naushniki_987654321", force=True)
        check("avito item(новое): condition=new", data.get("condition") == "new",
              str(data.get("condition")))
    finally:
        avito_api._relay_dom = relay_nocond
    try:
        data = await avito_api.item(
            "https://www.avito.ru/moskva/rAMKA_111222333", force=True)
        check("avito item(нет метки): condition=unknown, condition_raw=None",
              data.get("condition") == "unknown" and data.get("condition_raw") is None,
              f"{data.get('condition')}/{data.get('condition_raw')}")
    finally:
        avito_api._relay_dom = relay_search
    try:
        rows = await avito_api.search("наушники", 10, force=True, region="москва")
        check("avito search: 3 строки", len(rows) == 3, str(len(rows)))
        r0 = rows[0]
        check("avito search(б/у): condition=used + продавец 4.8/35",
              r0.get("condition") == "used" and r0.get("seller_rating") == 4.8
              and r0.get("seller_reviews") == 35,
              f"{r0.get('condition')}/{r0.get('seller_rating')}/{r0.get('seller_reviews')}")
        r2 = rows[2]
        check("avito search(нет данных): condition=unknown, продавец=None",
              r2.get("condition") == "unknown" and r2.get("seller_rating") is None
              and r2.get("seller_reviews") is None,
              f"{r2.get('condition')}/{r2.get('seller_rating')}")
        check("avito search: старые ключи на месте (snapshot)",
              all(AVITO_SEARCH_OLD_KEYS <= set(r) for r in rows))
        check("avito search: новые ключи ровно 4",
              all(set(r) - AVITO_SEARCH_OLD_KEYS ==
                  {"condition", "condition_raw", "seller_rating", "seller_reviews"}
                  for r in rows))
    finally:
        avito_api._relay_dom = orig


# ---------------- кейс 4: ozon card ----------------

async def case_ozon():
    say("== кейс 4: ozon_api.card по фикстурам ==")
    orig = ozon_api._page

    async def page_full(site_path):
        return load("ozon_card.json")

    async def page_bare(site_path):
        return load("ozon_card_bare.json")

    async def page_oos(site_path):
        return load("ozon_card_outofstock.json")

    ozon_api._page = page_full
    try:
        data = await ozon_api.card(123, force=True)
        check("ozon: продавец имя/рейтинг",
              data.get("seller_name") == "Roborock Official"
              and data.get("seller_rating") == 4.7,
              f"{data.get('seller_name')}/{data.get('seller_rating')}")
        check("ozon: in_stock=True (isAvailable=true)",
              data.get("in_stock") is True, str(data.get("in_stock")))
        check("ozon: доставка отдельной строкой (завтра/0 ₽)",
              data.get("delivery_text") == "Доставка завтра, бесплатно"
              and data.get("delivery_days") == 1
              and data.get("delivery_cost_u") == 0,
              f"{data.get('delivery_text')}/{data.get('delivery_days')}"
              f"/{data.get('delivery_cost_u')}")
        check("ozon: старые ключи на месте (snapshot)",
              OZON_CARD_OLD_KEYS <= set(data),
              str(sorted(OZON_CARD_OLD_KEYS - set(data))))
        check("ozon: новые ключи ровно 6",
              set(data) - OZON_CARD_OLD_KEYS ==
              {"in_stock", "seller_name", "seller_rating",
               "delivery_text", "delivery_days", "delivery_cost_u"},
              str(sorted(set(data) - OZON_CARD_OLD_KEYS)))
        check("ozon: старые значения не изменились (цена/наличие)",
              data.get("price_u") == 2500000 and data.get("card_price_u") == 2450000
              and data.get("available") is True,
              f"{data.get('price_u')}/{data.get('available')}")
    finally:
        ozon_api._page = page_bare
    try:
        data = await ozon_api.card(124, force=True)
        check("ozon(нет виджетов): продавец/наличие/доставка = None (не угадываем)",
              data.get("seller_name") is None and data.get("seller_rating") is None
              and data.get("in_stock") is None
              and data.get("delivery_text") is None
              and data.get("delivery_days") is None
              and data.get("delivery_cost_u") is None,
              f"{data.get('in_stock')}/{data.get('delivery_text')}")
    finally:
        ozon_api._page = page_oos
    try:
        data = await ozon_api.card(125, force=True)
        check("ozon(isAvailable=false): in_stock=False, available=False",
              data.get("in_stock") is False and data.get("available") is False,
              f"{data.get('in_stock')}/{data.get('available')}")
    finally:
        ozon_api._page = orig


# ---------------- кейс 5: yandex item ----------------

async def case_yandex():
    say("== кейс 5: yandex_api.item по фикстурам ==")
    orig = yandex_api._relay_dom

    async def relay_item(url, js, wait_ms=9000):
        return json.dumps(load("yandex_item.json"), ensure_ascii=False)

    async def relay_nodel(url, js, wait_ms=9000):
        return json.dumps(load("yandex_item_nodelivery.json"), ensure_ascii=False)

    yandex_api._relay_dom = relay_item
    try:
        data = await yandex_api.item(
            "https://market.yandex.ru/card/roborock/123456789", force=True)
        check("yandex: delivery_text — исходный текст",
              data.get("delivery_text") == "Доставка завтра — 0 ₽",
              str(data.get("delivery_text")))
        check("yandex: delivery_days=1 («завтра»)",
              data.get("delivery_days") == 1, str(data.get("delivery_days")))
        check("yandex: старые ключи на месте (snapshot)",
              YANDEX_ITEM_OLD_KEYS <= set(data),
              str(sorted(YANDEX_ITEM_OLD_KEYS - set(data))))
        check("yandex: новые ключи ровно delivery_text+delivery_days",
              set(data) - YANDEX_ITEM_OLD_KEYS == {"delivery_text", "delivery_days"},
              str(sorted(set(data) - YANDEX_ITEM_OLD_KEYS)))
        check("yandex: старый ключ delivery сохранён",
              "доставка" in data.get("delivery", "").lower()
              or data.get("delivery") == "",
              str(data.get("delivery")))
    finally:
        yandex_api._relay_dom = relay_nodel
    try:
        data = await yandex_api.item(
            "https://market.yandex.ru/card/tovar/987654321", force=True)
        check("yandex(нет доставки): delivery_text=None, delivery_days=None",
              data.get("delivery_text") is None and data.get("delivery_days") is None,
              f"{data.get('delivery_text')}/{data.get('delivery_days')}")
        check("yandex(нет доставки): старый delivery='' (как было)",
              data.get("delivery") == "", repr(data.get("delivery")))
    finally:
        yandex_api._relay_dom = orig


# ---------------- кейс 6: wb цены ----------------

def case_wb_price():
    say("== кейс 6: wb_api._normalize_price по фикстурам ==")
    p = load("wb_product_wallet.json")["products"][0]
    n = wb_api._normalize_price(p)
    check("wb(sizes.product): salePriceU/priceU как раньше",
          n.get("salePriceU") == 99900 and n.get("priceU") == 129900,
          f"{n.get('salePriceU')}/{n.get('priceU')}")
    check("wb(sizes.product): price_kind/price_source",
          n.get("price_kind") == "sizes.product"
          and n.get("price_source") == "sizes[].price.product",
          f"{n.get('price_kind')}/{n.get('price_source')}")
    check("wb: wallet_price_u=96900 (поле реально в ответе)",
          n.get("wallet_price_u") == 96900, str(n.get("wallet_price_u")))

    p2 = load("wb_product_legacy.json")["products"][0]
    n2 = wb_api._normalize_price(p2)
    check("wb(legacy salePriceU): price_kind=salePriceU, wallet=None",
          n2.get("price_kind") == "salePriceU"
          and n2.get("wallet_price_u") is None,
          f"{n2.get('price_kind')}/{n2.get('wallet_price_u')}")

    p3 = load("wb_product_nowallet.json")["products"][0]
    n3 = wb_api._normalize_price(p3)
    check("wb(нет wallet-поля): wallet_price_u=None (фикции нет)",
          n3.get("wallet_price_u") is None, str(n3.get("wallet_price_u")))

    n4 = wb_api._normalize_price(
        {"sizes": [{"priceInfo": {"discountedPrice": 80000, "price": 100000,
                                  "originalPrice": 120000}}]})
    check("wb(priceInfo): kind=priceInfo.discounted, sale=80000, basic=120000",
          n4.get("price_kind") == "priceInfo.discounted"
          and n4.get("salePriceU") == 80000 and n4.get("priceU") == 120000,
          f"{n4.get('price_kind')}/{n4.get('salePriceU')}/{n4.get('priceU')}")

    n5 = wb_api._normalize_price({"id": 1})
    check("wb(цен нет вовсе): price_kind=None, salePriceU отсутствует",
          n5.get("price_kind") is None and "salePriceU" not in n5
          and n5.get("wallet_price_u") is None,
          str(n5.get("price_kind")))


async def case_wb_card():
    say("== кейс 7: wb_api.card по фикстурам (fields и products) ==")
    orig = wb_api._api_get

    async def api_fields(path_and_query):
        return load("wb_card_fields.json")

    async def api_products(path_and_query):
        return load("wb_product_wallet.json")

    wb_api._api_get = api_fields
    try:
        c, ts = await wb_api.card(777, force=True)
        check("wb card(fields): старые ключи на месте (snapshot)",
              WB_CARD_FIELDS_OLD_KEYS <= set(c),
              str(sorted(WB_CARD_FIELDS_OLD_KEYS - set(c))))
        check("wb card(fields): цен нет → price_kind/price_source/wallet=None",
              c.get("price_kind") is None and c.get("price_source") is None
              and c.get("wallet_price_u") is None,
              f"{c.get('price_kind')}/{c.get('wallet_price_u')}")
    finally:
        wb_api._api_get = api_products
    try:
        c, ts = await wb_api.card(777, force=True)
        check("wb card(products): salePriceU=99900, kind=sizes.product, "
              "wallet=96900",
              c.get("salePriceU") == 99900 and c.get("price_kind") == "sizes.product"
              and c.get("wallet_price_u") == 96900,
              f"{c.get('salePriceU')}/{c.get('price_kind')}/{c.get('wallet_price_u')}")
        check("wb card(products): старые ключи товара сохранены (id/sizes)",
              c.get("id") == 777 and isinstance(c.get("sizes"), list))
    finally:
        wb_api._api_get = orig


async def main():
    case_helpers()
    case_js_markers()
    await case_avito()
    await case_ozon()
    await case_yandex()
    case_wb_price()
    await case_wb_card()
    say()
    say(f"ИТОГ: {len(FAILS)} падений"
        + (": " + ", ".join(FAILS) if FAILS else ""))
    with open("wave33_selftest_trace.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(TRACE) + "\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
