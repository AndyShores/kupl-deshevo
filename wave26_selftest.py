# -*- coding: utf-8 -*-
"""Wave 26 (23.12.2026): точность поиска/распознавания по итогам ретестов.

Проверки:
  W6  семантика: конфликт бренда — вето (в т.ч. по полю b карточек), суббренд
      Redmi при Xiaomi — не конфликт;
  W7  допуски diag/size: 55″ ≠ 52″, 42 ≠ 43, 55″ ≡ 55″;
  W9  ранжирование _finish: мягкий бонус за отзывы/рейтинг (лот с 0 отзывов
      не выигрывает при близкой цене, при большой разнице выбор по цене);
  W10 _similar 5b: кандидат без модели при модели у источника — only при
      общем бренде и совпадении остальных значимых слов.
"""
import io
import os
import sys
import asyncio
import sqlite3
import tempfile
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


# --- W7: допуски атрибутов ---
check("W7 diag 55 vs 52 — разные",
      semantic._attr_equal("diag", "55in", "52in") is False)
check("W7 diag 55 vs 55 — равны",
      semantic._attr_equal("diag", "55in", "55in"), True)
check("W7 diag 55 vs 54.6 — равны (округление)",
      semantic._attr_equal("diag", "55in", "54.6in"), True)
check("W7 diag 55 vs 54 — разные",
      semantic._attr_equal("diag", "55in", "54in") is False)
check("W7 size 42 vs 43 — разные",
      semantic._attr_equal("size", "42", "43") is False)
check("W7 size 42 vs 42 — равны",
      semantic._attr_equal("size", "42", "42"), True)

# --- W6: конфликт бренда — вето ---
sc = {"k": "product", "b": "Samsung", "t": "смартфон", "m": "S24",
      "s": {"ram": "8 GB", "storage": "256 GB"}}
cc = {"k": "product", "b": "Xiaomi", "t": "смартфон", "m": "S24",
      "s": {"ram": "8 GB", "storage": "256 GB"}}
v, why = semantic.score_pair("Samsung Galaxy S24 8/256",
                             "Xiaomi Galaxy S24 8/256", sc, cc)
check("W6 бренд-вето: Samsung vs Xiaomi → False", v is False, (v, why))
cc_ok = dict(cc, b="Samsung")
v2, why2 = semantic.score_pair("Samsung Galaxy S24 8/256",
                               "Samsung Galaxy S24 8/256", sc, cc_ok)
check("W6 тот же бренд — True", v2 is True, (v2, why2))
sc_r = {"k": "product", "b": "Xiaomi", "t": "смартфон", "m": "Note 13", "s": {}}
cc_r = {"k": "product", "b": "Redmi", "t": "смартфон", "m": "Note 13", "s": {}}
v3, why3 = semantic.score_pair("Xiaomi Redmi Note 13", "Redmi Note 13",
                               sc_r, cc_r)
check("W6 суббренд Redmi/Xiaomi — не вето", v3 is True, (v3, why3))

# --- W9: мягкий бонус за отзывы/рейтинг в _finish ---
it = cross._finish("wb", "Wildberries", [
    (1500, {"title": "A", "url": "https://w/1", "rating": 0, "reviews": 0}),
    (1600, {"title": "B", "url": "https://w/2", "rating": 4.8, "reviews": 120}),
])
check("W9 близкая цена: проверенный лот (4.8/120) лучше 0 отзывов",
      it["price_u"] == 1600 and it["title"] == "B", it)
check("W9 top[0] — выбранный лучший",
      it["top"][0]["title"] == "B" and it["top"][1]["title"] == "A",
      [x["title"] for x in it["top"]])
it2 = cross._finish("wb", "Wildberries", [
    (1000, {"title": "C", "url": "https://w/3", "rating": 0, "reviews": 0}),
    (1600, {"title": "B", "url": "https://w/2", "rating": 4.8, "reviews": 120}),
])
check("W9 большая разница цен: выбор по цене (1000)",
      it2["price_u"] == 1000 and it2["title"] == "C", it2)
it3 = cross._finish("ozon", "Ozon", [
    (2000, {"title": "Low", "url": "https://o/1", "rating": 3.0, "reviews": 5}),
    (2000, {"title": "High", "url": "https://o/2", "rating": 4.8, "reviews": 50}),
])
check("W9 равная цена: выше рейтинг — первый",
      it3["title"] == "High", it3)

