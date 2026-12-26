# -*- coding: utf-8 -*-
"""Wave 22 (23.12.2026): бюджет = диапазон поиска, а не только фильтр сверху.

Жалоба владельца: «порог 15000, а система ищет наушники за косарь».
Решение владельца 23.12.2026: «до 15000» → искать ~9000–15500 (низ 60%,
верх +3,33%). Проверяет без сети:
  B1  _budget_band: 60% низа и +3,33% верха, только для cap >= 1000 ₽;
  B2  scenario_search шлёт в WB серверный priceU (<низ>;<верх>) и cap в вердикт;
  B3  пусто в полосе → повтор по всему бюджету (0..верх);
  B4  подпись «Топ-5 по цене в бюджете»;
  B5  промпт и fallback вердикта учитывают бюджет как потолок;
  B6  wb_api.cache_key и URL search: priceU в запросе и в ключе кэша.
"""
import asyncio
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import avito_api  # noqa: E402
import bot  # noqa: E402
import config  # noqa: E402
import ozon_api  # noqa: E402
import store  # noqa: E402
import verdict  # noqa: E402
import wb_api  # noqa: E402
import yandex_api  # noqa: E402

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


class _SentMsg:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))


class _Msg:
    def __init__(self):
        self.sent = []

    async def answer(self, text, **kw):
        sm = _SentMsg()
        self.sent.append((text, kw, sm))
        return sm


def _prod(nm, name, brand, price_rub, rating=0, feedbacks=0, full=None):
    return {"id": nm, "name": name, "brand": brand,
            "salePriceU": price_rub * 100,
            "priceU": (full if full is not None else price_rub) * 100,
            "reviewRating": rating, "feedbacks": feedbacks}


class _Mocks:
    def __init__(self, handler, verdict_text="ВЕРДИКТ-БЮДЖЕТ"):
        self.handler = handler
        self.verdict_text = verdict_text
        self.search_calls = []
        self.verdict_calls = []
        self._orig_wb = bot.wb_api.search
        self._orig_oz = ozon_api.search
        self._orig_av = avito_api.search
        self._orig_ym = yandex_api.search
        self._orig_v = verdict.search_verdict

    def __enter__(self):
        async def fake_search(query, force=False, **kw):
            self.search_calls.append((query, force, kw))
            res = self.handler(query, force, kw)
            if asyncio.iscoroutine(res):
                res = await res
            return res, None

        async def fake_empty(*a, **kw):
            return []

        async def fake_verdict(query, rows, mismatch=False, **kw):
            self.verdict_calls.append((query, rows, mismatch, kw))
            return self.verdict_text

        bot.wb_api.search = fake_search
        ozon_api.search = fake_empty
        avito_api.search = fake_empty
        yandex_api.search = fake_empty
        verdict.search_verdict = fake_verdict
        return self

    def __exit__(self, *a):
        bot.wb_api.search = self._orig_wb
        ozon_api.search = self._orig_oz
        avito_api.search = self._orig_av
        yandex_api.search = self._orig_ym
        verdict.search_verdict = self._orig_v


