# -*- coding: utf-8 -*-
"""Хранилище: token.json (атомарная запись) + SQLite-кеш cache.db + флаг-очередь."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

import config

log = logging.getLogger(__name__)

_lock = threading.RLock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS price_history(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nm INTEGER NOT NULL,
    ts REAL NOT NULL,
    price_u INTEGER,
    min_price_u INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ph_nm ON price_history(nm, ts);
CREATE TABLE IF NOT EXISTS dup_cache(
    key TEXT PRIMARY KEY,
    match_id INTEGER,
    ts REAL NOT NULL,
    min_price_u INTEGER,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS search_cache(
    query_hash TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS card_cache(
    nm INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS review_url_cache(
    root INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    url TEXT
);
-- count_json: JSON {'count': N, 'reviews': [...]} (кеш только при живом токене)
CREATE TABLE IF NOT EXISTS reviews_cache(
    root INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    count_json TEXT
);
CREATE TABLE IF NOT EXISTS watches(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    nm INTEGER NOT NULL,
    base_price_u INTEGER NOT NULL,
    last_price_u INTEGER,
    drop_pct REAL,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    UNIQUE(user_id, nm)
);
CREATE TABLE IF NOT EXISTS ozon_card_cache(
    sku INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS ozon_sellers_cache(
    sku INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS ozon_reviews_cache(
    sku INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS ozon_search_cache(
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS ozon_watches(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    sku INTEGER NOT NULL,
    base_price_u INTEGER NOT NULL,
    last_price_u INTEGER,
    drop_pct REAL,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    UNIQUE(user_id, sku)
);
CREATE TABLE IF NOT EXISTS avito_item_cache(
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS avito_search_cache(
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS yandex_item_cache(
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS yandex_search_cache(
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
-- Волна 5Б (16.12.2026): кэш API ТакПродам (категории и товары офферов).
CREATE TABLE IF NOT EXISTS takprodam_cache(
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
-- 17.12.2026: семантический слой — кэш структурированных карточек товара
-- (semantic.py), память решений «тот же товар/другой» (в т.ч. ручные метки
-- владельца) и накопленная история цен по товару/площадке.
CREATE TABLE IF NOT EXISTS sem_cards(
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
CREATE TABLE IF NOT EXISTS sem_labels(
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    label TEXT NOT NULL,
    src TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS price_obs(
    concept_key TEXT NOT NULL,
    platform TEXT NOT NULL,
    price_u INTEGER NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_price_obs ON price_obs(concept_key, platform, ts);
CREATE TABLE IF NOT EXISTS avito_links(
    item_id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS yandex_links(
    item_id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS avito_watches(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    url TEXT NOT NULL,
    base_price_u INTEGER NOT NULL,
    last_price_u INTEGER,
    drop_pct REAL,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    UNIQUE(user_id, item_id)
);
CREATE TABLE IF NOT EXISTS yandex_watches(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    url TEXT NOT NULL,
    base_price_u INTEGER NOT NULL,
    last_price_u INTEGER,
    drop_pct REAL,
    created_ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    UNIQUE(user_id, item_id)
);
-- Тарифы отслеживания (12.12.2026, решение владельца):
-- бесплатно 1 подписка, 99 ₽/30 дн — 5 (pro5), 299 ₽/30 дн — безлимит (unlim).
CREATE TABLE IF NOT EXISTS tariffs(
    user_id INTEGER PRIMARY KEY,
    plan TEXT NOT NULL,
    stars INTEGER NOT NULL,
    paid_ts REAL NOT NULL,
    expires_ts REAL NOT NULL
);
-- Фото CDN WB: номер basket-хоста на vol (vol = nm // 100000).
-- Маппинг vol→хост WB периодически расширяет — не хардкодим, а находим
-- пробой и кешируем навсегда (один vol покрывает 100 тыс. артикулов).
CREATE TABLE IF NOT EXISTS wb_photo_hosts(
    vol INTEGER PRIMARY KEY,
    host INTEGER NOT NULL,
    ts REAL NOT NULL
);
-- Платежи эквайринга Т-Банка (12.12.2026): счёт живёт на стороне банка,
-- здесь — привязка PaymentId к пользователю/тарифу и последний статус,
-- чтобы пережить рестарт бота между Init и CONFIRMED.
CREATE TABLE IF NOT EXISTS tbank_payments(
    payment_id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    plan TEXT NOT NULL,
    amount_k INTEGER NOT NULL,
    status TEXT NOT NULL,
    ts REAL NOT NULL
);
-- Настройки пользователя (12.12.2026, решение владельца): город спрашиваем
-- один раз при знакомстве (/start), он понадобится для сравнения доставки и
-- сроков. city_asked=1 — вопрос задан и ждёт ответа (не пристаём повторно).
CREATE TABLE IF NOT EXISTS user_prefs(
    user_id INTEGER PRIMARY KEY,
    city TEXT,
    city_asked INTEGER NOT NULL DEFAULT 0,
    watch_drop_pct REAL
);
-- Платёжные предпочтения (12.12.2026): e-mail для чека 54-ФЗ (обязателен
-- для Receipt Т-Банка) и тариф, который ждёт этот e-mail после нажатия кнопки
-- оплаты СБП, чтобы продолжить оплату после ответа.
CREATE TABLE IF NOT EXISTS user_pay_prefs(
    user_id INTEGER PRIMARY KEY,
    email TEXT,
    pending_plan TEXT,
    pending_method TEXT,
    ts REAL
);
-- Ожидания текстового ввода (17.12.2026): свой порог слежения (kind='pct',
-- platform/item_id — цель изменения) и название города (kind='city').
-- Хранятся в БД, чтобы переживать рестарт и деплой бота (раньше жили только
-- в памяти процесса и терялись при перезапуске).
CREATE TABLE IF NOT EXISTS pending_inputs(
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    platform TEXT,
    item_id TEXT,
    ts REAL NOT NULL,
    PRIMARY KEY (user_id, kind)
);
-- Статистика пользования (13.12.2026): все события бота для /stats.
-- ts — unix-секунды (целые), чтобы дневная группировка была детерминированной.
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    user_id INTEGER,
    event TEXT NOT NULL,
    platform TEXT,
    city TEXT,
    method TEXT,
    payload TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_event_ts ON events(event, ts);
CREATE INDEX IF NOT EXISTS idx_events_user_ts ON events(user_id, ts);
-- 17.12.2026: настройки времени выполнения (веб-панель webadmin.py):
-- переопределения config без перезапуска бота (очередь моделей, провайдеры,
-- семантика, поведение бота). Секреты хранятся только в этой БД/файле .env,
-- в UI не возвращаются.
CREATE TABLE IF NOT EXISTS app_settings(
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    ts REAL NOT NULL
);
-- 22.12.2026 (P0 виральность): публикации «Поделиться выгодой» и рефералы.
-- share_id — короткий числовой id в deep-link t.me/<bot>?start=share_<id>.
CREATE TABLE IF NOT EXISTS shares(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    source_platform TEXT,
    source_url TEXT,
    source_price_u INTEGER,
    best_platform TEXT,
    best_label TEXT,
    best_price_u INTEGER,
    best_url TEXT,
    save_u INTEGER NOT NULL DEFAULT 0,
    pct INTEGER NOT NULL DEFAULT 0
);
-- referrals: приглашённый user_id → referrer_id; rewarded=1 только после
-- первого успешного сравнения приглашённого (защита от накрутки).
CREATE TABLE IF NOT EXISTS referrals(
    user_id INTEGER PRIMARY KEY,
    referrer_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    rewarded INTEGER NOT NULL DEFAULT 0,
    rewarded_ts REAL
);
-- user_stats: счётчики личной экономии/приглашений и бонусные слоты
-- отслеживания (реферальная награда +1 слот обоим).
CREATE TABLE IF NOT EXISTS user_stats(
    user_id INTEGER PRIMARY KEY,
    saved_u INTEGER NOT NULL DEFAULT 0,
    save_count INTEGER NOT NULL DEFAULT 0,
    invites INTEGER NOT NULL DEFAULT 0,
    invites_ok INTEGER NOT NULL DEFAULT 0,
    bonus_slots INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL
);
"""


