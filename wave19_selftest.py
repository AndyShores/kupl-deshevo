# -*- coding: utf-8 -*-
"""Wave 19 (22.12.2026): скорость — кэш мэтчинга, таймаут площадок, serve-stale.

Без сети: моки платформ cross._*_offers и fallback'а semantic.check_candidates.
Покрывает:
  S1  match_cache: hit пропускает LLM, miss → LLM → запись; ключ зависит от
      версии промпта и версии порогов; TTL 7 дней (просрочка → промах);
      prune_caches чистит match_cache;
  S2  PLATFORM_TIMEOUT_S: дефолт 25, переопределение через env, cross
      использует значение config;
  S3  serve-stale: частичный результат кэшируется с degraded-списком; при
      протухшей записи (<= 3x TTL) и всех площадках под breaker'ом отдаётся
      устаревший кэш с meta stale=True; при восстановлении площадок —
      живой сбор.
"""
import asyncio
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import config  # noqa: E402
import cross  # noqa: E402
import semantic  # noqa: E402
import store  # noqa: E402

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


def run(coro):
    return asyncio.run(coro)


class _FakeFallback:
    """Мок fallback'а check_candidates: считает вызовы, отдаёт заданный ответ."""

    def __init__(self, res):
        self.res = res
        self.calls = 0

    async def __call__(self, name, cands, src_params):
        self.calls += 1
        return self.res


def _item(platform, price_u):
    return {"platform": platform, "label": platform, "price_u": price_u,
            "url": "u-" + platform, "top": []}


def _set_offers_ts(key, age_s):
    con = store.db()
    try:
        con.execute("UPDATE offers_cache SET ts=? WHERE key=?",
                    (time.time() - age_s, key))
        con.commit()
    finally:
        con.close()


def _set_match_ts(key, age_s):
    con = store.db()
    try:
        con.execute("UPDATE match_cache SET ts=? WHERE key=?",
                    (time.time() - age_s, key))
        con.commit()
    finally:
        con.close()


