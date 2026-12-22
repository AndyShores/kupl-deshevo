# -*- coding: utf-8 -*-
"""Wave 17 (22.12.2026): P1 и P2 из system_research_20261222.md.

Без сети и прод-БД: временная SQLite, заглушки площадок/Telegram/LLM.
Покрывает:
 1) trace-тайминги → stage_timings, p50/p90;
 2) кэш офферов, параллельный сбор, деградация площадок, circuit breaker;
 3) целевая цена: миграция/парсер/антиспам _target_hit, батч watch-очереди;
 4) фидбек 👍/👎/🤔 → remember_pair/блокировка, статистика, калибровка;
 5) A/B вариант B (card_key/source_kind/check_candidates variant);
 6) no-name оговорка, доставка «итого», «ждать или брать»;
 7) публичная /p/<token> с OG, /health (breaker/timings/compare);
 8) vision graceful fallback, inline-режим, кнопки Пересчитать/фидбек;
 9) eval_gate: виральные/продуктовые метрики и скорость;
10) rtsettings: новые настройки P1/P2.
"""
import asyncio
import io
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import aiohttp.test_utils  # noqa: E402

import bot  # noqa: E402
import config  # noqa: E402
import cross  # noqa: E402
import eval_gate  # noqa: E402
import rtsettings  # noqa: E402
import semantic  # noqa: E402
import store  # noqa: E402
import verdict  # noqa: E402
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


class _User:
    def __init__(self, uid):
        self.id = uid


class _Msg:
    def __init__(self, uid, markup=None):
        self.from_user = _User(uid)
        self.chat = SimpleNamespace(id=uid)
        self.sent = []
        self.edited = []
        self.markup_edits = []
        self.reply_markup = markup

    async def answer(self, text, **kw):
        self.sent.append((text, kw))

    async def edit_reply_markup(self, reply_markup=None, **kw):
        self.markup_edits.append(reply_markup)
        self.reply_markup = reply_markup


class _Query:
    def __init__(self, uid, data, message=None, uname="kupl_deshevo_bot"):
        self.from_user = _User(uid)
        self.data = data
        self.message = message if message is not None else _Msg(uid)
        self.bot = SimpleNamespace(username=uname)
        self.answers = []
        self.query = ""

    async def answer(self, *a, **k):
        self.answers.append((a, k))


def run(coro):
    return asyncio.run(coro)


def flat_cb(kb):
    if kb is None:
        return []
    out = []
    for row in kb.inline_keyboard:
        for b in row:
            out.append(b.callback_data)
    return out


