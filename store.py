# -*- coding: utf-8 -*-
"""Хранилище: token.json (атомарная запись) + SQLite-кеш cache.db + флаг-очередь."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

import config

log = logging.getLogger(__name__)

_lock = threading.RLock()

# R4 (22.12.2026): потерянные записи в SQLite не глотаем молча — каждый
# молчаливый except вокруг db WRITE логируется и считается; счётчик
# store_lost_writes() отдаётся в /health. Чтения остаются тихими.
_store_lost_writes: int = 0


def _write_lost(op: str) -> None:
    global _store_lost_writes
    _store_lost_writes += 1
    log.warning("store write lost: %s", op)


def store_lost_writes() -> int:
    """Число потерянных (не записанных) db-операций с момента старта."""
    return _store_lost_writes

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
-- 23.12.2026: кэш реферальных ссылок Яндекс Маркета (ym_partner.py).
CREATE TABLE IF NOT EXISTS ym_partner_cache(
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
-- 25.12.2026 (M6): покрывающий индекс с price_u — дедуп-выборки по цене.
CREATE INDEX IF NOT EXISTS idx_price_obs_pu ON price_obs(concept_key, platform, price_u, ts);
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
-- P1/P2 (22.12.2026): кэш офферов по 4 площадкам, стадийные тайминги,
-- фидбек пользователей, дневные агрегаты (retention).
CREATE TABLE IF NOT EXISTS offers_cache(
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    payload_json TEXT
);
-- S1 (22.12.2026): кэш вердиктов мэтчинга «тот же товар» — ключ включает
-- канон-тайтлы пары + версию промпта/порогов, вердикт same/other, TTL
-- MATCH_CACHE_TTL_DAYS (по умолчанию 7 дней).
CREATE TABLE IF NOT EXISTS match_cache(
    key TEXT PRIMARY KEY,
    verdict TEXT,
    ts REAL
);
CREATE TABLE IF NOT EXISTS stage_timings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    user_id INTEGER,
    stage TEXT NOT NULL,
    ms REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stage_ts ON stage_timings(stage, ts);
-- R3 (22.12.2026): метрики площадок (offers per-platform): pid=platform,
-- ms=длительность, ok=успех сбора; агрегаты p50/p90/err_share в /health.
CREATE TABLE IF NOT EXISTS platform_metrics(
    pid TEXT NOT NULL,
    ts REAL NOT NULL,
    ms REAL NOT NULL,
    ok INT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pm_pid_ts ON platform_metrics(pid, ts);
CREATE TABLE IF NOT EXISTS feedback(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    user_id INTEGER,
    verdict TEXT NOT NULL,
    name TEXT,
    cand TEXT,
    platform TEXT,
    price_u INTEGER,
    variant TEXT,
    delta_pct REAL
);
CREATE INDEX IF NOT EXISTS idx_feedback_ts ON feedback(ts);
-- idx_feedback_status создаётся в init_db после миграции колонки status
-- (в базовой схеме feedback колонки status нет).
CREATE TABLE IF NOT EXISTS day_stats(
    day INTEGER NOT NULL,
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    PRIMARY KEY (day, metric)
);
-- 23.12.2026 (growth strategy): атрибуция источников/кампаний, учёт показов
-- партнёрских ссылок, контент-посты, SEO-поиски, эксперименты.
CREATE TABLE IF NOT EXISTS campaigns(
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'ad',
    channel TEXT NOT NULL DEFAULT '',
    cost_u INTEGER NOT NULL DEFAULT 0,
    budget_u INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    note TEXT NOT NULL DEFAULT '',
    started_ts REAL NOT NULL,
    updated_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS outbound_clicks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    user_id INTEGER,
    platform TEXT,
    sku TEXT,
    url TEXT,
    campaign TEXT,
    context TEXT
);
CREATE INDEX IF NOT EXISTS idx_clicks_ts ON outbound_clicks(ts, platform);
CREATE TABLE IF NOT EXISTS feedback_clusters(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'other',
    priority INTEGER NOT NULL DEFAULT 3,
    count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',
    sample_json TEXT
);
CREATE TABLE IF NOT EXISTS feedback_tasks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    updated_ts REAL NOT NULL,
    cluster_id INTEGER,
    title TEXT NOT NULL,
    spec_text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'new',
    commit_hash TEXT NOT NULL DEFAULT '',
    agent TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS content_posts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL DEFAULT 'deals',
    title TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    payload_json TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    channel TEXT NOT NULL DEFAULT '',
    published_ts REAL,
    error TEXT NOT NULL DEFAULT ''
);
-- 25.12.2026 (M1): горячий WHERE/GROUP BY по status (панель, RSS, дайджест).
CREATE INDEX IF NOT EXISTS idx_cposts_status ON content_posts(status);
CREATE TABLE IF NOT EXISTS content_deliveries(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    network TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    external_id TEXT NOT NULL DEFAULT '',
    ts REAL,
    error TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_cdel_post_net
    ON content_deliveries(post_id, network);
CREATE TABLE IF NOT EXISTS search_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    query TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 0,
    min_u INTEGER,
    max_u INTEGER,
    sample_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_search_log_ts ON search_log(ts);
CREATE TABLE IF NOT EXISTS experiments(
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    metric TEXT NOT NULL DEFAULT '',
    variants_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft',
    winner TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    started_ts REAL,
    updated_ts REAL NOT NULL
);
"""


_con: sqlite3.Connection | None = None
_con_path: str | None = None


class _ConnProxy:
    """Обёртка над общим соединением: каждый вызов сериализуется через
    _lock (RLock), close() — no-op (реальное закрытие — close_db()).
    Так один conn безопасен для потоков демона, бота и веб-панели."""

    __slots__ = ("_con",)

    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con

    def execute(self, *a, **k):
        with _lock:
            return self._con.execute(*a, **k)

    def executemany(self, *a, **k):
        with _lock:
            return self._con.executemany(*a, **k)

    def executescript(self, *a, **k):
        with _lock:
            return self._con.executescript(*a, **k)

    def commit(self):
        with _lock:
            return self._con.commit()

    def rollback(self):
        with _lock:
            return self._con.rollback()

    def close(self) -> None:
        return None

    def __getattr__(self, name):
        return getattr(self._con, name)


def db() -> sqlite3.Connection:
    """Одно общее соединение на процесс (WAL, timeout=15,
    check_same_thread=False); конкурентность расхлёбывает _lock (RLock).
    При смене config.DB_FILE (тесты: временная SQLite) старое соединение
    закрывается и открывается новое — как при per-call db() в wave S1.

    Волна A (H2, 24.12.2026): следующий db()-вызов сбрасывает буфер
    событий (executemany + один commit) — read-your-writes без
    INSERT+commit (fsync) на каждое сообщение."""
    global _con, _con_path
    path = str(config.DB_FILE)
    with _lock:
        if _event_buf:
            _event_flush()
        if _con is None or _con_path != path:
            if _con is not None:
                try:
                    _con.close()
                except sqlite3.Error:
                    pass
            con = sqlite3.connect(path, timeout=15, check_same_thread=False)
            con.execute("PRAGMA journal_mode=WAL")
            _con = con
            _con_path = path
        return _ConnProxy(_con)


def close_db() -> None:
    """Закрыть общее соединение (хук выхода). Идемпотентно, не бросает."""
    global _con, _con_path
    with _lock:
        if _con is not None:
            try:
                _con.close()
            except sqlite3.Error:
                pass
            _con = None
            _con_path = None


def _watch_dict(keys, r) -> dict:
    """Строка подписки; target_price_u опускается, если он не задан
    (обратная совместимость со старыми тестами watch_list/watch_get)."""
    d = dict(zip(keys, r))
    if d.get("target_price_u") is None:
        d.pop("target_price_u", None)
    return d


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
        # P1 (22.12.2026): целевая цена подписки target_price_u.
        # Волна 30 (26.12.2026): имя подписки name — пользовательское название
        # товара в списке подписок ('' — не задано). Идемпотентно.
        for _t in ("watches", "ozon_watches", "avito_watches",
                   "yandex_watches"):
            cols = [r[1] for r in con.execute(
                "PRAGMA table_info(%s)" % _t).fetchall()]
            if cols and "drop_pct" not in cols:
                con.execute("ALTER TABLE %s ADD COLUMN drop_pct REAL" % _t)
            if cols and "target_price_u" not in cols:
                con.execute("ALTER TABLE %s ADD COLUMN target_price_u INTEGER"
                            % _t)
            if cols and "name" not in cols:
                con.execute("ALTER TABLE %s ADD COLUMN name TEXT NOT NULL "
                            "DEFAULT ''" % _t)
        # P2 (22.12.2026): публичный токен шеринга /p/<token>.
        cols = [r[1] for r in con.execute(
            "PRAGMA table_info(shares)").fetchall()]
        if cols and "token" not in cols:
            con.execute("ALTER TABLE shares ADD COLUMN token TEXT")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_shares_token "
                    "ON shares(token)")
        # 23.12.2026 (growth): first-touch источник/кампания в user_stats.
        cols = [r[1] for r in con.execute(
            "PRAGMA table_info(user_stats)").fetchall()]
        if cols:
            if "source" not in cols:
                con.execute("ALTER TABLE user_stats ADD COLUMN source TEXT")
            if "campaign" not in cols:
                con.execute("ALTER TABLE user_stats ADD COLUMN campaign TEXT")
        # 23.12.2026 (feedback automation): тип/текст/оценка/статус/приоритет
        # отзыва, контекст, кластер, исправляющий коммит, уведомление.
        cols = [r[1] for r in con.execute(
            "PRAGMA table_info(feedback)").fetchall()]
        if cols:
            for _col, _ddl in (
                    ("kind", "TEXT DEFAULT 'match'"),
                    ("source", "TEXT DEFAULT ''"),
                    ("text", "TEXT DEFAULT ''"),
                    ("score", "INTEGER"),
                    ("context_json", "TEXT DEFAULT ''"),
                    ("status", "TEXT DEFAULT 'new'"),
                    ("priority", "INTEGER DEFAULT 3"),
                    ("cluster_id", "INTEGER"),
                    ("fixed_commit", "TEXT DEFAULT ''"),
                    ("notified_at", "REAL")):
                if _col not in cols:
                    con.execute("ALTER TABLE feedback ADD COLUMN %s %s"
                                % (_col, _ddl))
            # 25.12.2026 (M8): индекс по status — feedback_pending без
            # COALESCE (индекс-friendly WHERE). После добавления колонки.
            con.execute("CREATE INDEX IF NOT EXISTS idx_feedback_status "
                        "ON feedback(status)")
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


