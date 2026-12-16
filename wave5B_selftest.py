# -*- coding: utf-8 -*-
"""wave5B_selftest.py — самотест клиента ТакПродам (волна 5Б).

Сеть не трогается: подменяются takprodam._get и кэш store.
Запуск:
  $env:PYTHONIOENCODING='utf-8'
  & "C:\\Users\\Andy\\Documents\\Проект по умолчанию\\opencode-telegram-bot\\.venv\\Scripts\\python.exe" wave5B_selftest.py
"""
import asyncio
import io
import sys

import config
import store
import takprodam

TRACE = io.StringIO()


def say(line: str) -> None:
    print(line)
    TRACE.write(line + "\n")


def check(name: str, ok: bool, detail: str = "") -> None:
    say("[OK] %s" % name if ok else "[FAIL] %s %s" % (name, detail))


CATEGORIES = {"items": [{"id": 100, "title": "Электроника", "children": [
    {"id": 101, "title": "Ноутбуки", "children": []},
    {"id": 102, "title": "Смартфоны", "children": []}]}]}

PRODUCTS = {"items": [
    {"id": "a1", "product_id": 3523014, "title": "Ноутбук SANTIN 15.6 N4000 8GB 512GB",
     "sku": "111111", "price": 45990.0, "commission": 2207.52,
     "marketplace_title": "Ozon", "payment_type": "cpa",
     "tracking_link": "https://tdu.ru/click?a=1", "external_link": "https://ozon.ru/x",
     "legal_text": "Реклама", "product_category": "Ноутбуки"},
    {"id": "a2", "product_id": 3523015, "title": "Чехол для ноутбука SANTIN 15.6",
     "sku": "222222", "price": 990.0, "commission": 49.5,
     "marketplace_title": "Ozon", "tracking_link": "https://tdu.ru/click?a=2",
     "external_link": "https://ozon.ru/y", "legal_text": "Реклама"},
    {"id": "a3", "product_id": 3523016, "title": "Смартфон Samsung Galaxy S24 256GB",
     "sku": "333333", "price": 89990.0, "commission": 4499.5,
     "marketplace_title": "Ozon", "tracking_link": "https://tdu.ru/click?a=3",
     "external_link": "https://ozon.ru/z", "legal_text": "Реклама"},
]}

COMMISSIONS = {"items": [
    {"id": 1, "status": "approved", "commission_amount": 2207.52,
     "cart_amount": 45990.0, "marketplace": "Ozon"},
    {"id": 2, "status": "pending", "commission_amount": 49.5,
     "cart_amount": 990.0, "marketplace": "Ozon"},
    {"id": 3, "status": "declined", "commission_amount": 500.0,
     "cart_amount": 10000.0, "marketplace": "Ozon"},
]}

CACHE: dict = {}


async def fake_get(path: str, params: dict):
    if path.startswith("product-category"):
        return CATEGORIES
    if path.startswith("product/"):
        return PRODUCTS
    if path.startswith("commission/"):
        return COMMISSIONS
    return None


def fake_cache_get(table, key_col, key_val, ttl, payload_col="payload_json"):
    hit = CACHE.get(key_val)
    if hit is None:
        return None
    ts, payload = hit
    import time
    if time.time() - ts > ttl:
        return None
    return ts, payload


def fake_cache_set(table, key_col, key_val, payload, extra=None, payload_col="payload_json"):
    import time
    CACHE[key_val] = (time.time(), payload)


def case_off():
    say("== кейс 1: выключен по умолчанию ==")
    config.TAKPRODAM_ENABLED = False
    config.TAKPRODAM_TOKEN = ""
    config.TAKPRODAM_SOURCE_ID = 0
    check("enabled() False без токена", takprodam.enabled() is False)
    res = asyncio.run(takprodam.categories())
    check("categories() пусто", res == [], str(res))
    check("find() пусто", takprodam.find("ноутбук") == [])
    check("income_summary не падает",
          asyncio.run(takprodam.income_summary())["rows"] == 0)


