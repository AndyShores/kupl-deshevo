# -*- coding: utf-8 -*-
"""Wave 30 (26.12.2026): аддитивная схема store + UX-ручки config.

Проверяет без сети:
  1) миграция колонки name в watches/ozon_watches/avito_watches/yandex_watches
     идемпотентна (init_db дважды) и работает на старой БД без колонки;
  2) аксессоры watch_name_set/watch_name_get на 4 площадках: set/get,
     '' по умолчанию, чужая подписка не меняется, обрезка длины;
  3) backfill_watch_names: заполнение имён из кэшей карточек (WB/Ozon/Авито/ЯМ),
     безопасность на пустых кэшах и битом JSON, существующее имя не затирается;
  4) читатели истории цен: price_history_min_since, price_obs_recent,
     price_obs_min_since (только чтение, старые writers не тронуты);
  5) дефолты config волны 30: DELIVERY_DISPLAY=separate, AVITO_USED_BLOCK=1,
     DIGEST_ENABLED=true, PLATFORM_TIMEOUT_WB/OZON/AVITO/YANDEX,
     VERDICT_CACHE_TTL_S=1200, PLATFORM_TIMEOUT_S как фолбэк не тронут;
  6) регрессия: старые сигнатуры watch_add/... и форма dict watch_list/get
     unchanged (без ключа name).
"""
import hashlib
import io
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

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


def _cols(con, table):
    return [r[1] for r in con.execute(
        "PRAGMA table_info(%s)" % table).fetchall()]


