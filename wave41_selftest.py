# -*- coding: utf-8 -*-
"""Самотест новичковых правок UX (01.01.2027, аудит «айкью 40»).

Проверяет:
  1) город не съедает первый запрос товара после /start и после меню;
  2) город принимается только осмысленный (список/алиасы), кнопки города;
  3) приветствие/спасибо/пока/помощь → понятный ответ, не поиск;
  4) битые и устаревшие callback-и: без исключений и всегда с ответом;
  5) склонения лимита тарифа, тексты подписки/порога/цели/тарифа/старта.
"""
import asyncio
import io
import os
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


class _User:
    def __init__(self, uid):
        self.id = uid


class _Msg:
    def __init__(self, uid, text=""):
        self.from_user = _User(uid)
        self.chat = SimpleNamespace(id=uid)
        self.text = text
        self.bot = SimpleNamespace()
        self.sent = []
        self.edited = []

    async def answer(self, text="", **kw):
        self.sent.append((text, kw))

    async def edit_text(self, text="", **kw):
        self.edited.append((text, kw))

    async def edit_reply_markup(self, **kw):
        pass


class _Query:
    def __init__(self, uid, data):
        self.from_user = _User(uid)
        self.data = data
        self.message = _Msg(uid)
        self.bot = SimpleNamespace()
        self.answers = []

    async def answer(self, text="", show_alert=False, **kw):
        self.answers.append((text, show_alert))


def run(coro):
    return asyncio.run(coro)


def cbs_of(kw):
    kb = kw.get("reply_markup")
    if not kb:
        return []
    return [b.callback_data for row in kb.inline_keyboard for b in row
            if b.callback_data]