orig_db = config.DB_FILE
orig_sem = config.SEMANTIC_ENABLED
orig_timeout = config.PLATFORM_TIMEOUT_S
tmpdir = tempfile.mkdtemp(prefix="wave19_")
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()

    # ---------------- S1: кэш мэтчинга ----------------
    config.SEMANTIC_ENABLED = False  # без LLM-карточек — только fallback

    k_same = semantic.match_key("Наушники Топ", "Наушники Вторые")
    store.match_cache_set(k_same, "same")
    ff = _FakeFallback([True])
    out = run(semantic.check_candidates("Наушники Топ",
                                        [{"title": "Наушники Вторые"}],
                                        "", fallback=ff))
    check("S1: cache hit → вердикт без вызова LLM",
          out == [True] and ff.calls == 0, (out, ff.calls))

    ff2 = _FakeFallback([False])
    out2 = run(semantic.check_candidates("Товар А", [{"title": "Товар Б"}],
                                         "", fallback=ff2))
    k_miss = semantic.match_key("Товар А", "Товар Б")
    check("S1: miss → LLM вызван и вердикт сохранён",
          out2 == [False] and ff2.calls == 1
          and store.match_cache_get(k_miss) == "other",
          (out2, ff2.calls, store.match_cache_get(k_miss)))

    k1 = semantic.match_key("X", "Y")
    orig_pv = semantic._PROMPT_VERSION
    semantic._PROMPT_VERSION = "test-v2"
    k2 = semantic.match_key("X", "Y")
    semantic._PROMPT_VERSION = orig_pv
    check("S1: ключ меняется с версией промпта", k1 != k2, (k1, k2))

    k3 = semantic.match_key("X", "Y")
    orig_tv = semantic._THRESHOLDS_VERSION
    semantic._THRESHOLDS_VERSION = "test-v2"
    k4 = semantic.match_key("X", "Y")
    semantic._THRESHOLDS_VERSION = orig_tv
    check("S1: ключ меняется с версией порогов", k3 != k4, (k3, k4))

    k5 = semantic.match_key("TTL", "Проверка")
    store.match_cache_set(k5, "same")
    fresh_ok = store.match_cache_get(k5) == "same"
    _set_match_ts(k5, 8 * 86400)  # 8 дней > TTL 7 дней
    check("S1: TTL 7 дней — свежая запись есть, просроченная → промах",
          fresh_ok and store.match_cache_get(k5) is None)

    k6 = semantic.match_key("Prune", "Test")
    store.match_cache_set(k6, "other")
    _set_match_ts(k6, 40 * 86400)
    store.prune_caches(keep_days=30)
    check("S1: prune_caches (CACHE_KEEP_DAYS) чистит match_cache",
          store.match_cache_get(k6) is None)

    config.SEMANTIC_ENABLED = orig_sem

    # ---------------- S2: таймаут площадок ----------------
    check("S2: PLATFORM_TIMEOUT_S дефолт 25",
          float(config.PLATFORM_TIMEOUT_S) == 25.0,
          config.PLATFORM_TIMEOUT_S)
    env = dict(os.environ)
    env["PLATFORM_TIMEOUT_S"] = "30"
    r = subprocess.run(
        [sys.executable, "-c", "import config; print(config.PLATFORM_TIMEOUT_S)"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    check("S2: env PLATFORM_TIMEOUT_S=30 переопределяет дефолт",
          r.returncode == 0 and float(r.stdout.strip()) == 30.0,
          (r.returncode, r.stdout.strip(), r.stderr[:200]))

    # cross использует значение config: медленная площадка режется по таймауту
    config.PLATFORM_TIMEOUT_S = 0.5
    slow_calls = []

    async def slow_ozon(*a, **k):
        slow_calls.append("ozon")
        await asyncio.sleep(1.5)
        return _item("ozon", 1000), False

    async def fast_wb(*a, **k):
        return _item("wb", 9000), False, False

    async def fast_avito(*a, **k):
        return _item("avito", 8000), False

    async def fast_yandex(*a, **k):
        return _item("yandex", 8700), False

    orig2 = (cross._wb_offers, cross._ozon_offers, cross._avito_offers,
             cross._yandex_offers)
    cross._wb_offers, cross._ozon_offers = fast_wb, slow_ozon
    cross._avito_offers, cross._yandex_offers = fast_avito, fast_yandex
    try:
        meta5 = {}
        res5 = run(cross.offers("Медленный товар", None, None,
                                use_cache=False, meta=meta5))
        check("S2: cross режет площадку по config.PLATFORM_TIMEOUT_S",
              slow_calls and "ozon" in (meta5.get("degraded") or [])
              and len(res5) == 3,
              (slow_calls, meta5, res5))
    finally:
        (cross._wb_offers, cross._ozon_offers, cross._avito_offers,
         cross._yandex_offers) = orig2
    config.PLATFORM_TIMEOUT_S = orig_timeout

    # ---------------- S3: частичный кэш + serve-stale ----------------
    calls = {"wb": 0, "ozon": 0, "avito": 0, "yandex": 0}

    async def wb_ok(*a, **k):
        calls["wb"] += 1
        return _item("wb", 9000), False, False

    async def ozon_ok(*a, **k):
        calls["ozon"] += 1
        return _item("ozon", 8500), False

    async def avito_down(*a, **k):
        calls["avito"] += 1
        return None, True

    async def yandex_down(*a, **k):
        calls["yandex"] += 1
        return None, True

    orig = (cross._wb_offers, cross._ozon_offers, cross._avito_offers,
            cross._yandex_offers)
    cross._wb_offers, cross._ozon_offers = wb_ok, ozon_ok
    cross._avito_offers, cross._yandex_offers = avito_down, yandex_down
    cross.breaker_reset()
    config.OFFERS_CACHE_TTL_S = 600
    title = "Наушники Тест S3"
    ck = cross._offers_cache_key(title, None, None)
    try:
        meta = {}
        res = run(cross.offers(title, None, None, use_cache=True, meta=meta))
        raw = store.offers_cache_get(ck)
        check("S3: частичный результат кэшируется с degraded-списком",
              len(res) == 2 and meta.get("degraded") == ["avito", "yandex"]
              and raw and raw["payload"].get("degraded") == ["avito", "yandex"],
              (res, meta, raw))

        # запись протухла (1000 с > 600, но <= 3x600), площадки под breaker'ом
        _set_offers_ts(ck, 1000)
        cross.breaker_reset()
        for _ in range(int(config.PLATFORM_BREAKER_FAILS)):
            cross._breaker_fail("avito")
            cross._breaker_fail("yandex")
        cross._last_degraded = []
        meta2 = {}
        res2 = run(cross.offers(title, None, None, use_cache=True, meta=meta2))
        check("S3: stale-кэш отдаётся, когда все недостающие площадки "
              "под breaker'ом (без живого сбора)",
              meta2.get("stale") is True
              and meta2.get("degraded") == ["avito", "yandex"]
              and meta2.get("cached") is True
              and len(res2) == 2
              and sum(calls.values()) == 4,
              (meta2, res2, calls))

        # площадки восстановились → живой сбор, без stale
        cross.breaker_reset()
        cross._last_degraded = []

        async def avito_up(*a, **k):
            calls["avito"] += 1
            return _item("avito", 8000), False

        async def yandex_up(*a, **k):
            calls["yandex"] += 1
            return _item("yandex", 8700), False

        cross._avito_offers, cross._yandex_offers = avito_up, yandex_up
        _set_offers_ts(ck, 1000)
        meta3 = {}
        res3 = run(cross.offers(title, None, None, use_cache=True, meta=meta3))
        check("S3: площадки восстановлены → живой сбор, stale не отдаётся",
              not meta3.get("stale") and meta3.get("cached") is False
              and len(res3) == 4 and calls["avito"] > 1
              and calls["yandex"] > 1,
              (meta3, res3, calls))

        # слишком старая запись (> 3x TTL) → живой сбор
        _set_offers_ts(ck, 4000)
        meta4 = {}
        res4 = run(cross.offers(title, None, None, use_cache=True, meta=meta4))
        check("S3: запись старше 3x TTL → stale не отдаётся",
              not meta4.get("stale") and len(res4) == 4,
              (meta4, res4))
    finally:
        (cross._wb_offers, cross._ozon_offers, cross._avito_offers,
         cross._yandex_offers) = orig
        config.OFFERS_CACHE_TTL_S = 600
        cross.breaker_reset()

finally:
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", FAILS)
sys.exit(1 if FAILS else 0)