def db() -> sqlite3.Connection:
    """Отдельное соединение на поток; расхлебывает конкурентность демона и бота."""
    con = sqlite3.connect(str(config.DB_FILE), timeout=15)
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init_db() -> None:
    con = db()
    try:
        con.executescript(_SCHEMA)
        # Миграция 13.12.2026: способ отложенной оплаты (sbp/card) — для
        # явной карточной кнопки боевого терминала. Идемпотентно.
        cols = [r[1] for r in con.execute(
            "PRAGMA table_info(user_pay_prefs)").fetchall()]
        if cols and "pending_method" not in cols:
            con.execute("ALTER TABLE user_pay_prefs "
                        "ADD COLUMN pending_method TEXT")
        # Миграция 16.12.2026: персональный порог снижения цены для
        # watch-уведомлений (NULL — стандарт config.WATCH_DROP_PCT = 10%).
        cols = [r[1] for r in con.execute(
            "PRAGMA table_info(user_prefs)").fetchall()]
        if cols and "watch_drop_pct" not in cols:
            con.execute("ALTER TABLE user_prefs "
                        "ADD COLUMN watch_drop_pct REAL")
        # Миграция 16.12.2026: индивидуальный порог на конкретную подписку
        # (NULL — берётся порог пользователя, затем стандарт config).
        for _t in ("watches", "ozon_watches", "avito_watches",
                   "yandex_watches"):
            cols = [r[1] for r in con.execute(
                "PRAGMA table_info(%s)" % _t).fetchall()]
            if cols and "drop_pct" not in cols:
                con.execute("ALTER TABLE %s ADD COLUMN drop_pct REAL" % _t)
        con.commit()
    finally:
        con.close()


# ---------------- token.json ----------------

def save_token(ua: str, wbauid: str, x_wbaas_token: str,
               ttl: int | None = None) -> None:
    data = {
        "ua": ua,
        "wbauid": wbauid,
        "x_wbaas_token": x_wbaas_token,
        "ts": time.time(),
        "ttl": ttl if ttl is not None else config.TOKEN_TTL_SEC,
    }
    tmp = config.TOKEN_FILE.with_suffix(".json.tmp")
    with _lock:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, config.TOKEN_FILE)


