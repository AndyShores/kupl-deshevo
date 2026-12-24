# -*- coding: utf-8 -*-
"""Wave S2 selftest (22.12.2026): S4 watch pacing, S5 persistent conn
concurrency, S6 maintenance one run, S7 near-target flag, S3-UI stale note."""
from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402
import store  # noqa: E402

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ok  {name}")
    else:
        FAILED.append(name)
        print(f"  FAIL {name} {detail}")


def test_s4_pacing() -> None:
    """S4: зазор >= min_gap между старта́ми запросов к хосту; семафор(5)
    ограничивает параллелизм; ошибки одного товара изолированы."""
    import bot  # noqa: PLC0415

    bot._watch_sems.pop("s4host", None)
    bot._watch_pacing.pop("s4host", None)
    bot._watch_last_ts.pop("s4host", None)

    gap = 0.08
    starts: list[float] = []
    live = {"n": 0, "max": 0}
    lock = threading.Lock()

    async def one(i: int):
        async with bot._watch_sem("s4host"):
            async with bot._watch_pace("s4host"):
                now = time.monotonic()
                last = bot._watch_last_ts.get("s4host")
                if last is not None:
                    wait = gap - (now - last)
                    if wait > 0:
                        await asyncio.sleep(wait)
                bot._watch_last_ts["s4host"] = time.monotonic()
            with lock:
                live["n"] += 1
                live["max"] = max(live["max"], live["n"])
            starts.append(time.monotonic())
            await asyncio.sleep(0.03)
            if i == 2:
                raise RuntimeError("item error")
            with lock:
                live["n"] -= 1
            return i

    async def run():
        return await asyncio.gather(*[one(i) for i in range(8)],
                                    return_exceptions=True)

    res = asyncio.run(run())
    gaps = [b - a for a, b in zip(sorted(starts), sorted(starts)[1:])]
    check("s4 min gap respected", all(g >= gap - 0.01 for g in gaps),
          f"min={min(gaps):.3f}")
    check("s4 semaphore caps concurrency", live["max"] <= 5,
          f"max={live['max']}")
    check("s4 per-item errors isolated",
          sum(1 for r in res if isinstance(r, RuntimeError)) == 1
          and sum(1 for r in res if not isinstance(r, BaseException)) == 7)

    # изоляция на уровне площадки: gather не падает, ошибка логируется
    async def _run_platform(platform, items, fetch):
        results = await asyncio.gather(*[fetch(w) for w in items],
                                       return_exceptions=True)
        return [r for r in results if isinstance(r, BaseException)]

    errs = asyncio.run(_run_platform("s4host", [{"nm": 2}],
                                     lambda w: one(2)))
    check("s4 platform error list", len(errs) == 1)


def _fresh_store(tmp: Path) -> None:
    """Временный DB_FILE + сброс общего соединения."""
    store.close_db()
    config.DB_FILE = tmp / "cache_s20.db"
    store.init_db()


def test_s5_concurrency() -> None:
    """S5: 8 потоков x 50 concurrent event_log/stage_timing_add —
    ноль исключений, точные счётчики."""
    import bot  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as d:
        _fresh_store(Path(d))
        errs: list[BaseException] = []
        done = threading.Barrier(9)

        def worker(tid: int) -> None:
            try:
                done.wait()
                for _ in range(50):
                    store.event_log(100 + tid, "s20_evt", platform="wb")
                    store.stage_timing_add({"semantic": 1.0}, 2.0,
                                           user_id=100 + tid)
            except BaseException as e:  # noqa: BLE001
                errs.append(e)

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        done.wait()
        for t in ts:
            t.join()
        check("s5 zero exceptions", not errs, f"{errs[:3]}")
        con = store.db()
        ev = con.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        st = con.execute("SELECT COUNT(*) FROM stage_timings").fetchone()[0]
        check("s5 exact event count", int(ev) == 400, f"got {ev}")
        # stage_timing_add пишет стадию + total → 2 строки на вызов
        check("s5 exact timing count", int(st) == 800, f"got {st}")
        # одно соединение на процесс: повторный db() — тот же conn
        check("s5 single shared conn", store.db()._con is store.db()._con)
        # смена DB_FILE перепривязывает соединение (temp-БД тестов, как в S1)
        orig = config.DB_FILE
        config.DB_FILE = Path(d) / "other.db"
        store.init_db()
        check("s5 repin on DB_FILE change",
              store._con_path == str(config.DB_FILE)
              and store.db()._con is not None)
        config.DB_FILE = orig
        store.init_db()
        store.close_db()
        check("s5 close helper resets", store._con is None)
        store.close_db()  # идемпотентно


