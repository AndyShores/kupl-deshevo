# -*- coding: utf-8 -*-
"""Wave 16 (22.12.2026): P0 из system_research_20261222.md.

Покрывает:
 1) валидатор вердикта: рекомендация не дороже источника, экономия только из
    чисел (saving_pair), «модель и характеристики сверены» — только при
    совпавшем бренде+модели у обоих;
 2) единое правило p/a/r: сумки/рюкзаки/портфели — товар, чехол/кейс/футляр/
    сумка-конверт — аксессуар; новые расходники; синхронизация правил LLM;
 3) cross: фасовка «N шт/штук/пар/компл», конфликт дюймов/Ватт, цена за шт/л;
 4) eval_gate: приоритет trace.reject.kind и «Сравниваю цены» над текстом
    «не сам товар»; kind_expected только из явной метки;
 5) verdict/_strip_foreign: html.unescape, allowed_extra (Flickr/Samsung);
 6) bot.md_safe/esc: безопасные обратные кавычки в бренде;
 7) виральность: share/ref deep-link, бонусные слоты, счётчики экономии;
 8) скорость: rule-first отказ без LLM/поиска, параллельные semantic+offers,
    стадийные тайминги LAST_TRACE["stages"], спорный конфликт rule vs LLM.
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

import bot  # noqa: E402
import config  # noqa: E402
import cross  # noqa: E402
import eval_gate  # noqa: E402
import semantic  # noqa: E402
import store  # noqa: E402
import strategies  # noqa: E402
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


class _User:
    def __init__(self, uid):
        self.id = uid


class _Msg:
    def __init__(self, uid):
        self.from_user = _User(uid)
        self.chat = SimpleNamespace(id=uid)
        self.sent = []
        self.edited = []

    async def answer(self, text, **kw):
        self.sent.append((text, kw))

    async def edit_text(self, text, **kw):
        self.edited.append((text, kw))


class _Query:
    def __init__(self, uid, data, message=None, uname="kupl_deshevo_bot"):
        self.from_user = _User(uid)
        self.data = data
        self.message = message if message is not None else _Msg(uid)
        self.bot = SimpleNamespace(username=uname)
        self.answers = []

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


# ---------------- 1. валидатор вердикта ----------------
check("saving_pair: 17907 → 16041 = 1866 ₽ и 10%",
      verdict.saving_pair(1790700, 1604100) == (186600, 10),
      verdict.saving_pair(1790700, 1604100))
check("saving_pair: дороже источника → 0,0",
      verdict.saving_pair(100000, 120000) == (0, 0))
check("saving_pair: равная цена → 0,0",
      verdict.saving_pair(100000, 100000) == (0, 0))
check("saving_pair: нет источника → 0,0",
      verdict.saving_pair(None, 100000) == (0, 0))

_off_worse = [{"platform": "wb", "label": "Wildberries",
               "price_u": 120000, "match_ok": True,
               "title": "Nike Wildhorse 10"}]
_l_worse = "\n".join(verdict.compare_summary(
    "Кроссовки Nike Wildhorse 10", _off_worse, 100000))
check("вердикт: оффер дороже источника — своя карточка лучшая",
      "Твоя карточка и так лучшая" in _l_worse and "ближайшее" in _l_worse,
      _l_worse)
check("вердикт: дорогой оффер не рекомендуется",
      "берём" not in _l_worse.lower() and "экономия" not in _l_worse)

_off_match = [{"platform": "wb", "label": "Wildberries",
               "price_u": 80000, "match_ok": True,
               "title": "Nike Wildhorse 10"}]
_l_match = "\n".join(verdict.compare_summary(
    "Кроссовки Nike Wildhorse 10", _off_match, 100000))
check("вердикт: бренд+модель совпали — «модель и характеристики сверены»",
      "модель и характеристики сверены" in _l_match, _l_match)
check("вердикт: экономия 200 ₽ и −20% из чисел",
      "экономия 200 ₽" in _l_match and "−20%" in _l_match, _l_match)

_off_similar = [{"platform": "wb", "label": "Wildberries",
                 "price_u": 80000, "match_ok": True,
                 "title": "Nike Air Force 1"}]
_l_similar = "\n".join(verdict.compare_summary(
    "Кроссовки Nike Wildhorse 10", _off_similar, 100000))
check("вердикт: другая модель — «похожий товар», не «модель сверена»",
      "похожий товар" in _l_similar
      and "модель и характеристики сверены" not in _l_similar, _l_similar)
_off_notitle = [{"platform": "wb", "label": "Wildberries",
                 "price_u": 80000, "match_ok": True}]
_l_notitle = "\n".join(verdict.compare_summary(
    "Кроссовки Nike Wildhorse 10", _off_notitle, 100000))
check("вердикт: без названия у оффера — «название и ... похожий товар»",
      "название и" in _l_notitle and "похожий товар" in _l_notitle
      and "модель и" not in _l_notitle, _l_notitle)

# ---------------- 2. единое правило p/a/r ----------------
A_TRUE = ("Сумка-конверт для ноутбука 15.6", "Кейс для ноутбука",
          "Футляр для очков", "Фотосумка для камеры",
          "Тонер для принтера HP", "Светофильтр для объектива",
          "Венчик для миксера", "Кассета для бритвы",
          "Ремешок для фитнес-браслета Xiaomi", "Зарядка для iPhone",
          "Зарядное устройство Apple 20W")
A_FALSE = ("Сумка для ноутбука 15.6", "Рюкзак для ноутбука",
           "Портфель мужской", "Xiaomi Фитнес-браслет Smart Band 8")
for t in A_TRUE:
    check("a: " + t[:44], strategies.is_accessory(t) is True)
for t in A_FALSE:
    check("p: " + t[:44], strategies.is_accessory(t) is False)
check("LLM-правила: сумки/фитнес-браслет в p, чехол/кейс в a",
      "сумка" in semantic._CARD_SYSTEM_RULES
      and "фитнес-браслет" in semantic._CARD_SYSTEM_RULES
      and semantic._PROMPT_VERSION.startswith("2026-12-22"),
      semantic._PROMPT_VERSION)
check("peek_source_kind без кэша → None",
      semantic.peek_source_kind("Неизвестный товар 123") is None)

# ---------------- 3. cross ----------------
check("pack: набор 2 шт ≠ 1 шт",
      cross._pack_conflict("Набор 2 шт", "1 шт") is True)
check("pack: 70 шт ≡ 70 штук",
      cross._pack_conflict("Батарейки 70 шт", "Батарейки 70 штук") is False)
check("pack: 2 пары ≠ 4 шт",
      cross._pack_conflict("Носки 2 пары", "Носки 4 шт") is True)
check("dim: 55 ≠ 65 дюймов",
      cross._dim_conflict("Телевизор Samsung 55 дюймов",
                          "Телевизор Samsung 65 дюймов") is True)
check("dim: 1500 Вт ≠ 2000 Вт",
      cross._dim_conflict("Пылесос 1500 Вт", "Пылесос 2000 Вт") is True)
check("dim: 15.6 дюйма ≡ 15.6 (односторонне не конфликт)",
      cross._dim_conflict("Ноутбук 15.6 дюйма", "Ноутбук 15.6") is False)
check("unit_price: 70 шт за 700 ₽ → 10 ₽/шт",
      cross.unit_price("Батарейки AA 70 шт", 70000) == ("шт", 1000.0))
check("unit_price: 1,5 л за 150 ₽ → 100 ₽/л",
      cross.unit_price("Вода питьевая 1,5 л", 15000) == ("л", 10000.0))
check("unit_price: без фасовки → None",
      cross.unit_price("Кроссовки Nike Wildhorse 10", 799900) is None)
_note = bot._unit_price_note("Батарейки AA 70 шт", 70000)
check("_unit_price_note: подсказка /шт", "/шт" in _note and "·" in _note, _note)

# ---------------- 4. eval_gate ----------------
check("eval _kind: trace.reject.kind важнее текста «Сравниваю цены»",
      eval_gate._kind({"trace": {"reject": {"kind": "accessory"}}},
                      "🔀 Сравниваю цены на WB...") == "ACCESSORY_REJECT")
check("eval _kind: «Где дешевле» без reject → COMPARE",
      eval_gate._kind({}, "🔀 Где дешевле — сравниваю предложения") == "COMPARE")
check("eval _kind: текст «не сам товар» → ACCESSORY_REJECT",
      eval_gate._kind({}, "🚫 Это не сам товар (аксессуар)") == "ACCESSORY_REJECT")
check("eval _explicit_kind: только явное поле входа",
      eval_gate._explicit_kind({"kind": "product"}) == "product"
      and eval_gate._explicit_kind({"title": "Сумка", "expected_rule": "product"}) == "")
check("eval _card_allowed: отзывы карточки разрешены",
      "Flickr" in eval_gate._card_allowed(
          {"card": {"reviews": [{"text": "на Flickr есть фото"}]}}, {}))

# ---------------- 5. verdict артефакты/unescape ----------------
check("_has_artifacts: &amp; — не иноязычная вставка",
      verdict._has_artifacts("Товар A&amp;D отличный") is False)
check("_has_artifacts: чужое слово из отзыва — артефакт без allowed_extra",
      verdict._has_artifacts("Товар отличный Flickr") is True)
check("_has_artifacts: Flickr из отзыва — не артефакт с allowed_extra",
      verdict._has_artifacts("Товар отличный Flickr", "отзыв: Flickr") is False)
check("_strip_foreign: &amp; разворачивается и не режется",
      verdict._strip_foreign("Товар A&amp;D отличный", "A&D")
      == "Товар A&D отличный")
check("_strip_foreign: чужое слово убирается без allowed_extra",
      verdict._strip_foreign("Товар отличный Flickr", "отзыв")
      == "Товар отличный")

# ---------------- 6. md_safe/esc ----------------
_bt = chr(96)
_md_brand = bot.md_safe("JAGUAR" + _bt + "S GRIP кроссовки")
check("md_safe: одиночная кавычка в бренде не ломает <code>",
      "<code>" not in _md_brand and "JAGUAR&#96;S GRIP" in _md_brand, _md_brand)
_md_pair = bot.md_safe(_bt + "JAGUARS GRIP" + _bt + " и **жир** *курс*")
check("md_safe: парные кавычки и **/* работают",
      "<code>JAGUARS GRIP</code>" in _md_pair and "<b>жир</b>" in _md_pair
      and "<i>курс</i>" in _md_pair, _md_pair)
check("esc: апостроф бренда не экранируется, < > экранируются",
      bot.esc("O'STIN") == "O'STIN" and bot.esc("Q'bit") == "Q'bit"
      and "&lt;script&gt;" in bot.esc("<script>"))
check("esc: обратная кавычка бренда → &#96;",
      bot.esc("JAGUAR" + _bt + "S") == "JAGUAR&#96;S")

# ---------------- 7. виральность/рефералы (временная БД) ----------------
orig_db = config.DB_FILE
tmpdir = tempfile.mkdtemp(prefix="kupl_wave16_")
config.DB_FILE = Path(tmpdir) / "test.db"
store.init_db()
try:
    bot.BOT_USERNAME = "kupl_deshevo_bot"
    check("deep-link ref", bot._deep_link(None, "ref_77")
          == "https://t.me/kupl_deshevo_bot?start=ref_77")
    store.event_log(100, "start", city="Москва")
    check("реферал: новый пользователь зарегистрирован",
          store.referral_register(200, 100) is True)
    check("реферал: повторно/себе — False",
          store.referral_register(200, 100) is False
          and store.referral_register(100, 100) is False)
    check("реферал: неизвестный пригласивший — False",
          store.referral_register(201, 999) is False)
    st200 = store.user_stats_get(200)
    check("реферал: награда ещё не начислена до сравнения",
          st200["bonus_slots"] == 0 and st200["invites"] == 0)
    check("реферал: награда после первого сравнения → referrer 100",
          store.referral_reward(200) == 100)
    check("реферал: повторная награда не начисляется",
          store.referral_reward(200) is None)
    s200 = store.user_stats_get(200)
    s100 = store.user_stats_get(100)
    check("реферал: +1 слот обоим и счётчики",
          s200["bonus_slots"] == 1 and s100["bonus_slots"] == 1
          and s100["invites"] == 1 and s100["invites_ok"] == 1,
          (s200, s100))
    base_lim = int(config.TARIFF_FREE_LIMIT)
    exp_lim = (base_lim + 1) if base_lim > 0 else 0
    check("tariff_limit: бонусный слот добавлен к лимиту",
          store.tariff_limit(200) == exp_lim
          and store.bonus_slots_get(200) == 1,
          (store.tariff_limit(200), exp_lim))
    store.user_saving_add(200, 50000)
    store.user_saving_add(200, 10000)
    st = store.user_stats_get(200)
    check("счётчик личной экономии",
          st["saved_u"] == 60000 and st["save_count"] == 2, st)

    sid = store.share_add(100, "Кроссовки Nike Wildhorse 10", "wb",
                          "https://wildberries.ru/catalog/1", 1790700,
                          "wb", "Wildberries", 1604100,
                          "https://wildberries.ru/catalog/2", 186600, 10)
    sh = store.share_get(sid)
    check("share_add/share_get: снимок выгоды сохранён",
          sh and sh["pct"] == 10 and sh["save_u"] == 186600
          and sh["best_price_u"] == 1604100, sh)
    check("share_get: несуществующий id → None",
          store.share_get(999999) is None)

    # cmd_start с ref_<uid>
    m = _Msg(300)
    run(bot.cmd_start(m, SimpleNamespace(args="ref_100")))
    check("cmd_start ref_: приветствие награды + город",
          any("пригласил" in t for t in [x[0] for x in m.sent]),
          [x[0][:60] for x in m.sent])
    check("cmd_start ref_: связь записана",
          store.referral_register(300, 100) is False)  # уже есть

    # cmd_start с share_<id>: приветствие со сравнением и кнопкой shc
    m2 = _Msg(301)
    run(bot.cmd_start(m2, SimpleNamespace(args=f"share_{sid}")))
    joined = "\n".join(x[0] for x in m2.sent)
    # Волна C1 (P2-2): «{pct} %» → «{pct}%» без пробела.
    check("cmd_start share_: показана выгода и кнопка shc",
          "10%" in joined and "16 041" in joined and
          any(f"shc:{sid}" in flat_cb(kw.get("reply_markup"))
              for _, kw in m2.sent),
          joined[:200])

    # on_share_cb: ссылка на share_<id>
    q = _Query(100, f"sh:{sid}")
    run(bot.on_share_cb(q))
    txt = q.message.sent[-1][0] if q.message.sent else ""
    check("on_share_cb: текст с % и ссылкой share_",
          "10%" in txt and f"start=share_{sid}" in txt, txt)
    check("on_share_cb: кнопка-ссылка t.me",
          any("start=share_" in (getattr(b, "url", "") or "")
              for b in (q.message.sent[-1][1].get("reply_markup").inline_keyboard[0]
                        if q.message.sent and q.message.sent[-1][1].get("reply_markup")
                        else [])), txt)

    # on_share_compare_cb: делегирует в _send_compare
    calls = []
    orig_cmp = bot._send_compare

    async def fake_cmp(message, name, **kw):
        calls.append((name, kw))

    bot._send_compare = fake_cmp
    try:
        q2 = _Query(302, f"shc:{sid}")
        run(bot.on_share_compare_cb(q2))
        check("on_share_compare_cb: сравнивает товар из share",
              len(calls) == 1 and calls[0][0] == "Кроссовки Nike Wildhorse 10"
              and calls[0][1].get("source_price_u") == 1790700
              and calls[0][1].get("uid_override") == 302, calls)
    finally:
        bot._send_compare = orig_cmp

    # _compare_kb: кнопка «Поделиться выгодой»
    kb = bot._compare_kb([], None, None, share_cb=f"sh:{sid}")
    check("_compare_kb: кнопка sh: в клавиатуре",
          f"sh:{sid}" in flat_cb(kb), flat_cb(kb))

    # s:invite: ссылка и счётчики
    q3 = _Query(100, "s:invite")
    run(bot.on_start_cb(q3))
    itxt = q3.message.edited[-1][0]
    check("s:invite: ссылка ref_100 и счётчики",
          "start=ref_100" in itxt and "Сэкономлено" in itxt
          and "Приглашено: 2" in itxt, itxt)

    # ---------------- 8. скорость/порядок в _send_compare ----------------
    async def fail_sem(title):
        raise AssertionError("semantic.source_kind не должен вызываться")

    async def fail_offers(*a, **k):
        raise AssertionError("cross.offers не должен вызываться")

    orig_sem = semantic.source_kind
    orig_off = cross.offers
    orig_enabled = config.SEMANTIC_ENABLED
    try:
        config.SEMANTIC_ENABLED = True
        semantic.source_kind = fail_sem
        cross.offers = fail_offers
        bot._trace_reset()
        m3 = _Msg(400)
        run(bot._send_compare(m3, "Чехол для iPhone 15"))
        check("rule-first: отказ без LLM и поиска",
              len(m3.sent) == 1 and "не сам товар" in m3.sent[0][0],
              [x[0][:60] for x in m3.sent])
        stages = bot.LAST_TRACE.get("stages") or {}
        check("rule-first: тайминги rule/total, без offers",
              "rule" in stages and "total" in stages and "offers" not in stages,
              stages)
        check("rule-first: LAST_TRACE reject.kind=accessory",
              (bot.LAST_TRACE.get("reject") or {}).get("kind") == "accessory")

        # конфликт: правило говорит accessory, LLM-кэш уверенно product
        t_conf = "Сумка-конверт для ноутбука 15.6"
        semantic.remember_label(semantic.kind_key(t_conf), "product:0.95",
                                "semantic")
        called = {"sem": 0, "off": 0}

        async def sem_conf(title):
            called["sem"] += 1
            return {"kind": "product", "conf": 0.95}

        async def off_empty(*a, **k):
            called["off"] += 1
            return []

        semantic.source_kind = sem_conf
        cross.offers = off_empty
        bot._trace_reset()
        m4 = _Msg(401)
        run(bot._send_compare(m4, t_conf))
        joined4 = "\n".join(x[0] for x in m4.sent)
        check("конфликт rule/LLM: не отказ «не сам товар», идём в сравнение",
              "не сам товар" not in joined4 and called["off"] == 1,
              (joined4[:120], called))
        check("конфликт rule/LLM: зафиксирован в LAST_TRACE",
              (bot.LAST_TRACE.get("conflict") or {}).get("action") == "llm_check",
              bot.LAST_TRACE.get("conflict"))

        # параллельность semantic + offers
        async def sem_slow(title):
            await asyncio.sleep(0.25)
            return {"kind": "product", "conf": 0.9}

        async def off_slow(*a, **k):
            await asyncio.sleep(0.25)
            return []

        semantic.source_kind = sem_slow
        cross.offers = off_slow
        bot._trace_reset()
        m5 = _Msg(402)
        t0 = time.monotonic()
        run(bot._send_compare(m5, "Кроссовки Nike Wildhorse 10"))
        el = time.monotonic() - t0
        st5 = bot.LAST_TRACE.get("stages") or {}
        check("параллельность: semantic и offers идут одновременно (<0.44 с)",
              el < 0.44, round(el, 3))
        check("стадии: semantic/offers/verdict/total записаны",
              all(k in st5 for k in ("semantic", "offers", "verdict", "total")),
              st5)
        check("стадии: semantic и offers ≈ 0.25 с",
              abs(float(st5.get("semantic", 0)) - 0.25) < 0.12
              and abs(float(st5.get("offers", 0)) - 0.25) < 0.12, st5)
    finally:
        semantic.source_kind = orig_sem
        cross.offers = orig_off
        config.SEMANTIC_ENABLED = orig_enabled
finally:
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("ПАДЕНИЯ: " + "; ".join(FAILS))
sys.exit(1 if FAILS else 0)
