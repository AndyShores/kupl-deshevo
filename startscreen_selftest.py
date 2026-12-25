# -*- coding: utf-8 -*-
"""Самотест кнопочного меню и стартового экрана (17.12.2026).

Проверяет:
  1) START_TEXT короткий, без команд и скрытых блоков, HTML корректен;
  2) главное меню — 5 кнопок (как это работает, примеры, подписки и пороги,
     город, тариф), callback_data уникальны и <= 64 байт;
  3) на каждом экране есть навигация: «Назад»/«Главное меню», без
     дублирования callback_data;
  4) ни один экран не просит вводить команды (нет «/...»);
  5) сценарии: подписки и пороги, общий/свой порог, своё значение числом,
     отписка, город, тариф, устаревший callback s:pct;
  6) знакомство с городом при первом /start не сломано;
  7) регистрация обработчика s:* и меню команд только /start.
"""
import asyncio
import io
import os
import re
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
import store  # noqa: E402

FAILS = []
CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    CHECKS += 1
    if not ok:
        FAILS.append(name)
    print("%-4s %s%s" % ("OK" if ok else "FAIL", name,
                         (" :: " + str(detail)) if detail and not ok else ""))


ALLOWED_TAGS = {"b", "i", "code", "blockquote"}


def html_ok(text):
    stack = []
    for t in re.findall(r"<[^>]*>", text):
        m = re.fullmatch(r"<(/?)([a-z-]+)(?:\s+([a-z]+))?>", t)
        if not m:
            return False, "плохой тег " + t
        closing, name, attr = m.group(1), m.group(2), m.group(3)
        if name not in ALLOWED_TAGS:
            return False, "неизвестный тег " + t
        if attr and not (name == "blockquote" and attr == "expandable"
                         and not closing):
            return False, "лишний атрибут " + t
        if closing:
            if not stack or stack[-1] != name:
                return False, "несбалансированный " + t
            stack.pop()
        else:
            stack.append(name)
    if stack:
        return False, "не закрыты: " + ",".join(stack)
    no_tags = re.sub(r"<[^>]+>", "", text)
    if "<" in no_tags or ">" in no_tags:
        return False, "сырые угловые скобки"
    if re.search(r"&(?!amp;|lt;|gt;|quot;|#\d+;)", text):
        return False, "сырой амперсанд"
    return True, ""


def no_commands(text):
    plain = re.sub(r"<[^>]+>", "", text)
    return not re.search(r"(?<![\w<])/[а-яa-z]", plain, flags=re.I)


def flat_buttons(kb):
    return [b for row in kb.inline_keyboard for b in row]


def kb_ok(name, kb, back_cb):
    rows = kb.inline_keyboard
    btns = flat_buttons(kb)
    cbs = [b.callback_data for b in btns if b.callback_data]
    check(name + ": callback_data <= 64 байт",
          all(len(cb.encode("utf-8")) <= 64 for cb in cbs), cbs)
    check(name + ": нет дублей callback_data", len(cbs) == len(set(cbs)), cbs)
    check(name + ": подписи кнопок не пустые",
          all((b.text or "").strip() for b in btns))
    if back_cb is None:
        return
    nav = [b.callback_data for b in rows[-1]]
    if back_cb == "s:home":
        exp = ["s:home"]
    else:
        exp = [back_cb, "s:home"]
    check(name + ": навигация " + str(exp), nav == exp, nav)


# --- 1. Главный текст ---
check("START_TEXT: размер <= 1024", len(bot.START_TEXT) <= 1024,
      len(bot.START_TEXT))
ok, why = html_ok(bot.START_TEXT)
check("START_TEXT: HTML корректен", ok, why)
for word in ("WB", "Ozon", "Авито", "Яндекс Маркет"):
    check("START_TEXT: упомянут " + word, word in bot.START_TEXT)
check("START_TEXT: без команд и скрытых блоков",
      no_commands(bot.START_TEXT)
      and "<tg-spoiler>" not in bot.START_TEXT
      and "<blockquote" not in bot.START_TEXT)
check("старого блока команд нет", not hasattr(bot, "START_COMMANDS_TEXT"))