# --- W10: модель у источника, кандидат без модели ---
check("W10 Honor MagicBook X16 ≡ MagicBook 16/512 — True",
      cross._similar("Ноутбук Honor MagicBook X16 16/512",
                     "Ноутбук Honor MagicBook 16/512"), True)
check("W10 другая модель X14 — False",
      cross._similar("Ноутбук Honor MagicBook X16 16/512",
                     "Ноутбук Honor MagicBook X14 16/512") is False)
check("W10 нет бренда — False",
      cross._similar("Ноутбук Honor MagicBook X16 16/512",
                     "Ноутбук MagicBook 16/512") is False)
check("W10 generic-кандидат — False",
      cross._similar("Наушники Sony WH-1000XM5",
                     "Наушники Sony беспроводные") is False)

# --- W8: измерительный контур golden (23.12.2026) ---
import eval_gate  # noqa: E402

check("W8 norm_key yandex→ym",
      eval_gate.norm_key("item|yandex|tv|1") == "item|ym|tv|1")
check("W8 norm_key ozon не меняется",
      eval_gate.norm_key("item|ozon|tv|1") == "item|ozon|tv|1")

_txt = "🔀 Где дешевле\n📋 <b>О товаре</b>\nОтличный товар recognized бренд"
_row_nc = {"key": "item|yandex|k1|1", "ok": True, "input": "",
           "replies": [{"text": _txt}]}
_m = eval_gate.compute_metrics(
    [_row_nc], {"item|ym|k1|1": {"kind_expected": "product"}}, {},
    legacy_no_card=True)
check("W8 yandex↔ym: строка размечена", _m.get("rows_labeled") == 1,
      _m.get("rows_labeled"))
check("W8 legacy без карточки: artifact=0, unscored=1, prov=1",
      (_m.get("artifact", 0), _m.get("artifact_unscored"),
       _m.get("artifact_provisional")) == (0, 1, 1), _m)
_mc = eval_gate.compute_metrics(
    [dict(_row_nc, trace={"card": {"title": "Проектор", "params": "recognized"}})],
    {"item|ym|k1|1": {"kind_expected": "product"}}, {}, legacy_no_card=True)
check("W8 со снимком карточки: слово из карточки не артефакт",
      _mc.get("artifact", 0) == 0, _mc)
_mc2 = eval_gate.compute_metrics(
    [dict(_row_nc, trace={"card": {"title": "Проектор", "params": "HD"}})],
    {"item|ym|k1|1": {"kind_expected": "product"}}, {}, legacy_no_card=True)
check("W8 со снимком карточки: чужое слово — артефакт",
      _mc2.get("artifact", 0) == 1, _mc2)

_rej = {"key": "item|ym|k2|1", "ok": True, "input": "",
        "replies": [{"text": "🚫 «Ремешок» — это не сам товар (аксессуар)"}]}
_mr = eval_gate.compute_metrics(
    [_rej], {"item|ym|k2|1": {"kind_expected": "accessory"}}, {},
    legacy_no_card=True)
check("W8 legacy-отказ без trace: reject_text_only=1, miss=0",
      (_mr.get("reject_text_only"), _mr.get("reject_missing_reason", 0)) == (1, 0),
      _mr)

# --- Волна A (H1): конкурентная изоляция warnings мэтчинга ---
async def _t_wavea_h1():
    async def compare(warns):
        # точка входа сравнения (cross.offers) выставляет fresh ContextVar
        cross._match_warnings_var.set([])
        for w in warns:
            cross._register_warning(w)
        await asyncio.sleep(0.02)  # гарантированное переключение задач
        return cross.matching_warnings()

    a, b = await asyncio.gather(compare(["w1", "w2"]), compare(["w3"]))
    check("A.H1: два конкурентных compare не смешивают warnings",
          sorted(a) == ["w1", "w2"] and b == ["w3"], (a, b))
    # фолбэк без контекста — старая семантика (общий список)
    cross._match_warnings_var.set(None)
    cross._register_warning("fb1")
    out = cross.matching_warnings()
    check("A.H1: фолбэк без контекста — накопление/чтение работает",
          out == ["fb1"] and not cross._match_warnings, out)


asyncio.run(_t_wavea_h1())

