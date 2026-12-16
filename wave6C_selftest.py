# -*- coding: utf-8 -*-
r"""Самотест волны 6C (16.12.2026, ТВ): категорийные сиды вскрыли три дефекта.

Живые пары (WB/Ozon, 16.12.2026, `golden_tv_20261216.jsonl`, 24 пары):
  1) «Телевизор 55" 55P7L QLED 4 K Ultra HD» ↔ «TCL … 55P7L … Ultra HD» —
     ложный different: `_modifier_conflict` считал «ultra» из «Ultra HD»
     вариантом модели, хотя это разрешение. То же с Hisense 55U7S ↔ U7S 55″.
  2) «Телевизор TV X Mini LED 55 2026» ↔ «Xiaomi … TV S Mini LED 55 2026» —
     ложный same: буква серии (X ≠ S) не попадала в значимые слова (одна буква).
  3) «Телевизор смарт 55 дюймов TV S Pro Mini LED 55 2026» ↔ «Xiaomi …
     TV S Pro Mini LED 2026» — ложный different: `avito.is_similar` режет
     ИСХОДНОЕ название до 6 слов, и «смарт/дюймов» вытесняли модель.

Границы:
  «Ultra» как вариант модели — по-прежнему другой товар;
  диагональ (65U7S ≠ 55U7S) и разные линейки (QNED82 ≠ QNED80) — разное;
  аксессуар (подсветка) вместо телевизора — разное.

Запуск: python wave6C_selftest.py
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


def sec(title: str) -> None:
    say("")
    say("== " + title)


def main() -> int:
    sec("1. «Ultra HD» — разрешение, а не вариант модели")
    check("Ultra HD только у кандидата → НЕ конфликт",
          not cross._modifier_conflict(
              "Телевизор 55\" 55P7L QLED 4 K Ultra HD Smart TV",
              "TCL Телевизор 55P7L QLED HDR10+ Dolby Vision 55\u2033 4K UHD"))
    check("Ultra как вариант модели → конфликт",
          cross._modifier_conflict("Пылесос Roborock S40", "Пылесос Roborock S40 Ultra"))
    check("Pro как вариант модели → конфликт",
          cross._modifier_conflict("Телевизор 55E7S Pro", "Телевизор 55E7S"))

    sec("2. Буквенная серия ТВ (TV S ≠ TV X)")
    check("TV S ≠ TV X",
          cross._similar("Телевизор TV X Mini LED 55 2026",
                         "Xiaomi Телевизор TV S Mini LED 55 2026 55\u2033 4K UHD") is False)
    check("TV A ≡ TV A (одна и та же буква серии)",
          cross._similar("Телевизор TV A 55\" 2026",
                         "Xiaomi Телевизор TV A 55 2026 55\" 4K UHD") is True)
    check("TV A ≠ TV A Pro (pro — вариант модели)",
          cross._similar("Телевизор TV A 55\" 2026",
                         "Xiaomi Телевизор TV A Pro 55 2026 55\" 4K UHD") is False)
    check("одежда: S/M — размеры, серия не включается",
          cross._series_letters("Куртка The North Face Nuptse M черная") == set())

    sec("3. Мягкий гейт: шум не вытесняет модель из первых 6 слов")
    core = cross._soft_core("Телевизор смарт 55 дюймов TV S Pro Mini LED 55 2026 черный")
    check("в ядре остались mini/led", "mini" in core.lower() and "led" in core.lower(),
          core)
    check("TV S Pro Mini LED ≡ TV S Pro Mini LED",
          cross._similar("Телевизор смарт 55 дюймов TV S Pro Mini LED 55 2026 черный",
                         "Xiaomi Телевизор TV S Pro Mini LED 2026 55\" 4K UHD, черный") is True)

    sec("4. Диагональ в коде модели только у одной стороны")
    check("55U7S ≡ U7S 55″",
          cross._similar("Телевизор смарт 55 дюймов 55U7S черный",
                         "Hisense Телевизор U7S 55\u2033 Ultra HD, черный") is True)
    check("65U7S ≠ 55U7S (диагональ)",
          cross._similar("Телевизор смарт 65 дюймов 65U7S черный",
                         "Hisense Телевизор U7S 55\u2033 Ultra HD, черный") is False)

    sec("5. Разные модели и аксессуар (ложных same быть не должно)")
    check("QNED82 ≠ QNED80",
          cross._similar("Телевизор 55\" 55QNED82A6B 4K UHD, Smart TV",
                         "LG Телевизор 55QNED80B6B 55\" Ultra HD, черный") is False)
    check("UE65U8000 ≠ QE65LS03 (The Frame)",
          cross._similar("Телевизор 65\" 4K Ultra HD Smart TV UE65U8000HUXPY",
                         "Samsung Телевизор QE65LS03HAUXCE 65\u2033 Ultra HD, черный") is False)
    check("подсветка вместо телевизора",
          cross._similar("Телевизор 55OLED820, OLED EX, 4K UHD, Google TV",
                         "Подсветка для PHILIPS 55PFL5507T 55PFL5507T/12") is False)

    say("")
    say("ИТОГО падений: %d" % len(FAILS))
    for f in FAILS:
        say("  - " + f)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())