# --- 2. Клавиатура главного меню ---
kb = bot.start_kb()
rows = kb.inline_keyboard
flat = flat_buttons(kb)
check("start_kb: 4 ряда", len(rows) == 4, len(rows))
check("start_kb: 6 кнопок", len(flat) == 6, len(flat))
check("start_kb: callback_data и ссылка на канал",
      [b.callback_data for b in flat]
      == ["s:how", "s:ex", "s:subs", "s:city", "s:tariff", None]
      and "t.me/kupl_deshevo" in (flat[-1].url or ""),
      [b.callback_data for b in flat])
kb_ok("start_kb", kb, None)

# --- 3. Тексты экранов ---
for name, text in (("how", bot.START_HOW_TEXT),
                   ("ex", bot.START_EXAMPLES_TEXT)):
    ok, why = html_ok(text)
    check("текст %s: HTML корректен" % name, ok, why)
    check("текст %s: не пустой" % name, 50 <= len(text) <= 1500, len(text))
    check("текст %s: без команд" % name, no_commands(text))
check("how: упомянуты 4 площадки, слежка и кнопки подписок",
      all(w in bot.START_HOW_TEXT for w in ("WB", "Ozon", "Авито",
                                            "Яндекс Маркет", "10%",
                                            "Подписки и пороги")))
check("ex: упомянуты примеры и подписки",
      "734458915" in bot.START_EXAMPLES_TEXT
      and "Подписки и пороги" in bot.START_EXAMPLES_TEXT)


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
    def __init__(self, uid, data, message=None):
        self.from_user = _User(uid)
        self.data = data
        self.message = message if message is not None else _Msg(uid)
        self.bot = SimpleNamespace()
        self.answers = []

    async def answer(self, *a, **k):
        self.answers.append((a, k))


def run(coro):
    return asyncio.run(coro)