def load_token() -> dict | None:
    """Пара куок из token.json (даже просроченная — для ручных проверок)."""
    try:
        raw = json.loads(config.TOKEN_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not raw.get("wbauid") or not raw.get("x_wbaas_token"):
        return None
    return raw


def fresh_token() -> dict | None:
    """Токен, если он ещё не старше TTL."""
    tok = load_token()
    if not tok:
        return None
    if time.time() - float(tok.get("ts", 0)) > float(tok.get("ttl", config.TOKEN_TTL_SEC)):
        return None
    return tok


def invalidate_token(stale=None) -> None:
    """Удалить token.json и выставить флаг — демон снимет свежие куки.

    18.12.2026 (прогон 999): если передан stale (словарь токена или пара
    (wbauid, x_wbaas_token)), удаляем только когда в файле всё ещё эта пара:
    параллельные запросы со старым токеном не стирают уже обновлённый
    демоном свежий токен.
    """
    with _lock:
        if stale is not None:
            try:
                cur = json.loads(config.TOKEN_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cur = None
            if isinstance(stale, dict):
                exp = (stale.get("wbauid"), stale.get("x_wbaas_token"))
            else:
                exp = tuple(stale)
            if not cur or (cur.get("wbauid"), cur.get("x_wbaas_token")) != exp:
                return
        try:
            config.TOKEN_FILE.unlink()
        except OSError:
            pass
        signal_refresh()


def signal_refresh() -> None:
    try:
        config.NEED_REFRESH_FLAG.touch()
    except OSError:
        pass


def consume_refresh_flag() -> bool:
    if config.NEED_REFRESH_FLAG.exists():
        try:
            config.NEED_REFRESH_FLAG.unlink()
            return True
        except OSError:
            return False
    return False


def bootstrap_token_from_secrets() -> bool:
    """Если token.json нет, а в secrets-файле лежит рабочая пара — импортируем её.

    Формат: `_wbauid|x_wbaas_token` (одна строка). UA берём из config.WB_UA.
    Возвращает True, если импортён свежий (не протухший) токен.
    """
    if fresh_token():
        return True
    try:
        line = Path(config.WB_COOKIES_FILE).read_text(encoding="utf-8-sig").strip()
    except OSError:
        return False
    if "|" not in line:
        return False
    wbauid, token = line.split("|", 1)
    if not wbauid.strip() or not token.strip():
        return False
    # x_wbaas_token содержит base64 сегменты; время выдачи можно не парсить —
    # просто импортируем и даём wb_api проверить его живым запросом.
    save_token(config.WB_UA, wbauid.strip(), token.strip(),
               ttl=config.TOKEN_TTL_SEC)
    return True


# ---------------- кеши ----------------

def cache_get(table: str, key_col: str, key_val, ttl: int,
              payload_col: str = "payload_json") -> tuple[float, dict | list | str | None] | None:
    """Вернуть (ts, payload) если запись моложе ttl, иначе None."""
    con = db()
    try:
        row = con.execute(
            f"SELECT ts, {payload_col} FROM {table} WHERE {key_col}=?", (key_val,)
        ).fetchone()
    finally:
        con.close()
    if not row:
        return None
    ts, raw = row
    if time.time() - ts > ttl:
        return None
    try:
        return ts, json.loads(raw)
    except (TypeError, ValueError):
        return ts, raw


def cache_get_any(table: str, key_col: str, key_val,
                  payload_col: str = "payload_json") -> tuple[float, dict | list | str | None] | None:
    """Вернуть запись независимо от TTL (для деградации)."""
    con = db()
    try:
        row = con.execute(
            f"SELECT ts, {payload_col} FROM {table} WHERE {key_col}=?", (key_val,)
        ).fetchone()
    finally:
        con.close()
    if not row:
        return None
    try:
        return row[0], json.loads(row[1])
    except (TypeError, ValueError):
        return row[0], row[1]


def cache_set(table: str, key_col: str, key_val,
              payload, extra: dict | None = None,
              payload_col: str = "payload_json") -> None:
    """Сохранить payload (JSON) + ts; extra — доп. колонки."""
    cols = [key_col, "ts", payload_col]
    vals = [key_val, time.time(),
            payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)]
    if extra:
        for k, v in extra.items():
            cols.append(k)
            vals.append(v)
    ph = ",".join("?" for _ in cols)
    upd = ",".join(f"{c}=excluded.{c}" for c in cols[1:])
    con = db()
    try:
        con.execute(
            f"INSERT INTO {table}({','.join(cols)}) VALUES({ph}) "
            f"ON CONFLICT({key_col}) DO UPDATE SET {upd}",
            vals,
        )
        con.commit()
    finally:
        con.close()


# ---------------- история цен ----------------

def record_price(nm: int, price_u: int | None, min_price_u: int | None) -> None:
    if not price_u and not min_price_u:
        return
    con = db()
    try:
        con.execute(
            "INSERT INTO price_history(nm, ts, price_u, min_price_u) VALUES(?,?,?,?)",
            (nm, time.time(), price_u, min_price_u),
        )
        con.commit()
    finally:
        con.close()


def last_own_prices(nm: int, limit: int = 20) -> list[tuple[float, int | None, int | None]]:
    """Последние записи своей истории по артикулу: [(ts, price_u, min_price_u)] (свежие первыми)."""
    con = db()
    try:
        rows = con.execute(
            "SELECT ts, price_u, min_price_u FROM price_history WHERE nm=? "
            "ORDER BY ts DESC LIMIT ?",
            (nm, limit),
        ).fetchall()
    finally:
        con.close()
    return rows


# ---------------- семантический слой: метки и история цен ----------------

def sem_label_get(key: str) -> tuple[float, str, str] | None:
    """Метка памяти решений: (ts, label, src) или None."""
    con = db()
    try:
        row = con.execute(
            "SELECT ts, label, src FROM sem_labels WHERE key=?", (key,)).fetchone()
    finally:
        con.close()
    return (float(row[0]), str(row[1]), str(row[2])) if row else None


def sem_label_set(key: str, label: str, src: str = "semantic") -> None:
    """Записать метку (src: human — не протухает; semantic/llm — с TTL)."""
    con = db()
    try:
        con.execute(
            "INSERT INTO sem_labels(key, ts, label, src) VALUES(?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET ts=excluded.ts, "
            "label=excluded.label, src=excluded.src",
            (key, time.time(), str(label), str(src)))
        con.commit()
    finally:
        con.close()


def record_price_obs(concept_key: str, platform: str,
                     prices: list | tuple | None) -> int:
    """Записать наблюдённые цены товара на площадке (не чаще раза в сутки
    на каждую пару товар+площадка+цена). Возвращает число вставок."""
    if not concept_key or not platform or not prices:
        return 0
    now = time.time()
    day_ago = now - 86400
    vals: list[int] = []
    for p in prices:
        try:
            v = int(p)
        except (TypeError, ValueError):
            continue
        if v > 0 and v not in vals:
            vals.append(v)
    if not vals:
        return 0
    added = 0
    con = db()
    try:
        for v in vals:
            row = con.execute(
                "SELECT 1 FROM price_obs WHERE concept_key=? AND platform=? "
                "AND price_u=? AND ts>=? LIMIT 1",
                (concept_key, platform, v, day_ago)).fetchone()
            if row:
                continue
            con.execute(
                "INSERT INTO price_obs(concept_key, platform, price_u, ts) "
                "VALUES(?,?,?,?)",
                (concept_key, platform, v, now))
            added += 1
        con.commit()
    finally:
        con.close()
    return added


def price_obs_stats(concept_key: str, platform: str | None = None,
                    days: int = 90) -> dict:
    """Статистика своей истории цен товара (за days дней):
    {n, median, min, max}; n=0 — истории нет."""
    if not concept_key:
        return {"n": 0}
    since = time.time() - max(1, int(days)) * 86400
    con = db()
    try:
        if platform:
            rows = con.execute(
                "SELECT price_u FROM price_obs WHERE concept_key=? "
                "AND platform=? AND ts>=?", (concept_key, platform, since)).fetchall()
        else:
            rows = con.execute(
                "SELECT price_u FROM price_obs WHERE concept_key=? AND ts>=?",
                (concept_key, since)).fetchall()
    finally:
        con.close()
    xs = sorted(int(r[0]) for r in rows if r and r[0])
    n = len(xs)
    if not n:
        return {"n": 0}
    mid = n // 2
    med = xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2.0
    return {"n": n, "median": float(med), "min": xs[0], "max": xs[-1]}


# ---------------- подписки (watch) ----------------

def watch_add(user_id: int, nm: int, base_price_u: int) -> bool:
    """True — новая подписка, False — уже была (обновляем базу)."""
    now = time.time()
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO watches(user_id, nm, base_price_u, last_price_u, created_ts, updated_ts) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id, nm) DO UPDATE SET "
            "base_price_u=excluded.base_price_u, last_price_u=excluded.last_price_u, "
            "updated_ts=excluded.updated_ts",
            (user_id, nm, base_price_u, base_price_u, now, now),
        )
        con.commit()
        return cur.lastrowid is not None
    finally:
        con.close()


def watch_list() -> list[dict]:
    con = db()
    try:
        rows = con.execute(
            "SELECT user_id, nm, base_price_u, last_price_u, drop_pct "
            "FROM watches"
        ).fetchall()
    finally:
        con.close()
    keys = ("user_id", "nm", "base_price_u", "last_price_u", "drop_pct")
    return [dict(zip(keys, r)) for r in rows]


def watch_update(user_id: int, nm: int, last_price_u: int) -> None:
    con = db()
    try:
        con.execute(
            "UPDATE watches SET last_price_u=?, updated_ts=? WHERE user_id=? AND nm=?",
            (last_price_u, time.time(), user_id, nm),
        )
        con.commit()
    finally:
        con.close()


def watch_remove(user_id: int, nm: int | None = None) -> int:
    con = db()
    try:
        if nm is None:
            cur = con.execute("DELETE FROM watches WHERE user_id=?", (user_id,))
        else:
            cur = con.execute("DELETE FROM watches WHERE user_id=? AND nm=?", (user_id, nm))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


# ---------------- подписки Ozon (аналогично WB) ----------------

def ozon_watch_add(user_id: int, sku: int, base_price_u: int) -> bool:
    now = time.time()
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO ozon_watches(user_id, sku, base_price_u, last_price_u, created_ts, updated_ts) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(user_id, sku) DO UPDATE SET "
            "base_price_u=excluded.base_price_u, last_price_u=excluded.last_price_u, "
            "updated_ts=excluded.updated_ts",
            (user_id, sku, base_price_u, base_price_u, now, now),
        )
        con.commit()
        return cur.lastrowid is not None
    finally:
        con.close()


def ozon_watch_list() -> list[dict]:
    con = db()
    try:
        rows = con.execute(
            "SELECT user_id, sku, base_price_u, last_price_u, drop_pct "
            "FROM ozon_watches"
        ).fetchall()
    finally:
        con.close()
    keys = ("user_id", "sku", "base_price_u", "last_price_u", "drop_pct")
    return [dict(zip(keys, r)) for r in rows]


def ozon_watch_update(user_id: int, sku: int, last_price_u: int) -> None:
    con = db()
    try:
        con.execute(
            "UPDATE ozon_watches SET last_price_u=?, updated_ts=? WHERE user_id=? AND sku=?",
            (last_price_u, time.time(), user_id, sku),
        )
        con.commit()
    finally:
        con.close()