orig_db = config.DB_FILE
tmpdir = tempfile.mkdtemp(prefix="wave17_")
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()

    # ---------------- 1. trace-тайминги / p50-p90 ----------------
    store.stage_timing_add({"offers": 1200.0, "llm": 300.0}, 1500.0, 10)
    store.stage_timing_add({"offers": 800.0, "llm": 500.0}, 1300.0, 11)
    store.stage_timing_add({"offers": 4000.0, "llm": 700.0}, 4700.0, 12)
    st = store.stage_stats(7)
    ok = (st.get("offers", {}).get("n") == 3
          and st["offers"]["p50"] == 1200.0
          and st["offers"]["p90"] >= 3400.0
          and st.get("total", {}).get("p50") == 1500.0)
    check("stage_stats: p50/p90/avg/max по стадиям", ok, st)
    bot._trace_reset()
    bot._trace_stage("offers", 0.25)
    bot._trace_stage("total", 0.40)
    bot._timing_save(20)
    st2 = store.stage_stats(1)
    check("bot._timing_save: секунды → мс в stage_timings",
          st2.get("total", {}).get("n") == 4
          and st2["total"].get("avg") == 1975.0
          and st2.get("offers", {}).get("avg") == 1562.5, st2)

    # ---------------- 2. кэш офферов, параллель, breaker ----------------
    async def _t_cross():
        calls = []

        async def fake_wb(*a, **k):
            calls.append("wb")
            await asyncio.sleep(0.03)
            return ({"platform": "wb", "label": "Wildberries",
                     "price_u": 9000, "url": "u-wb", "top": []},
                    False, False)

        async def fake_ozon(*a, **k):
            calls.append("ozon")
            await asyncio.sleep(0.03)
            return ({"platform": "ozon", "label": "Ozon",
                     "price_u": 8500, "url": "u-oz", "top": []}, False)

        async def fake_avito(*a, **k):
            calls.append("avito")
            await asyncio.sleep(0.03)
            return ({"platform": "avito", "label": "Авито",
                     "price_u": 8000, "url": "u-av", "top": []}, False)

        yandex_state = {"ok": True}

        async def fake_yandex(*a, **k):
            calls.append("yandex")
            if not yandex_state["ok"]:
                return None  # площадка не ответила
            return ({"platform": "yandex", "label": "Яндекс Маркет",
                     "price_u": 8700, "url": "u-ym", "top": []}, False)

        orig = (cross._wb_offers, cross._ozon_offers, cross._avito_offers,
                cross._yandex_offers)
        orig_ttl = config.OFFERS_CACHE_TTL_S
        cross._wb_offers, cross._ozon_offers = fake_wb, fake_ozon
        cross._avito_offers, cross._yandex_offers = fake_avito, fake_yandex
        cross._BREAKER.clear()
        config.OFFERS_CACHE_TTL_S = 600
        try:
            meta = {}
            t0 = time.monotonic()
            res = await cross.offers("Наушники Тест P1", city="Москва",
                                     use_cache=True, meta=meta)
            dt = time.monotonic() - t0
            ok = (len(res) == 4
                  and [r["platform"] for r in res]
                  == ["wb", "ozon", "avito", "yandex"]
                  and meta.get("degraded") == []
                  and meta.get("cached") is False
                  and dt < 0.12)
            check("cross.offers: площадки параллельно, порядок",
                  ok, (res, meta, dt))
            calls.clear()
            meta2 = {}
            res2 = await cross.offers("Наушники Тест P1", city="Москва",
                                      use_cache=True, meta=meta2)
            check("cross.offers: кэш — повтор без сети",
                  meta2.get("cached") is True and not calls
                  and len(res2) == 4, (calls, meta2))
            meta3 = {}
            await cross.offers("Наушники Тест P1", city="Москва",
                               use_cache=True, force=True, meta=meta3)
            check("cross.offers: force=True обходит кэш",
                  meta3.get("cached") is False and calls, (calls, meta3))
            yandex_state["ok"] = False
            calls.clear()
            meta4 = {}
            res4 = await cross.offers("Наушники Тест P2", city="Москва",
                                      use_cache=True, meta=meta4)
            check("cross.offers: упавшая площадка → degraded и частичный ответ",
                  meta4.get("degraded") == ["yandex"] and len(res4) == 3
                  and cross.last_degraded() == ["yandex"], (res4, meta4))
        finally:
            (cross._wb_offers, cross._ozon_offers, cross._avito_offers,
             cross._yandex_offers) = orig
            config.OFFERS_CACHE_TTL_S = orig_ttl
            cross.breaker_reset()

        cross.breaker_reset()
        for _ in range(int(config.PLATFORM_BREAKER_FAILS)):
            cross._breaker_fail("wb")
        st_b = cross.breaker_status()
        check("breaker: после N отказов площадка открыта",
              st_b["wb"]["open"] is True and st_b["wb"]["fails"] >= 3, st_b)
        cross.breaker_reset("wb")
        check("breaker: reset снимает открытие",
              cross.breaker_status()["wb"]["open"] is False)
        cross._breaker_ok("wb")

    run(_t_cross())

    # ---------------- 3. целевая цена, watch, батч ----------------
    check("_parse_target_price: 15000 / 15 000 ₽ / 15к / 15,5к",
          bot._parse_target_price("15000") == 1500000
          and bot._parse_target_price("15 000 ₽") == 1500000
          and bot._parse_target_price("15к") == 1500000
          and bot._parse_target_price("15,5к") == 1550000)
    check("_parse_target_price: мусор и вне диапазона → None",
          bot._parse_target_price("abc") is None
          and bot._parse_target_price("0") is None
          and bot._parse_target_price("999999999999") is None)
    check("_target_hit: last > target >= price, антиспам",
          bot._target_hit({"target_price_u": 100000,
                           "last_price_u": 120000}, 99000) is True
          and bot._target_hit({"target_price_u": 100000,
                               "last_price_u": 99000}, 95000) is False
          and bot._target_hit({"target_price_u": 100000,
                               "last_price_u": 120000}, 110000) is False
          and bot._target_hit({}, 100) is False)

    U1, U2 = 101, 102
    store.watch_add(U1, 734458915, 200000)
    store.watch_add(U2, 734458915, 300000)
    check("watch_target_set: цель записана и видна в watch_list",
          store.watch_target_set(U1, "wb", 734458915, 150000) == 1
          and any(w["user_id"] == U1 and w.get("target_price_u") == 150000
                  for w in store.watch_list()), store.watch_list())
    check("watch_target_set: сброс цели и отсутствие ключа",
          store.watch_target_set(U1, "wb", 734458915, None) == 1
          and all("target_price_u" not in w for w in store.watch_list()
                  if w["user_id"] == U1), store.watch_list())
    store.watch_target_set(U1, "wb", 734458915, 150000)

    refs = bot._user_watch_refs(U1)
    check("_user_watch_refs: target_price_u прокинут",
          refs and refs[0].get("target_price_u") == 150000, refs)

    # кнопка «Целевая цена» → ожидание ввода → текст «15000» → цель 15000 ₽
    qt = _Query(U1, "s:target:wb:734458915", message=_Msg(U1))
    run(bot.on_start_cb(qt))
    check("s:target: включает ожидание целевой цены",
          (store.pending_input_get(U1, "target") or {}).get("platform")
          == "wb", store.pending_input_get(U1, "target"))
    m_txt = _Msg(U1)
    m_txt.text = "15000"
    run(bot.on_text(m_txt))
    check("on_text: ввод целевой цены сохраняет target_price_u",
          any(w["user_id"] == U1 and w["nm"] == 734458915
              and w.get("target_price_u") == 1500000
              for w in store.watch_list()) and m_txt.sent, m_txt.sent)
    qt2 = _Query(U1, "s:targetrst:wb:734458915", message=_Msg(U1))
    run(bot.on_start_cb(qt2))
    check("s:targetrst: сброс цели",
          all(w.get("target_price_u") is None for w in store.watch_list()
              if w["user_id"] == U1), store.watch_list())
    store.watch_target_set(U1, "wb", 734458915, 150000)

    class _FakeBot:
        def __init__(self):
            self.sent = []

        async def send_message(self, uid, text, **kw):
            self.sent.append((uid, text, kw))

    fb = _FakeBot()
    kb1 = bot.InlineKeyboardMarkup(inline_keyboard=[[
        bot.InlineKeyboardButton(text="Купить 1", url="https://e/1")]])
    kb2 = bot.InlineKeyboardMarkup(inline_keyboard=[[
        bot.InlineKeyboardButton(text="Купить 2", url="https://e/2")]])
    pending = {U1: [("алерт 1", kb1), ("алерт 2", kb2)]}
    run(bot._watch_batch_flush(fb, pending))
    ok = (len(fb.sent) == 1 and fb.sent[0][0] == U1
          and "Обновления по подпискам" in fb.sent[0][1]
          and "алерт 1" in fb.sent[0][1] and "алерт 2" in fb.sent[0][1]
          and len(fb.sent[0][2]["reply_markup"].inline_keyboard) == 2)
    check("watch-батч: несколько алертов одному юзеру → одно сообщение",
          ok, fb.sent)

    config.WATCH_NEAR_MULT = 2.0
    config.WATCH_NEAR_INTERVAL_S = 600
    store.watch_update(U1, 734458915, 250000)  # 250k <= 150k*2 → около цели
    bot._watch_near_rebuild()  # S7: флаг читается из in-memory dict
    check("_watch_near_interval: около цели опрос чаще",
          bot._watch_near_interval() == 600,
          bot._watch_near_interval())

    # ---------------- 4. фидбек, блокировка пары, калибровка ----------------
    fid = store.feedback_add(U1, "", "Кроссовки Nike Wildhorse 10",
                             "Nike Wildhorse 10 Trail", "wb", 1600000, "A", 10.0)
    check("feedback_add: pending-строка (verdict пустой) не в статистике",
          fid > 0 and store.feedback_stats(30).get("total", 0) == 0,
          store.feedback_stats(30))
    check("feedback_set_verdict: same проставлен один раз",
          store.feedback_set_verdict(fid, "same", U1) == 1
          and store.feedback_set_verdict(fid, "other", U1) == 0
          and store.feedback_get(fid)["verdict"] == "same")
    fid2 = store.feedback_add(U2, "", "Куртка Зима", "Куртка Зима Люкс",
                              "ozon", 500000, "B", 12.0)
    store.feedback_set_verdict(fid2, "other", U2)
    fst = store.feedback_stats(30)
    check("feedback_stats: total=2, by_variant и same_share",
          fst.get("total") == 2 and fst.get("same_share") == 0.5
          and "A" in fst.get("by_variant", {})
          and "B" in fst.get("by_variant", {}), fst)
    check("feedback_list: только завершённые оценки",
          len(store.feedback_list(30)) == 2
          and all(r.get("verdict") for r in store.feedback_list(30)))
    check("apply_feedback: same → пара запомнена как same (human)",
          semantic.apply_feedback("Кроссовки Nike Wildhorse 10",
                                  "Nike Wildhorse 10 Trail", "same") is True
          and semantic._label_get(semantic.pair_key(
              "Кроссовки Nike Wildhorse 10",
              "Nike Wildhorse 10 Trail")) == "same")
    semantic.block_pair("Куртка Зима", "Куртка Зима Люкс")
    check("block_pair/pair_is_blocked: «другой товар» заблокирован навсегда",
          semantic.pair_is_blocked("Куртка Зима", "Куртка Зима Люкс") is True
          and semantic._label_get(semantic.pair_key(
              "Куртка Зима", "Куртка Зима Люкс")) == "other")
    rep = semantic.feedback_weekly_report(7)
    check("feedback_weekly_report: статистика и rejected_pairs",
          rep.get("stats", {}).get("total") == 2
          and any("Куртка" in p[1] for p in rep.get("rejected_pairs", [])),
          rep)
    cal = semantic.calibrate_thresholds(90)
    check("calibrate_thresholds: результат сохранён в настройках",
          "acc_add_min" in cal
          and (store.setting_get("semantic.calibration") or {}).get("ts"))

    # обработчик кнопки фидбека
    fid3 = store.feedback_add(U1, "", "Кроссовки Nike Wildhorse 10",
                              "Nike Air Force 1", "wb", 900000, "A", 5.0)
    kb = bot.InlineKeyboardMarkup(inline_keyboard=[
        [bot.InlineKeyboardButton(text="👍 Тот же",
                                  callback_data=f"fb:{fid3}:same"),
         bot.InlineKeyboardButton(text="👎 Другой",
                                  callback_data=f"fb:{fid3}:other")],
        [bot.InlineKeyboardButton(text="🛒 Купить", url="https://e/1")],
    ])
    msg = _Msg(U1, markup=kb)
    q = _Query(U1, f"fb:{fid3}:other", message=msg)
    run(bot.on_feedback_cb(q))
    check("on_feedback_cb: вердикт записан, пара заблокирована, кнопки fb убраны",
          store.feedback_get(fid3)["verdict"] == "other"
          and semantic.pair_is_blocked("Кроссовки Nike Wildhorse 10",
                                       "Nike Air Force 1")
          and msg.markup_edits
          and all(not (b.callback_data or "").startswith("fb:")
                  for b in msg.markup_edits[0].inline_keyboard[0]),
          (store.feedback_get(fid3), msg.markup_edits))
    q2 = _Query(U1, f"fb:{fid3}:same", message=_Msg(U1))
    run(bot.on_feedback_cb(q2))
    check("on_feedback_cb: повторное нажатие не меняет вердикт",
          store.feedback_get(fid3)["verdict"] == "other")

    # ---------------- 5. A/B вариант ----------------
    orig_ab = config.AB_ENABLED
    config.AB_ENABLED = True
    try:
        variants = {semantic.ab_variant(i) for i in range(1, 30)}
        check("ab_variant: при AB_ENABLED оба варианта A и B",
              variants == {"A", "B"}, variants)
        check("card_key: вариант B отличается от A",
              semantic.card_key("Наушники X", "A")
              != semantic.card_key("Наушники X", "B"))
    finally:
        config.AB_ENABLED = orig_ab
    check("ab_variant: при выключенном AB — всегда A",
          semantic.ab_variant(1) == "A" and semantic.ab_variant(2) == "A")

    # ---------------- 6. no-name, доставка, ждать/брать ----------------
    check("identity_unconfirmed: разные no-name — не подтверждено",
          semantic.identity_unconfirmed("Кружка керамическая белая 350мл",
                                        "Набор носков хлопок 5 пар") is True)
    check("identity_unconfirmed: один бренд/модель — подтверждено",
          semantic.identity_unconfirmed("Кроссовки Nike Wildhorse 10",
                                        "Nike Wildhorse 10 мужские") is False)
    off_d = [{"platform": "wb", "label": "Wildberries", "price_u": 100000,
              "delivery_u": 0, "delivery_days": 2, "top": []},
             {"platform": "ozon", "label": "Ozon", "price_u": 90000,
              "delivery_u": 30000, "top": []}]
    dl = verdict.delivery_total_lines(off_d, city="Москва")
    dtxt = "\n".join(dl)
    check("delivery_total_lines: итого = цена + доставка, сортировка",
          "Москва" in dtxt and "доставка 300 ₽" in dtxt
          and "доставка бесплатно" in dtxt
          and dtxt.index("Wildberries") < dtxt.index("Ozon"), dtxt)
    off_nd = [{"platform": "wb", "label": "Wildberries",
               "price_u": 100000, "top": []}]
    dtxt2 = "\n".join(verdict.delivery_total_lines(off_nd))
    check("delivery_total_lines: нет данных — честная пометка",
          "не указана" in dtxt2 and "не отдают" in dtxt2, dtxt2)
    check("wait_or_buy_line: совет и медиана",
          "пора брать" in (verdict.wait_or_buy_line(
              {"advice": "buy", "why": "цена на уровне минимума за период",
               "d90": {"n": 10, "min": 8000, "median": 9000}}) or ""))
    now = time.time()
    for p in (9000, 8500, 9500, 8800, 9200):
        semantic.record_offers_history(
            "Кроссовки WaitBuy 42", [{"platform": "wb",
                                      "price_u": p * 100,
                                      "title": "Кроссовки WaitBuy 42"}],
            source_price_u=None, source_platform="wb")
    wst = semantic.wait_or_buy_stats("Кроссовки WaitBuy 42", 860000)
    check("wait_or_buy_stats: история всех площадок и совет",
          wst.get("d30", {}).get("n", 0) >= 3
          and wst.get("advice") in ("buy", "wait", "neutral"), wst)

    # ---------------- 7. /p/<token> и /health ----------------
    sid = store.share_add(U1, "Кроссовки Nike Wildhorse 10", "wb",
                          "https://wb.ru/1", 1790700, "wb", "Wildberries",
                          1604100, "https://wb.ru/2", 186600, 10)
    tok = store.share_token_ensure(sid)
    check("share_token_ensure/share_get_by_token: токен и поиск",
          bool(tok) and (store.share_get_by_token(tok) or {}).get("id") == sid
          and store.share_get_by_token("nope") is None)
    orig_base = getattr(config, "PUBLIC_BASE_URL", "")
    config.PUBLIC_BASE_URL = "https://kupl.example"
    try:
        req = aiohttp.test_utils.make_mocked_request(
            "GET", f"/p/{tok}", match_info={"token": tok})
        resp = run(webadmin.page_share(req))
        body = resp.text or ""
        flat_body = body.replace("\u00a0", " ").replace(" ", "")
        check("page_share: 200, OG-теги и публичная карточка",
              resp.status == 200 and 'property="og:title"' in body
              and 'property="og:description"' in body
              and f"https://kupl.example/p/{tok}" in body
              and "1 866 ₽" in body.replace("\u00a0", " ")
              and "1866₽" in flat_body
              and "админ" not in body.lower(), body[:300])
    finally:
        config.PUBLIC_BASE_URL = orig_base
    req404 = aiohttp.test_utils.make_mocked_request(
        "GET", "/p/nope", match_info={"token": "nope"})
    resp404 = run(webadmin.page_share(req404))
    check("page_share: неизвестный токен → 404", resp404.status == 404)
    for _i in range(10):
        store.event_log(U1, "compare", platform="wb")
    store.event_log(U1, "compare_ok", platform="wb")
    store.event_log(U1, "inline_query", payload="test")
    reqh = aiohttp.test_utils.make_mocked_request("GET", "/health")
    resp_h = run(webadmin.health(reqh))
    import json as _json
    hj = _json.loads(resp_h.text)
    check("health: breaker, timings, llm, compare-доля, alert",
          hj.get("ok") is True and "breaker" in hj and "timings" in hj
          and "llm" in hj
          and hj.get("compare", {}).get("compare") == 10
          and hj.get("compare", {}).get("share") == 0.1
          and hj.get("alert") == "low_compare_share", hj)
    ov = store.analytics_overview(30)
    check("analytics_overview: P1/P2-блоки (timings/feedback/ab/viral/retention)",
          all(k in ov for k in ("timings", "feedback", "ab", "viral",
                                "savings", "retention", "day_stats"))
          and ov["viral"].get("inline_queries") == 1, list(ov.keys()))
    store.day_stats_rollup()
    dstats = store.day_stats_get(30)
    check("day_stats_rollup: агрегаты за день записаны",
          bool(dstats) and dstats[-1].get("events", 0) >= 12
          and dstats[-1].get("ev_compare", 0) >= 10, dstats[-1])
    pr = store.prune_caches(30)
    check("prune_caches: вызов не падает и возвращает число",
          isinstance(pr, int), pr)

    # ---------------- 8. vision fallback, inline, кнопки ----------------
    orig_vis = (config.VISION_ENABLED, config.VISION_API_URL,
                config.VISION_API_KEY, config.VISION_MODEL)
    config.VISION_ENABLED = False
    m_ph = _Msg(U1)
    run(bot.on_photo(m_ph))
    check("on_photo: vision выключен → понятный отказ без падения",
          m_ph.sent and "не включён" in m_ph.sent[0][0], m_ph.sent)
    config.VISION_ENABLED = True
    config.VISION_API_URL = ""
    check("vision_extract_title: нет endpoint → None (graceful)",
          run(bot.vision_extract_title(b"\xff\xd8\xff" + b"0" * 50)) is None)
    config.VISION_ENABLED, config.VISION_API_URL = orig_vis[0], orig_vis[1]
    config.VISION_API_KEY, config.VISION_MODEL = orig_vis[2], orig_vis[3]

    m_in = _Msg(U1)
    m_in.photo = [SimpleNamespace(file_id="f1")]
    config.VISION_ENABLED = True
    config.VISION_API_URL = "http://127.0.0.1:1/v1"
    config.VISION_API_KEY = "k"
    config.VISION_MODEL = "m"
    m_in.bot = SimpleNamespace(async_=None)

    async def _fake_dl(fid, destination=None):
        return io.BytesIO(b"\xff\xd8\xff" + b"0" * 100)

    m_in.bot = SimpleNamespace(download=_fake_dl)
    run(bot.on_photo(m_in))
    check("on_photo: endpoint недоступен → мягкий отказ, не исключение",
          any("Не смог распознать" in t for t, _ in m_in.sent), m_in.sent)
    config.VISION_ENABLED, config.VISION_API_URL = orig_vis[0], orig_vis[1]
    config.VISION_API_KEY, config.VISION_MODEL = orig_vis[2], orig_vis[3]

    iq = _Query(U1, "", uname="kupl_deshevo_bot")
    iq.query = "наушники"
    iq.answered = []

    async def _ans(results, **kw):
        iq.answered.append((results, kw))

    iq.answer = _ans
    run(bot.on_inline_query(iq))
    check("on_inline_query: результат с описанием и ссылкой на бота",
          iq.answered and len(iq.answered[0][0]) == 1
          and "Сравнить" in iq.answered[0][0][0].title
          and "kupl_deshevo_bot" in str(
              iq.answered[0][0][0].input_message_content.message_text),
          iq.answered)
    iq2 = _Query(U1, "")
    iq2.query = ""
    iq2.answered = []
    async def _ans2(results, **kw):
        iq2.answered.append((results, kw))
    iq2.answer = _ans2
    run(bot.on_inline_query(iq2))
    check("on_inline_query: пустой запрос → подсказка",
          iq2.answered and "Купи дешевле" in iq2.answered[0][0][0].title)

    kb_cmp = bot._compare_kb(
        [{"platform": "wb", "label": "Wildberries", "price_u": 100000,
          "url": "https://e/1", "title": "Товар"}], None, None,
        "https://e/src", "Wildberries", "wb", share_cb="sh:1",
        fb_id=555, recompute_cb="cmp:abcd")
    cbs = flat_cb(kb_cmp)
    check("_compare_kb: кнопки фидбека fb:, Пересчитать cmp:, share sh:",
          "fb:555:same" in cbs and "fb:555:other" in cbs
          and "fb:555:unsure" in cbs and "cmp:abcd" in cbs
          and "sh:1" in cbs, cbs)

    # ---------------- 9. eval_gate: скорость/продукт/виральность ----------------
    rows = [
        {"key": "k1", "ok": True, "replies": [], "stages": {"total": 80.0}},
        {"key": "k2", "ok": True, "replies": [], "stages": {"total": 160.0},
         "shared": True, "saved_u": 50000, "feedback": "same", "inline": True},
    ]
    live = {"totals": {"users": 10, "events": 100},
            "funnel": {"compare": 20, "watch_add": 5, "pay_ok": 2},
            "viral": {"shares": 3, "share_visits": 7, "referrals": 4,
                      "k_factor": 0.4, "inline_queries": 9},
            "savings": {"saved_u": 150000, "save_count": 3, "users": 2},
            "feedback": {"total": 5, "same_share": 0.6},
            "ab": {"A": {"same": 2, "other": 1}, "B": {"same": 3}},
            "timings": {"total": {"p50": 12000.0, "p90": 90000.0}}}
    met = eval_gate.compute_metrics(rows, {}, {}, live=live)
    ok = (met.get("p50_ms") == 80000.0 and met.get("p90_ms") == 160000.0
          and met.get("slow_share") == 0.5 and met.get("shares") == 1
          and met.get("saved_u") == 50000
          and met.get("product_compare_to_watch") == 0.25
          and met.get("product_avg_saving_u") == 50000.0
          and met.get("viral_k_factor") == 0.4
          and met.get("viral_inline_queries") == 9
          and met.get("feedback_same_share") == 0.6
          and met.get("ab_A_total") == 3 and met.get("ab_B_total") == 3)
    check("eval_gate: p50/p90/slow_share + product/viral ключи", ok, met)
    check("eval_gate: новые ключи добавлены аддитивно",
          "p50_ms" in eval_gate.GATE_KEYS
          and "product_saved_u" in eval_gate.PRODUCT_KEYS
          and "artifact_rate" in eval_gate.GATE_KEYS)

    # ---------------- 10. rtsettings ----------------
    need = ("AB_ENABLED", "OFFERS_CACHE_TTL_S", "WATCH_BATCH_SIZE",
            "FEEDBACK_ENABLED", "DIGEST_ENABLED", "LLM_RISK_REVIEW",
            "VISION_ENABLED", "HEALTH_ALERT_ENABLED", "SEMANTIC_CALIBRATE",
            "NO_NAME_MIN_SIM", "PLATFORM_TIMEOUT_S", "REVIEW_RISK_DISCOUNT_PCT")
    check("rtsettings.SCALARS: новые настройки P1/P2 присутствуют",
          all(k in rtsettings.SCALARS for k in need),
          [k for k in need if k not in rtsettings.SCALARS])
    orig_to = config.PLATFORM_TIMEOUT_S
    try:
        ok_s, err = rtsettings.update_scalars({"PLATFORM_TIMEOUT_S": 12.5})
        check("rtsettings: скаляр применяется без перезапуска",
              ok_s and config.PLATFORM_TIMEOUT_S == 12.5, err)
    finally:
        rtsettings.reset_scalars(["PLATFORM_TIMEOUT_S"])
        config.PLATFORM_TIMEOUT_S = orig_to

finally:
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", FAILS)
sys.exit(1 if FAILS else 0)
