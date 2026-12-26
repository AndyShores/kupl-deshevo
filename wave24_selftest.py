# -*- coding: utf-8 -*-
"""Wave 24 (23.12.2026): ответ пользователю, когда WB недоступна.

Жалоба владельца (скрин 16:20): на «Ноутбук до 50000» бот ответил
«WB сейчас недоступна (нет свежего куки-токена (демон не отдал пару))…» —
абсолютно неприемлемо. Проверяет без сети:
  F1  WB упала (TokenDead) → поиск по Ozon/ЯМ, бюджетная полоса, без
      технических подробностей в тексте пользователю;
  F2  WB упала и Ozon/ЯМ пусты/ошибки → человеческий текст без «демон»,
      «куки», «WB сейчас недоступна»;
  F3  stale edge.pid == свой PID: _kill_edge_tree не вызывает kill;
  F4  LLM scout: модель по умолчанию qwen4-bel-iq3 (алиас .77, не scout).
"""
import asyncio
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

import avito_api  # noqa: E402
import bot  # noqa: E402
import config  # noqa: E402
import ozon_api  # noqa: E402
import store  # noqa: E402
import token_daemon  # noqa: E402
import verdict  # noqa: E402
import wb_api  # noqa: E402
import yandex_api  # noqa: E402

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


class _SentMsg:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))


class _Msg:
    def __init__(self):
        self.sent = []

    async def answer(self, text, **kw):
        sm = _SentMsg()
        self.sent.append((text, kw, sm))
        return sm


def _last_text(msg):
    parts = [msg.sent[0][0]] + [t for t, _ in msg.sent[0][2].edits]
    return "\n".join(parts)


orig_db = config.DB_FILE
tmpdir = tempfile.mkdtemp(prefix="wave24_")
orig = (bot.wb_api.search, ozon_api.search, avito_api.search,
        yandex_api.search, verdict.search_verdict,
        token_daemon.EDGE_PID_FILE, token_daemon.subprocess.run)
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()

    async def wb_dead(*a, **kw):
        raise wb_api.TokenDead("нет свежего куки-токена (демон не отдал пару)")

    async def verdict_stub(*a, **kw):
        return "ВЕРДИКТ-МОК"

    # ---------------- F1: fallback Ozon/ЯМ ----------------
    async def oz_ok(query, limit=30, force=False):
        return [
            {"sku": "1", "title": "Ноутбук Ozon Дешёвый", "price_u": 1500000,
             "url": "https://ozon.ru/product/1/"},
            {"sku": "2", "title": "Ноутбук Ozon Норма", "price_u": 3500000,
             "url": "https://ozon.ru/product/2/"},
            {"sku": "3", "title": "Ноутбук Ozon Дорогой", "price_u": 6000000,
             "url": "https://ozon.ru/product/3/"},
        ]

    async def ym_ok(query, limit=30, force=False):
        return [
            {"title": "Ноутбук Яндекс Норма", "price_u": 4000000,
             "url": "https://market.yandex.ru/card/ym/1"},
            {"title": "Чехол для ноутбука", "price_u": 100000,
             "url": "https://market.yandex.ru/card/ym/2"},
        ]

    async def av_empty(*a, **kw):
        return []

    bot.wb_api.search = wb_dead
    ozon_api.search = oz_ok
    avito_api.search = av_empty
    yandex_api.search = ym_ok
    verdict.search_verdict = verdict_stub
    msg = _Msg()
    run(bot.scenario_search(msg, "Ноутбук до 50000"))
    txt = _last_text(msg)
    check("F1 fallback: показаны Ozon и Яндекс в бюджете, дешёвые/дорогие отсечены",
          "Ноутбук Ozon Норма" in txt and "Ноутбук Яндекс Норма" in txt
          and "Ноутбук Ozon Дешёвый" not in txt
          and "Ноутбук Ozon Дорогой" not in txt
          and "Чехол для ноутбука" not in txt, txt[:500])
    check("F1 fallback: в тексте пользователю нет технических подробностей",
          "демон" not in txt.lower() and "куки" not in txt.lower()
          and "WB сейчас недоступна" not in txt, txt[:500])
    check("F1 сводка: WB не ответил, Ozon и Яндекс найдены",
          "WB: не ответил" in txt and "Ozon: от 35 000 ₽" in txt
          and "Яндекс Маркет: от 40 000 ₽" in txt, txt[:700])

    # ---------------- F2: всё недоступно → человеческий текст -------
    async def both_fail(*a, **kw):
        raise RuntimeError("relay недоступен")

    ozon_api.search = both_fail
    avito_api.search = both_fail
    yandex_api.search = both_fail
    msg2 = _Msg()
    run(bot.scenario_search(msg2, "Ноутбук до 50000"))
    txt2 = _last_text(msg2)
    check("F2 всё упало: человеческий ответ без внутренних деталей",
          "Не получилось получить цены" in txt2
          and "демон" not in txt2.lower() and "куки" not in txt2.lower()
          and "WB сейчас недоступна" not in txt2
          and "Traceback" not in txt2, txt2[:500])

    # ---------------- F3: stale edge.pid не убивает свой PID ---------
    fake_dir = Path(tmpdir) / "pids"
    fake_dir.mkdir(exist_ok=True)
    pidf = fake_dir / "edge.pid"
    pidf.write_text(str(os.getpid()), encoding="ascii")
    calls = []
    token_daemon.EDGE_PID_FILE = pidf
    token_daemon.subprocess.run = lambda *a, **k: calls.append((a, k))
    token_daemon._kill_edge_tree()
    check("F3 stale edge.pid=cвой PID: kill/subprocess не вызван, файл удалён",
          not calls and not pidf.exists(), calls)
    pidf.write_text("999999", encoding="ascii")
    token_daemon._kill_edge_tree()
    check("F3 несуществующий PID: без падения, файл удалён",
          not pidf.exists(), calls)

    # ---------------- F4: модель tesla4070 по умолчанию ----------------
    check("F4 дефолтная модель LLM — qwen4-bel-iq3 (не удалённый scout)",
          "qwen4-bel-scout" not in str(config.LLM_MODEL)
          and config.LLM_ENDPOINTS["tesla4070"]["model"] == config.LLM_MODEL,
          (config.LLM_MODEL, config.LLM_ENDPOINTS["tesla4070"]["model"]))

finally:
    (bot.wb_api.search, ozon_api.search, avito_api.search,
     yandex_api.search, verdict.search_verdict,
     token_daemon.EDGE_PID_FILE, token_daemon.subprocess.run) = orig
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", FAILS)
sys.exit(1 if FAILS else 0)
