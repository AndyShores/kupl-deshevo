# -*- coding: utf-8 -*-
"""Wave 31 (26.12.2026): детерминированный best-pick + честные вердикты.

Без сети: verdict.llm_chat и verdict.llm_enabled заглушены, LLM не вызывается.
  S1  rank_rows: порядок (рейтинг>=50 → цена), budget_fit, подозрительно
      дёшево — в конец, коды причин, пустой вход;
  S2  search_verdict: валидный JSON {pick,reason,confidence} → текст только
      из фактов строк + кеш (второй вызов без LLM);
  S3  битый JSON → один repair-повтор → валидный JSON принимается;
  S4  два битых JSON → детерминированный фолбэк («Дешевле всех», без LLM);
  S5  факт-чек: выдуманная цена/модель → перегенерация → фолбэк;
  S6  экономия «Дешевле на N ₽ (−P %)» из saving_pair — в промпте и рендере;
  S7  доставка: отдельная строка, не сливается с ценой выбора; нет данных —
      ничего не выдумываем;
  S8  нет рейтинга/отзывов → честная low-confidence формулировка (даже при
      confidence=high от LLM);
  S9  фолбэк Авито: has_delivery=False / флаг «нет Авито Доставки» → без
      обещания «Авито Доставка доступна»;
  S10 кеш TTL: истёк → повторный вызов LLM;
  S11 факт-чек юнит: выдуманная цена/модель ловятся, факты строк — чисто.
"""
import asyncio
import io
import os
import sys
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import config  # noqa: E402
import verdict  # noqa: E402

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


ROWS = [
    {"name": "Наушники Sven IM-220", "brand": "Sven", "price_u": 350000,
     "rating": 4.8, "feedbacks": 3565, "nm": 2, "platform_label": "WB"},
    {"name": "Наушники No-name TWS-5", "brand": "", "price_u": 120000,
     "rating": 0, "feedbacks": 0, "platform_label": "Ozon"},
    {"name": "Наушники Sony WH-1000XM5", "brand": "Sony", "price_u": 900000,
     "rating": 4.9, "feedbacks": 120, "platform_label": "Авито"},
]


# ---------------- S1: rank_rows ----------------
def s1():
    ranked, best_idx, reasons = verdict.rank_rows(ROWS)
    check("S1 лучший = рейтинг>=50 + минимальная цена",
          best_idx == 0 and ranked[0] is ROWS[0]
          and ranked[1] is ROWS[2], ranked)
    check("S1 коды причин: price + rating>=50 + discount_sanity",
          {"price", "rating>=50", "discount_sanity"} <= set(reasons), reasons)
    ranked_c, idx_c, reasons_c = verdict.rank_rows(ROWS, price_cap=5000)
    check("S1 budget_fit у лучшего, подозрительно дёшево — в конец",
          "budget_fit" in reasons_c and ranked_c[0] is ROWS[0]
          and ranked_c[-1] is ROWS[1], ranked_c)
    ranked_e, idx_e, reasons_e = verdict.rank_rows([])
    check("S1 пустой вход → ([], None, [])",
          ranked_e == [] and idx_e is None and reasons_e == [])
    rows4 = ROWS + [{"name": "Наушники копия", "brand": "", "price_u": 50000,
                     "rating": 0, "feedbacks": 0, "platform_label": "WB"}]
    ranked4, idx4, reasons4 = verdict.rank_rows(rows4)
    check("S1 подозрительно дёшево — в конец, discount_sanity у лучшего",
          ranked4[-1] is rows4[3] and ranked4[0] is ROWS[0]
          and "discount_sanity" in reasons4, ranked4)
    check("S1 детерминизм: два вызова дают один порядок",
          verdict.rank_rows(ROWS) == verdict.rank_rows(ROWS))


# ---------------- S2/S3/S4/S5: search_verdict ----------------
def _stub_llm(seq):
    """Подменяет llm_chat/llm_enabled, пишет вызовы."""
    calls = []

    async def fake_llm(prompt, **kw):
        calls.append(prompt)
        return seq[min(len(calls) - 1, len(seq) - 1)]

    verdict.llm_chat = fake_llm
    verdict.llm_enabled = lambda: True
    verdict._VERDICT_CACHE.clear()
    return calls


def s2():
    calls = _stub_llm(['{"pick": 0, "reason": "рейтинг 4.8 при 3 565 отзывах", '
                       '"confidence": "high"}'])
    t = run(verdict.search_verdict("наушники", ROWS))
    check("S2 текст из фактов строк (имя, цена, рейтинг)",
          "Sven IM-220" in t and "3 500 ₽" in t and "рейтинг 4.8" in t, t)
    check("S2 экономия против дорогого варианта",
          "Дешевле на 5 500 ₽ (−61 %), чем на Авито" in t, t)
    t2 = run(verdict.search_verdict("наушники", ROWS))
    check("S2 кеш: второй вызов без LLM", len(calls) == 1, len(calls))
    check("S2 кеш: тот же текст", t2 == t)


def s3():
    calls = _stub_llm(["мусор вместо JSON",
                       '{"pick": 2, "reason": "рейтинг 4.9, 120 отзывов", '
                       '"confidence": "medium"}'])
    t = run(verdict.search_verdict("наушники", ROWS))
    check("S3 repair-повтор принял валидный JSON", len(calls) == 2, len(calls))
    check("S3 рендер выбранного пика (Sony WH-1000XM5)",
          "Sony WH-1000XM5" in t and "9 000 ₽" in t, t)


def s4():
    calls = _stub_llm(["мусор", "тоже мусор"])
    t = run(verdict.search_verdict("наушники", ROWS))
    check("S4 два битых JSON → фолбэк", len(calls) == 2, len(calls))
    check("S4 фолбэк содержит «Дешевле всех» и пометку без LLM",
          "Дешевле всех" in t and "без LLM" in t, t)


