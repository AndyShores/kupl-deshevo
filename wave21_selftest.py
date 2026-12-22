# -*- coding: utf-8 -*-
"""Wave 21 (22.12.2026): надёжность R1-R4.

Без сети и прод-БД: временная SQLite, заглушки площадок.
Покрывает:
  R1) два конкурентных сравнения держат раздельные трассы/флаги
      (contextvars, fallback-словарь без контекста, LAST_TRACE-прокси);
  R2) breaker: closed → open → half-open → (отказ: cooldown*2) /
      (успех: closed, fails=0);
  R3) platform_metrics: строки пишутся, /health-агрегаты p50/p90/err_share;
  R4) потерянная запись в SQLite → logger.warning + счётчик
      store_lost_writes без исключения.
"""
import asyncio
import io
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                              errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import bot  # noqa: E402
import config  # noqa: E402
import cross  # noqa: E402
import store  # noqa: E402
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


def run(coro):
    return asyncio.run(coro)


# ---------------- R1: конкурентные трассы ----------------
async def _t_r1():
    # fallback: контекст ещё не создавался → get_trace() = _FALLBACK_TRACE
    check("R1: fallback без контекста — общий словарь",
          bot.get_trace() is bot._FALLBACK_TRACE)

    async def compare(tag, sec):
        bot._trace_reset()
        verdict.clear_review_flags()
        bot._trace_stage(f"st_{tag}", sec)
        bot.set_stage("total", sec)
        verdict.set_review_flags(f"flag_{tag}")
        await asyncio.sleep(0.05)
        # LAST_TRACE-прокси видит трассу ТЕКУЩЕГО сравнения
        proxy = (bot.LAST_TRACE.get("stages") or {}).get(f"st_{tag}")
        return (tag,
                dict(bot.get_trace().get("stages") or {}),
                sorted(verdict.get_review_flags()),
                proxy)

    a, b = await asyncio.gather(compare("a", 0.25), compare("b", 0.40))
    check("R1: сравнение A — только своя трасса",
          a[1] == {"st_a": 0.25, "total": 0.25}, a[1])
    check("R1: сравнение B — только своя трасса",
          b[1] == {"st_b": 0.4, "total": 0.4}, b[1])
    check("R1: флаги риска не смешиваются",
          a[2] == ["flag_a"] and b[2] == ["flag_b"], (a[2], b[2]))
    check("R1: LAST_TRACE-прокси делегирует в контекст",
          a[3] == 0.25 and b[3] == 0.4, (a[3], b[3]))
    check("R1: reset даёт свежий пустой словарь",
          len(bot.LAST_TRACE) == 0 and bot.get_trace() == {},
          (len(bot.LAST_TRACE), bot.get_trace()))


# ---------------- R2: breaker half-open ----------------
def _t_r2():
    cross.breaker_reset()
    st0 = cross.breaker_status()["wb"]
    check("R2: старт — closed", st0["state"] == "closed"
          and st0["open"] is False, st0)

    for _ in range(int(config.PLATFORM_BREAKER_FAILS)):
        cross._breaker_fail("wb")
    st1 = cross.breaker_status()["wb"]
    check("R2: после N отказов — open",
          st1["state"] == "open" and st1["open"] is True, st1)

    # cooldown истёк → half-open-eligible (status READ-ONLY: probe не тронут)
    cross._BREAKER["wb"]["open_until"] = time.monotonic() - 1
    st2 = cross.breaker_status()["wb"]
    check("R2: cooldown истёк → half-open-eligible, probe не потреблён",
          st2["state"] == "half-open" and st2["open"] is False
          and cross._BREAKER["wb"]["probe"] is False,
          (st2, cross._BREAKER["wb"]))
    # реальный запрос захватывает единственный probe
    check("R2: запрос после cooldown захватывает probe",
          cross._breaker_open("wb") is False
          and cross._BREAKER["wb"]["probe"] is True)
    # probe в полёте — конкурентные запросы ждут
    check("R2: probe в полёте — конкурентные запросы ждут",
          cross._breaker_open("wb") is True)

    # probe провалился → open с cooldown*2 (кап 3600)
    cross._breaker_fail("wb")
    st3 = cross.breaker_status()["wb"]
    cd = float(cross._BREAKER["wb"]["cooldown"])
    base = float(getattr(config, "PLATFORM_BREAKER_COOLDOWN_S", 600))
    check("R2: probe-отказ → open, cooldown удвоен",
          st3["state"] == "open" and cd == min(base * 2, 3600), (st3, cd))

    # успех probe → closed, fails=0
    cross._BREAKER["wb"]["open_until"] = time.monotonic() - 1
    cross._breaker_open("wb")          # half-open
    cross._breaker_ok("wb")
    st4 = cross.breaker_status()["wb"]
    check("R2: probe-успех → closed, fails=0",
          st4["state"] == "closed" and st4["fails"] == 0
          and st4["open"] is False, st4)
    cross.breaker_reset()


