# -*- coding: utf-8 -*-
"""Wave 34 (26.12.2026): недельный дайджест, шеринг после N сравнений,
счётчик экономии (growth.py).

Офлайн, без сети и LLM: временная SQLite (как wave25) + чистые билдеры
на in-memory данных. Проверяет:
  D1 build_digest_text: есть снижения / нет снижений / нет подписок;
  D2 weekly_digest_payload через store: saved_u, имена подписок, min_pct;
  D3 share_prompt_payload: порог N, дедуп, ссылка /p/<token>;
  D4 savings_summary: арифметика сравнения + подписок;
  D5 digest_enabled/digest_use_llm: дефолты defensive getattr.
"""
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import config  # noqa: E402
import growth  # noqa: E402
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


orig_db = config.DB_FILE
orig_proj = config.PROJECT_DIR
tmpdir = tempfile.mkdtemp(prefix="wave34_")
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    config.PROJECT_DIR = Path(tmpdir) / "proj"
    config.PROJECT_DIR.mkdir(parents=True, exist_ok=True)
    store.init_db()

    # --- D1: чистый билдер текста (in-memory, без store) ---
    drops = [
        {"name": "Наушники Sony WH-1000XM5", "base_u": 555200,
         "last_u": 431200, "saved_u": 124000, "drop_pct": 22.3},
        {"name": "Пылесос Robock", "base_u": 2000000,
         "last_u": 1850000, "saved_u": 150000, "drop_pct": 7.5},
    ]
    t = growth.build_digest_text(drops, watch_total=5,
                                 compare_saved_u=320000, compare_count=4)
    check("D1 has drops: заголовок", "Твоя неделя по ценам" in t)
    check("D1 has drops: имя товара", "Наушники Sony WH-1000XM5" in t)
    check("D1 has drops: деньги с пробелом", "1 240 ₽" in t, t)
    check("D1 has drops: процент", "−22,3 %" in t, t)
    check("D1 has drops: экономия", "экономия 1 240 ₽" in t, t)
    check("D1 has drops: итог просел", "просели на <b>2 740 ₽</b>" in t, t)
    check("D1 has drops: сравнения", "3 200 ₽" in t and "4 сравнения" in t, t)
    check("D1 has drops: дальше", "Дальше:" in t, t)

    t2 = growth.build_digest_text([], watch_total=3)
    check("D1 no drops: честно", "ничего не подешевело" in t2, t2)
    check("D1 no drops: plural 3 товара", "3 товара" in t2, t2)
    check("D1 no drops: пообещал сообщить", "Сообщу" in t2, t2)

    t3 = growth.build_digest_text([], watch_total=0)
    check("D1 no watches: честно", "Подписок пока нет" in t3, t3)
    check("D1 no watches: действие", "Следить за ценой" in t3, t3)

    check("D1 plural 1 товар",
          growth._plural_ru(1, "товар", "товара", "товаров") == "товар")
    check("D1 plural 2 товара",
          growth._plural_ru(2, "товар", "товара", "товаров") == "товара")
    check("D1 plural 5 товаров",
          growth._plural_ru(5, "товар", "товара", "товаров") == "товаров")
    check("D1 plural 11 товаров",
          growth._plural_ru(11, "товар", "товара", "товаров") == "товаров")

    # --- D2: payload через store (временная SQLite) ---
    uid = 777001
    store.watch_add(uid, 123456, 555200)          # WB base 5 552 ₽
    store.watch_update(uid, 123456, 431200)       # стало 4 312 ₽
    store.watch_add(uid, 654321, 100000)          # WB без снижения
    store.watch_update(uid, 654321, 100000)
    if callable(getattr(store, "watch_name_set", None)):
        store.watch_name_set(uid, "wb", 123456, "Наушники Sony WH-1000XM5")
    store.ozon_watch_add(uid, 987654, 300000)
    store.ozon_watch_update(uid, 987654, 290000)  # Ozon −100 ₽ (3,3 %)

    p = growth.weekly_digest_payload(uid)
    check("D2 saved_u = сумма base−last",
          p["saved_u"] == 124000 + 10000, p["saved_u"])
    check("D2 drops сортировка по экономии",
          [d["platform"] for d in p["drops"]] == ["wb", "ozon"], p["drops"])
    check("D2 имя подписки из name",
          p["drops"][0]["name"] == "Наушники Sony WH-1000XM5",
          p["drops"][0])
    check("D2 ozon имя — фолбэк без кэша",
          "Ozon" in p["drops"][1]["name"], p["drops"][1])
    check("D2 min_pct отсекает мелкое",
          len(p["shown"]) == 1 and p["shown"][0]["platform"] == "wb",
          [(d["platform"], d["drop_pct"]) for d in p["shown"]])
    check("D2 best = крупнейшее",
          p["best"] and p["best"]["saved_u"] == 124000, p["best"])
    check("D2 watch_total = 3", p["watch_total"] == 3, p["watch_total"])
    check("D2 текст содержит имя и деньги",
          "Наушники Sony WH-1000XM5" in p["text"]
          and "1 240 ₽" in p["text"], p["text"])
    check("D2 next_action есть", bool(p["next_action"]), p["next_action"])

    # без снижений (отдельный пользователь)
    uid2 = 777002
    store.watch_add(uid2, 111111, 50000)
    store.watch_update(uid2, 111111, 50000)
    p2 = growth.weekly_digest_payload(uid2)
    check("D2 no drops: saved_u=0", p2["saved_u"] == 0, p2["saved_u"])
    check("D2 no drops: текст честный",
          "ничего не подешевело" in p2["text"], p2["text"])

    # без подписок
    p3 = growth.weekly_digest_payload(777003)
    check("D2 no watches: текст", "Подписок пока нет" in p3["text"],
          p3["text"])
    check("D2 no watches: saved_u=0", p3["saved_u"] == 0)

    # --- D3: шеринг после N сравнений ---
    config.SHARE_PROMPT_AFTER_N = 3
    config.BOT_USERNAME = "kupl_testbot"
    config.PUBLIC_BASE_URL = "http://test.local"
    suid = 777010
    check("D3 n по умолчанию 3", growth.share_prompt_n() == 3)
    sp0 = growth.share_prompt_payload(suid)
    check("D3 0 сравнений: не показывать", sp0["should_prompt"] is False)
    for _ in range(2):
        store.event_log(suid, "compare_ok")
    sp2 = growth.share_prompt_payload(suid)
    check("D3 2 сравнения: рано", sp2["should_prompt"] is False
          and sp2["compares_done"] == 2, sp2)
    store.event_log(suid, "compare_ok")
    sp3 = growth.share_prompt_payload(suid)
    check("D3 3 сравнения: показывать", sp3["should_prompt"] is True, sp3)
    check("D3 без share: ref_link есть",
          "ref_%d" % suid in sp3["ref_link"], sp3["ref_link"])
    check("D3 без share: link пуст", sp3["link"] == "")
    check("D3 текст про шеринг", "📤" in sp3["text"], sp3["text"])

    sid = store.share_add(suid, "Наушники", "wb", "https://wb.ru/1",
                          555200, "ozon", "Ozon", 431200,
                          "https://ozon.ru/2", 124000, 22)
    tok = store.share_token_ensure(sid)
    sp4 = growth.share_prompt_payload(suid)
    check("D3 со share: ссылка /p/<token>",
          sp4["link"] == "http://test.local/p/" + str(tok), sp4["link"])

    # дедуп: уже показывали
    store.event_log(suid, "share_prompt")
    sp5 = growth.share_prompt_payload(suid)
    check("D3 дедуп: повторно не показывать", sp5["should_prompt"] is False)

    # порог N настраивается
    config.SHARE_PROMPT_AFTER_N = 2
    check("D3 n из config", growth.share_prompt_n() == 2)
    suid2 = 777011
    store.event_log(suid2, "compare_ok")
    store.event_log(suid2, "compare_ok")
    sp6 = growth.share_prompt_payload(suid2)
    check("D3 n=2: показывать", sp6["should_prompt"] is True, sp6)
    config.SHARE_PROMPT_AFTER_N = 3

    # uid=None
    check("D3 uid=None: не показывать",
          growth.share_prompt_payload(None)["should_prompt"] is False)

    # --- D4: счётчик экономии ---
    euid = 777020
    store.user_saving_add(euid, 50000)
    store.user_saving_add(euid, 25000)
    store.watch_add(euid, 222222, 80000)
    store.watch_update(euid, 222222, 60000)  # снижение 2 000 ₽
    s = growth.savings_summary(euid)
    check("D4 compare_saved_u", s["compare_saved_u"] == 75000, s)
    check("D4 compare_count", s["compare_count"] == 2, s)
    check("D4 watch_saved_u", s["watch_saved_u"] == 20000, s)
    check("D4 total_u = сумма", s["total_u"] == 95000, s)
    s_empty = growth.savings_summary(777021)
    check("D4 пустой пользователь: нули",
          s_empty["total_u"] == 0 and s_empty["compare_count"] == 0,
          s_empty)

    # --- D5: флаги defensive ---
    check("D5 digest_enabled по config",
          growth.digest_enabled() == bool(getattr(config, "DIGEST_ENABLED", False)))
    config.DIGEST_ENABLED = True
    check("D5 digest_enabled True", growth.digest_enabled() is True)
    check("D5 llm по умолчанию выключен", growth.digest_use_llm() is False)
    check("D5 min_pct по config",
          growth.digest_min_pct() == float(getattr(config, "DIGEST_MIN_PCT", 5)))

    # LLM-полировка выключена → текст без изменений, без вызовов LLM
    import asyncio
    polished = asyncio.run(growth.polish_digest_text("тест дайджеста"))
    check("D5 polish off: текст без изменений",
          polished == "тест дайджеста", polished)
finally:
    config.DB_FILE = orig_db
    config.PROJECT_DIR = orig_proj
    shutil.rmtree(tmpdir, ignore_errors=True)

print()
print("CHECKS: %d, FAILS: %d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED: " + ", ".join(FAILS))
    sys.exit(1)
print("WAVE34 OK")