def main():
    orig_db = config.DB_FILE
    tmpdir = tempfile.mkdtemp(prefix="wave30_selftest_")
    try:
        WATCH_TABLES = ("watches", "ozon_watches", "avito_watches",
                        "yandex_watches")

        # --- 1. Миграция name: новая БД, идемпотентность ---
        db_path = Path(tmpdir) / "wave30.db"
        config.DB_FILE = db_path
        store.init_db()
        store.init_db()  # повторно — идемпотентно
        con = sqlite3.connect(str(db_path))
        try:
            check("миграция: name есть во всех 4 watch-таблицах",
                  all("name" in _cols(con, t) for t in WATCH_TABLES),
                  {t: _cols(con, t) for t in WATCH_TABLES})
            check("миграция: name TEXT NOT NULL DEFAULT ''",
                  all((c[2] == "TEXT" and c[3] == 1 and c[4] in ("''", ""))
                      for t in WATCH_TABLES
                      for c in [r for r in con.execute(
                          "PRAGMA table_info(%s)" % t).fetchall()
                          if r[1] == "name"]))
        finally:
            con.close()
        store.close_db()

        # --- 1b. Миграция на старой БД (watch-таблица без name) ---
        legacy = Path(tmpdir) / "legacy.db"
        con = sqlite3.connect(str(legacy))
        con.execute(
            "CREATE TABLE watches(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "user_id INTEGER NOT NULL, nm INTEGER NOT NULL, "
            "base_price_u INTEGER NOT NULL, last_price_u INTEGER, "
            "created_ts REAL NOT NULL, updated_ts REAL NOT NULL, "
            "UNIQUE(user_id, nm))")
        con.execute("INSERT INTO watches(user_id, nm, base_price_u, "
                    "last_price_u, created_ts, updated_ts) "
                    "VALUES(7, 111, 100000, 100000, 1, 1)")
        con.commit()
        con.close()
        config.DB_FILE = legacy
        store.init_db()
        con = sqlite3.connect(str(legacy))
        try:
            check("миграция старой БД: name добавлен",
                  "name" in _cols(con, "watches"), _cols(con, "watches"))
        finally:
            con.close()
        store.init_db()  # идемпотентен и на старой БД
        w = store.watch_get(7, 111)
        check("миграция старой БД: данные сохранены, имя = ''",
              w is not None and w.get("nm") == 111
              and store.watch_name_get(7, "wb", 111) == "", w)
        store.close_db()

        # --- 2. Аксессоры имени ---
        config.DB_FILE = Path(tmpdir) / "main.db"
        store.init_db()
        U1, U2 = 101, 202
        store.watch_add(U1, 111, 100000)
        store.ozon_watch_add(U1, 222, 50000)
        store.avito_watch_add(U1, 555, "https://avito.ru/x_555", 300000)
        store.yandex_watch_add(U1, "777", "https://market.yandex.ru/card/777",
                               400000)
        check("watch_name_get: '' по умолчанию (4 площадки)",
              store.watch_name_get(U1, "wb", 111) == ""
              and store.watch_name_get(U1, "ozon", 222) == ""
              and store.watch_name_get(U1, "avito", 555) == ""
              and store.watch_name_get(U1, "yandex", "777") == "")
        check("watch_name_set: wb ставит имя",
              store.watch_name_set(U1, "wb", 111, "Кросовка") == 1
              and store.watch_name_get(U1, "wb", 111) == "Кросовка")
        check("watch_name_set: ozon/avito/yandex",
              store.watch_name_set(U1, "ozon", 222, "Ozon товар") == 1
              and store.watch_name_set(U1, "avito", 555, "Авито б/у") == 1
              and store.watch_name_set(U1, "yandex", "777", "ЯМ товар") == 1)
        check("watch_name_get: чужая подписка — ''",
              store.watch_name_get(U2, "wb", 111) == "")
        check("watch_name_set: чужая подписка — 0 изменений",
              store.watch_name_set(U2, "wb", 111, "Чужое") == 0
              and store.watch_name_get(U1, "wb", 111) == "Кросовка")
        check("watch_name_set: отсутствующая подписка — 0",
              store.watch_name_set(U1, "wb", 999, "Нет такой") == 0)
        check("watch_name_set: пустая строка сбрасывает имя",
              store.watch_name_set(U1, "wb", 111, "") == 1
              and store.watch_name_get(U1, "wb", 111) == "")
        long_name = "ы" * 300
        store.watch_name_set(U1, "wb", 111, long_name)
        check("watch_name_set: обрезка до %d символов" % store.WATCH_NAME_MAX_LEN,
              len(store.watch_name_get(U1, "wb", 111)) == store.WATCH_NAME_MAX_LEN)
        store.watch_name_set(U1, "wb", 111, "Кросовка")

        # --- 3. Backfill из кэшей карточек ---
        # Подписки с пустыми именами (имена из секции 2 не трогаем).
        store.watch_add(U1, 112, 10000)
        store.ozon_watch_add(U1, 223, 20000)
        store.avito_watch_add(U1, 556, "https://avito.ru/y_556?from=x", 30000)
        store.yandex_watch_add(U1, "778", "https://market.yandex.ru/card/778",
                               40000)
        # Пустые кэши: безопасно, все счётчики 0.
        res = store.backfill_watch_names()
        check("backfill: пустые кэши — без ошибок, все 0",
              res == {"wb": 0, "ozon": 0, "avito": 0, "yandex": 0}, res)

        # WB: card_cache (name), Ozon: ozon_card_cache (name).
        store.cache_set("card_cache", "nm", 112, {"name": "Ноутбук из кэша"})
        store.cache_set("ozon_card_cache", "sku", 223, {"name": "Ozon из кэша"})
        # Авито: ключ кэша = md5 чистого URL (query отброшен).
        av_key = hashlib.md5(
            b"https://avito.ru/y_556").hexdigest()
        store.cache_set("avito_item_cache", "key", av_key,
                        {"title": "Авито из кэша", "id": "556"})
        # ЯМ: ключ = item_id.
        store.cache_set("yandex_item_cache", "key", "778",
                        {"title": "ЯМ из кэша"})
        # Битый JSON в кэше Ozon (sku 999) — backfill не должен падать.
        con = store.db()
        try:
            con.execute(
                "INSERT INTO ozon_card_cache(sku, ts, payload_json) "
                "VALUES(999, ?, 'not-json')", (time.time(),))
            con.commit()
        finally:
            con.close()
        store.ozon_watch_add(U1, 999, 10000)  # подписка с битым JSON-кэшем

        res = store.backfill_watch_names()
        check("backfill: заполнил wb/ozon/avito/yandex из кэшей",
              res == {"wb": 1, "ozon": 1, "avito": 1, "yandex": 1}, res)
        check("backfill: имена из кэшей на месте",
              store.watch_name_get(U1, "wb", 112) == "Ноутбук из кэша"
              and store.watch_name_get(U1, "ozon", 223) == "Ozon из кэша"
              and store.watch_name_get(U1, "avito", 556) == "Авито из кэша"
              and store.watch_name_get(U1, "yandex", "778") == "ЯМ из кэша")
        check("backfill: битый JSON пропущен без ошибок",
              store.watch_name_get(U1, "ozon", 999) == "")
        # Существующее имя не затирается.
        store.watch_name_set(U1, "wb", 112, "Мое имя")
        store.cache_set("card_cache", "nm", 112, {"name": "Другое имя"})
        res = store.backfill_watch_names()
        check("backfill: существующее имя не перезаписано",
              res["wb"] == 0
              and store.watch_name_get(U1, "wb", 112) == "Мое имя", res)
        # Повторный backfill идемпотентен (остались пустые 999 без кэша).
        res = store.backfill_watch_names()
        check("backfill: повтор — все 0 (имена уже заполнены)",
              res == {"wb": 0, "ozon": 0, "avito": 0, "yandex": 0}, res)

        # --- 4. Читатели истории цен ---
        store.record_price(111, 100000, 90000)
        store.record_price(111, 80000, 80000)
        check("price_history_min_since: минимум по price_history",
              store.price_history_min_since(111, 0) == 80000)
        check("price_history_min_since: нет данных → None",
              store.price_history_min_since(424242, 0) is None)
        lp = store.last_own_prices(111)
        check("last_own_prices: старая сигнатура работает (2 записи)",
              len(lp) == 2 and all(len(t) == 3 for t in lp), lp)
        # price_obs: семантическая история.
        added = store.record_price_obs("ck1", "wb", [50000, 45000, 60000])
        check("record_price_obs: вставили 3 цены", added == 3, added)
        recent = store.price_obs_recent("ck1", "wb", 10)
        check("price_obs_recent: 3 записи, свежие первыми",
              len(recent) == 3
              and all(isinstance(t, float) and isinstance(p, int)
                      for t, p in recent), recent)
        check("price_obs_min_since: минимум по площадке",
              store.price_obs_min_since("ck1", "wb", 0) == 45000)
        check("price_obs_min_since: чужая площадка → None",
              store.price_obs_min_since("ck1", "ozon", 0) is None)
        check("price_obs_recent: пустой concept → []",
              store.price_obs_recent("", "wb") == [])
        check("price_obs_min_since: пустой concept → None",
              store.price_obs_min_since("", "wb", 0) is None)

        # --- 5. Дефолты config волны 30 ---
        check("DELIVERY_DISPLAY дефолт 'separate'",
              config.DELIVERY_DISPLAY == "separate", config.DELIVERY_DISPLAY)
        check("AVITO_USED_BLOCK дефолт True ('1')",
              config.AVITO_USED_BLOCK is True, config.AVITO_USED_BLOCK)
        check("DIGEST_ENABLED дефолт True (решение 26.12.2026)",
              config.DIGEST_ENABLED is True, config.DIGEST_ENABLED)
        check("PLATFORM_TIMEOUT_WB дефолт 25",
              float(config.PLATFORM_TIMEOUT_WB) == 25.0,
              config.PLATFORM_TIMEOUT_WB)
        check("PLATFORM_TIMEOUT_OZON дефолт = OZON_FETCH_TIMEOUT (60)",
              float(config.PLATFORM_TIMEOUT_OZON)
              == float(config.OZON_FETCH_TIMEOUT) == 60.0,
              (config.PLATFORM_TIMEOUT_OZON, config.OZON_FETCH_TIMEOUT))
        check("PLATFORM_TIMEOUT_AVITO дефолт 25",
              float(config.PLATFORM_TIMEOUT_AVITO) == 25.0,
              config.PLATFORM_TIMEOUT_AVITO)
        check("PLATFORM_TIMEOUT_YANDEX дефолт 25",
              float(config.PLATFORM_TIMEOUT_YANDEX) == 25.0,
              config.PLATFORM_TIMEOUT_YANDEX)
        check("PLATFORM_TIMEOUT_S фолбэк не тронут (25)",
              float(config.PLATFORM_TIMEOUT_S) == 25.0,
              config.PLATFORM_TIMEOUT_S)
        check("VERDICT_CACHE_TTL_S дефолт 1200",
              int(config.VERDICT_CACHE_TTL_S) == 1200,
              config.VERDICT_CACHE_TTL_S)
        # VISION_ENABLED: дефолт не переворачиваем — сверяем с env.
        _vis_env = os.getenv("VISION_ENABLED", "0").strip().lower() in (
            "1", "true", "yes", "on")
        check("VISION_ENABLED читает env, дефолт не переворачен",
              config.VISION_ENABLED is _vis_env, config.VISION_ENABLED)

        # --- 6. Регрессия: формы dict и старые сигнатуры ---
        wl = store.watch_list()
        check("watch_list: форма dict без ключа name (регрессия)",
              all(set(d) <= {"user_id", "nm", "base_price_u", "last_price_u",
                             "drop_pct"} for d in wl), wl)
        wg = store.watch_get(U1, 111)
        check("watch_get: форма dict без ключа name (регрессия)",
              wg is not None and set(wg) <= {"user_id", "nm", "base_price_u",
                                             "last_price_u", "drop_pct"}, wg)
        check("watch_add/ozon/avito/yandex_watch_add: старые сигнатуры",
              store.watch_add(U2, 333, 1000) is not None
              and store.ozon_watch_add(U2, 444, 2000) is not None
              and store.avito_watch_add(U2, 666, "https://avito.ru/y", 3000)
              is not None
              and store.yandex_watch_add(U2, "888", "https://market.yandex.ru/c/888",
                                         4000) is not None)
        check("watch_update/remove: старые сигнатуры",
              store.watch_update(U2, 333, 900) is None
              and store.watch_remove(U2, 333) == 1)
        store.close_db()
    finally:
        config.DB_FILE = orig_db
        shutil.rmtree(tmpdir, ignore_errors=True)

    print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
