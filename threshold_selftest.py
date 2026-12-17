# -*- coding: utf-8 -*-
"""Самотест порога снижения цены и подписок (17.12.2026, кнопочный UI).

Проверяет:
  1) миграцию user_prefs.watch_drop_pct и drop_pct в 4 watch-таблицах
     на старой БД + идемпотентность init_db;
  2) store.user_drop_pct_get/set: стандарт 10%, свой порог, сброс,
     независимость от города и других пользователей;
  3) store.watch_drop_pct_set: свой порог на подписку (WB/Ozon/Авито/ЯМ),
     сброс, чужая подписка не меняется, повторная подписка сохраняет порог;
  4) приоритет _sub_threshold_pct: подписка → общий → стандарт; fallback
     при сбое БД;
  5) границы _watch_should_notify;
  6) подтверждение /цена показывает действующий порог подписки и кнопки
     «Порог подписки» / «Главное меню» (без команд в тексте);
  7) watch_loop использует порог подписки на всех 4 площадках;
  8) экран подписок — без команд, кнопка отписки/порога на месте.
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


def no_commands(text):
    import re
    plain = re.sub(r"<[^>]+>", "", text)
    return not re.search(r"(?<![\w<])/[а-яa-z]", plain, flags=re.I)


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
        con.execute(
            "CREATE TABLE watches(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER NOT NULL, nm INTEGER NOT NULL, "
            "base_price_u INTEGER NOT NULL, last_price_u INTEGER, "
            "created_ts REAL NOT NULL, updated_ts REAL NOT NULL, "
            "UNIQUE(user_id, nm))")
        con.execute("INSERT INTO watches(user_id, nm, base_price_u, "
                    "last_price_u, created_ts, updated_ts) "
                    "VALUES(1, 111, 100000, 100000, 1, 1)")
        con.commit()
        con.close()
        config.DB_FILE = legacy
        store.init_db()
        con = sqlite3.connect(str(legacy))
        cols = [r[1] for r in con.execute(
            "PRAGMA table_info(user_prefs)").fetchall()]
        wcols = [r[1] for r in con.execute(
            "PRAGMA table_info(watches)").fetchall()]
        con.close()
        check("миграция: добавлена колонка user_prefs.watch_drop_pct",
              "watch_drop_pct" in cols, cols)
        check("миграция: в watches добавлена колонка drop_pct",
              "drop_pct" in wcols, wcols)
        check("миграция: старая подписка сохранилась, drop_pct = NULL",
              store.watch_list() == [{"user_id": 1, "nm": 111,
                                      "base_price_u": 100000,
                                      "last_price_u": 100000,
                                      "drop_pct": None}])
        check("миграция: старые данные сохранены (город)",
              store.user_city_get(1) == "Казань")
        check("миграция: старый пользователь получает стандарт 10%",
              store.user_drop_pct_get(1) == float(config.WATCH_DROP_PCT))
        store.init_db()
        check("миграция идемпотентна (повторный init_db без ошибок)", True)
        check("стандарт по умолчанию = 10%",
              float(config.WATCH_DROP_PCT) == 10.0, config.WATCH_DROP_PCT)
        check("пресеты порога заданы и целые/в диапазоне",
              len(config.WATCH_DROP_PCT_PRESETS) >= 2
              and all(config.WATCH_DROP_PCT_MIN <= p <= config.WATCH_DROP_PCT_MAX
                      for p in config.WATCH_DROP_PCT_PRESETS),
              config.WATCH_DROP_PCT_PRESETS)

        # --- 2. store: порог пользователя ---
        config.DB_FILE = Path(tmpdir) / "main.db"
        store.init_db()
        U1, U2, U3 = 424242, 424243, 424244
        check("новый пользователь: порог 10%",
              store.user_drop_pct_get(U1) == 10.0)
        store.user_drop_pct_set(U1, 15)
        check("установка порога 15%", store.user_drop_pct_get(U1) == 15.0)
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

        # --- 3. Порог на конкретную подписку (store) ---
        store.user_drop_pct_set(U1, 8)
        store.watch_add(U1, 734458915, 100000)
        store.ozon_watch_add(U1, 12345, 200000)
        store.avito_watch_add(U1, 555, "https://avito.ru/1", 300000)
        store.yandex_watch_add(U1, "777", "https://market.yandex.ru/1",
                               400000)
        store.watch_add(U2, 999, 50000)
        check("watch_drop_pct_set WB: 5",
              store.watch_drop_pct_set(U1, "wb", "734458915", 5) == 1
              and [w for w in store.watch_list()
                   if w["user_id"] == U1 and w["nm"] == 734458915][0][
                       "drop_pct"] == 5.0)
        check("watch_drop_pct_set Ozon: 20",
              store.watch_drop_pct_set(U1, "ozon", "12345", 20) == 1
              and [w for w in store.ozon_watch_list()
                   if w["user_id"] == U1 and w["sku"] == 12345][0][
                       "drop_pct"] == 20.0)
        check("watch_drop_pct_set Авито: 15",
              store.watch_drop_pct_set(U1, "avito", "555", 15) == 1
              and store.avito_watch_get(U1, 555)["drop_pct"] == 15.0)
        check("watch_drop_pct_set ЯМ: 25",
              store.watch_drop_pct_set(U1, "yandex", "777", 25) == 1
              and store.yandex_watch_get(U1, "777")["drop_pct"] == 25.0)
        check("общий порог пользователя не изменился",
              store.user_drop_pct_get(U1) == 8.0)
        check("чужая подписка не меняется",
              store.watch_drop_pct_set(U1, "wb", "999", 7) == 0
              and [w for w in store.watch_list()
                   if w["user_id"] == U2 and w["nm"] == 999][0][
                       "drop_pct"] is None)
        store.watch_add(U1, 734458915, 90000)
        wb_row = [w for w in store.watch_list()
                  if w["user_id"] == U1 and w["nm"] == 734458915][0]
        check("повторная подписка сохраняет свой порог и обновляет базу",
              wb_row["drop_pct"] == 5.0 and wb_row["base_price_u"] == 90000)
        store.watch_drop_pct_set(U1, "wb", "734458915", None)
        wb_row = [w for w in store.watch_list()
                  if w["user_id"] == U1 and w["nm"] == 734458915][0]
        check("сброс своего порога (None) → действует общий",
              wb_row["drop_pct"] is None
              and bot._sub_threshold_pct(U1, wb_row["drop_pct"]) == 8.0)
        store.watch_drop_pct_set(U1, "wb", "734458915", 5)

        # --- 4. Приоритет и fallback ---
        check("_sub_threshold_pct: свой порог подписки приоритетнее общего",
              bot._sub_threshold_pct(U1, 5.0) == 5.0
              and bot._sub_threshold_pct(U1, None) == 8.0)
        check("_watch_pct_info: свой порог WB = (5%, True)",
              bot._watch_pct_info(U1, "wb", 734458915) == (5.0, True))
        check("_watch_pct_info: общий порог Ozon = (20%, True)",
              bot._watch_pct_info(U1, "ozon", 12345) == (20.0, True))
        store.watch_drop_pct_set(U1, "ozon", "12345", None)
        check("_watch_pct_info после сброса = (8%, False)",
              bot._watch_pct_info(U1, "ozon", 12345) == (8.0, False))

        def _boom(uid):
            raise RuntimeError("db down")

        orig_get = store.user_drop_pct_get
        store.user_drop_pct_get = _boom
        try:
            check("сбой БД: _drop_threshold_pct отдаёт стандарт 10%",
                  bot._drop_threshold_pct(U2) == 10.0)
            check("сбой БД: _sub_threshold_pct со своим порогом не падает",
                  bot._sub_threshold_pct(U2, 5.0) == 5.0)
        finally:
            store.user_drop_pct_get = orig_get

        # --- 5. Границы _watch_should_notify ---
        check("граница 10%: 900 от 1000 → True",
              bot._watch_should_notify(900, 1000, 10) is True)
        check("10%: 901 от 1000 → False",
              bot._watch_should_notify(901, 1000, 10) is False)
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
        check("дробный порог 5.5%: 945000 от 1000000 → True",
              bot._watch_should_notify(945000, 1000000, 5.5) is True)
        check("дробный порог 5.5%: 945002 от 1000000 → False",
              bot._watch_should_notify(945002, 1000000, 5.5) is False)
        check("_parse_pct_arg: 5.5 и 5,5 → 5.5, мусор/вне границ → None",
              bot._parse_pct_arg("5.5") == 5.5
              and bot._parse_pct_arg("5,5") == 5.5
              and bot._parse_pct_arg("0.5") is None
              and bot._parse_pct_arg("90.5") is None
              and bot._parse_pct_arg("abc") is None)

        # --- 6. Подтверждение /цена: действующий порог и кнопки ---
        orig = {"card": bot.wb_api.card, "pick": bot._pick_price,
                "gate": bot._tariff_gate}

        async def fake_card(nm):
            return {"name": "Тестовый товар"}, None

        bot.wb_api.card = fake_card
        bot._pick_price = lambda nm, cd: 100000
        bot._tariff_gate = lambda uid: (True, 0, 0)
        try:
            store.user_drop_pct_set(U1, 8)
            store.watch_drop_pct_set(U1, "wb", "734458915", None)
            m = _Msg(U1)
            run(bot.cmd_price(m, SimpleNamespace(args="734458915")))
            kb = m.sent[0][1].get("reply_markup")
            cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
            check("cmd_price: в подтверждении общий порог 8% без команд",
                  "8%" in m.sent[0][0]
                  and no_commands(m.sent[0][0]), m.sent[0][0])
            check("cmd_price: кнопки «Порог подписки» и «Главное меню»",
                  cbs == ["s:sub:wb:734458915", "s:home"], cbs)
            store.watch_drop_pct_set(U1, "wb", "734458915", 5)
            m = _Msg(U1)
            run(bot.cmd_price(m, SimpleNamespace(args="734458915")))
            check("cmd_price: подтверждение показывает свой порог 5%",
                  "5%" in m.sent[0][0] and "свой порог" in m.sent[0][0],
                  m.sent[0][0])
        finally:
            bot.wb_api.card = orig["card"]
            bot._pick_price = orig["pick"]
            bot._tariff_gate = orig["gate"]

        # --- 7. Экраны без команд и с навигацией ---
        txt, kb = bot._screen_subs(U1)
        check("_screen_subs: без команд", no_commands(txt))
        btns = [b for row in kb.inline_keyboard for b in row]
        texts = " ".join(b.text for b in btns)
        check("_screen_subs: подписи показывают свой и общий порог",
              "5% (свой)" in texts and "8%" in texts, texts)
        nav = [b.callback_data for b in kb.inline_keyboard[-1]]
        check("_screen_subs: навигация назад в главное меню",
              nav == ["s:home"], nav)
        txt, kb = bot._screen_pctg(U1)
        check("_screen_pctg: без команд, есть навигация [s:subs, s:home]",
              no_commands(txt)
              and [b.callback_data for b in kb.inline_keyboard[-1]]
              == ["s:subs", "s:home"])
        res = bot._screen_sub(U1, "avito", 555)
        check("_screen_sub: экран подписки с навигацией",
              res and no_commands(res[0])
              and [b.callback_data for b in res[1].inline_keyboard[-1]]
              == ["s:subs", "s:home"])

        # --- 8. Исходники и регистрация ---
        src = open(os.path.join(REPO, "bot.py"), encoding="utf-8").read()
        n_pct = src.count(
            'pct = _sub_threshold_pct(w["user_id"], w.get("drop_pct"))')
        n_notify = src.count("if _watch_should_notify(price_u, base, pct):")
        check("watch_loop: порог по подписке на 4 площадках",
              n_pct == 4, n_pct)
        check("watch_loop: проверка через _watch_should_notify на 4 площадках",
              n_notify == 4, n_notify)
        check("watch_loop: прямых сравнений с config.WATCH_DROP_PCT нет",
              "config.WATCH_DROP_PCT / 100" not in src)
        check("регистрация команды /порог (совместимость)",
              'dp.message.register(cmd_threshold, Command("порог", "threshold"))'
              in src)
        check("в стартовом экране нет команд",
              "/порог" not in bot.START_TEXT
              and "/порог" not in bot.START_HOW_TEXT
              and "/порог" not in bot.START_EXAMPLES_TEXT)
    finally:
        config.DB_FILE = orig_db
        shutil.rmtree(tmpdir, ignore_errors=True)

    print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