# ---------------- FIX3: read-only polls + timeout path ----------------
def _t_r2_poll():
    """(a) poll после истечения cooldown не потребляет probe и оставляет
    half-open-eligible; следующий реальный запрос его захватывает.
    (c) повторные poll-ы идемпотентны."""
    cross.breaker_reset()
    for _ in range(int(config.PLATFORM_BREAKER_FAILS)):
        cross._breaker_fail("wb")
    cross._BREAKER["wb"]["open_until"] = time.monotonic() - 1
    snap = dict(cross._BREAKER["wb"])
    states = set()
    for _ in range(5):
        s = cross.breaker_status()["wb"]
        states.add(s["state"])
        if s != cross.breaker_status()["wb"]:
            raise AssertionError("poll не идемпотентен")
    check("FIX3a: 5 poll-ов → всегда half-open-eligible",
          states == {"half-open"}, states)
    check("FIX3c: poll-ы не мутировали probe/fails/open_until",
          cross._BREAKER["wb"] == snap, (cross._BREAKER["wb"], snap))
    check("FIX3a: реальный запрос после poll-ов захватывает probe",
          cross._breaker_open("wb") is False
          and cross._BREAKER["wb"]["probe"] is True)
    cross._breaker_ok("wb")
    cross.breaker_reset()


async def _t_r2_timeout():
    """(b) таймаут площадки: probe очищается + пишется fail-метрика."""
    orig_to = config.PLATFORM_TIMEOUT_S
    config.PLATFORM_TIMEOUT_S = 0.05
    orig_off = (cross._ozon_offers, cross._avito_offers,
                cross._yandex_offers)

    async def slow_wb(*a, **k):
        await asyncio.sleep(1.0)      # гарантированный таймаут wait_for
        return ({"platform": "wb", "label": "WB", "price_u": 1,
                 "url": "u", "top": []}, False, False)

    async def ok_oz(*a, **k):
        return ({"platform": "ozon", "label": "Ozon", "price_u": 2,
                 "url": "u", "top": []}, False)

    async def ok_av(*a, **k):
        return ({"platform": "avito", "label": "Авито", "price_u": 3,
                 "url": "u", "top": []}, False)

    async def ok_ya(*a, **k):
        return ({"platform": "yandex", "label": "ЯМ", "price_u": 4,
                 "url": "u", "top": []}, False)

    try:
        (cross._ozon_offers, cross._avito_offers,
         cross._yandex_offers) = (ok_oz, ok_av, ok_ya)
        cross._wb_offers = slow_wb
        res = await cross.offers("Кроссовки Тест FIX3b")
        check("FIX3b: offers деградировал без wb (частичный ответ)",
              len(res) == 3 and "wb" in (cross.last_degraded() or []),
              (res, cross.last_degraded()))
        st = cross.breaker_status()["wb"]
        check("FIX3b: probe очищен после таймаута (не залип half-open)",
              st["probe"] is False and st["state"] in ("open", "closed"),
              st)
        con = store.db()
        try:
            row = con.execute(
                "SELECT ok FROM platform_metrics WHERE pid='wb' "
                "ORDER BY rowid DESC LIMIT 1").fetchone()
        finally:
            con.close()
        check("FIX3b: fail-метрика площадки записана (ok=0)",
              row is not None and int(row[0]) == 0, row)
    finally:
        (cross._ozon_offers, cross._avito_offers,
         cross._yandex_offers) = orig_off
        config.PLATFORM_TIMEOUT_S = orig_to
        cross.breaker_reset()