def ozon_watch_remove(user_id: int, sku: int | None = None) -> int:
    con = db()
    try:
        if sku is None:
            cur = con.execute("DELETE FROM ozon_watches WHERE user_id=?", (user_id,))
        else:
            cur = con.execute("DELETE FROM ozon_watches WHERE user_id=? AND sku=?",
                              (user_id, sku))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


# ---------------- ссылки и подписки Авито ----------------

def avito_link_remember(item_id: int, url: str) -> None:
    """Запомнить ссылку объявления: callback кнопки несёт только item_id."""
    con = db()
    try:
        con.execute(
            "INSERT INTO avito_links(item_id, url, ts) VALUES(?,?,?) "
            "ON CONFLICT(item_id) DO UPDATE SET url=excluded.url, ts=excluded.ts",
            (item_id, url, time.time()))
        con.commit()
    finally:
        con.close()


def avito_link_get(item_id: int) -> str | None:
    con = db()
    try:
        row = con.execute("SELECT url FROM avito_links WHERE item_id=?",
                          (item_id,)).fetchone()
    finally:
        con.close()
    return row[0] if row else None


def yandex_link_remember(item_id: str, url: str) -> None:
    """Запомнить ссылку карточки Яндекса: callback кнопки несёт только id."""
    con = db()
    try:
        con.execute(
            "INSERT INTO yandex_links(item_id, url, ts) VALUES(?,?,?) "
            "ON CONFLICT(item_id) DO UPDATE SET url=excluded.url, ts=excluded.ts",
            (str(item_id), url, time.time()))
        con.commit()
    finally:
        con.close()


def yandex_link_get(item_id: str) -> str | None:
    con = db()
    try:
        row = con.execute("SELECT url FROM yandex_links WHERE item_id=?",
                          (str(item_id),)).fetchone()
    finally:
        con.close()
    return row[0] if row else None


def avito_watch_add(user_id: int, item_id: int, url: str,
                    base_price_u: int) -> bool:
    now = time.time()
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO avito_watches(user_id, item_id, url, base_price_u, "
            "last_price_u, created_ts, updated_ts) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(user_id, item_id) DO UPDATE SET url=excluded.url, "
            "base_price_u=excluded.base_price_u, last_price_u=excluded.last_price_u, "
            "updated_ts=excluded.updated_ts",
            (user_id, item_id, url, base_price_u, base_price_u, now, now))
        con.commit()
        return cur.lastrowid is not None
    finally:
        con.close()


def avito_watch_list() -> list[dict]:
    con = db()
    try:
        rows = con.execute(
            "SELECT user_id, item_id, url, base_price_u, last_price_u, "
            "drop_pct FROM avito_watches").fetchall()
    finally:
        con.close()
    keys = ("user_id", "item_id", "url", "base_price_u", "last_price_u",
            "drop_pct")
    return [dict(zip(keys, r)) for r in rows]


def avito_watch_get(user_id: int, item_id: int) -> dict | None:
    con = db()
    try:
        row = con.execute(
            "SELECT user_id, item_id, url, base_price_u, last_price_u, "
            "drop_pct FROM avito_watches WHERE user_id=? AND item_id=?",
            (user_id, item_id)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("user_id", "item_id", "url", "base_price_u", "last_price_u",
            "drop_pct")
    return dict(zip(keys, row))


def avito_watch_update(user_id: int, item_id: int, last_price_u: int) -> None:
    con = db()
    try:
        con.execute(
            "UPDATE avito_watches SET last_price_u=?, updated_ts=? "
            "WHERE user_id=? AND item_id=?",
            (last_price_u, time.time(), user_id, item_id))
        con.commit()
    finally:
        con.close()


def avito_watch_remove(user_id: int, item_id: int | None = None) -> int:
    con = db()
    try:
        if item_id is None:
            cur = con.execute("DELETE FROM avito_watches WHERE user_id=?",
                              (user_id,))
        else:
            cur = con.execute(
                "DELETE FROM avito_watches WHERE user_id=? AND item_id=?",
                (user_id, item_id))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


# ---------------- подписки Яндекс Маркета ----------------

def yandex_watch_add(user_id: int, item_id: str, url: str,
                     base_price_u: int) -> bool:
    now = time.time()
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO yandex_watches(user_id, item_id, url, base_price_u, "
            "last_price_u, created_ts, updated_ts) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(user_id, item_id) DO UPDATE SET url=excluded.url, "
            "base_price_u=excluded.base_price_u, last_price_u=excluded.last_price_u, "
            "updated_ts=excluded.updated_ts",
            (user_id, str(item_id), url, base_price_u, base_price_u, now, now))
        con.commit()
        return cur.lastrowid is not None
    finally:
        con.close()


def yandex_watch_list() -> list[dict]:
    con = db()
    try:
        rows = con.execute(
            "SELECT user_id, item_id, url, base_price_u, last_price_u, "
            "drop_pct FROM yandex_watches").fetchall()
    finally:
        con.close()
    keys = ("user_id", "item_id", "url", "base_price_u", "last_price_u",
            "drop_pct")
    return [dict(zip(keys, r)) for r in rows]


def yandex_watch_get(user_id: int, item_id: str) -> dict | None:
    con = db()
    try:
        row = con.execute(
            "SELECT user_id, item_id, url, base_price_u, last_price_u, "
            "drop_pct FROM yandex_watches WHERE user_id=? AND item_id=?",
            (user_id, str(item_id))).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("user_id", "item_id", "url", "base_price_u", "last_price_u",
            "drop_pct")
    return dict(zip(keys, row))


def yandex_watch_update(user_id: int, item_id: str,
                        last_price_u: int) -> None:
    con = db()
    try:
        con.execute(
            "UPDATE yandex_watches SET last_price_u=?, updated_ts=? "
            "WHERE user_id=? AND item_id=?",
            (last_price_u, time.time(), user_id, str(item_id)))
        con.commit()
    finally:
        con.close()


def yandex_watch_remove(user_id: int, item_id: str | None = None) -> int:
    con = db()
    try:
        if item_id is None:
            cur = con.execute("DELETE FROM yandex_watches WHERE user_id=?",
                              (user_id,))
        else:
            cur = con.execute(
                "DELETE FROM yandex_watches WHERE user_id=? AND item_id=?",
                (user_id, str(item_id)))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


# ---------------- тарифы отслеживания ----------------

def tariff_get(user_id: int) -> dict | None:
    """Активный тариф пользователя или None (бесплатный)."""
    con = db()
    try:
        row = con.execute(
            "SELECT plan, stars, paid_ts, expires_ts FROM tariffs WHERE user_id=?",
            (user_id,)).fetchone()
    finally:
        con.close()
    if not row or row[3] < time.time():
        return None
    return {"plan": row[0], "stars": row[1],
            "paid_ts": row[2], "expires_ts": row[3]}


def bonus_slots_get(user_id: int) -> int:
    """Бонусные слоты отслеживания (рефералы): +1 к лимиту за друга."""
    con = db()
    try:
        row = con.execute(
            "SELECT bonus_slots FROM user_stats WHERE user_id=?",
            (int(user_id),)).fetchone()
    finally:
        con.close()
    return int(row[0] or 0) if row else 0


def tariff_limit(user_id: int) -> int:
    """Лимит отслеживаний: 0 — безлимит, иначе число. Без тарифа — free-лимит.
    22.12.2026: бонусные слоты (рефералы) прибавляются к платному/бесплатному
    лимиту; безлимит (0) бонусом не становится."""
    row = tariff_get(user_id)
    if not row:
        base = int(config.TARIFF_FREE_LIMIT)
    elif row["plan"] == "unlim":
        return 0
    elif row["plan"] == "pro5":
        base = int(config.TARIFF_PRO5_LIMIT)
    else:
        base = int(config.TARIFF_FREE_LIMIT)
    if base <= 0:
        return 0
    return base + bonus_slots_get(user_id)


def tariff_watch_count(user_id: int) -> int:
    """Сколько всего отслеживаний у пользователя (все площадки вместе)."""
    con = db()
    try:
        n = 0
        for table in ("watches", "ozon_watches", "avito_watches",
                      "yandex_watches"):
            n += con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE user_id=?",
                (user_id,)).fetchone()[0]
    finally:
        con.close()
    return n