orig_db = config.DB_FILE
tmpdir = tempfile.mkdtemp(prefix="wave22_")
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()

    # ---------------- B1: _budget_band ----------------
    check("B1 _budget_band: 15000 → полоса 9000–15500",
          bot._budget_band(15000) == (9000, 15500),
          bot._budget_band(15000))
    check("B1 _budget_band: 5000 → 3000–5167, 1000 → 600–1033",
          bot._budget_band(5000) == (3000, 5167)
          and bot._budget_band(1000) == (600, 1033),
          [bot._budget_band(5000), bot._budget_band(1000)])
    check("B1 _budget_band: малый бюджет/None → без нижней границы",
          bot._budget_band(500) is None and bot._budget_band(999) is None
          and bot._budget_band(None) is None)

    # ---------------- B2+B4: range в WB, cap в вердикт ----------------
    prods = [
        _prod(1, "Наушники Дешёвые Реплика", "", 900, 4.8, 500),
        _prod(2, "Наушники Sven", "Sven", 9500, 4.8, 3565),
        _prod(3, "Наушники Marshall Major", "Marshall", 12000, 4.9, 94),
        _prod(4, "Наушники Дорогие", "Sony", 20000, 5.0, 100),
        _prod(5, "Наушники Верх Полосы", "JBL", 15400, 4.8, 200),
    ]

    def h_range(query, force, kw):
        # имитируем серверный priceU: отдаём только цену в диапазоне
        lo = (kw.get("price_min_u") or 0) / 100
        hi = (kw.get("price_max_u") or 10 ** 9) / 100
        return [p for p in prods if lo <= p["salePriceU"] / 100 <= hi]

    m = _Mocks(h_range)
    msg = _Msg()
    with m:
        run(bot.scenario_search(msg, "Наушники до 15000"))
    kw0 = m.search_calls[0][2]
    check("B2 в WB ушёл серверный диапазон 9000–15500 ₽ (копейки)",
          kw0.get("price_min_u") == 900000
          and kw0.get("price_max_u") == 1550000,
          m.search_calls)
    check("B2 в вердикт передан price_cap=15000",
          m.verdict_calls and m.verdict_calls[0][3].get("price_cap") == 15000,
          m.verdict_calls and m.verdict_calls[0][3])
    txt = msg.sent[0][0] + "\n".join(t for t, _ in msg.sent[0][2].edits)
    check("B4 подпись «Топ-5 по цене в бюджете» и реплики-косаря нет",
          "Топ-5 по цене в бюджете" in txt
          and "Наушники Дешёвые Реплика" not in txt
          and "Наушники Sven" in txt and "Наушники Marshall" in txt, txt[:400])

    # ---------------- B3: пусто в полосе → повтор 0..верх ----------------
    calls = []

    def h_fallback(query, force, kw):
        calls.append(kw)
        if kw.get("price_min_u"):
            return []
        if kw.get("price_max_u"):
            return [_prod(10, "Наушники Бюджетные", "Sven",
                          9500 if kw.get("price_max_u", 0) > 1550000 else 1200,
                          4.7, 800)]
        return []

    m3 = _Mocks(h_fallback)
    msg3 = _Msg()
    with m3:
        run(bot.scenario_search(msg3, "наушники до 15000"))
    txt3 = msg3.sent[0][0] + "\n".join(t for t, _ in msg3.sent[0][2].edits)
    check("B3 после пустой полосы — повтор без нижней границы (0..15500)",
          len(m3.search_calls) == 2
          and m3.search_calls[0][2].get("price_min_u") == 900000
          and "price_min_u" not in m3.search_calls[1][2]
          and m3.search_calls[1][2].get("price_max_u") == 1550000
          and "Наушники Бюджетные" in txt3,
          (m3.search_calls, txt3[:300]))

    # без бюджета — прежний поиск без ценовых параметров
    m4 = _Mocks(lambda q, f, kw: prods)
    msg4 = _Msg()
    with m4:
        run(bot.scenario_search(msg4, "наушники"))
    check("B2 без бюджета ценовые параметры не отправляются",
          m4.search_calls and m4.search_calls[0][2] == {}
          and m4.verdict_calls[0][3].get("price_cap") is None,
          m4.search_calls)

    # ---------------- B5: промпт/fallback вердикта ----------------
    rows_r = [{"name": "Наушники Sven", "brand": "Sven", "price_u": 350000,
               "rating": 4.8, "feedbacks": 3565, "nm": 2}]
    p_b = verdict.build_search_prompt("наушники", rows_r, price_cap=15000)
    p_n = verdict.build_search_prompt("наушники", rows_r)
    check("B5 промпт с бюджетом: потолок + все варианты в бюджете",
          "до 15000 ₽" in p_b and "потолок" in p_b
          and "потолок" not in p_n, p_b[:300])
    fb_b = verdict.fallback_search_verdict("наушники", rows_r,
                                           price_cap=15000)
    check("B5 fallback с бюджетом упоминает бюджет",
          "в бюджете до 15000 ₽" in fb_b, fb_b[:200])

    # ---------------- B6: wb_api cache_key и URL priceU ----------------
    k1 = wb_api.cache_key("наушники")
    k2 = wb_api.cache_key("наушники", price_min_u=300000,
                          price_max_u=1500000)
    k3 = wb_api.cache_key("наушники", price_min_u=300000,
                          price_max_u=1500000)
    check("B6 cache_key различает диапазон, одинаков для того же диапазона",
          k1 != k2 and k2 == k3, (k1, k2, k3))

    seen_urls = []

    async def fake_api_get(path_and_query):
        seen_urls.append(path_and_query)
        return {"products": [
            _prod(2, "Наушники Sven", "Sven", 3500, 4.8, 10),
            _prod(3, "Наушники Marshall", "Marshall", 8500, 4.9, 94),
        ]}

    orig_get = wb_api._api_get
    wb_api._api_get = fake_api_get
    try:
        got, ts = run(wb_api.search("наушники", force=True,
                                    price_min_u=300000, price_max_u=1500000))
    finally:
        wb_api._api_get = orig_get
    check("B6 URL search содержит priceU=300000;1500000",
          seen_urls and "priceU=300000;1500000" in seen_urls[0]
          and "sort=popular" in seen_urls[0] and len(got) == 2, seen_urls)
    # кэш записан под ключом диапазона и читается без сети
    hit = store.cache_get("search_cache", "query_hash",
                          wb_api.cache_key("наушники", 300000, 1500000),
                          config.SEARCH_TTL)
    check("B6 результат закэширован под ключом диапазона",
          bool(hit) and hit[1].get("products"), bool(hit))

finally:
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", FAILS)
sys.exit(1 if FAILS else 0)