# --- Волна A (H2): буферизация event_log ---
def _t_wavea_h2():
    tmpdir = tempfile.mkdtemp(prefix="kupl_wavea_h2_")
    orig_db = config.DB_FILE
    config.DB_FILE = Path(tmpdir) / "h2.db"
    store.init_db()
    try:
        store._event_buf.clear()
        store.event_log(7, "h2_evt", platform="wb")
        store.event_log(8, "h2_evt")
        # буфер не пуст — строки ещё не записаны отдельным commit
        check("A.H2: события накоплены в буфере (без per-message commit)",
              len(store._event_buf) == 2, store._event_buf)
        # следующий db()-вызов flush-ит буфер пачкой (executemany+commit)
        con = store.db()
        try:
            n = con.execute(
                "SELECT COUNT(*) FROM events WHERE event='h2_evt'").fetchone()[0]
        finally:
            con.close()
        check("A.H2: flush на следующем db()-вызове (executemany пачкой)",
              n == 2 and not store._event_buf, (n, store._event_buf))
        check("A.H2: flush пустого буфера — 0 строк, идемпотентно",
              store.flush_events() == 0 and store.flush_events() == 0)
    finally:
        store._event_buf.clear()
        config.DB_FILE = orig_db


_t_wavea_h2()

# --- Волна A-review (FIX 1): сброс кэша обложки при правке text/title ---
def _t_wavea_cache_invalidate():
    tmpdir = tempfile.mkdtemp(prefix="kupl_wavea_cache_")
    orig_db = config.DB_FILE
    config.DB_FILE = Path(tmpdir) / "cache_inv.db"
    store.init_db()
    try:
        import content_gen
        content_gen._IMAGE_BYTES_CACHE.clear()
        pid = store.content_post_add("deals", "Test post", "body text v1")
        # симулируем заполненный кэш (render не требует шрифта здесь)
        content_gen._IMAGE_BYTES_CACHE[(pid, "png")] = (
            store.content_post_get(pid)["ts"], b"stale-bytes")
        check("A.FIX1: кэш обложки заполнен до правки",
              (pid, "png") in content_gen._IMAGE_BYTES_CACHE)
        store.content_post_update(pid, text="body text v2")
        check("A.FIX1: кэш сброшен после правки text",
              (pid, "png") not in content_gen._IMAGE_BYTES_CACHE)
        content_gen._IMAGE_BYTES_CACHE[(pid, "png")] = (1.0, b"x")
        store.content_post_update(pid, title="New title")
        check("A.FIX1: кэш сброшен после правки title",
              (pid, "png") not in content_gen._IMAGE_BYTES_CACHE)
        content_gen._IMAGE_BYTES_CACHE[(pid, "png")] = (1.0, b"x")
        store.content_post_update(pid, status="published")
        check("A.FIX1: правка status обложку не меняет — кэш цел",
              (pid, "png") in content_gen._IMAGE_BYTES_CACHE)
    finally:
        content_gen._IMAGE_BYTES_CACHE.clear()
        config.DB_FILE = orig_db


_t_wavea_cache_invalidate()

# --- Волна A-review (FIX 2): строки событий переживают сбой flush ---
def _t_wavea_flush_requeue():
    tmpdir = tempfile.mkdtemp(prefix="kupl_wavea_requeue_")
    orig_db = config.DB_FILE
    orig_db_fn = store.db
    config.DB_FILE = Path(tmpdir) / "requeue.db"
    store.init_db()
    try:
        store._event_buf.clear()
        store.event_log(7, "rq_evt", platform="wb")
        store.event_log(8, "rq_evt")
        check("A.FIX2: события в буфере до flush",
              len(store._event_buf) == 2, store._event_buf)

        # первый flush: executemany падает → строки возвращаются в очередь
        class FailingCon:
            def executemany(self, *a, **k):
                raise sqlite3.Error("simulated failure")

            def commit(self):
                return None

            def close(self):
                return None

        store.db = lambda: FailingCon()
        n = store.flush_events()
        check("A.FIX2: сбойный flush возвращает 0", n == 0)
        check("A.FIX2: строки переживают сбойный flush (requeue)",
              len(store._event_buf) == 2, store._event_buf)

        # повторный flush реальным соединением → пачка записывается
        store.db = orig_db_fn
        n = store.flush_events()
        check("A.FIX2: повторный flush пишет строки", n == 2)
        con = store.db()
        try:
            cnt = con.execute(
                "SELECT COUNT(*) FROM events WHERE event='rq_evt'").fetchone()[0]
        finally:
            con.close()
        check("A.FIX2: строки сохранены в БД после повтора", cnt == 2)
    finally:
        store.db = orig_db_fn
        store._event_buf.clear()
        config.DB_FILE = orig_db


_t_wavea_flush_requeue()

