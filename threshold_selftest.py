# -*- coding: utf-8 -*-
"""Самотест регулируемого порога слежения за ценой (16.12.2026).

Проверяет:
  1) миграцию user_prefs (watch_drop_pct) на старой БД + идемпотентность;
  2) store.user_drop_pct_get/set: стандарт 10%, персональный порог, сброс,
     независимость от города и других пользователей;
  3) команду /порог: показ, установку, границы 1..90, отказ на мусор, сброс;
  4) чистую функцию _watch_should_notify (граница порога, разные пороги);
  5) watch_loop использует персональный порог на всех 4 площадках;
  6) подтверждения /цена и /мои_подписки показывают порог пользователя;
  7) регистрация команды и BotCommand threshold.
"""
import asyncio
import io
import os
import shutil
import sqlite3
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
        self.sent = []

    async def answer(self, text, **kw):
        self.sent.append((text, kw))


def run(coro):
    return asyncio.run(coro)


def main():
    orig_db = config.DB_FILE
    tmpdir = tempfile.mkdtemp(prefix="threshold_selftest_")
    try:
        # --- 1. Миграция старой БД ---
        legacy = Path(tmpdir) / "legacy.db"
        con = sqlite3.connect(str(legacy))
        con.execute(
            "CREATE TABLE user_prefs(user_id INTEGER PRIMARY KEY, city TEXT, "
            "city_asked INTEGER NOT NULL DEFAULT 0)")
        con.execute("INSERT INTO user_prefs(user_id, city, city_asked) "
                    "VALUES(1,'Казань',0)")
        con.commit()
        con.close()
        config.DB_FILE = legacy
        store.init_db()
        con = sqlite3.connect(str(legacy))
        cols = [r[1] for r in con.execute(
            "PRAGMA table_info(user_prefs)").fetchall()]
        con.close()
        check("миграция: добавлена колонка watch_drop_pct",
              "watch_drop_pct" in cols, cols)
        check("миграция: старые данные сохранены (город)",
              store.user_city_get(1) == "Казань")
        check("миграция: старый пользователь получает стандарт 10%",
              store.user_drop_pct_get(1) == float(config.WATCH_DROP_PCT))
        store.init_db()
        check("миграция идемпотентна (повторный init_db без ошибок)", True)
        check("стандарт по умолчанию = 10%",
              float(config.WATCH_DROP_PCT) == 10.0, config.WATCH_DROP_PCT)

        # --- 2. store: персональный порог ---
        config.DB_FILE = Path(tmpdir) / "main.db"
        store.init_db()
        U1, U2, U3 = 424242, 424243, 424244
        check("новый пользователь: порог 10%",
              store.user_drop_pct_get(U1) == 10.0)
        store.user_drop_pct_set(U1, 15)
        check("установка порога 15%",
              store.user_drop_pct_get(U1) == 15.0)
        store.user_city_set(U1, "Москва")
        check("город не сбрасывает порог",
              store.user_drop_pct_get(U1) == 15.0
              and store.user_city_get(U1) == "Москва")
        store.user_drop_pct_set(U1, 7.5)
        check("установка порога не стирает город",
              store.user_city_get(U1) == "Москва"
              and store.user_drop_pct_get(U1) == 7.5)
        check("другой пользователь не затронут",
              store.user_drop_pct_get(U2) == 10.0)
        store.user_drop_pct_set(U3, 20)
        check("пороги пользователей независимы",
              store.user_drop_pct_get(U3) == 20.0
              and store.user_drop_pct_get(U2) == 10.0)
        store.user_drop_pct_set(U1, None)
        check("сброс к стандарту (None)",
              store.user_drop_pct_get(U1) == 10.0)

        # --- 3. Команда /порог ---
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args=None)))
        check("/порог без аргумента: показан текущий 10%",
              len(m.sent) == 1 and "10%" in m.sent[0][0]
              and "сброс" in m.sent[0][0])
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="")))
        check("/порог с пустым args: показывает порог",
              len(m.sent) == 1 and "10%" in m.sent[0][0])
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="15")))
        check("/порог 15: сохранён",
              store.user_drop_pct_get(U1) == 15.0
              and "15%" in m.sent[0][0])
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="0")))
        check("/порог 0: отказ, порог не изменён",
              store.user_drop_pct_get(U1) == 15.0
              and "от 1 до 90" in m.sent[0][0])
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="91")))
        check("/порог 91: отказ",
              store.user_drop_pct_get(U1) == 15.0)
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="abc")))
        check("/порог abc: отказ",
              store.user_drop_pct_get(U1) == 15.0)
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="7.5")))
        check("/порог 7.5: отказ (только целое)",
              store.user_drop_pct_get(U1) == 15.0)
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="-5")))
        check("/порог -5: отказ",
              store.user_drop_pct_get(U1) == 15.0)
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="1")))
        check("/порог 1: нижняя граница принята",
              store.user_drop_pct_get(U1) == 1.0)
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="90")))
        check("/порог 90: верхняя граница принята",
              store.user_drop_pct_get(U1) == 90.0)
        m = _Msg(U1)
        run(bot.cmd_threshold(m, SimpleNamespace(args="сброс")))
        check("/порог сброс: стандарт 10%",
              store.user_drop_pct_get(U1) == 10.0
              and "10%" in m.sent[0][0])

        # --- 4. Чистая функция проверки порога ---
        check("граница 10%: 900 от 1000 → True",
              bot._watch_should_notify(900, 1000, 10) is True)
        check("10%: 901 от 1000 → False",
              bot._watch_should_notify(901, 1000, 10) is False)
        check("10%: 850 от 1000 → True",
              bot._watch_should_notify(850, 1000, 10) is True)
        check("5%: 950 от 1000 → True",
              bot._watch_should_notify(950, 1000, 5) is True)
        check("5%: 951 от 1000 → False",
              bot._watch_should_notify(951, 1000, 5) is False)
        check("15%: 850 от 1000 → True",
              bot._watch_should_notify(850, 1000, 15) is True)
        check("15%: 851 от 1000 → False",
              bot._watch_should_notify(851, 1000, 15) is False)
        check("нулевая база → False",
              bot._watch_should_notify(100, 0, 10) is False)
        check("нулевая цена → False",
              bot._watch_should_notify(0, 1000, 10) is False)
        store.user_drop_pct_set(U2, 8)
        pct_u2 = bot._drop_threshold_pct(U2)
        check("_drop_threshold_pct читает персональный порог",
              pct_u2 == 8.0)
        check("порог 8%: 920 от 1000 срабатывает (при 10% — нет)",
              bot._watch_should_notify(920, 1000, pct_u2) is True
              and bot._watch_should_notify(920, 1000, 10) is False)
        check("порог 8%: 930 от 1000 не срабатывает",
              bot._watch_should_notify(930, 1000, pct_u2) is False)

        def _boom(uid):
            raise RuntimeError("db down")

        orig_get = store.user_drop_pct_get
        store.user_drop_pct_get = _boom
        try:
            check("сбой БД: _drop_threshold_pct отдаёт стандарт 10%",
                  bot._drop_threshold_pct(U2) == 10.0)
        finally:
            store.user_drop_pct_get = orig_get

        # --- 5. Подтверждение /цена показывает порог ---
        orig = {
            "card": bot.wb_api.card, "pick": bot._pick_price,
            "gate": bot._tariff_gate, "wadd": bot.store.watch_add,
            "log": bot.store.event_log, "wkb": bot.buy_watch_kb,
        }

        async def fake_card(nm):
            return {"name": "Тестовый товар"}, None

        bot.wb_api.card = fake_card
        bot._pick_price = lambda nm, cd: 100000
        bot._tariff_gate = lambda uid: (True, 0, 0)
        bot.store.watch_add = lambda uid, nm, price_u: True
        bot.store.event_log = lambda *a, **k: None
        bot.buy_watch_kb = lambda nm, subscribed=False: None
        try:
            store.user_drop_pct_set(U1, 8)
            m = _Msg(U1)
            run(bot.cmd_price(m, SimpleNamespace(args="734458915")))
            check("cmd_price: в подтверждении порог 8%",
                  len(m.sent) == 1 and "8%" in m.sent[0][0]
                  and "/порог" in m.sent[0][0], m.sent)
        finally:
            bot.wb_api.card = orig["card"]
            bot._pick_price = orig["pick"]
            bot._tariff_gate = orig["gate"]
            bot.store.watch_add = orig["wadd"]
            bot.store.event_log = orig["log"]
            bot.buy_watch_kb = orig["wkb"]

        # --- 6. /мои_подписки показывает порог ---
        m = _Msg(U1)
        run(bot.cmd_mysubs(m))
        check("cmd_mysubs: строка порога 8%",
              len(m.sent) == 1
              and "Порог снижения цены: 8%" in m.sent[0][0], m.sent)

        # --- 7. Исходники и регистрация ---
        src = open(os.path.join(REPO, "bot.py"), encoding="utf-8").read()
        n_pct = src.count('pct = _drop_threshold_pct(w["user_id"])')
        n_notify = src.count("if _watch_should_notify(price_u, base, pct):")
        check("watch_loop: порог по пользователю на 4 площадках",
              n_pct == 4, n_pct)
        check("watch_loop: проверка через _watch_should_notify на 4 площадках",
              n_notify == 4, n_notify)
        check("watch_loop: прямых сравнений с config.WATCH_DROP_PCT нет",
              "config.WATCH_DROP_PCT / 100" not in src)
        check("регистрация /порог",
              'dp.message.register(cmd_threshold, Command("порог", "threshold"))'
              in src)
        check("BotCommand threshold",
              'BotCommand(command="threshold"' in src)
        check("/порог упомянут в стартовом блоке команд",
              "/порог" in bot.START_TEXT)
        check("порог упомянут в «Как это работает»",
              "порог" in bot.START_HOW_TEXT and "10%" in bot.START_HOW_TEXT)
    finally:
        config.DB_FILE = orig_db
        shutil.rmtree(tmpdir, ignore_errors=True)

    print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
