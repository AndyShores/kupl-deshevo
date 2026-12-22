# -*- coding: utf-8 -*-
"""Самопроверка фикс-пакета 2 волны 4А: F1 (Refusal при пустой WB-выдаче),
F2 (аксессуарный предикат + матрица 22 случая), F3 (алиасы pixel/buds).

Работает БЕЗ сети и БЕЗ прод-БД: сторонние либы (dotenv/aiohttp/curl_cffi),
которых в окружении может не быть, подставляются пустышками. Вывод пишется в
wave4A_fix2_selftest_trace.txt (UTF-8) средствами python, а не shell-редиректа.
"""
import asyncio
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

import py_compile  # noqa: E402

import strategies  # noqa: E402
import cross  # noqa: E402

LINES = []
_fails = 0
_checks = 0


def check(label, ok, detail=""):
    global _fails, _checks
    _checks += 1
    mark = "OK" if ok else "FAIL"
    if not ok:
        _fails += 1
    LINES.append(f"[{mark}] {label}" + (f" :: {detail}" if detail else ""))


def sec(t):
    LINES.append("")
    LINES.append("=== " + t + " ===")


# ---------------- 1) py_compile ----------------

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

# ---------------- 2) F2: is_accessory (матрица 22 случая) ----------------

sec("2. F2: is_accessory (матрица 22 случая)")
_ACC_TRUE = [
    "Чехол-книжка для iPhone 15 Pro Max",
    "Чехлы для iPhone 15",
    "Сумка-конверт для ноутбука 14",
    "Кейс для ноутбука 15.6",
    "Коврик для мыши",
    "Блок питания для ноутбука HP",
    "Запчасти для роботов-пылесосов Dreame",
    "Аккумулятор для ноутбука ASUS X515",
    "Насадка для пылесоса Dyson V11",
    "Кабель зарядки USB-C 2 м",
    "USB-C кабель для iPhone 15",
    "Cable USB-C for iPhone 15",
    "Case for iPhone 15",
    "Защитное стекло для iPhone 15",
    "Фильтр HEPA для робота-пылесоса Xiaomi",
    "Зарядка для iPhone",
    "Ремешок для фитнес-браслета Xiaomi",
    "Тонер для картриджа HP 106A",
    "Футляр для очков",
]
_ACC_FALSE = [
    "Ноутбук ASUS VivoBook 15 с зарядным устройством в комплекте",
    "Робот-пылесос Dreame с насадками для мебели",
    "Смартфон Samsung Galaxy S24 с чехлом в подарок",
    "Наушники AirPods Pro 2 с кабелем USB-C",
    "Пылесос вертикальный с насадкой для ковров",
    "Зарядная станция EcoFlow 1000",
    "Стеклянный чайник 1.7 л",
    "Сумка для ноутбука 15.6",
]
for t in _ACC_TRUE:
    v = cross.is_accessory(t)
    check(f"TRUE  : {t!r}", v is True, f"got {v}")
for t in _ACC_FALSE:
    v = cross.is_accessory(t)
    check(f"FALSE : {t!r}", v is False, f"got {v}")
check("матрица: 19 TRUE + 8 FALSE", len(_ACC_TRUE) == 19 and len(_ACC_FALSE) == 8)

# ---------------- 3) F3: classify (алиасы pixel/buds) ----------------

sec("3. F3: classify (алиасы pixel/buds/airpods, galaxy z)")
_CLS = [
    ("Galaxy Buds 3 Pro", "naushniki"),
    ("Pixel Buds Pro", "naushniki"),
    ("Наушники AirPods Pro 2", "naushniki"),
    ("Google Pixel 8 Pro", "smartfony"),
    ("Galaxy Z Fold 6", "smartfony"),
    ("iPhone 15 Pro Max", "smartfony"),
    ("Samsung Galaxy S24 Ultra", "smartfony"),
    ("Робот-пылесос Xiaomi Robot Vacuum S40C", "pylesosy"),
]
for title, want in _CLS:
    got = strategies.classify(title=title)
    check(f"classify {title!r} → {want}", got == want, f"got {got!r}")
pw = strategies.classify(title="Pixel Watch 3")
check("Pixel Watch 3 → НЕ smartfony", pw != "smartfony", f"got {pw!r}")

# ---------------- 4) F1: Refusal при пустой WB-выдаче ----------------

sec("4. F1: Refusal при пустой выдаче + классифицируемый тайтл")


async def _fake_empty(*a, **k):
    return []


async def _fake_wb_empty(*a, **k):
    return [], None


_wb = cross.wb_api.search
_oz = cross.ozon_api.search
_av = cross.avito_api.search
_ya = cross.yandex_api.search
_retr = cross._WB_RETRIES
_pause = cross._WB_RETRY_PAUSE
try:
    # Пустая выдача и до, и после retry (force=True) — без сети.
    cross.wb_api.search = _fake_wb_empty
    cross.ozon_api.search = _fake_empty
    cross.avito_api.search = _fake_empty
    cross.yandex_api.search = _fake_empty
    cross._WB_RETRIES = 1
    cross._WB_RETRY_PAUSE = 0.0
    # Категория по тайтлу должна дать pylesosy (не generic) и поднять отказ.
    title = "Робот-пылесос Xiaomi Robot Vacuum S40C"
    cat = strategies.classify(title=title)
    check("предусловие: тайтл классифицируется как pylesosy", cat == "pylesosy",
          f"got {cat!r}")
    try:
        asyncio.run(cross.offers(title))
        check("Refusal поднят при пустой WB-выдаче", False, "не выброшен")
    except cross.Refusal as e:
        check("Refusal поднят при пустой WB-выдаче", True, str(e))
finally:
    cross.wb_api.search = _wb
    cross.ozon_api.search = _oz
    cross.avito_api.search = _av
    cross.yandex_api.search = _ya
    cross._WB_RETRIES = _retr
    cross._WB_RETRY_PAUSE = _pause

# ---------------- итог ----------------

sec("ИТОГ")
LINES.append(f"    всего проверок: {_checks}")
LINES.append(f"    упало: {_fails}")
LINES.append("    РЕЗУЛЬТАТ: " + ("OK" if _fails == 0 else "ЕСТЬ ПРОВАЛЫ"))

text = "\n".join(LINES)
print(text)
with open(os.path.join(REPO, "wave4A_fix2_selftest_trace.txt"), "w",
          encoding="utf-8") as fh:
    fh.write(text + "\n")
sys.exit(0 if _fails == 0 else 1)