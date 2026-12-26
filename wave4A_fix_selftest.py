# -*- coding: utf-8 -*-
"""Самопроверка фикс-пакета волны 4А (7 замечаний аудита + дата-патч aliases).

Работает БЕЗ сети и БЕЗ прод-БД: сторонние либы (aiogram/curl_cffi/aiohttp/
dotenv), которых нет в окружении, подставляются пустышками. Вывод идёт в
wave4A_fix_selftest_trace.txt (UTF-8) средствами python, а не shell-редиректа.
"""
import asyncio
import io
import os
import sys
import types

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

# ---------------- пустышки отсутствующих зависимостей ----------------


def _module(name, attrs=None):
    m = types.ModuleType(name)
    if attrs:
        for k, v in attrs.items():
            setattr(m, k, v)
    sys.modules[name] = m
    return m


def _pkg(name):
    m = types.ModuleType(name)
    m.__path__ = []
    sys.modules[name] = m
    return m


_module("dotenv", {"load_dotenv": lambda *a, **k: None})
_module("aiohttp")
cc = _pkg("curl_cffi")
_module("curl_cffi.requests", {"AsyncSession": type("AsyncSession", (), {})})

aiogram = _pkg("aiogram")
aiogram.Bot = object
aiogram.Dispatcher = object
aiogram.F = type("F", (), {"text": "text", "successful_payment": "successful_payment"})
_pkg("aiogram.client")
_pkg("aiogram.client.session")
_module("aiogram.client.default", {"DefaultBotProperties": type("DefaultBotProperties", (), {})})
_module("aiogram.client.session.aiohttp", {"AiohttpSession": type("AiohttpSession", (), {})})
_module("aiogram.enums", {"ParseMode": type("ParseMode", (), {"HTML": "HTML"})})
_module("aiogram.exceptions", {"TelegramNetworkError": type("TelegramNetworkError", (Exception,), {})})
_module("aiogram.filters", {"Command": object, "CommandObject": object})
class _FakeIKB:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _FakeIKM:
    def __init__(self, inline_keyboard=None, **kw):
        self.inline_keyboard = inline_keyboard or []


_module("aiogram.types", {
    "BotCommand": object, "BufferedInputFile": object, "CallbackQuery": object,
    "InlineKeyboardButton": _FakeIKB, "InlineKeyboardMarkup": _FakeIKM,
    "LabeledPrice": object, "Message": object, "PreCheckoutQuery": object,
})

# ---------------- импорт под тест ----------------


import py_compile

import strategies  # noqa: E402
import cross  # noqa: E402
import bot  # noqa: E402
import store  # noqa: E402

LINES = []
_fails = 0
_checks = 0


def check(label, ok, detail=""):
    global _fails, _checks
    _checks += 1
    mark = "PASS" if ok else "FAIL"
    if not ok:
        _fails += 1
    LINES.append(f"[{mark}] {label}" + (f" :: {detail}" if detail else ""))


# ---------------- 1) py_compile всех изменённых .py ----------------


def sec(t):
    LINES.append("")
    LINES.append("=== " + t + " ===")


sec("1. py_compile")
ok_all = True
for f in ("strategies.py", "cross.py", "bot.py"):
    try:
        py_compile.compile(os.path.join(REPO, f), doraise=True)
        LINES.append(f"    compile OK: {f}")
    except Exception as e:  # noqa: BLE001
        ok_all = False
        LINES.append(f"    compile FAIL {f}: {e!r}")
check("py_compile strategies.py + cross.py + bot.py", ok_all)

# ---------------- 2) аксессуар/полный товар (замечание 3) ----------------


sec("2. is_accessory: аксессуар, а не полный товар (замечание 3)")
NODROP = [
    "Ноутбук 15.6 с зарядным устройством в комплекте",
    "Робот-пылесос Xiaomi с насадками",
    "Смартфон + чехол в подарок",
    "Наушники с кабелем USB-C",
]
DROP = [
    "Чехол для iPhone 15",
    "Аккумулятор для ноутбука ASUS VivoBook",
    "Кабель USB-C для Samsung Galaxy S24",
    "Насадки для робота-пылесоса Dreame",
]
for t in NODROP:
    v = cross.is_accessory(t)
    check(f"НЕ отбрасывается: {t[:44]!r}", v is False, f"got {v}")
for t in DROP:
    v = cross.is_accessory(t)
    check(f"ОТБРАСЫВАЕТСЯ: {t[:44]!r}", v is True, f"got {v}")

# ---------------- 3) классификация (дата-патч aliases) ----------------


sec("3. classify (дата-патч брендовые алиасы)")
check("iPhone 15 Pro Max 256GB → smartfony",
      strategies.classify(title="iPhone 15 Pro Max 256GB") == "smartfony")
check("Samsung Galaxy S24 Ultra → smartfony",
      strategies.classify(title="Samsung Galaxy S24 Ultra") == "smartfony")
# ФАКТ: token «buds» отсутствует в naushniki.yaml (другие YAML расширять нельзя),
# поэтому «Galaxy Buds» остаётся generic; ключевой инвариант — НЕ smartfony.
gb = strategies.classify(title="Galaxy Buds 3 Pro")
check("Galaxy Buds 3 Pro → НЕ smartfony (инвариант)", gb != "smartfony", f"got {gb!r}")
# ФАКТ по текущей схеме: категории noutbuki нет → generic (не подгоняем).
nb = strategies.classify(title="Ноутбук ASUS X1504VA")
LINES.append(f"    факт: Ноутбук ASUS X1504VA → {nb!r} (noutbuki.yaml нет)")