def offers_cache_get(key: str) -> dict | None:
    """Сырая запись кэша офферов: {"ts": float, "payload": ...} или None.
    TTL (положительный/отрицательный) проверяет вызывающий код."""
    if not key:
        return None
    try:
        con = db()
        try:
            row = con.execute(
                "SELECT ts, payload_json FROM offers_cache WHERE key=?",
                (str(key),)).fetchone()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None
    if not row:
        return None
    try:
        payload = json.loads(row[1])
    except (TypeError, ValueError):
        return None
    return {"ts": float(row[0]), "payload": payload}


def offers_cache_set(key: str, payload) -> None:
    """Сохранить кэш офферов (не бросает исключений)."""
    if not key:
        return
    try:
        con = db()
        try:
            con.execute(
                "INSERT INTO offers_cache(key, ts, payload_json) "
                "VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                "ts=excluded.ts, payload_json=excluded.payload_json",
                (str(key), time.time(),
                 json.dumps(payload, ensure_ascii=False)))
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        _write_lost("offers_cache_set")


def offers_cache_clear() -> int:
    try:
        con = db()
        try:
            cur = con.execute("DELETE FROM offers_cache")
            con.commit()
            return int(cur.rowcount or 0)
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        _write_lost("offers_cache_clear")
        return 0


# ---------------- S1 (22.12.2026): кэш вердиктов мэтчинга ----------------

def match_cache_get(key: str) -> str | None:
    """Вердикт мэтчинга пары ('same'/'other'), если запись моложе TTL
    (MATCH_CACHE_TTL_DAYS, по умолчанию 7 дней); None — промах/просрочка.
    Не бросает исключений."""
    if not key:
        return None
    try:
        ttl = int(getattr(config, "MATCH_CACHE_TTL_DAYS", 7)) * 86400
    except (TypeError, ValueError):
        ttl = 7 * 86400
    try:
        con = db()
        try:
            row = con.execute(
                "SELECT ts, verdict FROM match_cache WHERE key=?",
                (str(key),)).fetchone()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None
    if not row:
        return None
    try:
        if time.time() - float(row[0]) > ttl:
            return None
    except (TypeError, ValueError):
        return None
    v = str(row[1] or "")
    return v if v in ("same", "other") else None


def match_cache_set(key: str, verdict: str) -> None:
    """Сохранить вердикт мэтчинга пары ('same'/'other'). Не бросает."""
    if not key or str(verdict) not in ("same", "other"):
        return
    try:
        con = db()
        try:
            con.execute(
                "INSERT INTO match_cache(key, verdict, ts) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET verdict=excluded.verdict, "
                "ts=excluded.ts",
                (str(key), str(verdict), time.time()))
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        _write_lost("match_cache_set")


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


def record_prices_batch(rows: list | tuple) -> int:
    """Пакетная запись истории цен (M7, 25.12.2026): [(nm, price_u,
    min_price_u), ...] → один executemany вместо N INSERT на каждый товар
    выдачи поиска. Возвращает число вставок."""
    now = time.time()
    vals = [(int(nm), now, pu, mpu) for nm, pu, mpu in rows if (pu or mpu)]
    if not vals:
        return 0
    con = db()
    try:
        con.executemany(
            "INSERT INTO price_history(nm, ts, price_u, min_price_u) "
            "VALUES(?,?,?,?)", vals)
        con.commit()
        return len(vals)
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
        # M6 (25.12.2026): один SELECT по (concept_key, platform, ts>=day_ago)
        # + множество существующих цен, затем executemany пачкой — вместо
        # SELECT+INSERT на каждую цену (N+1 на оффер).
        rows = con.execute(
            "SELECT price_u FROM price_obs WHERE concept_key=? AND platform=? "
            "AND ts>=?", (concept_key, platform, day_ago)).fetchall()
        existing = {int(r[0]) for r in rows}
        batch = [(concept_key, platform, v, now)
                 for v in vals if v not in existing]
        if batch:
            con.executemany(
                "INSERT INTO price_obs(concept_key, platform, price_u, ts) "
                "VALUES(?,?,?,?)", batch)
            con.commit()
            added = len(batch)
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


# ---------------- читатели истории цен (волна 30, 26.12.2026) ----------------
# Только чтение: спарклайн «последние N наблюдений» и «минимум с момента ts».
# Записи остаются record_price/record_prices_batch/record_price_obs как были.

def price_history_min_since(nm: int, since_ts: float) -> int | None:
    """Минимальная цена price_history (WB) с момента since_ts (unix-сек);
    None — наблюдений нет. Учитываются только непустые price_u."""
    con = db()
    try:
        row = con.execute(
            "SELECT MIN(price_u) FROM price_history "
            "WHERE nm=? AND ts>=? AND price_u IS NOT NULL",
            (nm, since_ts)).fetchone()
    finally:
        con.close()
    return int(row[0]) if row and row[0] is not None else None


def price_obs_recent(concept_key: str, platform: str | None = None,
                     limit: int = 20) -> list[tuple[float, int]]:
    """Последние N наблюдений цены price_obs (семантический слой):
    [(ts, price_u)] свежие первыми; platform=None — все площадки."""
    if not concept_key:
        return []
    limit = max(1, int(limit))
    con = db()
    try:
        if platform:
            rows = con.execute(
                "SELECT ts, price_u FROM price_obs WHERE concept_key=? "
                "AND platform=? ORDER BY ts DESC LIMIT ?",
                (concept_key, platform, limit)).fetchall()
        else:
            rows = con.execute(
                "SELECT ts, price_u FROM price_obs WHERE concept_key=? "
                "ORDER BY ts DESC LIMIT ?",
                (concept_key, limit)).fetchall()
    finally:
        con.close()
    return [(float(r[0]), int(r[1])) for r in rows]


def price_obs_min_since(concept_key: str, platform: str | None = None,
                        since_ts: float = 0.0) -> int | None:
    """Минимальная цена price_obs с момента since_ts (unix-сек; 0 — без
    ограничения); None — наблюдений нет."""
    if not concept_key:
        return None
    con = db()
    try:
        if platform:
            row = con.execute(
                "SELECT MIN(price_u) FROM price_obs WHERE concept_key=? "
                "AND platform=? AND ts>=?",
                (concept_key, platform, since_ts)).fetchone()
        else:
            row = con.execute(
                "SELECT MIN(price_u) FROM price_obs WHERE concept_key=? "
                "AND ts>=?", (concept_key, since_ts)).fetchone()
    finally:
        con.close()
    return int(row[0]) if row and row[0] is not None else None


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
            "SELECT user_id, nm, base_price_u, last_price_u, drop_pct, "
            "target_price_u FROM watches"
        ).fetchall()
    finally:
        con.close()
    keys = ("user_id", "nm", "base_price_u", "last_price_u", "drop_pct",
            "target_price_u")
    return [_watch_dict(keys, r) for r in rows]


def watch_get(user_id: int, nm: int) -> dict | None:
    """Подписка пользователя на товар WB (или None)."""
    con = db()
    try:
        row = con.execute(
            "SELECT user_id, nm, base_price_u, last_price_u, drop_pct, "
            "target_price_u FROM watches WHERE user_id=? AND nm=?",
            (user_id, nm)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("user_id", "nm", "base_price_u", "last_price_u", "drop_pct",
            "target_price_u")
    return _watch_dict(keys, row)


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
            "SELECT user_id, sku, base_price_u, last_price_u, drop_pct, "
            "target_price_u FROM ozon_watches"
        ).fetchall()
    finally:
        con.close()
    keys = ("user_id", "sku", "base_price_u", "last_price_u", "drop_pct",
            "target_price_u")
    return [_watch_dict(keys, r) for r in rows]


def ozon_watch_get(user_id: int, sku: int) -> dict | None:
    """Подписка пользователя на товар Ozon (или None)."""
    con = db()
    try:
        row = con.execute(
            "SELECT user_id, sku, base_price_u, last_price_u, drop_pct, "
            "target_price_u FROM ozon_watches WHERE user_id=? AND sku=?",
            (user_id, sku)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("user_id", "sku", "base_price_u", "last_price_u", "drop_pct",
            "target_price_u")
    return _watch_dict(keys, row)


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
            "drop_pct, target_price_u FROM avito_watches").fetchall()
    finally:
        con.close()
    keys = ("user_id", "item_id", "url", "base_price_u", "last_price_u",
            "drop_pct", "target_price_u")
    return [_watch_dict(keys, r) for r in rows]


def avito_watch_get(user_id: int, item_id: int) -> dict | None:
    con = db()
    try:
        row = con.execute(
            "SELECT user_id, item_id, url, base_price_u, last_price_u, "
            "drop_pct, target_price_u FROM avito_watches "
            "WHERE user_id=? AND item_id=?",
            (user_id, item_id)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("user_id", "item_id", "url", "base_price_u", "last_price_u",
            "drop_pct", "target_price_u")
    return _watch_dict(keys, row)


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
            "drop_pct, target_price_u FROM yandex_watches").fetchall()
    finally:
        con.close()
    keys = ("user_id", "item_id", "url", "base_price_u", "last_price_u",
            "drop_pct", "target_price_u")
    return [_watch_dict(keys, r) for r in rows]


def yandex_watch_get(user_id: int, item_id: str) -> dict | None:
    con = db()
    try:
        row = con.execute(
            "SELECT user_id, item_id, url, base_price_u, last_price_u, "
            "drop_pct, target_price_u FROM yandex_watches "
            "WHERE user_id=? AND item_id=?",
            (user_id, str(item_id))).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("user_id", "item_id", "url", "base_price_u", "last_price_u",
            "drop_pct", "target_price_u")
    return _watch_dict(keys, row)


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
    """Сколько всего отслеживаний у пользователя (все площадки вместе).
    M9 (25.12.2026): один UNION ALL-запрос вместо четырёх COUNT под lock."""
    con = db()
    try:
        rows = con.execute(
            "SELECT COUNT(*) FROM watches WHERE user_id=? "
            "UNION ALL SELECT COUNT(*) FROM ozon_watches WHERE user_id=? "
            "UNION ALL SELECT COUNT(*) FROM avito_watches WHERE user_id=? "
            "UNION ALL SELECT COUNT(*) FROM yandex_watches WHERE user_id=?",
            (user_id, user_id, user_id, user_id)).fetchall()
        return sum(int(r[0] or 0) for r in rows)
    finally:
        con.close()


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


