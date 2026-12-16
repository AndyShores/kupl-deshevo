# -*- coding: utf-8 -*-
r"""Самотест волны 5E (16.12.2026): объём/вес как параметр идентичности косметики
и жилет как отдельный класс изделия.

Живые кейсы (WB/Ozon, собраны 16.12.2026 при доращивании положительного класса):
  «NIVEA Soft 200 мл» vs «NIVEA Soft 300 мл»      → разное (объём)
  «Sensibio H2O 100 мл» vs «… 250 мл»             → разное (объём)
  «Down Sweater жилет» vs «Down Sweater пуховик»  → разное (класс изделия)
  «Hyalu B5 50 мл» vs «Hyalu B5 50 г»             → совпадение (мл ≈ г)

Запуск: python wave5E_selftest.py   (в корне проекта)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cross  # noqa: E402

FAILS: list[str] = []
TRACE: list[str] = []


def say(line: str = "") -> None:
    TRACE.append(line)
    print(line)


def check(name: str, ok: bool, detail: str = "") -> None:
    say(f"[{'OK' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


def sim(a: str, b: str) -> bool:
    return cross._similar(a, b)


def main():
    say("== объём/вес как параметр идентичности ==")
    check("200 мл vs 300 мл — разное (NIVEA Soft)",
          not sim("NIVEA Soft увлажняющий крем для лица, рук и тела 200 мл",
                  "Крем интенсивный увлажняющий NIVEA Soft для лица, рук и тела "
                  "с маслом жожоба и витамином Е, 300 мл"))
    check("100 мл vs 250 мл — разное (Sensibio H2O)",
          not sim("Sensibio H2O Мицеллярная вода для очищения кожи лица, 100 мл",
                  "Bioderma Sensibio H2O мицеллярная вода для очищения нормальной "
                  "и чувствительной кожи лица, 250 мл"))
    check("200 мл vs 200 мл — совпадение",
          sim("NIVEA Soft увлажняющий крем для лица, рук и тела 200 мл",
              "Крем интенсивный увлажняющий NIVEA Soft для лица, рук и тела "
              "с маслом жожоба и витамином Е, 200 мл"))
    check("50 мл vs 50 г — НЕ конфликт (та же упаковка)",
          cross._volume_conflict("Крем Hyalu B5 50 мл", "Крем Hyalu B5 50 г") is False)
    check("1,5 л ≡ 1500 мл",
          cross._volume_tokens("Лосьон 1,5 л") == cross._volume_tokens("Лосьон 1500 мл"))
    check("объём только с одной стороны — не конфликт",
          cross._volume_conflict("Крем Hyalu B5 50 мл", "Крем Hyalu B5") is False)
    check("в технике объём не включается (числа значат другое)",
          cross._volume_conflict("Ноутбук MacBook Air 13 M5 16 512GB",
                                 "Ноутбук MacBook Air 13 M4 16 512GB") is False)

    say()
    say("== жилет — отдельный класс изделия ==")
    check("жилет vs пуховик — разное",
          not sim("Пуховый жилет Down Sweater розовый",
                  "Пуховик Patagonia Down Sweater 84684"))
    check("_type_conflict(жилет, куртка) = True",
          cross._type_conflict("Жилет Down Sweater", "Куртка Down Sweater") is True)
    check("жилет vs жилет — не конфликт класса",
          cross._type_conflict("Пуховый жилет Down Sweater",
                               "Жилет Patagonia Down Sweater") is False)

    say()
    say("== живые кросс-площадочные пары same не сломаны ==")
    check("Hyalu B5 сыворотка 30 мл (WB) ≡ Hyalu B5 сыворотка 30 мл (Ozon)",
          sim("HYALU B5 Сыворотка для лица антивозрастная увлажняющая 30 мл",
              "La Roche-Posay Hyalu B5 Сыворотка для лица антивозрастная "
              "увлажняющая против морщин с витамином В5 и гиалуроновой кислотой, 30 мл"))
    check("Olay Micro Sculpting 48 г (WB) ≡ Olay Micro Sculpting 48 г (Ozon)",
          sim("Крем Olay Regenerist Micro Sculpting 48г лифтинг уход",
              "Olay Regenerist Micro Sculpting Антивозрастной Увлажняющий крем "
              "без отдушек, 48 г"))
    check("Watertight II дождевик (WB) ≡ Куртка Watertight II (Ozon)",
          sim("Watertight II мужской дождевик темно-синий", "Куртка Watertight II"))
    check("Greenland Winter Parka: куртка ≡ парка",
          sim("Куртка Greenland Winter Parka W 575 (Night Sky)",
              "Парка Fjallraven Greenland Winter Parka W женская"))

    say()
    say(f"ИТОГО падений: {len(FAILS)}")
    if FAILS:
        for f in FAILS:
            say(f"  FAIL: {f}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())