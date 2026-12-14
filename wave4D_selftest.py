# -*- coding: utf-8 -*-
"""Самотест волны 4D: аксессуары-«товары» больше не проходят как кандидаты.

Дефект: WB-выдача на «Honor MagicBook X16» начиналась с аксессуаров
(«Прозрачный накладной чехол…», «Корпуса для Huawei…», «Запчасть для
ноутбука…») — strategies.is_accessory матчил паттерны только с начала
тайтла, а в _GLOBAL_ACCESSORY не было корней «корпус/запчасть/бампер».

Без сети: только чистые предикаты strategies.is_accessory и cross._similar.
Трассу пишет сам в wave4D_selftest_trace.txt (UTF-8, без BOM).
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cross
import strategies

TRACE: list[str] = []
RESULTS: list[tuple[str, bool, str]] = []


def say(msg: str) -> None:
    TRACE.append(msg)
    print(msg)


def check(name: str, cond: bool, detail: str = "") -> None:
    RESULTS.append((name, cond, detail))
    say(f"[{'OK' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


strategies.load()

# ---------------- 1) is_accessory: TRUE (аксессуар/запчасть/арт-объект) ----
TRUE_CASES = [
    "Прозрачный накладной чехол для ноутбуков Honor Magicbook X16",
    "Корпуса для Huawei Honor MagicBook X16 2025",
    "Запчасть для ноутбука Honor MagicBook X16 B Cover",
    "Бампер на Honor X16",
    "Чехол для iPhone 15",
    "Картина Флакон духов Chanel No5",
    "Корпус ноутбука Lenovo IdeaPad 3",
]
for t in TRUE_CASES:
    check(f"true: {t!r}", strategies.is_accessory(t) is True)

# ---------------- 2) is_accessory: FALSE (полный товар / комплект) ---------
FALSE_CASES = [
    "Пылесос Dyson V15 с насадками",
    "Ноутбук Honor MagicBook X16 с чехлом в комплекте",
    'Honor MagicBook X16 2026 Ноутбук 16" AMD Ryzen 5 6600U, RAM 16 ГБ, SSD 512 ГБ',
    "Сапоги Storm MAGNUM -60",
    "Ноутбук Intel Celeron N4000, 6 ГБ ОЗУ, 128 ГБ",
    # волна 4D (приёмка): описательное «корпус»/«бампер» — НЕ аксессуар
    "Ноутбук Honor MagicBook X16 16 AMD Ryzen 5, алюминиевый корпус, 16 ГБ",
    'Ноутбук ASUS Vivobook 15 металлический корпус 15.6"',
    "Ноутбук Lenovo IdeaPad 3 15IAU7 пластиковый корпус",
    "Смартфон Samsung Galaxy S24 бампер силиконовый в комплекте",
]
for t in FALSE_CASES:
    check(f"false: {t!r}", strategies.is_accessory(t) is False)

# ---------------- 3) пробы cross._similar (кандидат отсекается, товар жив) --
v1 = cross._similar("Honor MagicBook X16",
                    "Прозрачный накладной чехол для ноутбуков Honor Magicbook X16")
check('probe _similar(запрос, аксессуар) -> False', v1 is False, f"вердикт={v1!r}")
v2 = cross._similar("Honor MagicBook X16",
                    'Honor MagicBook X16 2026 Ноутбук 16" AMD Ryzen 5 6600U')
check('probe _similar(запрос, ноутбук) -> True', v2 is True, f"вердикт={v2!r}")

# ---------------- итог -------------------------------------------------------
n_ok = sum(1 for _, c, _ in RESULTS if c)
say("")
say(f"ИТОГ: {n_ok}/{len(RESULTS)} кейсов зелёные")
if n_ok != len(RESULTS):
    say("ЕСТЬ FAIL — коммитовать нельзя")

(HERE / "wave4D_selftest_trace.txt").write_text(
    "\n".join(TRACE) + "\n", encoding="utf-8")
sys.exit(0 if n_ok == len(RESULTS) else 1)