def watch_target_set(user_id: int, platform: str, item_id,
                     target_u: int | None) -> int:
    """Целевая цена конкретной подписки (в единицах *_u); None — сбросить.
    Возвращает число изменённых подписок (0 — подписка не найдена)."""
    table, col, cast = WATCH_ID_TABLES[platform]
    value = cast(item_id)
    con = db()
    try:
        cur = con.execute(
            "UPDATE %s SET target_price_u=? WHERE user_id=? AND %s=?"
            % (table, col),
            (None if target_u is None else int(target_u), user_id, value))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


# ---------------- имя подписки (волна 30, 26.12.2026) ----------------

WATCH_NAME_MAX_LEN = 120


def watch_name_set(user_id: int, platform: str, item_id,
                   name: str) -> int:
    """Пользовательское имя подписки (wb/ozon/avito/yandex). Пустая строка —
    сброс имени. Возвращает число изменённых подписок (0 — не найдена).
    Существующие подписки не трогаются, если имя не задано (DEFAULT '')."""
    table, col, cast = WATCH_ID_TABLES[platform]
    value = cast(item_id)
    con = db()
    try:
        cur = con.execute(
            "UPDATE %s SET name=? WHERE user_id=? AND %s=?" % (table, col),
            (str(name or "").strip()[:WATCH_NAME_MAX_LEN], user_id, value))
        con.commit()
        return cur.rowcount
    finally:
        con.close()


def watch_name_get(user_id: int, platform: str, item_id) -> str:
    """Имя подписки; '' — не задано или подписка не найдена."""
    table, col, cast = WATCH_ID_TABLES[platform]
    value = cast(item_id)
    con = db()
    try:
        row = con.execute(
            "SELECT name FROM %s WHERE user_id=? AND %s=?" % (table, col),
            (user_id, value)).fetchone()
    finally:
        con.close()
    return str(row[0] or "") if row else ""


def _watch_name_from_payload(payload) -> str:
    """Название из payload карточки: первое непустое из name/title."""
    if not isinstance(payload, dict):
        return ""
    for key in ("name", "title"):
        val = payload.get(key)
        if val:
            return str(val).strip()[:WATCH_NAME_MAX_LEN]
    return ""


def _clean_url_local(url: str) -> str:
    """Чистка URL как в avito_api/yandex_api (без hashlib-зависимости от них):
    отбрасываются query/fragment и хвостовой '/'."""
    return str(url or "").split("?")[0].split("#")[0].rstrip("/")


def backfill_watch_names() -> dict[str, int]:
    """Волна 30 (26.12.2026): заполнить пустые имена подписок из кэшей
    карточек (без сети). Источники: card_cache (WB, ключ nm → name),
    ozon_card_cache (sku → name), avito_item_cache (key=md5(чистый URL) →
    title), yandex_item_cache (key=item_id или md5(чистый URL) → title).
    Безопасно при пустых кэшах и битом JSON (ошибки записи игнорируются).
    Возвращает {'wb': N, 'ozon': N, 'avito': N, 'yandex': N} — сколько имён
    заполнено."""
    filled = {"wb": 0, "ozon": 0, "avito": 0, "yandex": 0}
    con = db()
    try:
        # --- WB ---
        rows = con.execute(
            "SELECT id, nm FROM watches WHERE name=''").fetchall()
        for row_id, nm in rows:
            try:
                got = cache_get_any("card_cache", "nm", nm)
            except Exception:  # noqa: BLE001
                got = None
            name = _watch_name_from_payload(got[1]) if got else ""
            if name:
                con.execute("UPDATE watches SET name=? WHERE id=?",
                            (name, row_id))
                filled["wb"] += 1
        # --- Ozon ---
        rows = con.execute(
            "SELECT id, sku FROM ozon_watches WHERE name=''").fetchall()
        for row_id, sku in rows:
            try:
                got = cache_get_any("ozon_card_cache", "sku", sku)
            except Exception:  # noqa: BLE001
                got = None
            name = _watch_name_from_payload(got[1]) if got else ""
            if name:
                con.execute("UPDATE ozon_watches SET name=? WHERE id=?",
                            (name, row_id))
                filled["ozon"] += 1
        # --- Авито (ключ кэша = md5 чистого URL) ---
        rows = con.execute(
            "SELECT id, url FROM avito_watches WHERE name=''").fetchall()
        for row_id, url in rows:
            if not url:
                continue
            key = hashlib.md5(_clean_url_local(url).encode("utf-8")).hexdigest()
            try:
                got = cache_get_any("avito_item_cache", "key", key)
            except Exception:  # noqa: BLE001
                got = None
            name = _watch_name_from_payload(got[1]) if got else ""
            if name:
                con.execute("UPDATE avito_watches SET name=? WHERE id=?",
                            (name, row_id))
                filled["avito"] += 1
        # --- Яндекс Маркет (ключ = item_id или md5 чистого URL) ---
        rows = con.execute(
            "SELECT id, item_id, url FROM yandex_watches WHERE name=''").fetchall()
        for row_id, item_id, url in rows:
            got = None
            for key in (str(item_id) if item_id else None,
                        hashlib.md5(_clean_url_local(url).encode("utf-8"))
                        .hexdigest() if url else None):
                if not key:
                    continue
                try:
                    got = cache_get_any("yandex_item_cache", "key", key)
                except Exception:  # noqa: BLE001
                    got = None
                if got:
                    break
            name = _watch_name_from_payload(got[1]) if got else ""
            if name:
                con.execute("UPDATE yandex_watches SET name=? WHERE id=?",
                            (name, row_id))
                filled["yandex"] += 1
        con.commit()
    except Exception:  # noqa: BLE001
        _write_lost("backfill_watch_names")
        try:
            con.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        con.close()
    return filled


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

# Волна A (H2, 24.12.2026): буферизация событий — in-memory очередь;
# executemany пачкой + один commit в maintenance_loop и в shutdown-хуке;
# без INSERT+commit (WAL fsync) на каждое сообщение. При переполнении
# (_EVENT_BUF_MAX) — немедленный flush, чтобы не держать лишнее.
_EVENT_BUF_MAX = 1000
_event_buf: list[tuple] = []


def event_log(user_id: int | None, event: str, platform: str | None = None,
              city: str | None = None, method: str | None = None,
              payload: str | None = None) -> None:
    """Записать одно событие для /stats. НИКОГДА не бросает исключений —
    статистика не должна ронять хендлеры."""
    try:
        _event_buf.append((int(time.time()), user_id, event, platform, city,
                           method, payload))
        if len(_event_buf) >= _EVENT_BUF_MAX:
            _event_flush()
    except Exception:  # noqa: BLE001
        _write_lost("event_log")


def _event_flush() -> int:
    """Записать очередь событий пачкой (executemany + один commit).
    Не бросает; возвращает число записанных строк."""
    if not _event_buf:
        return 0
    with _lock:
        rows = list(_event_buf)
        _event_buf.clear()
    try:
        con = db()
        try:
            con.executemany(
                "INSERT INTO events(ts, user_id, event, platform, city, "
                "method, payload) VALUES(?,?,?,?,?,?,?)", rows)
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        _write_lost("event_flush")
        # Волна A-review (FIX 2): при сбое executemany/commit строки НЕ теряются
        # — возвращаем их в очередь; повторный flush запишет пачкой. Очередь
        # очищается только после успешного executemany+commit.
        with _lock:
            _event_buf.extend(rows)
        return 0
    return len(rows)


def flush_events() -> int:
    """Публичный flush очереди событий (maintenance_loop + shutdown-хук)."""
    return _event_flush()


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
    token = secrets.token_urlsafe(8)
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO shares(ts, user_id, name, source_platform, "
            "source_url, source_price_u, best_platform, best_label, "
            "best_price_u, best_url, save_u, pct, token) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), int(user_id), (name or "")[:200],
             source_platform or "", (source_url or "")[:1000],
             source_price_u, best_platform or "", best_label or "",
             best_price_u, (best_url or "")[:1000], int(save_u or 0),
             int(pct or 0), token))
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
            "best_url, save_u, pct, token FROM shares WHERE id=?",
            (int(share_id),)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("id", "ts", "user_id", "name", "source_platform", "source_url",
            "source_price_u", "best_platform", "best_label", "best_price_u",
            "best_url", "save_u", "pct", "token")
    return dict(zip(keys, row))


def share_token_ensure(share_id: int) -> str | None:
    """Публичный токен шеринга (создаёт, если у старой записи его нет)."""
    s = share_get(share_id)
    if not s:
        return None
    if s.get("token"):
        return str(s["token"])
    tok = secrets.token_urlsafe(8)
    con = db()
    try:
        con.execute("UPDATE shares SET token=COALESCE(token, ?) WHERE id=?",
                    (tok, int(share_id)))
        con.commit()
        row = con.execute("SELECT token FROM shares WHERE id=?",
                          (int(share_id),)).fetchone()
    finally:
        con.close()
    return str(row[0]) if row and row[0] else None