def tariff_can_watch(user_id: int) -> tuple[int, int | None]:
    """(занято, лимит). Лимит None или занято < лимит — можно добавлять;
    лимит 0 (безлимит) тоже можно."""
    used = tariff_watch_count(user_id)
    limit = tariff_limit(user_id)
    if limit == 0 or used < limit:
        return used, None
    return used, limit


# ---------------- фото CDN WB (vol → basket-хост) ----------------

def wb_photo_host_get(vol: int) -> int | None:
    con = db()
    try:
        row = con.execute("SELECT host FROM wb_photo_hosts WHERE vol=?",
                          (vol,)).fetchone()
    finally:
        con.close()
    return int(row[0]) if row else None


def wb_photo_host_set(vol: int, host: int) -> None:
    con = db()
    try:
        con.execute(
            "INSERT INTO wb_photo_hosts(vol, host, ts) VALUES(?,?,?) "
            "ON CONFLICT(vol) DO UPDATE SET host=excluded.host, ts=excluded.ts",
            (vol, host, time.time()))
        con.commit()
    finally:
        con.close()


def wb_photo_host_nearest(vol: int) -> int | None:
    """Хост ближайшего известного vol (маппинг basket примерно монотонный)."""
    con = db()
    try:
        row = con.execute(
            "SELECT host FROM wb_photo_hosts ORDER BY ABS(vol-?) LIMIT 1",
            (vol,)).fetchone()
    finally:
        con.close()
    return int(row[0]) if row else None


def tariff_apply(user_id: int, plan: str, stars: int,
                 days: int | None = None) -> dict:
    """Активировать/продлить тариф (+days дней к текущему сроку или от сейчас)."""
    days = config.TARIFF_DAYS if days is None else days
    now = time.time()
    cur = tariff_get(user_id)
    base = max(now, float(cur["expires_ts"])) if cur else now
    expires = base + days * 86400
    con = db()
    try:
        con.execute(
            "INSERT INTO tariffs(user_id, plan, stars, paid_ts, expires_ts) "
            "VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "plan=excluded.plan, stars=excluded.stars, paid_ts=excluded.paid_ts, "
            "expires_ts=excluded.expires_ts",
            (user_id, plan, stars, now, expires))
        con.commit()
    finally:
        con.close()
    return {"plan": plan, "stars": stars, "paid_ts": now, "expires_ts": expires}


# ---------------- платежи Т-Банка ----------------

def tbank_pay_add(payment_id: int, user_id: int, plan: str,
                  amount_k: int) -> None:
    con = db()
    try:
        con.execute(
            "INSERT OR REPLACE INTO tbank_payments"
            "(payment_id, user_id, plan, amount_k, status, ts) "
            "VALUES(?,?,?,?,?,?)",
            (int(payment_id), user_id, plan, int(amount_k), "NEW",
             time.time()))
        con.commit()
    finally:
        con.close()


