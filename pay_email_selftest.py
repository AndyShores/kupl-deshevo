# -*- coding: utf-8 -*-
"""Самотест: e-mail для чека 54-ФЗ не уходит в «город» (17.12.2026).

Баг из боя (скриншот владельца): после вопроса о городе при первом /start
пользователь нажал оплату тарифа, бот попросил e-mail для чека 54-ФЗ, а
ответ «Shoreslvr@gmail.com» был съеден вопросом о городе:
«📍 Принял, город — Shoreslvr@gmail.com».

Проверяет:
  1) _looks_like_city отклоняет e-mail;
  2) e-mail в ответ на просьбу чека обрабатывается как платёж (СБП и карта),
     даже когда ждёт ответа вопрос о городе (флаг user_city_asked);
  3) город не затирается адресом; вопрос о городе остаётся ждать ответа;
  4) без pending-оплаты e-mail не сохраняется городом.
"""
import asyncio
import io
import os
import shutil
import sys
import tempfile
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
    def __init__(self, uid):
        self.from_user = _User(uid)
        self.chat = SimpleNamespace(id=uid)
        self.bot = SimpleNamespace()
        self.sent = []

    async def answer(self, text, **kw):
        self.sent.append((text, kw))


class _Query:
    def __init__(self, uid, data):
        self.from_user = _User(uid)
        self.data = data
        self.message = _Msg(uid)
        self.bot = self.message.bot
        self.answers = []

    async def answer(self, *a, **k):
        self.answers.append((a, k))


def run(coro):
    return asyncio.run(coro)


def main():
    orig_db = config.DB_FILE
    tmpdir = tempfile.mkdtemp(prefix="pay_email_selftest_")
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()
    calls = []
    orig_sbp = bot._start_sbp_payment
    orig_card = bot._start_card_payment

    async def fake_sbp(b, chat_id, uid, plan, email):
        calls.append(("sbp", uid, plan, email))

    async def fake_card(b, chat_id, uid, plan, email):
        calls.append(("card", uid, plan, email))

    bot._start_sbp_payment = fake_sbp
    bot._start_card_payment = fake_card
    searches = []
    orig_search = bot.scenario_search

    async def fake_search(message, q):
        searches.append((message.from_user.id, q))

    bot.scenario_search = fake_search
    try:
        # 1. Валидатор города
        check("_looks_like_city: город — да", bot._looks_like_city("Казань"))
        check("_looks_like_city: e-mail — нет",
              not bot._looks_like_city("Shoreslvr@gmail.com"))
        check("_looks_like_city: e-mail с подчёркиванием — нет",
              not bot._looks_like_city("a_b@mail.ru"))
        check("_looks_like_email: адрес распознан",
              bot._looks_like_email("Shoreslvr@gmail.com"))

        # 2. СБП: /start → вопрос о городе ждёт ответа → кнопка тарифа →
        #    бот просит e-mail → e-mail обрабатывается как платёж
        U = 2001
        m = _Msg(U)
        run(bot.cmd_start(m))
        check("после /start: вопрос о городе ждёт ответа",
              store.user_city_asked(U))
        q = _Query(U, "tariff:sbp:unlim")
        run(bot.on_tariff_sbp_cb(q))
        check("СБП без e-mail: pending_plan=unlim, просьба e-mail показана",
              store.pay_prefs_get(U)["pending_plan"] == "unlim"
              and q.message.sent
              and "e-mail" in q.message.sent[0][0])

        m = _Msg(U)
        m.text = "Shoreslvr@gmail.com"
        run(bot.on_text(m))
        check("e-mail не стал городом", store.user_city_get(U) is None)
        check("e-mail сохранён для чека",
              store.pay_prefs_get(U)["email"] == "Shoreslvr@gmail.com")
        check("pending-оплата снята",
              not store.pay_prefs_get(U)["pending_plan"])
        check("запущен старт оплаты СБП, а не «Принял, город»",
              calls == [("sbp", U, "unlim", "Shoreslvr@gmail.com")]
              and m.sent and "QR" in m.sent[0][0]
              and "город" not in m.sent[0][0].lower(), m.sent)
        check("вопрос о городе остался ждать ответа",
              store.user_city_asked(U))

        # 3. Вопрос о городе после оплаты работает как раньше
        m = _Msg(U)
        m.text = "Казань"
        run(bot.on_text(m))
        check("следующий текст — город принимается",
              store.user_city_get(U) == "Казань"
              and m.sent and "Казань" in m.sent[0][0])

        # 4. Карта + ожидание города через кнопку «✏️ Изменить город»
        U2 = 2002
        store.pay_pending_set(U2, "pro5", "card")
        store.pending_input_set(U2, "city")
        m = _Msg(U2)
        m.text = "buyer@example.com"
        run(bot.on_text(m))
        check("карта: e-mail при ожидании города → оплата картой",
              store.pay_prefs_get(U2)["email"] == "buyer@example.com"
              and calls[-1] == ("card", U2, "pro5", "buyer@example.com")
              and store.user_city_get(U2) is None
              and store.pending_input_get(U2, "city") is None, m.sent)
        check("карта: в ответе нет «Принял, город»",
              m.sent and "картой" in m.sent[0][0]
              and "город" not in m.sent[0][0].lower(), m.sent)

        # 5. Без pending-оплаты e-mail не сохраняется городом (ожидание города)
        store.pending_input_set(U2, "city")
        m = _Msg(U2)
        m.text = "other@example.com"
        run(bot.on_text(m))
        check("без pending-оплаты e-mail не город — отказ",
              store.user_city_get(U2) is None
              and m.sent and "не название города" in m.sent[0][0], m.sent)

        # 6. Вопрос о городе при /start без оплаты: e-mail не город, вопрос
        #    снимается, дальше сообщение идёт обычным путём (не «Принял, город»)
        U3 = 2003
        store.user_city_ask_set(U3)
        m = _Msg(U3)
        m.text = "someone@example.com"
        run(bot.on_text(m))
        check("user_city_asked + e-mail без оплаты: город не сохранён",
              store.user_city_get(U3) is None
              and all("Принял, город" not in t for t, _ in m.sent)
              and searches and searches[-1] == (U3, "someone@example.com"),
              m.sent)
    finally:
        bot._start_sbp_payment = orig_sbp
        bot._start_card_payment = orig_card
        bot.scenario_search = orig_search
        config.DB_FILE = orig_db
        shutil.rmtree(tmpdir, ignore_errors=True)

    print("ИТОГО: %d проверок, провалов: %d" % (CHECKS, len(FAILS)))
    if FAILS:
        print("ПРОВАЛЫ:", ", ".join(FAILS))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