def case_on():
    say("== кейс 2: включён, мок API ==")
    config.TAKPRODAM_ENABLED = True
    config.TAKPRODAM_TOKEN = "test-token"
    config.TAKPRODAM_SOURCE_ID = 26514
    takprodam._get = fake_get
    store.cache_get = fake_cache_get
    store.cache_set = fake_cache_set
    check("enabled() True", takprodam.enabled() is True)

    cats = asyncio.run(takprodam.categories())
    check("категории свёрнуты в плоский список (3)", len(cats) == 3, str(len(cats)))
    check("id/названия на месте",
          {c["id"] for c in cats} == {100, 101, 102}, str({c["id"] for c in cats}))

    prods = asyncio.run(takprodam.products(category_id=101, marketplace="ozon"))
    check("товаров 3", len(prods) == 3, str(len(prods)))
    n = prods[0]
    check("цена в price_u (копейки)", n["price_u"] == 4599000, str(n["price_u"]))
    check("комиссия в commission_u", n["commission_u"] == 220752, str(n["commission_u"]))
    check("tracking_link сохранён", n["tracking_link"].startswith("https://tdu.ru/"), n["tracking_link"])
    check("legal_text сохранён", n["legal_text"] == "Реклама", n["legal_text"])

    # кэш: второй вызов берёт из кэша (мок _get считает вызовы)
    calls = {"n": 0}
    real = takprodam._get

    async def counting(path, params):
        calls["n"] += 1
        return await real(path, params)

    takprodam._get = counting
    asyncio.run(takprodam.products(category_id=101, marketplace="ozon"))
    check("повторный вызов из кэша (0 сетевых)", calls["n"] == 0, str(calls["n"]))
    takprodam._get = counting
    asyncio.run(takprodam.products(category_id=101, marketplace="ozon", force=True))
    check("force=True идёт в сеть", calls["n"] == 1, str(calls["n"]))

    # find: локальный подбор по тайтлу
    hits = takprodam.find("ноутбук SANTIN", limit=3, categories_ids=[101], marketplace="ozon")
    check("find() возвращает непустое", len(hits) > 0, str(len(hits)))
    check("лучший хит — ноутбук, а не чехол",
          hits and hits[0]["title"].startswith("Ноутбук"),
          hits[0]["title"] if hits else "")
    check("пустой запрос → пусто", takprodam.find("", categories_ids=[101]) == [])


def case_degrade():
    say("== кейс 3: деградация API ==")
    config.TAKPRODAM_ENABLED = True
    config.TAKPRODAM_TOKEN = "test-token"
    config.TAKPRODAM_SOURCE_ID = 26514
    store.cache_get = fake_cache_get
    store.cache_set = fake_cache_set
    CACHE.clear()

    async def boom(path, params):
        raise RuntimeError("сеть упала")

    takprodam._get = boom
    check("ошибка сети → пустой список, без исключения",
          asyncio.run(takprodam.products(category_id=101)) == [])

    async def bad401(path, params):
        return None  # имитация 401: _get вернул None
    takprodam._get = bad401
    check("просроченный токен → пусто", asyncio.run(takprodam.categories()) == [])
    check("income_summary при пустом API → нули",
          asyncio.run(takprodam.income_summary())["approved_u"] == 0)


def case_income():
    say("== кейс 4: сводка комиссий ==")
    takprodam._get = fake_get
    store.cache_get = fake_cache_get
    store.cache_set = fake_cache_set
    rows = asyncio.run(takprodam.commissions(limit=50))
    check("комиссии разобраны (3)", len(rows) == 3, str(len(rows)))
    s = asyncio.run(takprodam.income_summary())
    check("total_u = 220752+4950+50000", s["total_u"] == 220752 + 4950 + 50000, str(s["total_u"]))
    check("approved_u = 220752", s["approved_u"] == 220752, str(s["approved_u"]))
    check("pending_u = 4950", s["pending_u"] == 4950, str(s["pending_u"]))
    check("порог вывода 3000 ₽", s["payout_min_u"] == 300000, str(s["payout_min_u"]))


def case_norm():
    say("== кейс 5: нормализация цены ==")
    it = takprodam._norm_item({"title": "  Крем Olay  ", "price": "1 299,90",
                               "commission": None})
    check("строковая цена с запятой → price_u", it["price_u"] == 129990, str(it["price_u"]))
    check("тайтл обрезан и потримлен", it["title"] == "Крем Olay", it["title"])
    it2 = takprodam._norm_item({"title": "x", "price": 0})
    check("нулевая цена → None, а не 0", it2["price_u"] is None, str(it2["price_u"]))
    it3 = takprodam._norm_item({"title": "y", "price": "мусор"})
    check("нечитаемая цена → None", it3["price_u"] is None, str(it3["price_u"]))


def main() -> int:
    # Схема БД создаётся в init_db(); в свежей/старой локальной БД таблицы
    # takprodam_cache может не быть — инициализация идемпотентна.
    store.init_db()
    failures = 0
    for fn in (case_off, case_on, case_degrade, case_income, case_norm):
        before = TRACE.getvalue().count("[FAIL]")
        fn()
        after = TRACE.getvalue().count("[FAIL]")
        failures += after - before
    say("")
    say("ИТОГ: %d падений" % failures)
    with open("wave5B_selftest_trace.txt", "w", encoding="utf-8") as f:
        f.write(TRACE.getvalue())
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