# ================= Волна C2 (25.12.2026): efficiency MED M1-M11 ============

# --- M1/M6: индексы через схему (CREATE INDEX IF NOT EXISTS) ---
def _t_wavec2_indexes():
    tmpdir = tempfile.mkdtemp(prefix="kupl_wavec2_idx_")
    orig_db = config.DB_FILE
    config.DB_FILE = Path(tmpdir) / "idx.db"
    store.init_db()
    try:
        con = store.db()
        try:
            names = {str(r[0]) for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
        finally:
            con.close()
        check("C2.M1: idx_cposts_status на content_posts(status)",
              "idx_cposts_status" in names, sorted(names))
        check("C2.M8: idx_feedback_status на feedback(status)",
              "idx_feedback_status" in names)
        check("C2.M6: idx_price_obs_pu покрывает price_u",
              "idx_price_obs_pu" in names)
    finally:
        config.DB_FILE = orig_db


_t_wavec2_indexes()

# --- M9: tariff_watch_count — один UNION ALL == сумма старых 4 COUNT ---
def _t_wavec2_m9():
    tmpdir = tempfile.mkdtemp(prefix="kupl_wavec2_m9_")
    orig_db = config.DB_FILE
    config.DB_FILE = Path(tmpdir) / "m9.db"
    store.init_db()
    try:
        uid = 42
        con = store.db()
        try:
            now = 1000.0
            for i in range(3):  # 3 wb-подписки
                con.execute(
                    "INSERT INTO watches(user_id, nm, base_price_u, "
                    "created_ts, updated_ts) VALUES(?,?,?,?,?)",
                    (uid, 100 + i, 5000, now, now))
            con.execute(
                "INSERT INTO ozon_watches(user_id, sku, base_price_u, "
                "created_ts, updated_ts) VALUES(?,?,?,?,?)",
                (uid, 7, 3000, now, now))
            for i in range(2):  # 2 avito-подписки
                con.execute(
                    "INSERT INTO avito_watches(user_id, item_id, url, "
                    "base_price_u, created_ts, updated_ts) VALUES(?,?,?,?,?,?)",
                    (uid, 20 + i, "https://a/%d" % (20 + i), 1000, now, now))
            con.commit()
            # старая реализация: 4 отдельных COUNT
            old_n = 0
            for table in ("watches", "ozon_watches", "avito_watches",
                          "yandex_watches"):
                old_n += con.execute(
                    "SELECT COUNT(*) FROM %s WHERE user_id=?" % table,
                    (uid,)).fetchone()[0]
        finally:
            con.close()
        new_n = store.tariff_watch_count(uid)
        check("C2.M9: UNION ALL == сумма 4 COUNT (3+1+2+0=6)",
              new_n == old_n == 6, (new_n, old_n))
        check("C2.M9: чужой пользователь — 0",
              store.tariff_watch_count(999) == 0)
    finally:
        config.DB_FILE = orig_db


_t_wavec2_m9()

# --- M11: settings_snapshot == per-key reads; кэш инвалидируется записью ---
def _t_wavec2_m11():
    tmpdir = tempfile.mkdtemp(prefix="kupl_wavec2_m11_")
    orig_db = config.DB_FILE
    config.DB_FILE = Path(tmpdir) / "m11.db"
    store.init_db()
    store._settings_cache.clear()
    try:
        import json as _json
        import growth
        store.setting_set("growth.report_enabled", False)
        store.setting_set("admin.digest_hour", 5)
        snap = growth.settings_snapshot()
        # сверка ссылок напрямую с БД (не через кэшированный setting_get)
        con = store.db()
        try:
            raw = con.execute(
                "SELECT value_json FROM app_settings "
                "WHERE key='growth.report_enabled'").fetchone()
            expect_re = _json.loads(raw[0]) if raw else True
            raw2 = con.execute(
                "SELECT value_json FROM app_settings "
                "WHERE key='admin.digest_hour'").fetchone()
            expect_hr = _json.loads(raw2[0]) if raw2 else 9
        finally:
            con.close()
        check("C2.M11: snapshot == per-key reads из БД",
              snap["growth.report_enabled"] == expect_re
              and snap["admin.digest_hour"] == expect_hr
              and expect_re is False and expect_hr == 5,
              (snap["growth.report_enabled"], snap["admin.digest_hour"],
               expect_re, expect_hr))
        check("C2.M11: значения попали в TTL-кэш",
              "growth.report_enabled" in store._settings_cache)
        # read-your-writes: setting_set инвалидирует кэш
        store.setting_set("growth.report_enabled", True)
        snap2 = growth.settings_snapshot()
        check("C2.M11: setting_set инвалидирует кэш (read-your-writes)",
              snap2["growth.report_enabled"] is True,
              snap2["growth.report_enabled"])
        store.setting_delete("admin.digest_hour")
        check("C2.M11: setting_delete инвалидирует кэш",
              "admin.digest_hour" not in store._settings_cache)
    finally:
        store._settings_cache.clear()
        config.DB_FILE = orig_db


_t_wavec2_m11()

# --- M8: feedback_pending без COALESCE — NULL+'new' попадают, triaged нет ---
def _t_wavec2_m8():
    tmpdir = tempfile.mkdtemp(prefix="kupl_wavec2_m8_")
    orig_db = config.DB_FILE
    config.DB_FILE = Path(tmpdir) / "m8.db"
    store.init_db()
    try:
        con = store.db()
        try:
            for ts, verdict, status in ((100.0, "v_null", None),
                                        (101.0, "v_new", "new"),
                                        (102.0, "v_triaged", "triaged")):
                con.execute(
                    "INSERT INTO feedback(ts, verdict, status) "
                    "VALUES(?,?,?)", (ts, verdict, status))
            con.commit()
        finally:
            con.close()
        pend = store.feedback_pending(100)
        got = {str(r.get("verdict")) for r in pend}
        check("C2.M8: pending = NULL+new (индекс-friendly WHERE)",
              got == {"v_null", "v_new"}, got)
    finally:
        config.DB_FILE = orig_db


_t_wavec2_m8()

# --- M3: общая aiohttp-сессия — без per-call создания ---
def _t_wavec2_m3():
    import warnings
    import aiohttp
    import verdict
    verdict._llm_session = None
    created: list = []
    orig_cls = aiohttp.ClientSession

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)

        class CountingSession(orig_cls):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                created.append(self)

    aiohttp.ClientSession = CountingSession

    async def run():
        ep = {"name": "t", "model": "m", "api_key": "",
              "status_url": "http://127.0.0.1:1/v1/models",
              "slots_urls": ["http://127.0.0.1:1/slots"]}
        r1 = await verdict._ep_ready(ep)
        r2 = await verdict._ep_ready(ep)
        r3 = await verdict._ep_busy(ep)
        await verdict.close_llm_sessions()
        return r1, r2, r3

    try:
        r1, r2, r3 = asyncio.run(run())
    finally:
        aiohttp.ClientSession = orig_cls
    check("C2.M3: _ep_ready×2+_ep_busy — ровно одна сессия (без per-call)",
          len(created) == 1 and verdict._llm_session is None,
          (len(created), r1, r2, r3))
    check("C2.M3: close_llm_sessions идемпотентна",
          asyncio.run(verdict.close_llm_sessions()) is None)


