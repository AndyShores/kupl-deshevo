# -*- coding: utf-8 -*-
r"""Самотест волны 6A (16.12.2026): концентрация парфюма, цветовой код модели,
реплика в источнике, фланкер аромата — по живым парам grow3.

Живые кейсы (WB/Ozon, 16.12.2026, состав golden_grow3_20261216.jsonl):
  «Versace Eros EDP, 100 мл» ↔ «Туалетная вода Versace Eros 100 мл» → разное
      (EDP против EDT — та же туалетная вода не «дешевле», а другой товар)
  «Lacoste L.12.12 Blanc EDT, 100мл» ↔ «Парфюмерная вода … L.12.12 Blanc» → разное
  «Versace Eros EDP» ↔ «Versace Eros Energy 100 мл» → разное (фланкер)
  «Парка TNF McMurdo NF0A5GJF-KX7» ↔ «… NF0A5GJF-BRI» → разное (colorway)
  «Духи Эрос EDT (по мотивам Versace Eros)» → источник-реплика, отказ A2

Границы (ложных different быть не должно):
  EDP ↔ «eau de parfum» — одна концентрация;
  EDP ↔ без концентрации — не конфликт (параметр только у одной стороны);
  один и тот же код модели — не конфликт;
  «Gentleman Eau de Parfum» ↔ «… Gentleman Eau de Parfum» — тот же товар.

Запуск: python wave6A_selftest.py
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
    sec("1. Концентрация парфюма (_conc_conflict)")
    check("EDP vs туалетная вода → конфликт",
          cross._conc_conflict("Versace Eros EDP, 100 мл",
                               "Туалетная вода Versace Eros 100 мл"))
    check("EDT vs парфюмерная вода → конфликт",
          cross._conc_conflict("Lacoste L.12.12 Blanc EDT, 100мл",
                               "Lacoste Парфюмерная вода для мужчин L.12.12 Blanc, 100 мл"))
    check("edp ≡ eau de parfum → НЕ конфликт",
          not cross._conc_conflict("Dior Sauvage Eau De Parfum 100 мл",
                                   "Sauvage Eau de Parfum Парфюмерная вода 100 мл"))
    check("концентрация только у одной стороны → НЕ конфликт",
          not cross._conc_conflict("Духи мужские Dior sauvage 100 мл",
                                   "Туалетная вода Christian Dior Sauvage 100 мл"))

    sec("2. Цветовой код модели (_code_conflict)")
    check("NF0A5GJF-KX7 vs NF0A5GJF-BRI → конфликт",
          cross._code_conflict("Парка The North Face McMurdo NF0A5GJF-KX7",
                               "Парка The North Face McMurdo NF0A5GJF-BRI"))
    check("тот же код → НЕ конфликт",
          not cross._code_conflict("Парка TNF NF0A5GJF-BRI", "Пуховик TNF NF0A5GJF-BRI"))
    check("разные базы кодов → НЕ конфликт",
          not cross._code_conflict("Куртка NF0A5GJF-KX7", "Куртка NF0A7XYZ-ABC"))
    check("точки в коде (ECAM22.110.B) не ловятся",
          not cross._code_conflict("Кофемашина ECAM22.110.B", "Кофемашина ECAM22.110.SB"))

    sec("3. Реплика и фланкер")
    check("«по мотивам» в источнике → is_replica",
          cross.is_replica("Духи мужские Эрос EDT 100 мл (по мотивам Versace Eros)"))
    check("обычный товар → не реплика",
          not cross.is_replica("Туалетная вода Versace Eros 100 мл"))
    check("Eros vs Eros Energy → фланкер",
          cross._flanker_conflict("Versace Eros EDP, 100 мл",
                                  "Вода парфюмерная Versace Eros Energy 100 мл"))
    check("Eros vs Eros Flame → фланкер",
          cross._flanker_conflict("Versace Eros EDP, 100 мл",
                                  "Вода парфюмерная Versace Eros Flame 100 мл"))
    check("Gentleman EDP vs Gentleman EDP → не фланкер",
          not cross._flanker_conflict("духи мужчины оригинал Gentleman Eau de Parfum 100 мл",
                                      "Парфюмерная вода для мужчин Gentleman Eau De Parfum, 100 мл"))
    check("не парфюмерия (ноутбуки) → фланкер не включается",
          not cross._flanker_conflict("Ноутбук D16 MCLG-X i5 13420H",
                                      "Ноутбук D16 MCLG-X i7 13700H Pro"))

    sec("4. Интеграция в _similar (живые пары grow3)")
    check("Eros EDP vs Eros EDT → разное",
          cross._similar("Versace Eros EDP, 100 мл",
                         "Туалетная вода Versace Eros Версаче Эр 100 мл") is False)
    check("Lacoste Blanc EDT vs парфюмерная вода → разное",
          cross._similar("Lacoste L.12.12 Blanc EDT, 100мл",
                         "Lacoste Парфюмерная вода для мужчин L.12.12 Blanc, 100 мл") is False)
    check("Eros vs Eros Energy → разное",
          cross._similar("Versace Eros EDP, 100 мл",
                         "Вода парфюмерная Versace Eros Energy 100 мл") is False)
    check("парка KX7 vs BRI → разное",
          cross._similar("Парка The North Face McMurdo с меховой отделкой NF0A5GJF-KX7",
                         "Парка The North Face McMurdo NF0A5GJF-BRI") is False)
    check("Dior Sauvage EDP 100 ↔ Sauvage EDP 100 → то же",
          cross._similar("Dior Sauvage Eau De Parfum 100 мл",
                         "Dior Sauvage Eau de Parfum Парфюмерная вода 100 мл") is True)
    check("Bosch MMB2111S ↔ MMB2111S → то же",
          cross._similar("Блендер стационарный VitaPower Serie 2 MMB2111S",
                         "Блендер стационарный Bosch VitaPower Serie 2 MMB2111S 450Вт хром") is True)
    check("Bosch MMB2111T ↔ MMB2111T → то же",
          cross._similar("Блендер стационарный VitaPower Serie 2. MMB2111T",
                         "Блендер стационарный Bosch VitaPower Serie 2 MMB2111T 450Вт серебристый") is True)
    check("McMurdo Parka ↔ McMurdo Parka → то же",
          cross._similar("McMurdo Parka Coat",
                         "Пуховик The North Face M MCMURDO PARKA") is True)
    check("McMurdo Bomber ↔ McMurdo Bomber → то же",
          cross._similar("Пуховик M MCMURDO BOMBER", "Пуховик M MCMURDO BOMBER") is True)
    check("MateBook D16 MCLG-X i5 16/1000 ↔ то же",
          cross._similar("Ноутбук D16 MCLG-X 16\" i5 13420H 16ГБ SSD 1ТБ",
                         "HUAWEI MateBook D 16 MCLG-X Ноутбук 16\", Intel Core i5-13420H, "
                         "RAM 16 ГБ, SSD 1000 ГБ, Intel UHD Graphics") is True)

    say("")
    say("ИТОГО падений: %d" % len(FAILS))
    for f in FAILS:
        say("  - " + f)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())