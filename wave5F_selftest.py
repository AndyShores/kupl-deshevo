# -*- coding: utf-8 -*-
r"""Самотест волны 5F (16.12.2026): англо-русский канон значимых слов.

Живые кейсы (WB/Ozon, 16.12.2026, оставались честным отказом на 324 парах):
  «Garnier Micellar Hyaluronic Aloe Water for removing» ↔ «… Вода для снятия
   макияжа 400 мл»                          → совпадение (water/removing)
  «L'Oreal Revitalift Filler Hyaluronic Acid and PDR» ↔ «Revitalift Филлер
   Сыворотка … с гиалуроновой кислотой и ПДРН+» → совпадение
  «Женский пуховик uniqlo Ultra Light Down Jacket» ↔ «Пуховик Ultra Light
   Down 486171»                             → совпадение (бренд вне заголовка)

Границы послаблений (ложные same не появляются):
  «Nike Windrunner Hooded» ↔ «Nike Windrunner Loose UV» → разное
  «Крем …» ↔ «Сыворотка …»  → разное (форма)

Запуск: python wave5F_selftest.py   (в корне проекта)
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
    say("== три живых промаха 324-парного прогона ==")
    check("Water for removing ≡ Вода для снятия макияжа",
          sim("Garnier Micellar Hyaluronic Aloe Water for removing — 400.0",
              "Garnier Micellar Hyaluronik Aloe Вода для снятия макияжа 400 мл"))
    check("Filler Hyaluronic Acid and PDR ≡ Филлер … гиалуроновой кислотой и ПДРН+",
          sim("L'Oreal Paris Revitalift Filler Hyaluronic Acid and PDR — 30",
              "L'Oreal Paris Revitalift Филлер Сыворотка для лица увлажняющая "
              "с гиалуроновой кислотой и ПДРН+ против морщин, 30 мл"))
    check("uniqlo Ultra Light Down Jacket ≡ Пуховик Ultra Light Down 486171",
          sim("Женский пуховик uniqlo Ultra Light Down Jacket",
              "Пуховик Ultra Light Down 486171"))

    say()
    say("== границы: перевод не склеивает разные товары ==")
    check("Nike Windrunner Hooded vs Loose UV — разное",
          not sim("Nike Windrunner Hooded",
                  "Nike Windrunner Loose UV"))
    check("крем vs сыворотка с той же кислотой — разное",
          not sim("Крем для лица с гиалуроновой кислотой 50 мл",
                  "Сыворотка для лица с гиалуроновой кислотой 50 мл"))
    check("перевод не отменяет объём: 100 мл vs 250 мл — разное",
          not sim("Мицеллярная вода 100 мл",
                  "Micellar water 250 мл"))
    check("Revitalift Filler vs Лазер-Ретинол — разное",
          not sim("L'Oreal Paris Revitalift Filler Hyaluronic Acid and PDR — 30",
                  "L'Oreal Paris Revitalift Лазер-Ретинол Сыворотка 30 мл"))

    say()
    say("== канон по отдельности ==")
    check("_syn_normalize: вода/снятия/макияжа → water/removing",
          "water" in cross._syn_normalize("Вода для снятия макияжа")
          and "removing" in cross._syn_normalize("Вода для снятия макияжа"))
    check("_syn_normalize: филлер/гиалуроновой/кислотой/ПДРН",
          "filler" in cross._syn_normalize("Филлер с гиалуроновой кислотой и ПДРН")
          and "hyaluronic" in cross._syn_normalize("Филлер с гиалуроновой кислотой и ПДРН")
          and "acid" in cross._syn_normalize("Филлер с гиалуроновой кислотой и ПДРН")
          and "pdr" in cross._syn_normalize("Филлер с гиалуроновой кислотой и ПДРН"))
    check("_syn_normalize: куртка → outerwear (канон 5D сохранён)",
          "outerwear" in cross._syn_normalize("Куртка Jacket"))
    check("_head_latin: uniqlo первым латинским словом",
          cross._head_latin("Женский пуховик uniqlo Ultra Light Down Jacket")
          == "uniqlo")
    check("_head_latin: пунктуация/цвет в скобках не ломают",
          cross._head_latin("Куртка (Night Sky) The North Face") == "night")

    say()
    say("== 5F-2: форма косметики и служебные английские слова ==")
    check("«крем» ≡ «cream» (крем Olay Regenerist 48 г ↔ Olay Regenerist cream 48 g)",
          sim("Крем Olay Regenerist 48 г",
              "Olay Regenerist cream 48 g"))
    check("«with hood» ≡ «с капюшоном»",
          sim("Куртка Nike Windrunner with hood",
              "Куртка Nike Windrunner с капюшоном"))
    check("служебные слова не отменяют разницу моделей: Loose UV ≠ Hooded",
          not sim("Куртка Nike Windrunner Hooded",
                  "Куртка Nike Windrunner Loose UV Woven full-zip jacket"))

    say()
    say("== прежние волны не тронуты ==")
    check("Greenland Winter Parka: куртка ≡ парка",
          sim("Куртка Greenland Winter Parka W 575 (Night Sky)",
              "Парка Fjallraven Greenland Winter Parka W женская"))
    check("Olay Micro Sculpting ≠ Olay Regenerist базовый",
          not sim("Крем Olay Regenerist Micro Sculpting 48г лифтинг уход",
                  "Olay Regenerist Антивозрастной крем 50 г"))
    check("Watertight II мужской дождевик ≡ Куртка Watertight II",
          sim("Watertight II мужской дождевик темно-синий",
              "Куртка Watertight II"))
    check("пуховик 84242 vs 84243 (артикулы обеих сторон) — разное",
          not sim("Куртка Nano Puff 84242",
                  "Пуховик Nano Puff 84243"))

    say()
    say(f"ИТОГО падений: {len(FAILS)}")
    if FAILS:
        for f in FAILS:
            say(f"  FAIL: {f}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())