_t_wavec2_m3()


# --- Бейдж «✅ В подписке»: watch_get / ozon_watch_get ---
def _t_watch_get():
    tmpdir = tempfile.mkdtemp(prefix="kupl_watch_get_")
    orig_db = config.DB_FILE
    config.DB_FILE = Path(tmpdir) / "watch_get.db"
    store.init_db()
    try:
        store.watch_add(1, 100, 50000)
        store.ozon_watch_add(1, 200, 70000)
        w = store.watch_get(1, 100)
        check("watch_get: находит подписку WB (nm/base_price_u)",
              w is not None and w["nm"] == 100
              and w["base_price_u"] == 50000, w)
        check("watch_get: None для отсутствующей/чужой",
              store.watch_get(1, 101) is None
              and store.watch_get(2, 100) is None)
        o = store.ozon_watch_get(1, 200)
        check("ozon_watch_get: находит подписку Ozon (sku/base_price_u)",
              o is not None and o["sku"] == 200
              and o["base_price_u"] == 70000, o)
        check("ozon_watch_get: None для отсутствующей/чужой",
              store.ozon_watch_get(1, 201) is None
              and store.ozon_watch_get(2, 200) is None)
        store.watch_remove(1, 100)
        store.ozon_watch_remove(1, 200)
        check("watch_get/ozon_watch_get: None после отписки",
              store.watch_get(1, 100) is None
              and store.ozon_watch_get(1, 200) is None)
    finally:
        config.DB_FILE = orig_db


_t_watch_get()

print("\nCHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", ", ".join(FAILS))
sys.exit(1 if FAILS else 0)