def share_get_by_token(token: str) -> dict | None:
    if not token:
        return None
    con = db()
    try:
        row = con.execute(
            "SELECT id, ts, user_id, name, source_platform, source_url, "
            "source_price_u, best_platform, best_label, best_price_u, "
            "best_url, save_u, pct, token FROM shares WHERE token=?",
            (str(token),)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("id", "ts", "user_id", "name", "source_platform", "source_url",
            "source_price_u", "best_platform", "best_label", "best_price_u",
            "best_url", "save_u", "pct", "token")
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
        _write_lost("prune_events")


# ---------------- P1/P2 (22.12.2026): тайминги, фидбек, retention ----------------

def stage_timing_add(stages: dict | None, total_ms: float | None = None,
                     user_id: int | None = None) -> None:
    """Записать длительности стадий (мс) из LAST_TRACE. Не бросает."""
    if not stages:
        return
    try:
        now = time.time()
        vals: list[tuple] = []
        for name, ms in stages.items():
            try:
                f = float(ms)
            except (TypeError, ValueError):
                continue
            if f < 0:
                continue
            vals.append((now, user_id, str(name)[:40], f))
        if total_ms is not None:
            try:
                vals.append((now, user_id, "total", float(total_ms)))
            except (TypeError, ValueError):
                pass
        if not vals:
            return
        con = db()
        try:
            con.executemany(
                "INSERT INTO stage_timings(ts, user_id, stage, ms) "
                "VALUES(?,?,?,?)", vals)
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        _write_lost("stage_timing_add")


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return float(xs[0])
    pos = (len(xs) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(xs) - 1)
    frac = pos - lo
    return float(xs[lo] * (1 - frac) + xs[hi] * frac)


def stage_stats(days: int = 7) -> dict:
    """p50/p90/avg/n по стадиям за период (мс)."""
    since = time.time() - max(1, int(days)) * 86400
    out: dict = {}
    try:
        con = db()
        try:
            rows = con.execute(
                "SELECT stage, ms FROM stage_timings WHERE ts>=?",
                (since,)).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return out
    by: dict[str, list[float]] = {}
    for stage, ms in rows:
        by.setdefault(str(stage), []).append(float(ms or 0))
    for stage, xs in by.items():
        n = len(xs)
        out[stage] = {
            "n": n,
            "p50": round(_pct(xs, 0.50), 1),
            "p90": round(_pct(xs, 0.90), 1),
            "avg": round(sum(xs) / n, 1) if n else 0.0,
            "max": round(max(xs), 1) if n else 0.0,
        }
    return out


def platform_metric_add(pid: str, ms: float, ok: bool) -> None:
    """R3 (22.12.2026): запись метрики площадки (ms, ok). Не бросает."""
    if not pid:
        return
    try:
        con = db()
        try:
            con.execute(
                "INSERT INTO platform_metrics(pid, ts, ms, ok) "
                "VALUES(?,?,?,?)",
                (str(pid)[:40], time.time(), float(ms), 1 if ok else 0))
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        _write_lost("platform_metric_add")


def platform_stats(hours: int = 24) -> dict:
    """R3 (22.12.2026): p50/p90/err_share/n по площадкам за период.
    err_share = доля отказов (ok=0); n = 0 — площадка молчала."""
    since = time.time() - max(1, int(hours)) * 3600
    out: dict = {}
    try:
        con = db()
        try:
            rows = con.execute(
                "SELECT pid, ms, ok FROM platform_metrics WHERE ts>=?",
                (since,)).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return out
    by: dict[str, list] = {}
    for pid, ms, ok in rows:
        by.setdefault(str(pid), []).append((float(ms or 0), int(ok or 0)))
    for pid, pairs in by.items():
        xs = [ms for ms, _ in pairs]
        n = len(xs)
        errs = sum(1 for _, ok in pairs if not ok)
        out[pid] = {
            "n": n,
            "p50": round(_pct(xs, 0.50), 1),
            "p90": round(_pct(xs, 0.90), 1),
            "err_share": round(errs / n, 3) if n else 0.0,
        }
    return out


def feedback_add(user_id: int | None, verdict: str, name: str = "",
                 cand: str = "", platform: str = "",
                 price_u: int | None = None, variant: str = "",
                 delta_pct: float | None = None) -> int:
    """Сохранить оценку пользователя: verdict same|other|unsure."""
    con = db()
    try:
        # 23.12.2026: заготовка без вердикта — status='awaiting' (авто-триаж
        # берёт только реальные отзывы); после вердикта → 'new'.
        st = "new" if str(verdict or "").strip() else "awaiting"
        cur = con.execute(
            "INSERT INTO feedback(ts, user_id, verdict, name, cand, platform, "
            "price_u, variant, delta_pct, status) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (time.time(), user_id, str(verdict)[:16], (name or "")[:300],
             (cand or "")[:300], (platform or "")[:32], price_u,
             (variant or "")[:16], delta_pct, st))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def feedback_get(fid: int) -> dict | None:
    con = db()
    try:
        row = con.execute(
            "SELECT id, ts, user_id, verdict, name, cand, platform, price_u, "
            "variant, delta_pct FROM feedback WHERE id=?",
            (int(fid),)).fetchone()
    finally:
        con.close()
    if not row:
        return None
    keys = ("id", "ts", "user_id", "verdict", "name", "cand", "platform",
            "price_u", "variant", "delta_pct")
    return dict(zip(keys, row))


def feedback_set_verdict(fid: int, verdict: str,
                         user_id: int | None = None) -> int:
    """Выставить вердикт у заготовки фидбека (same|other|unsure).
    Пустой/неизвестный вердикт не пишется; возвращает число изменённых строк."""
    v = str(verdict or "").strip().lower()
    if v not in ("same", "other", "unsure"):
        return 0
    con = db()
    try:
        if user_id is None:
            cur = con.execute(
                "UPDATE feedback SET verdict=?, status=CASE WHEN "
                "COALESCE(status,'new') IN ('new','awaiting') THEN 'new' "
                "ELSE status END WHERE id=? AND verdict=''",
                (v, int(fid)))
        else:
            cur = con.execute(
                "UPDATE feedback SET verdict=?, status=CASE WHEN "
                "COALESCE(status,'new') IN ('new','awaiting') THEN 'new' "
                "ELSE status END WHERE id=? AND verdict='' "
                "AND (user_id=? OR user_id IS NULL)",
                (v, int(fid), int(user_id)))
        con.commit()
        return int(cur.rowcount or 0)
    finally:
        con.close()


def feedback_list(days: int = 30, limit: int = 500) -> list[dict]:
    since = time.time() - max(1, int(days)) * 86400
    con = db()
    try:
        rows = con.execute(
            "SELECT id, ts, user_id, verdict, name, cand, platform, price_u, "
            "variant, delta_pct FROM feedback WHERE ts>=? AND verdict<>'' "
            "ORDER BY id DESC LIMIT ?",
            (since, int(limit))).fetchall()
    finally:
        con.close()
    keys = ("id", "ts", "user_id", "verdict", "name", "cand", "platform",
            "price_u", "variant", "delta_pct")
    return [dict(zip(keys, r)) for r in rows]


def feedback_stats(days: int = 30) -> dict:
    """Сводка фидбека: по вердиктам, площадкам, A/B-вариантам."""
    since = time.time() - max(1, int(days)) * 86400
    out = {"total": 0, "by_verdict": {}, "by_platform": {}, "by_variant": {},
           "same_share": 0.0}
    try:
        con = db()
        try:
            for r in con.execute(
                    "SELECT verdict, COUNT(*) FROM feedback WHERE ts>=? "
                    "AND verdict<>'' GROUP BY verdict", (since,)).fetchall():
                if str(r[0]):
                    out["by_verdict"][str(r[0])] = int(r[1] or 0)
            for r in con.execute(
                    "SELECT platform, COUNT(*) FROM feedback WHERE ts>=? "
                    "AND verdict<>'' GROUP BY platform", (since,)).fetchall():
                key = str(r[0] or "")
                out["by_platform"][key] = int(r[1] or 0)
            for r in con.execute(
                    "SELECT variant, verdict, COUNT(*) FROM feedback "
                    "WHERE ts>=? AND verdict<>'' GROUP BY variant, verdict",
                    (since,)).fetchall():
                v = str(r[0] or "")
                out["by_variant"].setdefault(v, {})[str(r[1])] = int(r[2] or 0)
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return out
    total = sum(out["by_verdict"].values())
    out["total"] = total
    if total:
        out["same_share"] = round(
            out["by_verdict"].get("same", 0) / total, 3)
    return out