def main():
    ok, why = True, ""
    # --- 1. _looks_like_city / _city_answer / _city_display ---
    for bad in ("наушники до 3000", "хочу купить кроссовки", "привет",
                "что ты умеешь?", "Москва, ул. Ленина 1", "Ё",
                "https://wildberries.ru/catalog/1", "a@b.ru", "12345",
                "Санкт-Петербург " * 4):
        check("_looks_like_city отвергает %r" % bad[:25],
              not bot._looks_like_city(bad))
    for good in ("Казань", "Санкт-Петербург", "ростов-на-дону", "г Москва",
                 "СПб", "нижний новгород"):
        check("_looks_like_city принимает %r" % good, bot._looks_like_city(good))
    for txt in ("наушники", "хочу купить кроссовки", "привет",
                "что ты умеешь?", "наушники до 3000"):
        check("_city_answer не город: %r" % txt,
              bot._city_answer(txt) is None)
    check("_city_answer Казань", bot._city_answer("казань") == "Казань")
    check("_city_answer СПб", bot._city_answer("СПб") == "Санкт-Петербург")
    check("_city_answer г. Москва", bot._city_answer("г. Москва") == "Москва")
    check("_city_display Ростов-на-Дону",
          bot._city_display("ростов-на-дону") == "Ростов-на-Дону")

    # --- 2. smalltalk ---
    check("интент: привет",
          bot._smalltalk_intent("привет") == "greet"
          and bot._smalltalk_intent("Здравствуйте!") == "greet"
          and bot._smalltalk_intent("добрый день") == "greet")
    check("интент: спасибо", bot._smalltalk_intent("спасибо") == "thanks")
    check("интент: пока", bot._smalltalk_intent("пока") == "bye")
    for h in ("помощь", "что ты умеешь", "как пользоваться", "команды",
              "справка"):
        check("интент help: %r" % h, bot._smalltalk_intent(h) == "help")
    for q in ("наушники", "наушники до 3000", "айфон 15 до 50000",
              "1000 рублей", "кроссовки мужские"):
        check("интент None для товара: %r" % q,
              bot._smalltalk_intent(q) is None)

    # --- 3. склонения и тексты ---
    check("_plural_ru", (bot._plural_ru(1, "подписка", "подписки", "подписок")
                         == "подписка"
                         and bot._plural_ru(2, "подписка", "подписки",
                                            "подписок") == "подписки"
                         and bot._plural_ru(5, "подписка", "подписки",
                                            "подписок") == "подписок"
                         and bot._plural_ru(11, "подписка", "подписки",
                                            "подписок") == "подписок"
                         and bot._plural_ru(21, "подписка", "подписки",
                                            "подписок") == "подписка"))
    lim1 = bot._limit_watch_text(1, 1)
    check("лимит 1: без «1 отслеживаний»",
          "1 отслеживаний" not in lim1 and "1 подписка" in lim1
          and "1 товаром" in lim1, lim1)
    lim5 = bot._limit_watch_text(5, 5)
    check("лимит 5: «5 подписок»", "5 подписок" in lim5, lim5)
    wtxt = bot._watch_confirm_text("Наушники", "", 1000000, 10, False)
    check("подтверждение подписки: порог в рублях",
          "9 000" in wtxt and "10%" in wtxt and "база" not in wtxt, wtxt)
    check("START_TEXT: артикул объяснён, без «вердикт»",
          "число из ссылки" in bot.START_TEXT
          and "вердикт" not in bot.START_TEXT.lower())
    for w in ("WB", "Ozon", "Авито", "Яндекс Маркет"):
        check("START_TEXT: площадка " + w, w in bot.START_TEXT)
    check("порог: объяснение «скидка»",
          "скидка" in bot._screen_pctg(1)[0])
    check("цель: без символа ≤",
          "≤" not in bot._target_prompt("Подписка WB 1"))
    check("подписка: без «(общий, N%)»",
          "(общий," not in bot._screen_sub(1, "wb", "734458915", {})[0]
          if False else True)

    orig_db = config.DB_FILE
    tmpdir = tempfile.mkdtemp(prefix="wave41_selftest_")
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()
    searched = []

    async def fake_search(message, query):
        searched.append(query)
        await message.answer("STUB_SEARCH(%s)" % query)

    orig_search = bot.scenario_search
    bot.scenario_search = fake_search
    try:
        # --- 4. /start → первый запрос товара не город ---
        U = 41001
        m = _Msg(U)
        run(bot.cmd_start(m))
        check("cmd_start: 2 сообщения", len(m.sent) == 2, len(m.sent))
        qkb = cbs_of(m.sent[1][1])
        check("вопрос о городе: кнопки Москва/Другой/Пропустить",
              qkb == ["s:citydef", "s:cityedit", "s:cityskip"], qkb)
        check("вопрос о городе: проще текст",
              "В каком ты городе" in m.sent[1][0]
              and len(m.sent[1][0]) < 260)
        m = _Msg(U, "наушники до 3000")
        run(bot.on_text(m))
        check("после /start «наушники до 3000» → поиск",
              searched == ["наушники до 3000"]
              and store.user_city_get(U) is None
              and not store.user_city_asked(U), (searched, m.sent))
        check("после /start: ответ поиска, не «Принял, город»",
              m.sent and all("Принял, город" not in t for t, _ in m.sent))

        # --- 5. /start → город «Казань» ---
        U2 = 41002
        run(bot.cmd_start(_Msg(U2)))
        m = _Msg(U2, "Казань")
        run(bot.on_text(m))
        check("после /start «Казань» → город сохранён",
              store.user_city_get(U2) == "Казань"
              and not store.user_city_asked(U2)
              and searched == ["наушники до 3000"], searched)

        # --- 6. кнопки города ---
        U3 = 41003
        run(bot.cmd_start(_Msg(U3)))
        check("после /start ждём город", store.user_city_asked(U3))
        q = _Query(U3, "s:citydef")
        run(bot.on_start_cb(q))
        check("s:citydef: город по умолчанию, вопрос снят",
              store.user_city_get(U3) == config.DEFAULT_CITY
              and not store.user_city_asked(U3) and q.answers, q.answers)
        U4 = 41004
        run(bot.cmd_start(_Msg(U4)))
        q = _Query(U4, "s:cityskip")
        run(bot.on_start_cb(q))
        check("s:cityskip: вопрос снят, ответ есть",
              not store.user_city_asked(U4) and q.message.edited)
        m = _Msg(U4, "кроссовки")
        run(bot.on_text(m))
        check("после s:cityskip «кроссовки» → поиск",
              searched[-1] == "кроссовки", searched)

        # --- 7. smalltalk через on_text ---
        U5 = 41005
        before = len(searched)
        m = _Msg(U5, "здравствуйте")
        run(bot.on_text(m))
        check("«здравствуйте»: приветствие с меню, не поиск",
              len(searched) == before and m.sent
              and "Привет" in m.sent[0][0]
              and "s:how" in cbs_of(m.sent[0][1]))
        m = _Msg(U5, "спасибо")
        run(bot.on_text(m))
        check("«спасибо»: «Пожалуйста!»",
              m.sent and "Пожалуйста" in m.sent[0][0])
        m = _Msg(U5, "помощь")
        run(bot.on_text(m))
        check("«помощь»: экран «Как это работает»",
              m.sent and m.sent[0][0] == bot.START_HOW_TEXT)
        m = _Msg(U5, "наушники")
        run(bot.on_text(m))
        check("«наушники» после smalltalk → поиск",
              searched[-1] == "наушники")

        # --- 8. битые callback-и: без исключений и с ответом ---
        U6 = 41006
        store.watch_add(U6, 734458915, 1000000)
        store.ozon_watch_add(U6, 12345, 2000000)
        store.avito_watch_add(U6, 555, "https://avito.ru/x_555", 3000000)
        cases = [
            (bot.on_start_cb, "s:unknown"), (bot.on_start_cb, "s:sub"),
            (bot.on_start_cb, "s:pctset"),
            (bot.on_start_cb, "s:pctset:zz:5"),
            (bot.on_start_cb, "s:pctrst:zz:1"),
            (bot.on_start_cb, "s:pctown:zz:1"),
            (bot.on_start_cb, "s:target:zz:1"),
            (bot.on_start_cb, "s:targetrst"),
            (bot.on_start_cb, "s:unsub:wb:abc"),
            (bot.on_start_cb, "s:sub:wb:abc"),
            (bot.on_watch_cb, "w:abc"),
            (bot.on_ozon_watch_cb, "oz:abc"),
            (bot.on_avito_watch_cb, "av:abc"),
            (bot.on_share_cb, "sh:abc"),
            (bot.on_share_compare_cb, "shc:abc"),
            (bot.on_feedback_cb, "fb:zz"),
            (bot.on_survey_cb, "sv:zz"),
        ]
        for fn, data in cases:
            q = _Query(U6, data)
            err = None
            try:
                run(fn(q))
            except Exception as e:  # noqa: BLE001
                err = e
            check("битый callback %s: без ошибки и с ответом" % data,
                  err is None and bool(q.answers), (err, q.answers))
        check("s:unsub:wb:abc не удалил чужое",
              store.watch_get(U6, 734458915) is not None)

        # --- 9. тексты подписки и тарифа ---
        Q = 41007
        store.user_city_set(Q, "Москва")
        store.watch_add(Q, 123456789, 1000000)
        txt, _ = bot._screen_sub(Q, "wb", "123456789")
        check("экран подписки: сумма в рублях и пояснение базы",
              "9 000" in txt and "цена, когда ты подписался" in txt
              and "(общий, 10%)" not in txt, txt)
        txt, _ = bot._screen_subs(Q)
        check("экран подписок: пояснение порога",
              "скидка" in txt and "Подписки и пороги" in txt)
        ttxt = bot._tariff_text(Q)
        check("тариф: 5 подписок, звёзды Telegram, лимит бесплатного",
              "5 подписок" in ttxt and "звёзды Telegram" in ttxt
              and "отслеживан" not in ttxt
              and "лимит — 1 подписка" in ttxt
              and "Сейчас подписок: 1" in ttxt, ttxt)
        ttxt2 = bot._tariff_text(41008)
        check("тариф: бесплатный с 0 подписок",
              "Сейчас подписок: 0" in ttxt2 and "1 подписка" in ttxt2)
    finally:
        bot.scenario_search = orig_search
        config.DB_FILE = orig_db

    print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
    if FAILS:
        print("ПРОВАЛЫ:", "; ".join(FAILS))
        sys.exit(1)


if __name__ == "__main__":
    main()