# ---------------- R3: platform_metrics ----------------
async def _t_r3():
    orig_ttl = config.OFFERS_CACHE_TTL_S
    config.OFFERS_CACHE_TTL_S = 0
    orig = (cross._wb_offers, cross._ozon_offers, cross._avito_offers,
            cross._yandex_offers)
    # чистим метрики предыдущих тестов (общая тестовая SQLite)
    con0 = store.db()
    try:
        con0.execute("DELETE FROM platform_metrics")
        con0.commit()
    finally:
        con0.close()

    async def ok_wb(*a, **k):
        return ({"platform": "wb", "label": "Wildberries",
                 "price_u": 9000, "url": "u", "top": []}, False, False)

    async def ok_oz(*a, **k):
        return ({"platform": "ozon", "label": "Ozon",
                 "price_u": 8500, "url": "u", "top": []}, False)

    async def deg_av(*a, **k):
        return (None, True)

    async def ok_ya(*a, **k):
        return ({"platform": "yandex", "label": "ЯМ",
                 "price_u": 8000, "url": "u", "top": []}, False)

    try:
        (cross._wb_offers, cross._ozon_offers, cross._avito_offers,
         cross._yandex_offers) = (ok_wb, ok_oz, deg_av, ok_ya)
        res = await cross.offers("Кроссовки Тест R3")
        check("R3: offers вернул частичный результат", len(res) == 3, res)
    finally:
        (cross._wb_offers, cross._ozon_offers, cross._avito_offers,
         cross._yandex_offers) = orig
        config.OFFERS_CACHE_TTL_S = orig_ttl
        cross.breaker_reset()

    con = store.db()
    try:
        rows = con.execute(
            "SELECT pid, ms, ok FROM platform_metrics").fetchall()
    finally:
        con.close()
    by = {}
    for pid, ms, ok in rows:
        by.setdefault(str(pid), []).append((float(ms), int(ok)))
    check("R3: platform_metrics — строки по всем 4 площадкам",
          set(by) == {"wb", "ozon", "avito", "yandex"}, sorted(by))
    check("R3: ms записаны >= 0",
          all(ms >= 0 for xs in by.values() for ms, _ in xs))
    check("R3: ok-флаги — degraded-площадка провалена",
          by.get("avito", [(0, 1)])[-1][1] == 0
          and all(ok == 1 for p in ("wb", "ozon", "yandex")
                  for _, ok in by.get(p, [])), by)

    st = store.platform_stats(24)
    check("R3: /health-агрегаты p50/p90/err_share по площадкам",
          set(st) == {"wb", "ozon", "avito", "yandex"}
          and all("p50" in v and "p90" in v and "err_share" in v
                  for v in st.values())
          and st["avito"]["err_share"] == 1.0
          and st["wb"]["err_share"] == 0.0, st)


# ---------------- R4: потерянные записи ----------------
def _t_r4(mem):
    store._store_lost_writes = 0
    before = store.store_lost_writes()
    store._write_lost("test_op")
    after = store.store_lost_writes()
    check("R4: счётчик инкрементирован без исключения",
          before == 0 and after == before + 1, (before, after))
    records = list(mem.buffer)
    recs = [r for r in records
            if r.name == "store" and "store write lost" in r.getMessage()]
    check("R4: logger.warning('store write lost: %s', op)",
          bool(recs) and recs[-1].getMessage() == "store write lost: test_op",
          [r.getMessage() for r in records][-3:])
    store._store_lost_writes = 0


def main():
    orig_db = config.DB_FILE
    tmpdir = tempfile.mkdtemp(prefix="wave21_")
    root = logging.getLogger()
    from logging import handlers  # noqa: PLC0415
    mem = handlers.MemoryHandler(capacity=200)
    mem.setTarget(logging.NullHandler())
    old_level = root.level
    root.addHandler(mem)
    root.setLevel(logging.WARNING)
    try:
        config.DB_FILE = Path(tmpdir) / "test.db"
        store.init_db()

        run(_t_r1())
        _t_r2()
        _t_r2_poll()
        run(_t_r2_timeout())
        run(_t_r3())

        store._write_lost("probe")
        _t_r4(mem)
    finally:
        root.removeHandler(mem)
        root.setLevel(old_level)
        config.DB_FILE = orig_db
        shutil.rmtree(tmpdir, ignore_errors=True)

    print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
    if FAILS:
        print("FAILED:", FAILS)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
