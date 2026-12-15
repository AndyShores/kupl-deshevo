# -*- coding: utf-8 -*-
r"""Самотест волны 4F (решение владельца 15.12): жёсткий гейт конфигурации
ноутбука (диагональ, CPU, ОЗУ, накопитель), температурный вариант обуви,
корень «крышка» в аксессуарах.

Запуск: python wave4F_selftest.py   (в корне проекта)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cross              # noqa: E402
import store              # noqa: E402
import strategies         # noqa: E402

store.cache_get = lambda *a, **k: None
store.cache_set = lambda *a, **k: None
strategies.load()

FAILS: list[str] = []
TRACE: list[str] = []


def say(line: str = "") -> None:
    TRACE.append(line)
    print(line)


def check(name: str, ok: bool, detail: str = "") -> None:
    say(f"[{'OK' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


# ---------------- кейс 1: извлечение параметров ----------------

def case_extract():
    say("== кейс 1: извлечение параметров ==")
    check("диагональ 14.1", cross._laptop_diag('Ноутбук SANTIN 14.1", N4000') == {"14.1"})
    check("диагональ 14.1 без единиц", cross._laptop_diag('ноутбук 14.1 N4000') == {"14.1"},
          str(cross._laptop_diag('ноутбук 14.1 N4000')))
    check("диагональ 16 дюймов", cross._laptop_diag('Ноутбук Honor X16 16 дюймов') == {"16.0"})
    check("диагональ у не-ноутбука не извлекается",
          cross._laptop_diag('Телевизор 55"') == set())
    check("ОЗУ RAM 16 ГБ", cross._ram_gigabytes('RAM 16 ГБ, SSD 512 ГБ') == {"16"})
    check("ОЗУ 6 ГБ ОЗУ", cross._ram_gigabytes('6 ГБ ОЗУ, 128 ГБ') == {"6"})
    check("накопитель SSD 512 ГБ", cross._disk_gigabytes('RAM 8 ГБ, SSD 512 ГБ') == {"512"})
    check("накопитель SSD 1 ТБ → 1000", cross._disk_gigabytes('SSD 1 ТБ') == {"1000"})
    check("CPU Ryzen 5 6600U → 6600u", "6600u" in cross._cpu_tokens('AMD Ryzen 5 6600U'),
          str(cross._cpu_tokens('AMD Ryzen 5 6600U')))
    check("CPU Core i5-13420H → 13420h", "13420h" in cross._cpu_tokens('Core i5-13420H'),
          str(cross._cpu_tokens('Core i5-13420H')))
    check("CPU Celeron N4000 → n4000", "n4000" in cross._cpu_tokens('Intel Celeron N4000'),
          str(cross._cpu_tokens('Intel Celeron N4000')))
    check("CPU Core 5 120U → 120u", "120u" in cross._cpu_tokens('Intel Core 5 120U'),
          str(cross._cpu_tokens('Intel Core 5 120U')))
    check("вариант -60 у обуви", cross._temp_variants('Сапоги Storm MAGNUM -60') == {"60"})
    check("вариант вне обуви не извлекается", cross._temp_variants('Ноутбук X16') == set())


# ---------------- кейс 2: конфликты конфигурации ----------------

def case_conflicts():
    say("== кейс 2: жёсткие конфликты (диагональ/ОЗУ/накопитель/CPU/вариант) ==")
    pairs = [
        ('Ноутбук SANTIN 14.1", Intel N4000, RAM 8 ГБ, SSD 128 ГБ',
         'Ноутбук SANTIN 15.6", Intel N4000, RAM 8 ГБ, SSD 128 ГБ', True, "диагональ"),
        ('Honor MagicBook X16 16", RAM 16 ГБ, SSD 512 ГБ',
         'Honor MagicBook X16 16", RAM 8 ГБ, SSD 512 ГБ', True, "ОЗУ"),
        ('Honor MagicBook X16 16", RAM 8 ГБ, SSD 512 ГБ',
         'Honor MagicBook X16 16", RAM 8 ГБ, SSD 1000 ГБ', True, "накопитель"),
        ('Honor MagicBook X16 16", RAM 8 ГБ, SSD 1 ТБ',
         'Honor MagicBook X16 16", RAM 8 ГБ, SSD 1000 ГБ', False, ""),
        ('Honor MagicBook X16 16", AMD Ryzen 5 6600U, RAM 16 ГБ',
         'Honor MagicBook X16 16", Core i5-13420H, RAM 16 ГБ', True, "CPU"),
        ('Honor MagicBook X16 16", AMD Ryzen 5 6600U',
         'Honor MagicBook X16 16", Ryzen 5 6600U', False, ""),
        ('Ноутбук Intel Celeron N4000, 6 ГБ ОЗУ, 128 ГБ',
         'Ноутбук N4000 14.1"', False, ""),
        ('ноутбук 14.1 N4000',
         'SANTIN Ноутбук 15.6", Intel N4000, RAM 8 ГБ, SSD 128 ГБ', True, "диагональ"),
        ('ноутбук 14.1 N4000',
         'SANTIN Ноутбук 14.1", Intel N4000, RAM 8 ГБ, SSD 128 ГБ', False, ""),
        ('Сапоги Storm MAGNUM -60', 'Сапоги Storm MAGNUM -20', True, "вариант"),
        ('Сапоги Storm MAGNUM -60', 'Сапоги Storm MAGNUM -60', False, ""),
        ('Телевизор Samsung 55"', 'Телевизор Samsung 65"', False, ""),
    ]
    for src, cand, want_conflict, token in pairs:
        got = cross._hard_conflicts(src, cand)
        ok = (bool(got) == want_conflict) and (not want_conflict or token in "".join(got))
        check(f"{src[:34]!r} vs {cand[:34]!r}", ok, "; ".join(got) or "нет конфликтов")


# ---------------- кейс 3: _similar и аксессуары ----------------

def case_similar():
    say("== кейс 3: _similar отсекает другую конфигурацию ==")
    ok = cross._similar('Honor MagicBook X16 16", RAM 16 ГБ, SSD 512 ГБ',
                        'Honor MagicBook X16 16", RAM 8 ГБ, SSD 512 ГБ')
    check("_similar(ОЗУ 16 vs 8) → False", ok is False)
    ok = cross._similar('Honor MagicBook X16 16", RAM 16 ГБ, SSD 512 ГБ',
                        'Honor MagicBook X16 16", RAM 16 ГБ, SSD 512 ГБ')
    check("_similar(одинаковая конфигурация) → True", ok is True)

    say("== кейс 4: корень «крышка» ==")
    check("крышка ноутбука → True",
          strategies.is_accessory('Крышка ноутбука HONOR MagicBook X16 16 дюймов Серая') is True)
    check("крышка матрицы → True",
          strategies.is_accessory('Крышка матрицы для ноутбука Honor MagicBook X16 BRG-761') is True)
    check("ноутбук остаётся товаром",
          strategies.is_accessory('Ноутбук Honor MagicBook X16 2026 AMD Ryzen 5 RAM 16 ГБ SSD 512 ГБ') is False)
    check("чехол по-прежнему аксессуар",
          strategies.is_accessory('Прозрачный накладной чехол для ноутбуков Honor Magicbook X16') is True)
    check("описательный корпус не аксессуар",
          strategies.is_accessory('Ноутбук Honor MagicBook X16 алюминиевый корпус 16 ГБ') is False)


def main():
    case_extract()
    case_conflicts()
    case_similar()
    say()
    say(f"ИТОГ: {len(FAILS)} падений" + (": " + ", ".join(FAILS) if FAILS else ""))
    with open("wave4F_selftest_trace.txt", "w", encoding="utf-8") as f:
        f.write("\n".join(TRACE) + "\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