def main():
    orig_db = config.DB_FILE
    tmpdir = tempfile.mkdtemp(prefix="startscreen_selftest_")
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()
    orig_invoice = bot._tariff_invoice_links

    async def fake_invoice_links(b):
        return {"pro5": "https://t.me/inv/pro5",
                "unlim": "https://t.me/inv/unlim"}

    bot._tariff_invoice_links = fake_invoice_links
    try:
        U = 1001
        # /start: экран + вопрос о городе
        m = _Msg(U)
        run(bot.cmd_start(m))
        check("cmd_start: 2 сообщения (экран + город)", len(m.sent) == 2,
              len(m.sent))
        check("cmd_start: первое — START_TEXT с меню",
              m.sent[0][0] == bot.START_TEXT
              and m.sent[0][1].get("reply_markup") == bot.start_kb())
        check("cmd_start: вопрос о городе без команд",
              "городе" in m.sent[1][0] and no_commands(m.sent[1][0]))
        # ответ города текстом
        m = _Msg(U)
        m.text = "Казань"
        run(bot.on_text(m))
        check("on_text: город принят, есть кнопка в меню",
              store.user_city_get(U) == "Казань"
              and len(m.sent) == 1
              and [b.callback_data for b in
                   m.sent[0][1]["reply_markup"].inline_keyboard[-1]]
              == ["s:home"])
        # /start повторно — 1 сообщение
        m = _Msg(U)
        run(bot.cmd_start(m))
        check("cmd_start повторно: 1 сообщение", len(m.sent) == 1)

        # главное меню и верхние экраны
        def cb(data, msg=None):
            q = _Query(U, data, msg)
            run(bot.on_start_cb(q))
            return q

        q = cb("s:home")
        check("s:home: главное меню отредактировано",
              q.message.edited and q.message.edited[-1][0] == bot.START_TEXT
              and q.message.edited[-1][1]["reply_markup"] == bot.start_kb())
        for data, exp_text, back in (
                ("s:how", bot.START_HOW_TEXT, "s:home"),
                ("s:ex", bot.START_EXAMPLES_TEXT, "s:home")):
            q = cb(data)
            txt, kw = q.message.edited[-1]
            check("%s: текст и навигация" % data,
                  txt == exp_text and q.answers)
            kb_ok(data, kw["reply_markup"], back)

        # подписки: пусто
        q = cb("s:subs")
        txt, kw = q.message.edited[-1]
        check("s:subs (пусто): сообщение и навигация",
              "Подписок пока нет" in txt and no_commands(txt))
        kb_ok("s:subs(пусто)", kw["reply_markup"], "s:home")
        check("s:subs(пусто): нет кнопки отписки от всех",
              all(b.callback_data != "s:unsuball"
                  for b in flat_buttons(kw["reply_markup"])))

        # добавляем подписки на 4 площадках
        store.watch_add(U, 734458915, 100000)
        store.ozon_watch_add(U, 12345, 200000)
        store.avito_watch_add(U, 555, "https://avito.ru/x_555", 300000)
        store.yandex_watch_add(U, "777", "https://market.yandex.ru/card/777",
                               400000)
        check("store.watch_get: находит подписку и None для чужой",
              store.watch_get(U, 734458915) is not None
              and store.watch_get(U, 999) is None
              and store.watch_get(U + 1, 734458915) is None)
        check("store.ozon_watch_get: находит подписку и None для чужой",
              store.ozon_watch_get(U, 12345) is not None
              and store.ozon_watch_get(U, 999) is None
              and store.ozon_watch_get(U + 1, 12345) is None)
        wb_btns = flat_buttons(bot.buy_watch_kb(734458915, True))
        wb_btns0 = flat_buttons(bot.buy_watch_kb(734458915))
        check("buy_watch_kb: subscribed=True → «✅ В подписке» (s:unsub)",
              any(b.text == "✅ В подписке"
                  and b.callback_data == "s:unsub:wb:734458915"
                  for b in wb_btns)
              and any(b.text == "🔔 Следить за ценой"
                      and b.callback_data == "w:734458915"
                      for b in wb_btns0))
        oz_btns = flat_buttons(bot.ozon_kb(12345, True))
        oz_btns0 = flat_buttons(bot.ozon_kb(12345))
        check("ozon_kb: subscribed=True → «✅ В подписке» (s:unsub)",
              any(b.text == "✅ В подписке"
                  and b.callback_data == "s:unsub:oz:12345"
                  for b in oz_btns)
              and any(b.text == "🔔 Следить за ценой"
                      and b.callback_data == "oz:12345"
                      for b in oz_btns0))
        q = cb("s:pct")  # устаревший callback старого меню
        txt, kw = q.message.edited[-1]
        btns = flat_buttons(kw["reply_markup"])
        cbs = [b.callback_data for b in btns]
        check("s:pct (старая кнопка): открывает «Подписки и пороги»",
              "Подписки и пороги" in txt)
        check("s:subs: кнопка общего порога + 4 подписки + отписка",
              "s:pctg" in cbs
              and all(c in cbs for c in (
                  "s:sub:wb:734458915", "s:sub:oz:12345",
                  "s:sub:av:555", "s:sub:ym:777", "s:unsuball")), cbs)
        check("s:subs: подписи с действующим порогом",
              any("WB 734458915 · 10%" in b.text for b in btns))
        kb_ok("s:subs", kw["reply_markup"], "s:home")
        check("s:subs: без команд", no_commands(txt))

        # общий порог: пресеты, своё значение, сброс
        q = cb("s:pctg")
        txt, kw = q.message.edited[-1]
        cbs = [b.callback_data for b in flat_buttons(kw["reply_markup"])]
        check("s:pctg: пресеты + своё значение",
              all(f"s:pctset:g:{p}" in cbs
                  for p in config.WATCH_DROP_PCT_PRESETS)
              and "s:pctown:g" in cbs)
        check("s:pctg: нет кнопки сброса при стандарте",
              "s:pctrst:g" not in cbs)
        kb_ok("s:pctg", kw["reply_markup"], "s:subs")
        check("s:pctg: без команд", no_commands(txt))
        q = cb("s:pctset:g:15")
        txt, kw = q.message.edited[-1]
        cbs = [b.callback_data for b in flat_buttons(kw["reply_markup"])]
        check("s:pctset:g:15: общий порог 15 и показан ✓",
              store.user_drop_pct_get(U) == 15.0
              and "15%" in txt and "✓ 15%" in [b.text for b in
                                               flat_buttons(kw["reply_markup"])])
        check("s:pctg: появилась кнопка сброса к стандарту",
              "s:pctrst:g" in cbs)
        q = cb("s:pctset:g:0")
        check("s:pctset:g:0: отказ, порог не изменён",
              store.user_drop_pct_get(U) == 15.0 and q.answers)
        q = cb("s:pctset:g:91")
        check("s:pctset:g:91: отказ", store.user_drop_pct_get(U) == 15.0)
        q = cb("s:pctset:g:abc")
        check("s:pctset:g:abc: отказ", store.user_drop_pct_get(U) == 15.0)
        q = cb("s:pctrst:g")
        check("s:pctrst:g: сброс к стандарту 10",
              store.user_drop_pct_get(U) == 10.0)

        # экран подписки WB
        q = cb("s:sub:wb:734458915")
        txt, kw = q.message.edited[-1]
        cbs = [b.callback_data for b in flat_buttons(kw["reply_markup"])]
        check("s:sub:wb: карточка подписки (база, порог, кнопки)",
              "734458915" in txt and "База:" in txt and "10%" in txt
              and all(c in cbs for c in (
                  "s:pctset:wb:734458915:5", "s:pctown:wb:734458915",
                  "s:unsub:wb:734458915")))
        check("s:sub:wb: нет кнопки снятия своего порога, пока порог общий",
              "s:pctrst:wb:734458915" not in cbs)
        kb_ok("s:sub:wb", kw["reply_markup"], "s:subs")
        check("s:sub:wb: без команд", no_commands(txt))
        q = cb("s:pctset:wb:734458915:5")
        txt, kw = q.message.edited[-1]
        cbs = [b.callback_data for b in flat_buttons(kw["reply_markup"])]
        rows = [w for w in store.watch_list() if w["nm"] == 734458915]
        check("s:pctset:wb:5: свой порог 5 у подписки, общий не тронут",
              rows and rows[0]["drop_pct"] == 5.0
              and store.user_drop_pct_get(U) == 10.0)
        check("s:sub:wb: показан свой порог и кнопка снятия",
              "5%" in txt and "(свой)" in txt
              and "s:pctrst:wb:734458915" in cbs)
        q = cb("s:subs")
        txt, kw = q.message.edited[-1]
        check("s:subs: подпись WB показывает 5% (свой)",
              any("WB 734458915 · 5% (свой)" in b.text
                  for b in flat_buttons(kw["reply_markup"])))
        q = cb("s:pctrst:wb:734458915")
        rows = [w for w in store.watch_list() if w["nm"] == 734458915]
        check("s:pctrst:wb: снят свой порог → снова общий 10",
              rows[0]["drop_pct"] is None
              and "10%" in q.message.edited[-1][0])

        # своё значение числом: общий и подписка
        q = cb("s:pctown:g")
        txt, kw = q.message.edited[-1]
        check("s:pctown:g: запрос числа с навигацией",
              "Пришли число от" in txt and "Например: 12" in txt
              and "5,5" in txt and "дробное" in txt)
        kb_ok("s:pctown:g", kw["reply_markup"], "s:pctg")
        m = _Msg(U)
        m.text = "12"
        run(bot.on_text(m))
        check("своё значение общего порога текстом: 12%",
              store.user_drop_pct_get(U) == 12.0
              and len(m.sent) == 1 and "12%" in m.sent[0][0]
              and m.sent[0][1].get("reply_markup") is not None)
        q = cb("s:pctown:wb:734458915")
        txt, kw = q.message.edited[-1]
        kb_ok("s:pctown:wb", kw["reply_markup"], "s:sub:wb:734458915")
        m = _Msg(U)
        m.text = "7"
        run(bot.on_text(m))
        rows = [w for w in store.watch_list() if w["nm"] == 734458915]
        check("своё значение подписки текстом: 7%",
              rows[0]["drop_pct"] == 7.0 and "7%" in m.sent[0][0])
        q = cb("s:pctown:g")
        m = _Msg(U)
        m.text = "abc"
        run(bot.on_text(m))
        check("нечисловое своё значение: отказ, порог не изменён",
              store.user_drop_pct_get(U) == 12.0
              and "Нужно число от" in m.sent[0][0]
              and "5,5" in m.sent[0][0]
              and m.sent[0][1].get("reply_markup") is not None)
        check("после отказа ожидание числа сохранено (можно повторить)",
              store.pending_input_get(U, "pct") is not None)
        m = _Msg(U)
        m.text = "5,5"
        run(bot.on_text(m))
        check("повтор без кнопки: «5,5» → общий порог 5.5%",
              store.user_drop_pct_get(U) == 5.5
              and "5.5%" in m.sent[0][0] and "Готово" in m.sent[0][0]
              and store.pending_input_get(U, "pct") is None, m.sent)
        q = cb("s:pctown:wb:734458915")
        m = _Msg(U)
        m.text = "7.5"
        run(bot.on_text(m))
        rows = [w for w in store.watch_list() if w["nm"] == 734458915]
        check("подписка: дробное «7.5» (точка) → свой порог 7.5%",
              rows[0]["drop_pct"] == 7.5 and "7.5%" in m.sent[0][0]
              and "свой" in m.sent[0][0], m.sent)
        check("_parse_pct_arg: дроби с точкой и запятой",
              bot._parse_pct_arg("5.5") == 5.5
              and bot._parse_pct_arg("5,5") == 5.5
              and bot._parse_pct_arg("12") == 12.0
              and bot._parse_pct_arg("1") == 1.0
              and bot._parse_pct_arg("0.5") is None
              and bot._parse_pct_arg("90.5") is None
              and bot._parse_pct_arg("5.555") is None
              and bot._parse_pct_arg("5.") is None
              and bot._parse_pct_arg("abc") is None)
        check("_looks_like_product_input: ссылка/артикул vs число",
              bot._looks_like_product_input(
                  "https://www.wildberries.ru/catalog/734458915/detail.aspx")
              and bot._looks_like_product_input("734458915")
              and not bot._looks_like_product_input("5.5")
              and not bot._looks_like_product_input("abc"))

        # отписка одной подписки (Авито)
        q = cb("s:unsub:av:555")
        txt, kw = q.message.edited[-1]
        check("s:unsub:av:555: убрана только подписка Авито",
              not store.avito_watch_get(U, 555)
              and [w["nm"] for w in store.watch_list()] == [734458915]
              and "Подписка убрана" in txt)
        kb_ok("s:unsub:av", kw["reply_markup"], "s:home")
        # отписка от всех: подтверждение → да
        q = cb("s:unsuball")
        txt, kw = q.message.edited[-1]
        cbs = [b.callback_data for b in flat_buttons(kw["reply_markup"])]
        check("s:unsuball: подтверждение с кнопкой «Да»",
              "3" in txt and "s:unsuball_yes" in cbs)
        kb_ok("s:unsuball", kw["reply_markup"], "s:subs")
        q = cb("s:unsuball_yes")
        txt, kw = q.message.edited[-1]
        check("s:unsuball_yes: все подписки убраны",
              not store.watch_list() and not store.ozon_watch_list()
              and not store.avito_watch_list()
              and not store.yandex_watch_list()
              and "Убрал подписок: 3" in txt)
        kb_ok("s:unsuball_yes", kw["reply_markup"], "s:home")

        # город
        q = cb("s:city")
        txt, kw = q.message.edited[-1]
        cbs = [b.callback_data for b in flat_buttons(kw["reply_markup"])]
        check("s:city: текущий город и кнопка изменения",
              "Казань" in txt and "s:cityedit" in cbs and no_commands(txt))
        kb_ok("s:city", kw["reply_markup"], "s:home")
        q = cb("s:cityedit")
        txt, kw = q.message.edited[-1]
        check("s:cityedit: запрос города",
              "название города" in txt)
        kb_ok("s:cityedit", kw["reply_markup"], "s:city")
        check("s:cityedit: включено ожидание города",
              store.pending_input_get(U, "city") is not None)
        # смена города текстом (даже когда город уже был задан)
        m = _Msg(U)
        m.text = "Москва"
        run(bot.on_text(m))
        check("on_text после кнопки «Изменить город»: город обновлён",
              store.user_city_get(U) == "Москва"
              and "Москва" in m.sent[0][0]
              and m.sent[0][1].get("reply_markup") is not None)
        q = cb("s:cityedit")
        m = _Msg(U)
        m.text = "12345"
        run(bot.on_text(m))
        check("on_text: не город — отказ с кнопками",
              store.user_city_get(U) == "Москва"
              and "не название города" in m.sent[0][0]
              and [b.callback_data for b in
                   m.sent[0][1]["reply_markup"].inline_keyboard[-1]]
              == ["s:city", "s:home"])

        # тариф
        q = cb("s:tariff")
        txt, kw = q.message.edited[-1]
        btns = flat_buttons(kw["reply_markup"])
        check("s:tariff: экран тарифа с кнопками оплаты и навигацией в меню",
              "Тарифы" in txt and any(b.url for b in btns)
              and [b.callback_data for b in
                   kw["reply_markup"].inline_keyboard[-1]] == ["s:home"])
        check("s:tariff: без команд", no_commands(txt))

        # SBP-оплата: QR + кнопка-ссылка «Оплатить через СБП» (17.12.2026)
        class _PayBot:
            def __init__(self):
                self.photos = []
                self.msgs = []

            async def send_photo(self, chat_id, photo, caption=None,
                                 reply_markup=None, **kw):
                self.photos.append((chat_id, caption, reply_markup))

            async def send_message(self, chat_id, text, reply_markup=None,
                                   **kw):
                self.msgs.append((chat_id, text, reply_markup))

        async def fake_init(order_id, amount, desc="", email=""):
            return {"PaymentId": 777001,
                    "PaymentURL": "https://pay.tbank.ru/777001"}

        async def fake_qr(pid, data_type="PAYLOAD"):
            return "https://qr.nspk.ru/AS123TEST"

        async def fake_poll(*a, **k):
            return None

        orig_tb = (bot.tbank_api.init, bot.tbank_api.get_qr, bot._poll_tbank,
                   bot._qr_png)
        bot.tbank_api.init = fake_init
        bot.tbank_api.get_qr = fake_qr
        bot._poll_tbank = fake_poll
        bot._qr_png = lambda data: io.BytesIO(b"PNG")  # qrcode в тест-venv нет
        try:
            pb = _PayBot()
            run(bot._start_sbp_payment(pb, U, U, "pro5", "buyer@example.com"))
            btns_p = ([b for row in pb.photos[-1][2].inline_keyboard
                       for b in row] if pb.photos else [])
            urls_p = {b.text: b.url for b in btns_p if b.url}
            cbs_p = [b.callback_data for b in btns_p if b.callback_data]
            cap = pb.photos[-1][1] if pb.photos else ""
            check("SBP QR: кнопка «Оплатить через СБП» с NSPK-ссылкой",
                  urls_p.get("📲 Оплатить через СБП")
                  == "https://qr.nspk.ru/AS123TEST", urls_p)
            check("SBP QR: «Оплатить картой», «Я оплатил», навигация",
                  urls_p.get("💳 Оплатить картой")
                  == "https://pay.tbank.ru/777001"
                  and "tariff:sbpcheck:777001" in cbs_p
                  and [b.callback_data for b in pb.photos[-1][2]
                       .inline_keyboard[-1]] == ["s:tariff", "s:home"],
                  urls_p)
            check("SBP QR: подпись зовёт кнопку, без 54-ФЗ",
                  "Оплатить через СБП" in cap and "54-ФЗ" not in cap, cap)

            async def fake_qr_plain(pid, data_type="PAYLOAD"):
                return "PAYLOAD-NOT-URL"
            bot.tbank_api.get_qr = fake_qr_plain
            pb2 = _PayBot()
            run(bot._start_sbp_payment(pb2, U, U, "unlim", "buyer@example.com"))
            btns_p2 = ([b for row in pb2.photos[-1][2].inline_keyboard
                        for b in row] if pb2.photos else [])
            check("SBP QR без URL в payload: кнопки СБП нет",
                  len(pb2.photos) == 1
                  and not any(b.text == "📲 Оплатить через СБП"
                              for b in btns_p2)
                  and "Оплатить через СБП»" not in pb2.photos[-1][1])

            async def fake_qr_err(pid, data_type="PAYLOAD"):
                raise bot.tbank_api.TbankError("СБП не включён")
            bot.tbank_api.get_qr = fake_qr_err
            pb3 = _PayBot()
            run(bot._start_sbp_payment(pb3, U, U, "pro5", "buyer@example.com"))
            btns_p3 = ([b for row in pb3.msgs[-1][2].inline_keyboard
                        for b in row] if pb3.msgs else [])
            check("SBP GetQr упал: сообщение с «Перейти к оплате» и «Я оплатил»",
                  any(b.url == "https://pay.tbank.ru/777001" for b in btns_p3)
                  and any(b.callback_data == "tariff:sbpcheck:777001"
                          for b in btns_p3), pb3.msgs)
        finally:
            (bot.tbank_api.init, bot.tbank_api.get_qr,
             bot._poll_tbank, bot._qr_png) = orig_tb

        # устаревшие команды открывают кнопочные экраны
        m = _Msg(U)
        run(bot.cmd_threshold(m, SimpleNamespace(args=None)))
        check("cmd_threshold (устар.): кнопочный экран подписок",
              len(m.sent) == 1 and "Подписки и пороги" in m.sent[0][0]
              and m.sent[0][1].get("reply_markup") is not None)
        m = _Msg(U)
        run(bot.cmd_mysubs(m))
        check("cmd_mysubs (устар.): кнопочный экран подписок",
              len(m.sent) == 1 and "Подписки и пороги" in m.sent[0][0])
        m = _Msg(U)
        run(bot.cmd_help(m))
        check("cmd_help: START_TEXT + меню",
              len(m.sent) == 1 and m.sent[0][0] == bot.START_TEXT
              and m.sent[0][1].get("reply_markup") == bot.start_kb())

        # старые кнопки из ранее отправленных сообщений
        q = cb("s:cmd")
        check("s:cmd (старая кнопка «Команды»): открывает главное меню",
              q.message.edited and q.message.edited[-1][0] == bot.START_TEXT)

        # неизвестный callback
        q = cb("s:unknown")
        check("s:unknown: без правок и с ответом",
              q.answers and not q.message.edited)

        # --- профиль бота: имя и описания с эмодзи (17.12.2026) ---
        def has_emoji(s):
            return any(ord(ch) >= 0x1F000 for ch in s)

        check("профиль: имя/краткое описание/описание в лимитах Telegram",
              len(config.BOT_PROFILE_NAME) <= 64
              and len(config.BOT_PROFILE_SHORT_DESCRIPTION) <= 120
              and len(config.BOT_PROFILE_DESCRIPTION) <= 512)
        check("профиль: эмодзи в имени и обоих описаниях",
              has_emoji(config.BOT_PROFILE_NAME)
              and has_emoji(config.BOT_PROFILE_SHORT_DESCRIPTION)
              and has_emoji(config.BOT_PROFILE_DESCRIPTION))
        check("профиль: код верификации сохранён, 54-ФЗ нет",
              "8fa4088b-4443-4d06-99dd-99b34b51f0d9"
              in config.BOT_PROFILE_DESCRIPTION
              and "54-ФЗ" not in config.BOT_PROFILE_DESCRIPTION
              and "54-фз" not in config.BOT_PROFILE_DESCRIPTION)
        check("профиль: Яндекс Маркет указан в имени и обоих описаниях",
              "Яндекс Маркет" in config.BOT_PROFILE_NAME
              and "Яндекс Маркет" in config.BOT_PROFILE_SHORT_DESCRIPTION
              and "Яндекс Маркет" in config.BOT_PROFILE_DESCRIPTION)

        class _ProfileBot:
            def __init__(self, fail=None):
                self.calls = []
                self.fail = fail

            async def set_my_name(self, **kw):
                self.calls.append(("name", kw.get("name")))
                if self.fail == "name":
                    raise RuntimeError("boom")

            async def set_my_short_description(self, **kw):
                self.calls.append(("short_description",
                                   kw.get("short_description")))

            async def set_my_description(self, **kw):
                self.calls.append(("description", kw.get("description")))

        pb = _ProfileBot()
        run(bot.apply_bot_profile(pb))
        check("apply_bot_profile: ставит имя и оба описания",
              pb.calls == [("name", config.BOT_PROFILE_NAME),
                           ("short_description",
                            config.BOT_PROFILE_SHORT_DESCRIPTION),
                           ("description", config.BOT_PROFILE_DESCRIPTION)])
        pb2 = _ProfileBot(fail="name")
        run(bot.apply_bot_profile(pb2))
        check("apply_bot_profile: сбой имени не мешает описаниям",
              [c[0] for c in pb2.calls]
              == ["name", "short_description", "description"])

        # --- ожидания ввода порога/города в БД (переживают рестарт) ---
        check("ожидания ввода: in-memory словарей больше нет",
              not hasattr(bot, "_PCT_INPUT")
              and not hasattr(bot, "_CITY_INPUT"))
        U9 = 9009
        q = _Query(U9, "s:pctown:g")
        run(bot.on_start_cb(q))
        row = store.pending_input_get(U9, "pct")
        check("s:pctown:g: ожидание порога записано в БД",
              row is not None and row["platform"] is None, row)
        m = _Msg(U9)
        m.text = "8,5"
        run(bot.on_text(m))
        check("ожидание порога из БД: «8,5» → 8.5% и запись удалена",
              store.user_drop_pct_get(U9) == 8.5
              and store.pending_input_get(U9, "pct") is None, m.sent)
        U11 = 9011
        q = _Query(U11, "s:cityedit")
        run(bot.on_start_cb(q))
        check("s:cityedit: ожидание города записано в БД",
              store.pending_input_get(U11, "city") is not None)
        m = _Msg(U11)
        m.text = "Тверь"
        run(bot.on_text(m))
        check("ожидание города из БД: «Тверь» принят и запись удалена",
              store.user_city_get(U11) == "Тверь"
              and store.pending_input_get(U11, "city") is None)
        U10 = 9010
        store.pending_input_set(U10, "city")
        con = store.db()
        con.execute("UPDATE pending_inputs SET ts=? WHERE user_id=?",
                    (time.time() - 10000, U10))
        con.commit()
        con.close()
        m = _Msg(U10)
        m.text = "Казань"
        run(bot.on_text(m))
        check("просроченное ожидание города (TTL) снято без смены города",
              store.user_city_get(U10) is None
              and store.pending_input_get(U10, "city") is None
              and not any("Принял, город" in t for t, _ in m.sent),
              m.sent)
    finally:
        bot._tariff_invoice_links = orig_invoice
        config.DB_FILE = orig_db
        shutil.rmtree(tmpdir, ignore_errors=True)

    # --- регистрация и список команд ---
    src = open(os.path.join(REPO, "bot.py"), encoding="utf-8").read()
    check("main: on_start_cb зарегистрирован",
          'dp.callback_query.register(on_start_cb, F.data.startswith("s:"))'
          in src)
    check("main: в меню команд Telegram только /start",
          'BotCommand(command="start"' in src
          and 'BotCommand(command="threshold"' not in src
          and 'BotCommand(command="price"' not in src)
    check("main: старый длинный START_TEXT удалён",
          "твой помощник, который не даёт переплачивать" not in src)
    check("main: профиль бота (имя/описания) применяется при старте",
          "await apply_bot_profile(bot)" in src)
    check("в bot.py нет in-memory словарей ожидания ввода",
          "_PCT_INPUT:" not in src and "_CITY_INPUT:" not in src)
    check("в bot.py нет упоминаний 54-ФЗ (пользователю не показываем)",
          "54-ФЗ" not in src and "54-фз" not in src)

    print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