def day_stats_rollup(days_back: int = 2) -> None:
    """Свернуть события последних дней в дневные агрегаты day_stats."""
    now = time.time()
    end_day = int(now // 86400)
    start_day = end_day - max(1, int(days_back))
    try:
        con = db()
        try:
            for d in range(start_day, end_day + 1):
                lo, hi = d * 86400, (d + 1) * 86400
                ev = dict(con.execute(
                    "SELECT event, COUNT(*) FROM events "
                    "WHERE ts>=? AND ts<? GROUP BY event", (lo, hi)).fetchall())
                users = con.execute(
                    "SELECT COUNT(DISTINCT user_id) FROM events "
                    "WHERE ts>=? AND ts<? AND user_id IS NOT NULL",
                    (lo, hi)).fetchone()[0]
                shares = con.execute(
                    "SELECT COUNT(*) FROM shares WHERE ts>=? AND ts<?",
                    (lo, hi)).fetchone()[0]
                fb = con.execute(
                    "SELECT COUNT(*) FROM feedback WHERE ts>=? AND ts<? "
                    "AND verdict<>''", (lo, hi)).fetchone()[0]
                metrics = {
                    "events": sum(int(v) for v in ev.values()),
                    "users": int(users or 0),
                    "shares": int(shares or 0),
                    "feedback": int(fb or 0),
                }
                for k in ("start", "card", "compare", "watch_add",
                          "share", "ref_start", "ref_bonus"):
                    metrics["ev_" + k] = int(ev.get(k, 0))
                for k, v in metrics.items():
                    con.execute(
                        "INSERT INTO day_stats(day, metric, value) "
                        "VALUES(?,?,?) ON CONFLICT(day, metric) DO UPDATE "
                        "SET value=excluded.value", (d, k, float(v)))
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        _write_lost("day_stats_rollup")


def day_stats_get(days: int = 30) -> list[dict]:
    since_day = int(time.time() // 86400) - max(1, int(days))
    try:
        con = db()
        try:
            rows = con.execute(
                "SELECT day, metric, value FROM day_stats WHERE day>=? "
                "ORDER BY day", (since_day,)).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return []
    by_day: dict[int, dict] = {}
    for d, m, v in rows:
        by_day.setdefault(int(d), {})[str(m)] = float(v)
    return [{"day": d, **vals} for d, vals in sorted(by_day.items())]


def prune_caches(keep_days: int | None = None) -> int:
    """Удалить устаревшие записи кэшей и pending_inputs. Не бросает."""
    try:
        kd = int(keep_days if keep_days is not None
                 else getattr(config, "CACHE_KEEP_DAYS", 30))
    except (TypeError, ValueError):
        kd = 30
    cutoff = time.time() - max(1, kd) * 86400
    tables = (
        "card_cache", "search_cache", "dup_cache", "review_url_cache",
        "reviews_cache", "ozon_card_cache", "ozon_sellers_cache",
        "ozon_reviews_cache", "ozon_search_cache", "avito_item_cache",
        "avito_search_cache", "yandex_item_cache", "yandex_search_cache",
        "takprodam_cache", "ym_partner_cache", "offers_cache", "match_cache",
        "platform_metrics")
    total = 0
    try:
        con = db()
        try:
            for t in tables:
                try:
                    cur = con.execute(
                        "DELETE FROM %s WHERE ts<?" % t, (cutoff,))
                    total += int(cur.rowcount or 0)
                except Exception:  # noqa: BLE001
                    _write_lost("prune_caches:%s" % t)
                    continue
            try:
                cur = con.execute(
                    "DELETE FROM pending_inputs WHERE ts<?",
                    (time.time() - max(60, int(getattr(
                        config, "PENDING_INPUT_TTL_S", 3600))),))
                total += int(cur.rowcount or 0)
            except Exception:  # noqa: BLE001
                _write_lost("prune_caches:pending_inputs")
            # Волна A (H4, 24.12.2026): ретенция 14 бесконечно растущих
            # таблиц (price_history ... feedback_tasks) — сроки по
            # таблице из config.RETENTION_DAYS (разумные дефолты);
            # day_stats считается по `day`. Не бросает.
            for _t, _rdays in (getattr(config, "RETENTION_DAYS", None)
                                or {}).items():
                try:
                    if _t == "day_stats":
                        _cut_day = int(time.time() // 86400) - max(
                            1, int(_rdays))
                        cur = con.execute(
                            "DELETE FROM day_stats WHERE day<?", (_cut_day,))
                    else:
                        cur = con.execute(
                            "DELETE FROM %s WHERE ts<?" % _t,
                            (time.time() - max(1, int(_rdays)) * 86400,))
                    total += int(cur.rowcount or 0)
                except Exception:  # noqa: BLE001
                    _write_lost("prune_caches:%s" % _t)
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        _write_lost("prune_caches")
    return total


def retention_stats(days: int = 30) -> dict:
    """Простая когортная ретенция D1/D7 по событиям (первые N дней)."""
    days = max(1, int(days))
    now = int(time.time())
    since = now - days * 86400
    out = {"d1": 0.0, "d7": 0.0, "cohort": 0, "returning_share": 0.0}
    try:
        con = db()
        try:
            rows = con.execute(
                "SELECT user_id, (ts+10800)/86400 AS d FROM events "
                "WHERE ts>=? AND user_id IS NOT NULL GROUP BY user_id, d",
                (since,)).fetchall()
            first_rows = con.execute(
                "SELECT user_id, MIN((ts+10800)/86400) FROM events "
                "WHERE user_id IS NOT NULL GROUP BY user_id").fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return out
    active: dict[int, set] = {}
    for uid, d in rows:
        active.setdefault(int(uid), set()).add(int(d))
    first = {int(u): int(d or 0) for u, d in first_rows}
    today = int((now + 10800) // 86400)
    cohort = d1_ok = d7_ok = 0
    for uid, dayset in active.items():
        f = first.get(uid)
        if f is None or f < (since // 86400) or f >= today:
            continue
        if not dayset:
            continue
        cohort += 1
        if f + 1 in dayset:
            d1_ok += 1
        for dd in range(f + 1, f + 8):
            if dd in dayset:
                d7_ok += 1
                break
    if cohort:
        out["cohort"] = cohort
        out["d1"] = round(d1_ok / cohort, 3)
        out["d7"] = round(d7_ok / cohort, 3)
    multi = sum(1 for ds in active.values() if len(ds) >= 2)
    if active:
        out["returning_share"] = round(multi / len(active), 3)
    return out


# ---------------- настройки времени выполнения (веб-панель) ----------------

# M11 (25.12.2026): короткий TTL-кэш setting_get — снапшоты настроек (~25
# setting_get на каждый вызов) читают из памяти; инвалидация в setting_set/
# setting_delete сохраняет read-your-writes. TTL — страховка от внешних
# правок БД в обход store.
_settings_cache: dict[str, tuple[float, object]] = {}
_SETTINGS_CACHE_TTL = 30.0
_MISSING = object()  # ключ отсутствует в БД (кэшируем, чтобы не переспрашивать)


def setting_get(key: str, default=None):
    """Значение настройки из app_settings (JSON) или default."""
    key = str(key)
    now = time.time()
    hit = _settings_cache.get(key)
    if hit is not None and now - hit[0] < _SETTINGS_CACHE_TTL:
        return default if hit[1] is _MISSING else hit[1]
    try:
        con = db()
        try:
            row = con.execute(
                "SELECT value_json FROM app_settings WHERE key=?",
                (key,)).fetchone()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return default
    if row is None:
        _settings_cache[key] = (now, _MISSING)
        return default
    try:
        value = json.loads(row[0])
    except (TypeError, ValueError):
        return default
    _settings_cache[key] = (now, value)
    return value


def setting_set(key: str, value) -> None:
    """Сохранить настройку (JSON-сериализуемое значение)."""
    _settings_cache.pop(str(key), None)  # M11: инвалидация кэша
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
    _settings_cache.pop(str(key), None)  # M11: инвалидация кэша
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
        # M10 (25.12.2026): 4 COUNT-запросов по events → один агрегирующий
        # (COUNT(*) / COUNT(DISTINCT) / CASE-суммы по окну).
        try:
            r = con.execute(
                "SELECT COUNT(*), COUNT(DISTINCT user_id), "
                "SUM(CASE WHEN ts>=? THEN 1 ELSE 0 END), "
                "COUNT(DISTINCT CASE WHEN ts>=? THEN user_id END) "
                "FROM events", (since, since)).fetchone()
            totals["events_all"] = int(r[0] or 0)
            totals["users_all"] = int(r[1] or 0)
            totals["events"] = int(r[2] or 0)
            totals["users"] = int(r[3] or 0)
        except Exception:  # noqa: BLE001
            totals["events_all"] = totals["users_all"] = 0
            totals["events"] = totals["users"] = 0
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
        # M10: 4 COUNT по watch-таблицам → один UNION ALL-запрос.
        watch_map: dict = {}
        try:
            rows = con.execute(
                "SELECT 'wb', COUNT(*), COUNT(DISTINCT user_id) FROM watches "
                "UNION ALL SELECT 'ozon', COUNT(*), COUNT(DISTINCT user_id) "
                "FROM ozon_watches "
                "UNION ALL SELECT 'avito', COUNT(*), COUNT(DISTINCT user_id) "
                "FROM avito_watches "
                "UNION ALL SELECT 'yandex', COUNT(*), COUNT(DISTINCT user_id) "
                "FROM yandex_watches").fetchall()
            watch_map = {str(x[0]): (int(x[1] or 0), int(x[2] or 0))
                         for x in rows}
        except Exception:  # noqa: BLE001
            watch_map = {}
        for p in ("wb", "ozon", "avito", "yandex"):
            n, u = watch_map.get(p, (0, 0))
            watchers[p] = {"count": n, "users": u}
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
        # M10: 11 COUNT по кэш-таблицам → один UNION ALL-запрос.
        _cache_tables = ("card_cache", "search_cache", "dup_cache",
                         "ozon_card_cache", "ozon_search_cache",
                         "avito_item_cache", "avito_search_cache",
                         "yandex_item_cache", "yandex_search_cache",
                         "reviews_cache", "offers_cache")
        caches = {t: 0 for t in _cache_tables}
        try:
            rows = con.execute(" UNION ALL ".join(
                "SELECT '%s', COUNT(*) FROM %s" % (t, t)
                for t in _cache_tables)).fetchall()
            for t, c in rows:
                caches[str(t)] = int(c or 0)
        except Exception:  # noqa: BLE001
            pass
        # P1/P2: виральность, экономия, фидбек, A/B, дневные агрегаты.
        viral = {"shares": 0, "sharers": 0, "referrals": 0, "rewarded": 0,
                 "ref_starts": int(by_event.get("ref_start", 0)),
                 "ref_bonus": int(by_event.get("ref_bonus", 0)),
                 "share_visits": int(by_event.get("share_visit", 0)),
                 "inline_queries": int(by_event.get("inline_query", 0)),
                 "k_factor": 0.0,
                 "invites": 0, "invites_ok": 0}
        try:
            # M10: 2 COUNT по shares → один запрос.
            n_sh, sharers = con.execute(
                "SELECT COUNT(*), COUNT(DISTINCT user_id) FROM shares"
            ).fetchone()
            viral["shares"], viral["sharers"] = int(n_sh or 0), int(sharers or 0)
            # M10: referrals + user_stats-приглашения → один UNION ALL.
            rows = con.execute(
                "SELECT 'ref', COUNT(*), COALESCE(SUM(rewarded),0) "
                "FROM referrals "
                "UNION ALL SELECT 'us', COALESCE(SUM(invites),0), "
                "COALESCE(SUM(invites_ok),0) FROM user_stats").fetchall()
            m = {str(x[0]): (int(x[1] or 0), int(x[2] or 0)) for x in rows}
            viral["referrals"], viral["rewarded"] = m.get("ref", (0, 0))
            viral["invites"], viral["invites_ok"] = m.get("us", (0, 0))
            users_n = int(totals.get("users") or 0)
            if users_n > 0:
                viral["k_factor"] = round(viral["referrals"] / float(users_n),
                                          3)
        except Exception:  # noqa: BLE001
            pass
        savings = {"saved_u": 0, "save_count": 0, "users": 0}
        try:
            r = con.execute(
                "SELECT COALESCE(SUM(saved_u),0), COALESCE(SUM(save_count),0), "
                "COUNT(*) FROM user_stats WHERE saved_u>0").fetchone()
            savings = {"saved_u": int(r[0] or 0),
                       "save_count": int(r[1] or 0), "users": int(r[2] or 0)}
        except Exception:  # noqa: BLE001
            pass
    finally:
        con.close()
    try:
        db_size = config.DB_FILE.stat().st_size
    except OSError:
        db_size = 0
    timings = stage_stats(days)
    fb_stats = feedback_stats(days)
    retention = retention_stats(days)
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
        "timings": timings,
        "feedback": fb_stats,
        "ab": fb_stats.get("by_variant", {}),
        "viral": viral,
        "savings": savings,
        "retention": retention,
        "day_stats": day_stats_get(min(days, 30)),
    }


# ---------------- 23.12.2026: growth / кампании / фидбек-автоматика ----------------

_SOURCE_PREFIXES = ("ref", "share", "ad", "ch", "seo", "dir", "partner", "vk")


def source_bucket(payload: str | None) -> str:
    """Источник старта из payload deep-link: префикс до '_' или organic."""
    raw = str(payload or "").strip()
    if not raw:
        return "organic"
    head = raw.split("_", 1)[0].lower()
    return head if head in _SOURCE_PREFIXES else "other"


def source_register(user_id: int | None, source: str,
                    campaign: str | None = None) -> bool:
    """First-touch источник/кампания пользователя (не перезаписываем)."""
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return False
    if not uid:
        return False
    now = time.time()
    src = str(source or "")[:32]
    camp = (str(campaign)[:64] if campaign else None)
    con = db()
    try:
        con.execute(
            "INSERT INTO user_stats(user_id, source, campaign, ts) "
            "VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET "
            "source=CASE WHEN user_stats.source IS NULL OR user_stats.source='' "
            "THEN excluded.source ELSE user_stats.source END, "
            "campaign=CASE WHEN user_stats.campaign IS NULL OR user_stats.campaign='' "
            "THEN excluded.campaign ELSE user_stats.campaign END, "
            "ts=excluded.ts",
            (uid, src, camp, now))
        con.commit()
    except Exception:  # noqa: BLE001
        return False
    finally:
        con.close()
    return True


def user_source_get(user_id: int | None) -> dict:
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return {"source": "", "campaign": ""}
    con = db()
    try:
        row = con.execute(
            "SELECT source, campaign FROM user_stats WHERE user_id=?",
            (uid,)).fetchone()
    finally:
        con.close()
    if not row:
        return {"source": "", "campaign": ""}
    return {"source": row[0] or "", "campaign": row[1] or ""}


def user_event_count(user_id: int | None, event: str) -> int:
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return 0
    if not uid:
        return 0
    con = db()
    try:
        row = con.execute(
            "SELECT COUNT(*) FROM events WHERE user_id=? AND event=?",
            (uid, str(event or ""))).fetchone()
    finally:
        con.close()
    return int(row[0] or 0) if row else 0


def _campaign_row(r) -> dict:
    return {"code": r[0], "name": r[1] or "", "kind": r[2] or "ad",
            "channel": r[3] or "", "cost_u": int(r[4] or 0),
            "budget_u": int(r[5] or 0), "status": r[6] or "active",
            "note": r[7] or "", "started_ts": r[8] or 0,
            "updated_ts": r[9] or 0}


_CAMPAIGN_COLS = "code, name, kind, channel, cost_u, budget_u, status, note, started_ts, updated_ts"


def campaign_ensure(code: str, kind: str = "ad", name: str = "") -> bool:
    """Создать кампанию, если её ещё нет. True — если создана."""
    code = str(code or "").strip()[:64]
    if not code:
        return False
    now = time.time()
    con = db()
    try:
        cur = con.execute(
            "INSERT OR IGNORE INTO campaigns(code, name, kind, channel, "
            "cost_u, budget_u, status, note, started_ts, updated_ts) "
            "VALUES(?,?,?,'',0,0,'active','',?,?)",
            (code, (name or code)[:120], (kind or "ad")[:16], now, now))
        con.commit()
        return cur.rowcount == 1
    finally:
        con.close()


def campaign_upsert(code: str, name: str = "", kind: str = "ad",
                    channel: str = "", cost_u: int = 0, budget_u: int = 0,
                    status: str = "active", note: str = "") -> dict | None:
    code = str(code or "").strip()[:64]
    if not code:
        return None
    now = time.time()
    con = db()
    try:
        con.execute(
            "INSERT INTO campaigns(code, name, kind, channel, cost_u, "
            "budget_u, status, note, started_ts, updated_ts) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET "
            "name=excluded.name, kind=excluded.kind, channel=excluded.channel, "
            "cost_u=excluded.cost_u, budget_u=excluded.budget_u, "
            "status=excluded.status, note=excluded.note, "
            "updated_ts=excluded.updated_ts",
            (code, (name or code)[:120], (kind or "ad")[:16],
             (channel or "")[:120], max(0, int(cost_u or 0)),
             max(0, int(budget_u or 0)), (status or "active")[:16],
             (note or "")[:400], now, now))
        con.commit()
    finally:
        con.close()
    return campaign_get(code)


def campaign_get(code: str) -> dict | None:
    con = db()
    try:
        r = con.execute("SELECT " + _CAMPAIGN_COLS + " FROM campaigns "
                        "WHERE code=?", (str(code or ""),)).fetchone()
    finally:
        con.close()
    return _campaign_row(r) if r else None


def campaign_list() -> list[dict]:
    con = db()
    try:
        rows = con.execute("SELECT " + _CAMPAIGN_COLS + " FROM campaigns "
                           "ORDER BY started_ts DESC, code").fetchall()
    finally:
        con.close()
    return [_campaign_row(r) for r in rows]


def campaign_update(code: str, **fields) -> bool:
    allowed = ("name", "kind", "channel", "cost_u", "budget_u", "status",
               "note")
    sets, vals = [], []
    for k in allowed:
        if k in fields:
            v = fields[k]
            if k in ("cost_u", "budget_u"):
                v = max(0, int(v or 0))
            else:
                v = str(v or "")[:400]
            sets.append(k + "=?")
            vals.append(v)
    if not sets:
        return bool(campaign_get(code))
    sets.append("updated_ts=?")
    vals.append(time.time())
    vals.append(str(code or ""))
    con = db()
    try:
        cur = con.execute("UPDATE campaigns SET " + ", ".join(sets)
                          + " WHERE code=?", tuple(vals))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def campaign_add_cost(code: str, delta_u: int) -> bool:
    con = db()
    try:
        cur = con.execute(
            "UPDATE campaigns SET cost_u=MAX(0, cost_u+?), updated_ts=? "
            "WHERE code=?", (int(delta_u or 0), time.time(),
                             str(code or "")))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def click_log(user_id: int | None, platform: str, sku: str = "",
              url: str = "", campaign: str = "",
              context: str = "") -> int:
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO outbound_clicks(ts, user_id, platform, sku, url, "
            "campaign, context) VALUES(?,?,?,?,?,?,?)",
            (time.time(), user_id, (platform or "")[:32], (sku or "")[:120],
             (url or "")[:1000], (campaign or "")[:64], (context or "")[:32]))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def feedback_add_ext(user_id: int | None, kind: str = "other",
                     text: str = "", score: int | None = None,
                     source: str = "bot", context_json: str | dict | None = "",
                     verdict: str = "", name: str = "", cand: str = "",
                     platform: str = "", price_u: int | None = None,
                     variant: str = "", delta_pct: float | None = None) -> int:
    if isinstance(context_json, (dict, list)):
        try:
            context_json = json.dumps(context_json, ensure_ascii=False)
        except (TypeError, ValueError):
            context_json = ""
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO feedback(ts, user_id, verdict, name, cand, platform, "
            "price_u, variant, delta_pct, kind, source, text, score, "
            "context_json, status, priority) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'new',3)",
            (time.time(), user_id, str(verdict or "")[:16],
             (name or "")[:300], (cand or "")[:300], (platform or "")[:32],
             price_u, (variant or "")[:16], delta_pct,
             (kind or "other")[:24], (source or "bot")[:32],
             (text or "")[:2000], score, str(context_json or "")[:2000]))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


_FEEDBACK_COLS = ("id, ts, user_id, verdict, name, cand, platform, price_u, "
                  "variant, delta_pct, kind, source, text, score, "
                  "context_json, status, priority, cluster_id, fixed_commit, "
                  "notified_at")


def _feedback_row(r) -> dict:
    keys = [c.strip() for c in _FEEDBACK_COLS.split(",")]
    return dict(zip(keys, r))


def feedback_list_ext(days: int = 30, status: str | None = None,
                      kind: str | None = None, limit: int = 200) -> list[dict]:
    since = time.time() - max(1, int(days or 30)) * 86400
    where = ["ts>=?"]
    args: list = [since]
    if status:
        where.append("status=?")
        args.append(str(status))
    if kind:
        where.append("kind=?")
        args.append(str(kind))
    args.append(max(1, min(1000, int(limit or 200))))
    con = db()
    try:
        rows = con.execute(
            "SELECT " + _FEEDBACK_COLS + " FROM feedback WHERE "
            + " AND ".join(where) + " ORDER BY ts DESC LIMIT ?",
            tuple(args)).fetchall()
    finally:
        con.close()
    return [_feedback_row(r) for r in rows]


def feedback_get_ext(fid: int) -> dict | None:
    con = db()
    try:
        r = con.execute("SELECT " + _FEEDBACK_COLS + " FROM feedback "
                        "WHERE id=?", (int(fid),)).fetchone()
    finally:
        con.close()
    return _feedback_row(r) if r else None


def feedback_status_counts() -> dict:
    con = db()
    try:
        rows = con.execute(
            "SELECT COALESCE(status,'new'), COUNT(*) FROM feedback "
            "GROUP BY COALESCE(status,'new')").fetchall()
    finally:
        con.close()
    return {str(r[0]): int(r[1] or 0) for r in rows}


def feedback_update(fid: int, **fields) -> bool:
    allowed = ("status", "priority", "cluster_id", "fixed_commit",
               "notified_at", "kind", "text", "score", "source")
    sets, vals = [], []
    for k in allowed:
        if k in fields:
            v = fields[k]
            if k == "priority":
                v = max(0, min(3, int(v if v is not None else 3)))
            elif k == "cluster_id":
                v = int(v) if v is not None else None
            else:
                v = str(v or "")[:2000]
            sets.append(k + "=?")
            vals.append(v)
    if not sets:
        return False
    vals.append(int(fid))
    con = db()
    try:
        cur = con.execute("UPDATE feedback SET " + ", ".join(sets)
                          + " WHERE id=?", tuple(vals))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def feedback_pending(limit: int = 100) -> list[dict]:
    con = db()
    try:
        # M8 (25.12.2026): без COALESCE(status,'new') — индекс idx_feedback_status
        # используется; семантика та же (NULL трактуется как 'new').
        rows = con.execute(
            "SELECT " + _FEEDBACK_COLS + " FROM feedback "
            "WHERE status IS NULL OR status='new' "
            "ORDER BY ts ASC LIMIT ?",
            (max(1, min(500, int(limit or 100))),)).fetchall()
    finally:
        con.close()
    return [_feedback_row(r) for r in rows]


def _cluster_row(r) -> dict:
    return {"id": r[0], "ts": r[1], "updated_ts": r[2], "title": r[3],
            "category": r[4], "priority": int(r[5] or 3),
            "count": int(r[6] or 0), "status": r[7] or "open",
            "sample_json": r[8] or ""}


def feedback_cluster_add_or_inc(title: str, category: str = "other",
                                priority: int = 3,
                                sample: str = "") -> int:
    title = str(title or "").strip()[:200] or "Без темы"
    now = time.time()
    con = db()
    try:
        row = con.execute(
            "SELECT id FROM feedback_clusters WHERE status='open' AND title=? "
            "AND category=? ORDER BY id DESC LIMIT 1",
            (title, (category or "other")[:32])).fetchone()
        if row:
            cid = int(row[0])
            con.execute(
                "UPDATE feedback_clusters SET count=count+1, "
                "priority=MIN(priority, ?), updated_ts=?, "
                "sample_json=CASE WHEN COALESCE(sample_json,'')='' THEN ? "
                "ELSE sample_json END WHERE id=?",
                (int(priority), now, str(sample or "")[:1000], cid))
            con.commit()
            return cid
        cur = con.execute(
            "INSERT INTO feedback_clusters(ts, updated_ts, title, category, "
            "priority, count, status, sample_json) VALUES(?,?,?,?,?,1,'open',?)",
            (now, now, title, (category or "other")[:32], int(priority),
             str(sample or "")[:1000]))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def feedback_cluster_get(cluster_id: int) -> dict | None:
    """Одна кластер-запись по id (M2, 25.12.2026): точечное чтение вместо
    перечитывания списка кластеров на каждую запись триажа."""
    con = db()
    try:
        row = con.execute(
            "SELECT id, ts, updated_ts, title, category, priority, count, "
            "status, sample_json FROM feedback_clusters WHERE id=?",
            (int(cluster_id),)).fetchone()
    finally:
        con.close()
    return _cluster_row(row) if row else None


def feedback_cluster_list(limit: int = 100) -> list[dict]:
    con = db()
    try:
        rows = con.execute(
            "SELECT id, ts, updated_ts, title, category, priority, count, "
            "status, sample_json FROM feedback_clusters "
            "ORDER BY updated_ts DESC LIMIT ?",
            (max(1, min(500, int(limit or 100))),)).fetchall()
    finally:
        con.close()
    return [_cluster_row(r) for r in rows]


def feedback_task_add(cluster_id: int | None, title: str, spec_text: str = "",
                      status: str = "new") -> int:
    now = time.time()
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO feedback_tasks(ts, updated_ts, cluster_id, title, "
            "spec_text, status) VALUES(?,?,?,?,?,?)",
            (now, now, cluster_id, str(title or "")[:200],
             str(spec_text or "")[:4000], (status or "new")[:24]))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def feedback_task_ensure(cluster_id: int | None, title: str,
                         spec_text: str = "") -> int:
    con = db()
    try:
        row = con.execute(
            "SELECT id FROM feedback_tasks WHERE cluster_id IS ? AND "
            "status NOT IN ('done','rejected','deployed') "
            "ORDER BY id DESC LIMIT 1", (cluster_id,)).fetchone()
    finally:
        con.close()
    if row:
        return int(row[0])
    return feedback_task_add(cluster_id, title, spec_text)


def _task_row(r) -> dict:
    return {"id": r[0], "ts": r[1], "updated_ts": r[2], "cluster_id": r[3],
            "title": r[4], "spec_text": r[5], "status": r[6],
            "commit_hash": r[7] or "", "agent": r[8] or "",
            "note": r[9] or ""}


def feedback_task_list(limit: int = 100) -> list[dict]:
    con = db()
    try:
        rows = con.execute(
            "SELECT id, ts, updated_ts, cluster_id, title, spec_text, status, "
            "commit_hash, agent, note FROM feedback_tasks "
            "ORDER BY updated_ts DESC LIMIT ?",
            (max(1, min(500, int(limit or 100))),)).fetchall()
    finally:
        con.close()
    return [_task_row(r) for r in rows]


def feedback_task_get(tid: int) -> dict | None:
    con = db()
    try:
        r = con.execute(
            "SELECT id, ts, updated_ts, cluster_id, title, spec_text, status, "
            "commit_hash, agent, note FROM feedback_tasks WHERE id=?",
            (int(tid),)).fetchone()
    finally:
        con.close()
    return _task_row(r) if r else None


def feedback_task_update(tid: int, **fields) -> bool:
    allowed = ("status", "commit_hash", "agent", "note", "spec_text", "title")
    sets, vals = [], []
    for k in allowed:
        if k in fields:
            v = str(fields[k] or "")[:4000]
            sets.append(k + "=?")
            vals.append(v)
    if not sets:
        return False
    sets.append("updated_ts=?")
    vals.append(time.time())
    vals.append(int(tid))
    con = db()
    try:
        cur = con.execute("UPDATE feedback_tasks SET " + ", ".join(sets)
                          + " WHERE id=?", tuple(vals))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def content_post_add(kind: str, title: str, text: str,
                     payload_json=None, status: str = "draft",
                     channel: str = "") -> int:
    if not isinstance(payload_json, str):
        payload_json = json.dumps(payload_json or [], ensure_ascii=False)
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO content_posts(ts, kind, title, text, payload_json, "
            "status, channel) VALUES(?,?,?,?,?,?,?)",
            (time.time(), (kind or "deals")[:32], (title or "")[:200],
             str(text or ""), payload_json, (status or "draft")[:24],
             (channel or "")[:80]))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def content_post_get(pid: int) -> dict | None:
    con = db()
    try:
        r = con.execute(
            "SELECT id, ts, kind, title, text, payload_json, status, channel, "
            "published_ts, error FROM content_posts WHERE id=?",
            (int(pid),)).fetchone()
    finally:
        con.close()
    return _post_row(r) if r else None


def _post_row(r) -> dict:
    return {"id": r[0], "ts": r[1], "kind": r[2], "title": r[3],
            "text": r[4], "payload_json": r[5] or "", "status": r[6] or "draft",
            "channel": r[7] or "", "published_ts": r[8], "error": r[9] or ""}


def content_post_list(limit: int = 50, status: str | None = None) -> list[dict]:
    args: list = []
    q = ("SELECT id, ts, kind, title, text, payload_json, status, channel, "
         "published_ts, error FROM content_posts")
    if status:
        q += " WHERE status=?"
        args.append(str(status))
    q += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(500, int(limit or 50))))
    con = db()
    try:
        rows = con.execute(q, tuple(args)).fetchall()
    finally:
        con.close()
    return [_post_row(r) for r in rows]


def content_post_update(pid: int, **fields) -> bool:
    allowed = ("status", "channel", "published_ts", "error", "text", "title")
    sets, vals = [], []
    for k in allowed:
        if k in fields:
            v = fields[k]
            if k == "published_ts":
                v = float(v) if v is not None else None
            else:
                v = str(v or "")[:8000]
            sets.append(k + "=?")
            vals.append(v)
    if not sets:
        return False
    vals.append(int(pid))
    con = db()
    try:
        cur = con.execute("UPDATE content_posts SET " + ", ".join(sets)
                          + " WHERE id=?", tuple(vals))
        con.commit()
        ok = cur.rowcount > 0
    finally:
        con.close()
    # Волна A-review (FIX 1): правка text/title меняет обложку поста — сбросить
    # кэш байтов обложки (content_gen._IMAGE_BYTES_CACHE), иначе следующий
    # render_post_image отдаст устаревшие bytes. Статус/канал обложку не меняют.
    if ok and ("text" in fields or "title" in fields):
        try:
            import content_gen  # noqa: PLC0415 — ленивый импорт (store↔content_gen)
            content_gen.evict_image_cache(pid)
        except Exception:  # noqa: BLE001
            pass
    return ok


def content_delivery_upsert(post_id: int, network: str, target: str = "",
                            status: str = "published",
                            external_id: str = "", error: str = "") -> None:
    """Записать/обновить результат доставки поста на площадку (TG/Instagram)."""
    con = db()
    try:
        con.execute(
            "INSERT INTO content_deliveries(post_id, network, target, status, "
            "external_id, ts, error) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(post_id, network) DO UPDATE SET "
            "target=excluded.target, status=excluded.status, "
            "external_id=excluded.external_id, ts=excluded.ts, "
            "error=excluded.error",
            (int(post_id), str(network or "")[:24], str(target or "")[:120],
             str(status or "pending")[:24], str(external_id or "")[:120],
             time.time(), str(error or "")[:2000]))
        con.commit()
    finally:
        con.close()


def _delivery_row(r) -> dict:
    return {"post_id": int(r[0]), "network": r[1] or "", "target": r[2] or "",
            "status": r[3] or "pending", "external_id": r[4] or "",
            "ts": r[5], "error": r[6] or ""}


def content_delivery_list(post_id: int | None = None,
                          limit: int = 200) -> list[dict]:
    con = db()
    try:
        if post_id is not None:
            rows = con.execute(
                "SELECT post_id, network, target, status, external_id, ts, error "
                "FROM content_deliveries WHERE post_id=? ORDER BY id",
                (int(post_id),)).fetchall()
        else:
            rows = con.execute(
                "SELECT post_id, network, target, status, external_id, ts, error "
                "FROM content_deliveries ORDER BY id DESC LIMIT ?",
                (max(1, min(1000, int(limit or 200))),)).fetchall()
    finally:
        con.close()
    return [_delivery_row(r) for r in rows]


def content_delivery_map(post_ids: list[int]) -> dict[int, list[dict]]:
    ids = [int(x) for x in (post_ids or [])]
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    con = db()
    try:
        rows = con.execute(
            "SELECT post_id, network, target, status, external_id, ts, error "
            "FROM content_deliveries WHERE post_id IN (%s) ORDER BY id" % marks,
            tuple(ids)).fetchall()
    finally:
        con.close()
    out: dict[int, list[dict]] = {}
    for r in rows:
        d = _delivery_row(r)
        out.setdefault(int(d["post_id"]), []).append(d)
    return out


def search_log_add(query: str, products: list[dict], min_u: int | None = None,
                   max_u: int | None = None) -> int:
    """Сохранить реальную поисковую выдачу (для /top и контента)."""
    q = str(query or "").strip()[:120]
    if not q:
        return 0
    sample = []
    for p in (products or [])[:20]:
        if not isinstance(p, dict):
            continue
        try:
            sample.append({
                "id": p.get("id"),
                "name": str(p.get("name") or "")[:200],
                "brand": str(p.get("brand") or "")[:80],
                "salePriceU": p.get("salePriceU"),
                "priceU": p.get("priceU"),
                "rating": p.get("rating"),
                "feedbacks": p.get("feedbacks"),
            })
        except Exception:  # noqa: BLE001
            continue
    try:
        raw = json.dumps(sample, ensure_ascii=False)
    except (TypeError, ValueError):
        raw = "[]"
    con = db()
    try:
        cur = con.execute(
            "INSERT INTO search_log(ts, query, n, min_u, max_u, sample_json) "
            "VALUES(?,?,?,?,?,?)",
            (time.time(), q, len(products or []), min_u, max_u, raw))
        con.commit()
        return int(cur.lastrowid)
    finally:
        con.close()


def search_log_recent(days: int = 30, limit: int = 50) -> list[dict]:
    since = time.time() - max(1, int(days or 30)) * 86400
    con = db()
    try:
        rows = con.execute(
            "SELECT id, ts, query, n, min_u, max_u, sample_json FROM search_log "
            "WHERE ts>=? AND n>0 ORDER BY ts DESC LIMIT ?",
            (since, max(1, min(500, int(limit or 50))))).fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        try:
            sample = json.loads(r[6] or "[]")
        except (TypeError, ValueError):
            sample = []
        out.append({"id": r[0], "ts": r[1], "query": r[2], "n": int(r[3] or 0),
                    "min_u": r[4], "max_u": r[5], "products": sample})
    return out


def experiments_list() -> list[dict]:
    con = db()
    try:
        rows = con.execute(
            "SELECT code, name, metric, variants_json, status, winner, note, "
            "started_ts, updated_ts FROM experiments ORDER BY updated_ts DESC"
        ).fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        try:
            variants = json.loads(r[3] or "[]")
        except (TypeError, ValueError):
            variants = []
        out.append({"code": r[0], "name": r[1] or "", "metric": r[2] or "",
                    "variants": variants, "status": r[4] or "draft",
                    "winner": r[5] or "", "note": r[6] or "",
                    "started_ts": r[7], "updated_ts": r[8]})
    return out


def growth_overview(days: int = 30) -> dict:
    """Воронка продвижения по источникам/кампаниям, retention, фидбек, клики."""
    days = max(1, int(days or 30))
    now = time.time()
    since = int(now - days * 86400)
    con = db()
    try:
        rows = con.execute(
            "SELECT ts, user_id, event, platform, method, payload FROM events "
            "WHERE ts>=?", (since,)).fetchall()
        starts_all = con.execute(
            "SELECT user_id, payload FROM events WHERE event='start' AND "
            "user_id IS NOT NULL ORDER BY ts ASC, id ASC").fetchall()
        clicks = con.execute(
            "SELECT ts, user_id, platform, campaign FROM outbound_clicks "
            "WHERE ts>=?", (since,)).fetchall()
        fb_rows = con.execute(
            "SELECT kind, status, priority, score, verdict FROM feedback "
            "WHERE ts>=?", (since,)).fetchall()
        clusters = con.execute(
            "SELECT status, COUNT(*) FROM feedback_clusters GROUP BY status"
        ).fetchall()
        tasks = con.execute(
            "SELECT status, COUNT(*) FROM feedback_tasks GROUP BY status"
        ).fetchall()
        posts = con.execute(
            "SELECT status, COUNT(*) FROM content_posts GROUP BY status"
        ).fetchall()
        campaigns = campaign_list()
    finally:
        con.close()

    user_src: dict[int, str] = {}
    user_camp: dict[int, str] = {}
    for uid, payload in starts_all:
        if uid in user_src:
            continue
        bucket = source_bucket(payload)
        user_src[int(uid)] = bucket
        camp = str(payload or "").strip()[:64]
        head = camp.split("_", 1)[0].lower()
        user_camp[int(uid)] = camp if head in ("ad", "ch", "seo", "dir",
                                               "partner") else ""

    event_counts: dict[str, int] = {}
    day_map: dict[str, dict] = {}
    for i in range(days):
        d = time.strftime("%Y-%m-%d", time.localtime(now - i * 86400))
        day_map[d] = {"day": d, "starts": 0, "compares": 0, "users": set(),
                      "shares": 0, "pay_ok": 0}
    bucket_stats: dict[str, dict] = {}

    def _bs(bucket: str) -> dict:
        return bucket_stats.setdefault(bucket, {
            "source": bucket, "starts": 0, "users": set(), "active": set(),
            "compares": 0, "shares": 0, "pay_start": 0, "pay_ok": 0})

    period_users: set[int] = set()
    user_events: dict[int, list[float]] = {}
    first_start: dict[int, float] = {}
    active_users: set[int] = set()
    for ts, uid, event, platform, method, payload in rows:
        event = str(event or "")
        event_counts[event] = event_counts.get(event, 0) + 1
        try:
            fts = float(ts)
        except (TypeError, ValueError):
            continue
        dkey = time.strftime("%Y-%m-%d", time.localtime(fts))
        dm = day_map.get(dkey)
        if uid:
            uid = int(uid)
            period_users.add(uid)
            if dm is not None:
                dm["users"].add(uid)
            user_events.setdefault(uid, []).append(fts)
        if event == "start":
            bucket = user_src.get(uid or 0) or source_bucket(payload)
            st = _bs(bucket)
            st["starts"] += 1
            if uid:
                st["users"].add(uid)
            if dm is not None:
                dm["starts"] += 1
                if uid:
                    first_start.setdefault(uid, fts)
        elif event in ("compare", "compare_ok", "card", "price"):
            if uid:
                active_users.add(uid)
                st = _bs(user_src.get(uid, "organic"))
                st["active"].add(uid)
            if event == "compare_ok":
                if uid:
                    _bs(user_src.get(uid, "organic"))["compares"] += 1
                if dm is not None:
                    dm["compares"] += 1
        elif event == "share":
            if uid:
                _bs(user_src.get(uid, "organic"))["shares"] += 1
            if dm is not None:
                dm["shares"] += 1
        elif event == "pay_start":
            if uid:
                _bs(user_src.get(uid, "organic"))["pay_start"] += 1
        elif event == "pay_ok":
            if uid:
                _bs(user_src.get(uid, "organic"))["pay_ok"] += 1
            if dm is not None:
                dm["pay_ok"] += 1

    sources = []
    for bucket, st in sorted(bucket_stats.items(),
                             key=lambda kv: -kv[1]["starts"]):
        sources.append({
            "source": bucket, "starts": st["starts"],
            "users": len(st["users"]), "active": len(st["active"]),
            "compares": st["compares"], "shares": st["shares"],
            "pay_start": st["pay_start"], "pay_ok": st["pay_ok"],
            "activation_rate": round(len(st["active"]) / len(st["users"]), 3)
            if st["users"] else 0.0,
        })

    # Кампании: старты/активации/клики/стоимость/цена активации.
    starts_by_code: dict[str, int] = {}
    users_by_code: dict[str, set] = {}
    active_by_code: dict[str, set] = {}
    clicks_by_code: dict[str, int] = {}
    for ts, uid, event, platform, method, payload in rows:
        if event == "start" and payload:
            code = str(payload)[:64]
            starts_by_code[code] = starts_by_code.get(code, 0) + 1
            if uid:
                users_by_code.setdefault(code, set()).add(int(uid))
    for uid in active_users:
        code = user_camp.get(uid, "")
        if code:
            active_by_code.setdefault(code, set()).add(uid)
    clicks_by_platform: dict[str, int] = {}
    click_users: set[int] = set()
    for ts, uid, platform, campaign in clicks:
        clicks_by_platform[str(platform or "?")] = \
            clicks_by_platform.get(str(platform or "?"), 0) + 1
        if uid:
            click_users.add(int(uid))
        if campaign:
            clicks_by_code[campaign] = clicks_by_code.get(campaign, 0) + 1
    camp_out = []
    for c in campaigns:
        code = c["code"]
        act = len(active_by_code.get(code, set()))
        cost = int(c.get("cost_u") or 0)
        camp_out.append(dict(c, starts=starts_by_code.get(code, 0),
                             users=len(users_by_code.get(code, set())),
                             active=act, clicks=clicks_by_code.get(code, 0),
                             cac_u=(round(cost / act, 1) if act and cost
                                    else None),
                             over_budget=bool(c.get("budget_u")
                                              and cost > int(c["budget_u"]))))

    # Retention D1/D7 по стартам в периоде.
    d1_elig = d1_ret = d7_elig = d7_ret = 0
    for uid, st in first_start.items():
        evs = user_events.get(uid, [])
        if st + 86400 <= now:
            d1_elig += 1
            if any(st + 86400 <= t <= st + 2 * 86400 for t in evs):
                d1_ret += 1
        if st + 7 * 86400 <= now:
            d7_elig += 1
            if any(st + 6 * 86400 <= t <= st + 8 * 86400 for t in evs):
                d7_ret += 1

    fb_by_status: dict[str, int] = {}
    fb_by_kind: dict[str, int] = {}
    nps_scores: list[int] = []
    negatives = 0
    for kind, status, priority, score, verdict in fb_rows:
        fb_by_status[str(status or "new")] = \
            fb_by_status.get(str(status or "new"), 0) + 1
        fb_by_kind[str(kind or "match")] = \
            fb_by_kind.get(str(kind or "match"), 0) + 1
        if kind == "nps" and score is not None:
            nps_scores.append(int(score))
        if verdict == "other" or (kind == "help" and score == 0) or \
                (kind == "nps" and score is not None and int(score) <= 6):
            negatives += 1
    nps_avg = round(sum(nps_scores) / len(nps_scores), 1) if nps_scores else None

    series = [dict(day_map[k], users=len(day_map[k]["users"]))
              for k in sorted(day_map)]
    funnel_keys = ("start", "card", "compare", "compare_ok", "share",
                   "share_visit", "ref_start", "ref_bonus", "buy_link",
                   "pay_start", "pay_ok", "feedback", "survey_shown")
    return {
        "days": days,
        "generated_ts": int(now),
        "funnel": {k: event_counts.get(k, 0) for k in funnel_keys},
        "sources": sources,
        "campaigns": camp_out,
        "clicks": {"total": len(clicks),
                   "users": len(click_users),
                   "by_platform": clicks_by_platform},
        "retention": {
            "d1": round(d1_ret / d1_elig, 3) if d1_elig else None,
            "d7": round(d7_ret / d7_elig, 3) if d7_elig else None,
            "d1_eligible": d1_elig, "d7_eligible": d7_elig,
        },
        "feedback": {
            "total": len(fb_rows), "by_status": fb_by_status,
            "by_kind": fb_by_kind, "nps_avg": nps_avg,
            "nps_count": len(nps_scores), "negatives": negatives,
            "clusters": {str(k): int(v) for k, v in clusters},
            "tasks": {str(k): int(v) for k, v in tasks},
        },
        "content": {str(k): int(v) for k, v in posts},
        "series": series,
        "period_users": len(period_users),
        "active_users": len(active_users),
    }