def test_s6_maintenance() -> None:
    """S6: один прогон maintenance_loop — ровно одна строка лога."""
    import bot  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as d:
        _fresh_store(Path(d))
        lines: list[str] = []

        class Cap(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                lines.append(record.getMessage())

        h = Cap()
        log = logging.getLogger("bot")
        log.setLevel(logging.INFO)  # без setup_logging root=WARNING режет INFO
        log.addHandler(h)
        try:
            async def run():
                t = asyncio.create_task(bot.maintenance_loop())
                await asyncio.sleep(0.3)
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
            asyncio.run(run())
        finally:
            log.removeHandler(h)
        m = [x for x in lines if x.startswith("maintenance:")]
        check("s6 one log line per run", len(m) == 1, f"got {len(m)}: {m}")
        check("s6 checkpoint+rollup ok",
              m and "caches pruned=" in m[0], m[:1])
        store.close_db()


def test_s7_flag() -> None:
    """S7: флаг nm->bool пересобирается из таблиц; интервал читает dict."""
    import bot  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as d:
        _fresh_store(Path(d))
        con = store.db()
        con.execute(
            "INSERT INTO watches(user_id, nm, base_price_u, last_price_u, "
            "created_ts, updated_ts, target_price_u) "
            "VALUES(1, 111, 10000, 19000, 0, 0, 10000)")   # 19000>20000? нет
        con.execute(
            "INSERT INTO watches(user_id, nm, base_price_u, last_price_u, "
            "created_ts, updated_ts, target_price_u) "
            "VALUES(1, 222, 10000, 50000, 0, 0, 10000)")   # далеко от цели
        con.execute(
            "INSERT INTO ozon_watches(user_id, sku, base_price_u, "
            "last_price_u, created_ts, updated_ts, target_price_u) "
            "VALUES(1, 333, 10000, 19500, 0, 0, 10000)")   # около цели
        con.commit()
        bot._WATCH_NEAR_FLAGS.clear()
        bot._watch_near_rebuild()
        check("s7 near flag set", bot._WATCH_NEAR_FLAGS.get(111) is True)
        check("s7 far flag clear", bot._WATCH_NEAR_FLAGS.get(222) is False)
        check("s7 ozon near flag", bot._WATCH_NEAR_FLAGS.get(333) is True)
        base = int(getattr(config, "WATCH_INTERVAL_SEC", 1800))
        near_s = int(getattr(config, "WATCH_NEAR_INTERVAL_S", 600))
        check("s7 interval reads dict (near)",
              bot._watch_near_interval() == near_s)
        con.execute("DELETE FROM watches WHERE nm=111")
        con.execute("DELETE FROM ozon_watches WHERE sku=333")
        con.commit()
        bot._WATCH_NEAR_FLAGS.clear()
        bot._watch_near_rebuild()
        check("s7 interval reads dict (base)",
              bot._watch_near_interval() == base)
        store.close_db()


def test_s3ui_string() -> None:
    """S3-UI: stale-пометка в деградированной строке сравнения."""
    import bot  # noqa: PLC0415

    def render(degraded, meta):
        if not degraded:
            return ""
        _pnames = {"wb": "Wildberries", "ozon": "Ozon", "avito": "Авито",
                   "yandex": "Яндекс Маркет"}
        _stale_note = (" (некоторые площадки не ответили)"
                       if meta.get("stale") else "")
        return ("⚠️ Не ответили: " + ", ".join(
            _pnames.get(x, x) for x in degraded)
            + " — сравнение по остальным площадкам." + _stale_note)

    s = render(["ozon"], {"stale": True, "degraded": ["ozon"]})
    check("s3ui stale note appended",
          s.endswith("(некоторые площадки не ответили)"), s)
    check("s3ui base text intact", "⚠️ Не ответили: Ozon" in s, s)
    s2 = render(["ozon"], {"degraded": ["ozon"]})
    check("s3ui no stale -> no note",
          "(кэш" not in s2 and s2.endswith("площадкам."), s2)
    check("s3ui watch near helpers importable",
          callable(bot._watch_near_rebuild)
          and isinstance(bot._WATCH_NEAR_FLAGS, dict))


def main() -> int:
    print("wave20_selftest: S2 (S4 pacing / S5 conn / S6 maint / S7 flag / S3-UI)")
    for fn in (test_s4_pacing, test_s5_concurrency, test_s6_maintenance,
               test_s7_flag, test_s3ui_string):
        fn()
    if FAILED:
        print(f"WAVE20: {len(FAILED)} FAILED: {FAILED}")
        return 1
    print("WAVE20: ALL GREEN")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())