# ---------------- 4) пороги из honest_refusal.min_search_results ----------------


sec("4. пороги из YAML (замечание 2)")
sr = strategies.get("smartfony")
msr = (sr.get("honest_refusal") or {}).get("min_search_results")
check("smartfony.min_search_results == 4", msr == 4, f"got {msr!r}")
check("_wb_retry_cfg('smartfony') → (3,2,2.5)",
      cross._wb_retry_cfg("smartfony") == (3, 2, 2.5),
      repr(cross._wb_retry_cfg("smartfony")))
_orig_get = strategies.get
try:
    strategies.get = lambda k: {"honest_refusal": {"min_search_results": 10}}
    got = cross._wb_retry_cfg("x")
    check("min_search_results=10 → порог 9 (поведение меняется)", got == (9, 2, 2.5), repr(got))
finally:
    strategies.get = _orig_get

# subjectId из выдачи → категория (замечание 4а)
check("_category_from_items subjectId=515 → smartfony",
      cross._category_from_items([{"subjectId": 515}]) == "smartfony")

# ---------------- 5) event_log на аксессуарном отказе (замечание 5) ----------------


sec("5. event_log на отказе (замечание 5, без сети/БД)")


class _User:
    id = 777


class _Msg:
    from_user = _User()
    answered = []

    async def answer(self, text, **kw):
        self.answered.append(text)


_log_calls = []
_store_orig = store.event_log
store.event_log = lambda *a, **kw: _log_calls.append((a, kw))

try:
    msg = _Msg()
    bot._trace_reset()
    asyncio.run(bot._send_compare(msg, "Чехол для iPhone 15"))
    check("event_log вызван на аксессуарном отказе", len(_log_calls) == 1,
          f"calls={len(_log_calls)}")
    if _log_calls:
        args, kw = _log_calls[0]
        check("событие `compare`, platform передан", args[1] == "compare" and "platform" in kw,
              f"args[1]={args[1]!r} kw={kw}")
    check("отказ-сообщение отправлено", len(msg.answered) == 1)
finally:
    store.event_log = _store_orig

# ---------------- 6) честный отказ по min_search_results (замечание 4б) ----------------


sec("6. enforced-отказ (замечание 4б)")


async def _fake_wb(q, force=False):
    return [{"subjectId": 515, "salePriceU": 100, "name": "Совсем другой товар", "id": 1}], None


async def _fake_empty(*a, **k):
    return []


_wb_search = cross.wb_api.search
_oz_search = cross.ozon_api.search
_av_search = cross.avito_api.search
_ya_search = cross.yandex_api.search
_retr = cross._WB_RETRIES
_pause = cross._WB_RETRY_PAUSE
try:
    cross.wb_api.search = _fake_wb
    cross.ozon_api.search = _fake_empty
    cross.avito_api.search = _fake_empty
    cross.yandex_api.search = _fake_empty
    cross._WB_RETRIES = 1
    cross._WB_RETRY_PAUSE = 0.0
    try:
        asyncio.run(cross.offers("iPhone 15 Pro Max 256GB"))
        check("Refusal поднят при провале WB-выдачи", False, "не выброшен")
    except cross.Refusal as e:
        check("Refusal поднят при провале WB-выдачи", True, str(e))
finally:
    cross.wb_api.search = _wb_search
    cross.ozon_api.search = _oz_search
    cross.avito_api.search = _av_search
    cross.yandex_api.search = _ya_search
    cross._WB_RETRIES = _retr
    cross._WB_RETRY_PAUSE = _pause

# ---------------- 7) _pick_model (замечание 6) ----------------


sec("7. _pick_model (замечание 6)")
p1 = cross._pick_model("Samsung Galaxy S24 Ultra")
check("Samsung Galaxy S24 Ultra → s24", p1 == "s24", repr(p1))
p2 = cross._pick_model("Увлажнитель Xiaomi Deerma 5L белый")
check("обрывок «5l» не берётся как модель", p2 != "5l", repr(p2))

# ---------------- 8) _pick_brand (замечание 7) ----------------


sec("8. _pick_brand (замечание 7)")
b1 = cross._pick_brand("Samsung Galaxy S24", "")
check("Samsung Galaxy S24 → samsung", b1 == "samsung", repr(b1))
b2 = cross._pick_brand("Gaming laptop Dual", "")
check("«gaming/dual/laptop» не бренд", b2 == "", repr(b2))

# ---------------- итог ----------------


sec("ИТОГ")
LINES.append(f"    всего проверок: {_checks}")
LINES.append(f"    упало: {_fails}")
LINES.append("    РЕЗУЛЬТАТ: " + ("OK" if _fails == 0 else "ЕСТЬ ПРОВАЛЫ"))

text = "\n".join(LINES)
print(text)
with open(os.path.join(REPO, "wave4A_fix_selftest_trace.txt"), "w",
          encoding="utf-8") as fh:
    fh.write(text + "\n")
sys.exit(0 if _fails == 0 else 1)