def tbank_pay_get(payment_id: int) -> dict | None:
    con = db()
    try:
        row = con.execute(
            "SELECT payment_id, user_id, plan, amount_k, status, ts "
            "FROM tbank_payments WHERE payment_id=?",
            (int(payment_id),)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    return {"payment_id": row[0], "user_id": row[1], "plan": row[2],
            "amount_k": row[3], "status": row[4], "ts": row[5]}


def tbank_pay_set_status(payment_id: int, status: str) -> None:
    con = db()
    try:
        con.execute("UPDATE tbank_payments SET status=? WHERE payment_id=?",
                    (status, int(payment_id)))
        con.commit()
    finally:
        con.close()


# ---------------- настройки пользователя (город) ----------------

def user_city_get(user_id: int) -> str | None:
    con = db()
    try:
        row = con.execute("SELECT city FROM user_prefs WHERE user_id=?",
                          (user_id,)).fetchone()
    finally:
        con.close()
    return (row[0] or None) if row else None


def user_city_set(user_id: int, city: str) -> None:
    con = db()
    try:
        con.execute(
            "INSERT INTO user_prefs(user_id, city, city_asked) VALUES(?,?,0) "
            "ON CONFLICT(user_id) DO UPDATE SET city=excluded.city, "
            "city_asked=0",
            (user_id, city.strip()[:40]))
        con.commit()
    finally:
        con.close()


def user_city_asked(user_id: int) -> bool:
    """Вопрос о городе задан и ждёт ответа (ещё не отвечен)."""
    con = db()
    try:
        row = con.execute(
            "SELECT city_asked, city FROM user_prefs WHERE user_id=?",
            (user_id,)).fetchone()
    finally:
        con.close()
    return bool(row) and bool(row[0]) and not row[1]


def user_city_ask_set(user_id: int) -> None:
    con = db()
    try:
        con.execute(
            "INSERT INTO user_prefs(user_id, city, city_asked) VALUES(?,NULL,1) "
            "ON CONFLICT(user_id) DO UPDATE SET city_asked=1",
            (user_id,))
        con.commit()
    finally:
        con.close()


def user_city_ask_clear(user_id: int) -> None:
    con = db()
    try:
        con.execute(
            "INSERT INTO user_prefs(user_id, city, city_asked) "
            "VALUES(?,NULL,0) ON CONFLICT(user_id) DO UPDATE SET city_asked=0",
            (user_id,))
        con.commit()
    finally:
        con.close()


# ---------------- порог снижения цены (watch-уведомления, 16.12.2026) ----------------

def user_drop_pct_get(user_id: int) -> float:
    """Порог снижения цены для уведомлений, %; NULL — стандарт из config."""
    con = db()
    try:
        row = con.execute(
            "SELECT watch_drop_pct FROM user_prefs WHERE user_id=?",
            (user_id,)).fetchone()
    finally:
        con.close()
    if row and row[0] is not None:
        return float(row[0])
    return float(config.WATCH_DROP_PCT)


def user_drop_pct_set(user_id: int, pct: float | None) -> None:
    """Сохраняет персональный порог; None — вернуть стандартный."""
    con = db()
    try:
        con.execute(
            "INSERT INTO user_prefs(user_id, watch_drop_pct) VALUES(?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "watch_drop_pct=excluded.watch_drop_pct",
            (user_id, None if pct is None else float(pct)))
        con.commit()
    finally:
        con.close()


# таблица/колонка/тип id для порога конкретной подписки
WATCH_ID_TABLES = {
    "wb": ("watches", "nm", int),
    "ozon": ("ozon_watches", "sku", int),
    "avito": ("avito_watches", "item_id", int),
    "yandex": ("yandex_watches", "item_id", str),
}


def watch_drop_pct_set(user_id: int, platform: str, item_id,
                       pct: float | None) -> int:
    """Порог конкретной подписки; None — вернуть общий порог пользователя.

    Возвращает число изменённых подписок (0 — подписка не найдена).
    """
    table, col, cast = WATCH_ID_TABLES[platform]
    value = cast(item_id)
    con = db()
    try:
        cur = con.execute(
            "UPDATE %s SET drop_pct=? WHERE user_id=? AND %s=?" % (table, col),
            (None if pct is None else float(pct), user_id, value))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


# ---------------- платёжные предпочтения (e-mail для чека) ----------------

def pay_prefs_get(user_id: int) -> dict:
    con = db()
    try:
        row = con.execute(
            "SELECT email, pending_plan, pending_method "
            "FROM user_pay_prefs WHERE user_id=?",
            (user_id,)).fetchone()
    finally:
        con.close()
    if not row:
        return {"email": None, "pending_plan": None,
                "pending_method": "sbp"}
    return {"email": row[0] or None, "pending_plan": row[1] or None,
            "pending_method": row[2] or "sbp"}


def pay_email_set(user_id: int, email: str) -> None:
    con = db()
    try:
        con.execute(
            "INSERT INTO user_pay_prefs(user_id, email, ts) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET email=excluded.email, "
            "ts=excluded.ts",
            (user_id, email.strip()[:64], time.time()))
        con.commit()
    finally:
        con.close()


def pay_pending_set(user_id: int, plan: str, method: str = "sbp") -> None:
    con = db()
    try:
        con.execute(
            "INSERT INTO user_pay_prefs(user_id, pending_plan, "
            "pending_method, ts) VALUES(?,?,?,?) ON CONFLICT(user_id) "
            "DO UPDATE SET pending_plan=excluded.pending_plan, "
            "pending_method=excluded.pending_method, ts=excluded.ts",
            (user_id, plan, method, time.time()))
        con.commit()
    finally:
        con.close()


def pay_pending_clear(user_id: int) -> None:
    con = db()
    try:
        con.execute(
            "INSERT INTO user_pay_prefs(user_id, pending_plan, "
            "pending_method, ts) VALUES(?,NULL,NULL,?) "
            "ON CONFLICT(user_id) DO UPDATE SET pending_plan=NULL, "
            "pending_method=NULL, ts=excluded.ts",
            (user_id, time.time()))
        con.commit()
    finally:
        con.close()


# ---------------- ожидания текстового ввода (17.12.2026) ----------------

def pending_input_set(user_id: int, kind: str, platform: str | None = None,
                      item_id: str | None = None) -> None:
    """Запомнить, что ждём от пользователя текст (kind: 'pct' | 'city')."""
    con = db()
    try:
        con.execute(
            "INSERT INTO pending_inputs(user_id, kind, platform, item_id, ts) "
            "VALUES(?,?,?,?,?) ON CONFLICT(user_id, kind) DO UPDATE SET "
            "platform=excluded.platform, item_id=excluded.item_id, "
            "ts=excluded.ts",
            (user_id, kind, platform,
             None if item_id is None else str(item_id), time.time()))
        con.commit()
    finally:
        con.close()


def pending_input_get(user_id: int, kind: str) -> dict | None:
    """Ожидание ввода: {"platform", "id", "ts"} или None (TTL проверяет bot)."""
    con = db()
    try:
        row = con.execute(
            "SELECT platform, item_id, ts FROM pending_inputs "
            "WHERE user_id=? AND kind=?",
            (user_id, kind)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    return {"platform": row[0], "id": row[1], "ts": float(row[2])}


def pending_input_clear(user_id: int, kind: str) -> None:
    con = db()
    try:
        con.execute(
            "DELETE FROM pending_inputs WHERE user_id=? AND kind=?",
            (user_id, kind))
        con.commit()
    finally:
        con.close()


# ---------------- статистика пользования (события) ----------------

def event_log(user_id: int | None, event: str, platform: str | None = None,
              city: str | None = None, method: str | None = None,
              payload: str | None = None) -> None:
    """Записать одно событие для /stats. НИКОГДА не бросает исключений —
    статистика не должна ронять хендлеры."""
    try:
        con = db()
        try:
            con.execute(
                "INSERT INTO events(ts, user_id, event, platform, city, "
                "method, payload) VALUES(?,?,?,?,?,?,?)",
                (int(time.time()), user_id, event, platform, city, method,
                 payload))
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        pass


def _events_since(days: int) -> int:
    """Unix-граница периода «последние N дней»."""
    return int(time.time()) - int(days) * 86400


# ---------------- шеринг выгоды и рефералы (22.12.2026) ----------------

def share_add(user_id: int, name: str, source_platform: str | None,
              source_url: str, source_price_u: int | None,
              best_platform: str | None, best_label: str,
              best_price_u: int | None, best_url: str,
              save_u: int, pct: int) -> int:
    """Сохранить снимок выгодного сравнения для deep-link share_<id>."""
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO shares(ts, user_id, name, source_platform, "
            "source_url, source_price_u, best_platform, best_label, "
            "best_price_u, best_url, save_u, pct) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), int(user_id), (name or "")[:200],
             source_platform or "", (source_url or "")[:1000],
             source_price_u, best_platform or "", best_label or "",
             best_price_u, (best_url or "")[:1000], int(save_u or 0),
             int(pct or 0)))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def share_get(share_id: int) -> dict | None:
    con = db()
    try:
        row = con.execute(
            "SELECT id, ts, user_id, name, source_platform, source_url, "
            "source_price_u, best_platform, best_label, best_price_u, "
            "best_url, save_u, pct FROM shares WHERE id=?",
            (int(share_id),)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("id", "ts", "user_id", "name", "source_platform", "source_url",
            "source_price_u", "best_platform", "best_label", "best_price_u",
            "best_url", "save_u", "pct")
    return dict(zip(keys, row))


def user_stats_get(user_id: int) -> dict:
    """Личные счётчики: экономия, приглашения, бонусные слоты."""
    con = db()
    try:
        row = con.execute(
            "SELECT saved_u, save_count, invites, invites_ok, bonus_slots "
            "FROM user_stats WHERE user_id=?", (int(user_id),)).fetchone()
    finally:
        con.close()
    if not row:
        return {"saved_u": 0, "save_count": 0, "invites": 0,
                "invites_ok": 0, "bonus_slots": 0}
    return {"saved_u": int(row[0] or 0), "save_count": int(row[1] or 0),
            "invites": int(row[2] or 0), "invites_ok": int(row[3] or 0),
            "bonus_slots": int(row[4] or 0)}


def user_saving_add(user_id: int | None, save_u: int) -> None:
    """Учесть личную экономию пользователя (рекомендация дешевле источника)."""
    if not user_id or not save_u or int(save_u) <= 0:
        return
    now = time.time()
    con = db()
    try:
        con.execute(
            "INSERT INTO user_stats(user_id, saved_u, save_count, ts) "
            "VALUES(?,?,1,?) ON CONFLICT(user_id) DO UPDATE SET "
            "saved_u=user_stats.saved_u+excluded.saved_u, "
            "save_count=user_stats.save_count+1, ts=excluded.ts",
            (int(user_id), int(save_u), now))
        con.commit()
    finally:
        con.close()


def referral_register(user_id: int | None, referrer_id: int | None) -> bool:
    """Записать реферальную связь. Только новый пользователь и только если
    пригласивший уже пользовался ботом (есть событие start). Повторно/себе —
    False. Награда здесь НЕ начисляется (после первого сравнения)."""
    try:
        uid, ref = int(user_id or 0), int(referrer_id or 0)
    except (TypeError, ValueError):
        return False
    if not uid or not ref or uid == ref:
        return False
    con = db()
    try:
        if con.execute("SELECT 1 FROM events WHERE user_id=? LIMIT 1",
                       (ref,)).fetchone() is None:
            return False
        if con.execute("SELECT 1 FROM events WHERE user_id=? LIMIT 1",
                       (uid,)).fetchone() is not None:
            return False
        if con.execute("SELECT 1 FROM referrals WHERE user_id=?",
                       (uid,)).fetchone() is not None:
            return False
        con.execute(
            "INSERT INTO referrals(user_id, referrer_id, ts, rewarded) "
            "VALUES(?,?,?,0)", (uid, ref, time.time()))
        con.execute(
            "INSERT INTO user_stats(user_id, invites, ts) VALUES(?,1,?) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "invites=user_stats.invites+1, ts=excluded.ts",
            (ref, time.time()))
        con.commit()
    finally:
        con.close()
    event_log(uid, "ref_start", payload=str(ref))
    event_log(ref, "invite", payload=str(uid))
    return True


def referral_reward(user_id: int | None) -> int | None:
    """Первое успешное сравнение приглашённого: +1 бонусный слот обоим.
    Идемпотентно (rewarded=0 → 1 атомарно). Возвращает referrer_id или None."""
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return None
    if not uid:
        return None
    now = time.time()
    con = db()
    try:
        row = con.execute(
            "SELECT referrer_id, rewarded FROM referrals WHERE user_id=?",
            (uid,)).fetchone()
        if not row or int(row[1] or 0):
            return None
        ref = int(row[0])
        cur = con.execute(
            "UPDATE referrals SET rewarded=1, rewarded_ts=? "
            "WHERE user_id=? AND rewarded=0", (now, uid))
        if cur.rowcount != 1:
            con.rollback()
            return None
        bonus = max(1, int(getattr(config, "REF_BONUS_SLOTS", 1)))
        for target, ok_inc in ((uid, 0), (ref, 1)):
            con.execute(
                "INSERT INTO user_stats(user_id, invites_ok, bonus_slots, ts) "
                "VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
                "invites_ok=user_stats.invites_ok+excluded.invites_ok, "
                "bonus_slots=user_stats.bonus_slots+excluded.bonus_slots, "
                "ts=excluded.ts",
                (target, ok_inc, bonus, now))
        con.commit()
    finally:
        con.close()
    event_log(uid, "ref_bonus", payload=str(ref))
    event_log(ref, "ref_bonus", payload=str(uid))
    return ref


def stats_period(days: int) -> dict:
    """Уникальные пользователи, всего событий и счётчики по типам за период."""
    since = _events_since(days)
    con = db()
    try:
        users, total = con.execute(
            "SELECT COUNT(DISTINCT user_id), COUNT(*) FROM events "
            "WHERE ts>=?", (since,)).fetchone()
        by_event = dict(con.execute(
            "SELECT event, COUNT(*) FROM events WHERE ts>=? "
            "GROUP BY event", (since,)).fetchall())
    finally:
        con.close()
    return {"users": users or 0, "events": total or 0,
            "by_event": by_event}


def stats_dau(days: int = 7) -> float:
    """DAU: среднее дневных уникальных пользователей за последние N дней."""
    con = db()
    try:
        rows = con.execute(
            "SELECT COUNT(DISTINCT user_id) FROM events "
            "WHERE ts>=? GROUP BY ts/86400", (_events_since(days),)
        ).fetchall()
    finally:
        con.close()
    if not rows:
        return 0.0
    return round(sum(r[0] for r in rows) / len(rows), 2)


def stats_wau(days: int = 7) -> int:
    """WAU: уникальные пользователи за последние N дней."""
    con = db()
    try:
        row = con.execute(
            "SELECT COUNT(DISTINCT user_id) FROM events WHERE ts>=?",
            (_events_since(days),)).fetchone()
    finally:
        con.close()
    return row[0] or 0


FUNNEL_EVENTS = ("start", "card", "compare", "watch_add", "pay_start",
                 "pay_ok")


def stats_funnel(days: int = 30) -> dict:
    """Воронка start → card → compare → watch_add → pay_start → pay_ok."""
    since = _events_since(days)
    con = db()
    try:
        rows = dict(con.execute(
            "SELECT event, COUNT(*) FROM events WHERE ts>=? AND event IN ("
            + ",".join("?" * len(FUNNEL_EVENTS)) + ") GROUP BY event",
            (since, *FUNNEL_EVENTS)).fetchall())
    finally:
        con.close()
    return {e: rows.get(e, 0) for e in FUNNEL_EVENTS}


def stats_platforms(days: int = 30) -> dict:
    """Разрез по площадкам (wb/ozon/avito/yandex): события и уникальные
    пользователи за период."""
    since = _events_since(days)
    con = db()
    try:
        rows = con.execute(
            "SELECT platform, COUNT(*), COUNT(DISTINCT user_id) FROM events "
            "WHERE ts>=? AND platform IS NOT NULL AND platform<>'' "
            "GROUP BY platform", (since,)).fetchall()
    finally:
        con.close()
    return {r[0]: {"events": r[1], "users": r[2]} for r in rows}


def stats_cities(limit: int = 10, days: int = 30) -> list:
    """Топ-N городов по числу уникальных пользователей (город не пустой)."""
    con = db()
    try:
        rows = con.execute(
            "SELECT city, COUNT(DISTINCT user_id) AS u FROM events "
            "WHERE ts>=? AND city IS NOT NULL AND TRIM(city)<>'' "
            "GROUP BY city ORDER BY u DESC, city ASC LIMIT ?",
            (_events_since(days), int(limit))).fetchall()
    finally:
        con.close()
    return [(r[0], r[1]) for r in rows]


def prune_events(keep_days: int) -> None:
    """Удалить события старше keep_days дней. Не бросает исключений."""
    try:
        con = db()
        try:
            con.execute("DELETE FROM events WHERE ts<?",
                        (_events_since(keep_days),))
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        pass


# ---------------- настройки времени выполнения (веб-панель) ----------------

def setting_get(key: str, default=None):
    """Значение настройки из app_settings (JSON) или default."""
    try:
        con = db()
        try:
            row = con.execute(
                "SELECT value_json FROM app_settings WHERE key=?",
                (str(key),)).fetchone()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return default
    if not row:
        return default
    try:
        return json.loads(row[0])
    except (TypeError, ValueError):
        return default


def setting_set(key: str, value) -> None:
    """Сохранить настройку (JSON-сериализуемое значение)."""
    con = db()
    try:
        con.execute(
            "INSERT INTO app_settings(key, value_json, ts) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
            "ts=excluded.ts",
            (str(key), json.dumps(value, ensure_ascii=False), time.time()))
        con.commit()
    finally:
        con.close()


def setting_delete(key: str) -> None:
    con = db()
    try:
        con.execute("DELETE FROM app_settings WHERE key=?", (str(key),))
        con.commit()
    finally:
        con.close()


def settings_prefix(prefix: str) -> dict:
    """Все настройки с ключом, начинающимся с prefix: {key: value}."""
    try:
        con = db()
        try:
            rows = con.execute(
                "SELECT key, value_json FROM app_settings "
                "WHERE key LIKE ? ESCAPE '\\'",
                (str(prefix).replace("\\", "\\\\").replace("%", "\\%")
                 .replace("_", "\\_") + "%",)).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for k, raw in rows:
        try:
            out[k] = json.loads(raw)
        except (TypeError, ValueError):
            pass
    return out


def _count(con, table: str) -> int:
    try:
        return int(con.execute("SELECT COUNT(*) FROM %s" % table).fetchone()[0] or 0)
    except Exception:  # noqa: BLE001
        return 0


def analytics_overview(days: int = 30) -> dict:
    """Сводка для веб-панели: события по дням/типам, площадки, воронка,
    города, подписки, тарифы, платежи, семантический слой, кеши."""
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415
    days = max(1, min(int(days or 30), 365))
    now = time.time()
    since = int(now) - days * 86400
    msk = timezone(timedelta(hours=3))

    def _day_label(d: int) -> str:
        return datetime.fromtimestamp(d * 86400, msk).strftime("%d.%m")

    series = []
    by_event: dict = {}
    plats: dict = {}
    cities: list = []
    funnel: dict = {}
    recent: list = []
    totals = {"events": 0, "users": 0, "events_all": 0, "users_all": 0}
    watchers: dict = {}
    tariffs: dict = {}
    payments: dict = {}
    sem = {}
    caches = {}
    con = db()
    try:
        totals["events_all"] = _count(con, "events")
        try:
            totals["users_all"] = int(con.execute(
                "SELECT COUNT(DISTINCT user_id) FROM events "
                "WHERE user_id IS NOT NULL").fetchone()[0] or 0)
        except Exception:  # noqa: BLE001
            totals["users_all"] = 0
        totals["events"] = int(con.execute(
            "SELECT COUNT(*) FROM events WHERE ts>=?", (since,)).fetchone()[0] or 0)
        totals["users"] = int(con.execute(
            "SELECT COUNT(DISTINCT user_id) FROM events "
            "WHERE ts>=? AND user_id IS NOT NULL", (since,)).fetchone()[0] or 0)
        per_day = {}
        for d, cnt, usr in con.execute(
                "SELECT (ts+10800)/86400 AS d, COUNT(*), "
                "COUNT(DISTINCT user_id) FROM events WHERE ts>=? "
                "GROUP BY d", (since + 10800,)).fetchall():
            per_day[int(d)] = (int(cnt), int(usr or 0))
        start_day = int((since + 10800) // 86400)
        end_day = int((int(now) + 10800) // 86400)
        for d in range(start_day, end_day + 1):
            cnt, usr = per_day.get(d, (0, 0))
            series.append({"day": _day_label(d), "events": cnt, "users": usr})
        by_event = dict(con.execute(
            "SELECT event, COUNT(*) FROM events WHERE ts>=? "
            "GROUP BY event ORDER BY 2 DESC", (since,)).fetchall())
        for p, ev, us in con.execute(
                "SELECT platform, COUNT(*), COUNT(DISTINCT user_id) FROM events "
                "WHERE ts>=? AND platform IS NOT NULL AND platform<>'' "
                "GROUP BY platform ORDER BY 2 DESC", (since,)).fetchall():
            plats[p] = {"events": int(ev), "users": int(us or 0)}
        cities = [[c, int(u)] for c, u in con.execute(
            "SELECT city, COUNT(DISTINCT user_id) AS u FROM events "
            "WHERE ts>=? AND city IS NOT NULL AND TRIM(city)<>'' "
            "GROUP BY city ORDER BY u DESC, city ASC LIMIT 10",
            (since,)).fetchall()]
        fe = dict(con.execute(
            "SELECT event, COUNT(*) FROM events WHERE ts>=? AND event IN ("
            + ",".join("?" * len(FUNNEL_EVENTS)) + ") GROUP BY event",
            (since, *FUNNEL_EVENTS)).fetchall())
        funnel = {e: int(fe.get(e, 0)) for e in FUNNEL_EVENTS}
        recent = [[int(r[0]), r[1], r[2], r[3], r[4]] for r in con.execute(
            "SELECT ts, user_id, event, platform, method FROM events "
            "ORDER BY id DESC LIMIT 40").fetchall()]
        for p, table in (("wb", "watches"), ("ozon", "ozon_watches"),
                         ("avito", "avito_watches"), ("yandex", "yandex_watches")):
            try:
                n, u = con.execute(
                    "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM %s" % table
                ).fetchone()
            except Exception:  # noqa: BLE001
                n, u = 0, 0
            watchers[p] = {"count": int(n or 0), "users": int(u or 0)}
        try:
            act = con.execute(
                "SELECT plan, COUNT(*), COALESCE(SUM(stars),0) FROM tariffs "
                "WHERE expires_ts>? GROUP BY plan", (now,)).fetchall()
        except Exception:  # noqa: BLE001
            act = []
        tariffs = {"active": int(sum(r[1] for r in act)),
                   "by_plan": {r[0]: {"count": int(r[1]), "stars": int(r[2])}
                               for r in act}}
        try:
            pays = con.execute(
                "SELECT status, COUNT(*), COALESCE(SUM(amount_k),0) "
                "FROM tbank_payments GROUP BY status").fetchall()
        except Exception:  # noqa: BLE001
            pays = []
        payments = {r[0]: {"count": int(r[1]), "amount_u": int(r[2])}
                    for r in pays}
        try:
            labels = dict(con.execute(
                "SELECT src, COUNT(*) FROM sem_labels GROUP BY src").fetchall())
        except Exception:  # noqa: BLE001
            labels = {}
        try:
            concepts, obs = con.execute(
                "SELECT COUNT(DISTINCT concept_key), COUNT(*) FROM price_obs"
            ).fetchone()
        except Exception:  # noqa: BLE001
            concepts, obs = 0, 0
        sem = {"cards": _count(con, "sem_cards"),
               "labels": int(sum(labels.values())),
               "labels_by_src": {k: int(v) for k, v in labels.items()},
               "price_obs": int(obs or 0),
               "price_concepts": int(concepts or 0)}
        caches = {t: _count(con, t) for t in (
            "card_cache", "search_cache", "dup_cache", "ozon_card_cache",
            "ozon_search_cache", "avito_item_cache", "avito_search_cache",
            "yandex_item_cache", "yandex_search_cache", "reviews_cache")}
    finally:
        con.close()
    try:
        db_size = config.DB_FILE.stat().st_size
    except OSError:
        db_size = 0
    return {
        "days": days,
        "generated_ts": int(now),
        "totals": totals,
        "series": series,
        "by_event": {k: int(v) for k, v in by_event.items()},
        "platforms": plats,
        "cities": cities,
        "funnel": funnel,
        "recent": recent,
        "watches": watchers,
        "tariffs": tariffs,
        "payments": payments,
        "semantic": sem,
        "caches": caches,
        "db_size": int(db_size),
    }