def s5():
    bad = ('{"pick": 0, "reason": "цена 999 999 ₽, модель WH-9000", '
           '"confidence": "high"}')
    calls = _stub_llm([bad])
    t = run(verdict.search_verdict("наушники", ROWS))
    check("S5 факт-чек: перегенерация + фолбэк", len(calls) == 2, len(calls))
    check("S5 фолбэк без выдуманных цифр",
          "999 999" not in t and "WH-9000" not in t and "Дешевле всех" in t, t)


# ---------------- S6: экономия в промпте ----------------
def s6():
    p = verdict.build_search_prompt("наушники", ROWS)
    check("S6 промпт содержит детерминированную экономию (дешёвый vs дорогой)",
          "Дешевле на 7 800 ₽ (−87 %)" in p, p[-200:])
    save, pct = verdict.saving_pair(900000, 350000)
    check("S6 saving_pair: 550000 коп. и 61 %", (save, pct) == (550000, 61))


# ---------------- S7: доставка ----------------
def s7():
    rows_d = [dict(ROWS[0]), dict(ROWS[2])]
    rows_d[0]["delivery_text"] = "3–5 дней"
    t = verdict.fallback_search_verdict("наушники", rows_d)
    lines = t.split("\n")
    check("S7 доставка — отдельная строка",
          any(l.startswith("🚚 Доставка: 3–5 дней") for l in lines), t)
    check("S7 цена выбора не содержит доставку",
          all("Доставк" not in l for l in lines if "3 500 ₽" in l), t)
    t2 = verdict.fallback_search_verdict("наушники", ROWS)
    check("S7 нет данных о доставке → строки нет, не выдумываем",
          "Доставк" not in t2, t2)


# ---------------- S8: честная low-confidence ----------------
def s8():
    rows_n = [{"name": "Наушники X", "brand": "", "price_u": 100000,
               "rating": 0, "feedbacks": 0, "platform_label": "WB"}]
    t = verdict.fallback_search_verdict("наушники", rows_n)
    check("S8 нет рейтинга/отзывов → честная формулировка",
          "качество не подтвердить" in t and "Дешевле всех" in t, t)
    calls = _stub_llm(['{"pick": 0, "reason": "самый дешёвый", '
                       '"confidence": "high"}'])
    t2 = run(verdict.search_verdict("наушники", rows_n))
    check("S8 confidence=high от LLM сброшен до честной low",
          "качество не подтвердить" in t2, t2)


# ---------------- S9: фолбэк Авито ----------------
def s9():
    t = verdict.fallback_avito_verdict("iPhone 12", 100000, 120000, 80000, 5,
                                       ["нет Авито Доставки"])
    check("S9 флаг «нет Авито Доставки» → без обещания доставки",
          "Авито Доставка доступна" not in t and "Доставки нет" in t, t)
    t2 = verdict.fallback_avito_verdict("iPhone 12", 100000, 120000, 80000, 5,
                                        [], has_delivery=False)
    check("S9 has_delivery=False → без обещания доставки",
          "Авито Доставка доступна" not in t2 and "Доставки нет" in t2, t2)
    t3 = verdict.fallback_avito_verdict("iPhone 12", 100000, 120000, 80000, 5,
                                        [], has_delivery=True)
    check("S9 has_delivery=True → доставка с защитой",
          "Авито Доставка доступна" in t3, t3)
    t4 = verdict.fallback_avito_verdict("iPhone 12", 100000, 120000, 80000, 5,
                                        [])
    check("S9 доставка неизвестна → без claims, предоплату не отправлять",
          "через Авито Доставку" not in t4 and "не отправляй предоплату" in t4, t4)


# ---------------- S10: TTL кеша ----------------
def s10():
    calls = _stub_llm(['{"pick": 0, "reason": "рейтинг 4.8", '
                       '"confidence": "high"}'])
    old_ttl = getattr(config, "VERDICT_CACHE_TTL_S", 1200)
    config.VERDICT_CACHE_TTL_S = 0
    run(verdict.search_verdict("наушники", ROWS))
    time.sleep(0.01)
    run(verdict.search_verdict("наушники", ROWS))
    check("S10 TTL истёк → повторный вызов LLM", len(calls) == 2, len(calls))
    config.VERDICT_CACHE_TTL_S = old_ttl


# ---------------- S11: факт-чек юнит ----------------
def s11():
    v = verdict.fact_check_verdict("Цена 999 999 ₽", ROWS, query="наушники")
    check("S11 выдуманная цена поймана", v, v)
    v = verdict.fact_check_verdict("Наушники Sven IM-220 — 3 500 ₽", ROWS,
                                   query="наушники")
    check("S11 факты строк — чисто", not v, v)
    v = verdict.fact_check_verdict("Модель WH-9000 Ultra", ROWS,
                                   query="наушники")
    check("S11 выдуманная модель поймана", v, v)
    v = verdict.fact_check_verdict("Дешевле на 5 500 ₽ (−61 %)", ROWS,
                                   query="наушники",
                                   extra_numbers={550000}, extra_pcts={61})
    check("S11 детерминированные числа разрешены", not v, v)
    v = verdict.fact_check_verdict("", ROWS)
    check("S11 пустой текст — нарушение", v, v)


s1()
s2()
s3()
s4()
s5()
s6()
s7()
s8()
s9()
s10()
s11()

print(f"\nИтого: {CHECKS} проверок, {len(FAILS)} провалов")
if FAILS:
    print("Провалы: " + "; ".join(FAILS))
    sys.exit(1)
print("WAVE31 PASS")
