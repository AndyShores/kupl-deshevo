# -*- coding: utf-8 -*-
r"""Самотест волны 5D (16.12.2026): синонимы типа изделия и гейты косметики.

Что проверяется (все кейсы взяты из живых тайтлов WB/Ozon, найденных при
доращивании golden 16.12.2026):
  1) одна модель в разных словах — «куртка» ≡ «пуховик» ≡ «jacket»;
  2) разные КЛАССЫ изделий (куртка vs брюки/рюкзак) — по-прежнему разное;
  3) дублирующийся бренд и слово jacket не ломают совпадение;
  4) хвост «, 48 г» не ломает совпадение косметики;
  5) разные ФОРМЫ (крем vs сыворотка) — разное;
  6) разные ЛИНЕЙКИ (Hyalu vs Cicaplast, Regenerist vs Micro Sculpting) — разное;
  7) техника не затронута: короткий код (MacBook «m5») остаётся моделью.

Запуск: python wave5D_selftest.py   (в корне проекта)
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


def sim(src: str, cand: str) -> bool:
    return cross._similar(src, cand)


# ---------------- 1-2: синонимы и классы изделий ----------------

def case_garments():
    say("== 1–2: синонимы верхней одежды и разные классы изделий ==")
    check("кейс 1: куртка ≡ пуховик (Nuptse, одна модель)",
          sim("Куртка The North Face M 1996 Retro Nuptse Jacket",
              "Пуховик The North Face M 1996 Retro Nuptse Jacket"))
    check("кейс 2: парка ≡ куртка (Nuptse, одна модель)",
          sim("Парка The North Face M 1996 Retro Nuptse Jacket",
              "Куртка The North Face M 1996 Retro Nuptse Jacket"))
    check("кейс 2: куртка ≡ jacket (Watertight)",
          sim("Куртка Columbia Watertight II",
              "Куртка Columbia Columbia Watertight II jacket"))
    check("кейс 3: куртка vs брюки — разное",
          not sim("Куртка Columbia Watertight II",
                  "Брюки Columbia Watertight II"))
    check("кейс 3: куртка vs рюкзак — разное",
          not sim("Куртка The North Face Nuptse",
                  "Рюкзак The North Face Nuptse"))
    check("кейс 3: пуховик vs сумка — разное",
          not sim("Пуховик The North Face Nuptse",
                  "Сумка The North Face Nuptse"))
    check("кейс 3: платье vs юбка — разное",
          not sim("Платье Zara 1234", "Юбка Zara 1234"))
    check("тип: _type_conflict(low) на outerwear+outerwear = False",
          cross._type_conflict("Куртка Nike Air", "Пуховик Nike Air") is False)
    check("тип: _type_conflict на cross-class = True",
          cross._type_conflict("Куртка Nike Air", "Штаны Nike Air") is True)


# ---------------- 3-4: бренд-дубль и хвост объёма ----------------

def case_brand_and_suffix():
    say("== 3–4: дубль бренда и хвост «, 48 г» ==")
    a = "Olay Regenerist Micro Sculpting Антивозрастной Увлажняющий крем без отдушек, 48 г"
    b = "Olay Regenerist Micro Sculpting Антивозрастной Увлажняющий крем без отдушек"
    check("кейс 4: одинаковый товар, разница только «, 48 г»", sim(a, b))
    check("кейс 4: объём на другой стороне (30 мл vs 48 г) — не ломает форму",
          sim("Крем Olay Regenerist 48 г", "Крем Olay Regenerist, 48 г"))


# ---------------- 5-6: гейты косметики ----------------

def case_cosmetics():
    say("== 5–6: формы и линейки косметики ==")
    check("кейс 5: крем для глаз vs сыворотка — разное",
          not sim("LA ROCHE-POSAY Hyalu B5 Крем для кожи вокруг глаз антивозрастной, 15 мл",
                  "Сыворотка La Roche-Posay Cicaplast B5, восстанавливающая, 30 мл"))
    check("кейс 5: крем-гель vs крем — НЕ конфликт форм (пересечение)",
          cross._form_conflict("Крем-гель La Roche-Posay Hyalu B5 50 мл",
                               "Крем La Roche-Posay Hyalu B5 50 мл") is False)
    check("кейс 6: базовый Regenerist vs Micro Sculpting — разное",
          not sim("Антивозрастной крем Olay Regenerist 48 г",
                  "Olay Regenerist Micro Sculpting Антивозрастной Увлажняющий "
                  "крем без отдушек, 48 г"))
    check("кейс 6: одна линейка Hyalu B5 — совпадение",
          sim("Сыворотка La Roche-Posay Hyalu B5, 30 мл",
              "La Roche-Posay Hyalu B5 сыворотка для лица 30 мл"))
    check("кейс 6: Hyalu vs Cicaplast (одна форма) — разное",
          cross._line_conflict("Крем La Roche-Posay Hyalu B5 50 мл",
                               "Крем La Roche-Posay Cicaplast B5 50 мл") is True)
    check("формы: духи ≡ парфюмерная вода (одна функция)",
          cross._cosmetic_forms("Духи Chanel No5 100 мл")
          == cross._cosmetic_forms("Chanel Вода парфюмерная No5 100 мл"))


# ---------------- 7: техника не затронута ----------------

def case_no_tech_regression():
    say("== 7: техника не затронута (короткий код — это модель) ==")
    check("MacBook Air M5: одинаковый товар — совпадение",
          sim("Ноутбук MacBook Air 13 M5 16 512GB Midnight (EN)",
              "Apple MacBook Air 13 M5 Ноутбук 13.6\", RAM 16 ГБ, SSD 512 ГБ, "
              "Apple M5, MacOS, черный матовый"))
    check("MacBook M5 vs M4 — разное",
          not sim("Ноутбук MacBook Air 13 M5 16 512GB",
                  "Ноутбук MacBook Air 13 M4 16 512GB"))
    check("код модели b5 сам по себе в технике не включает гейт линейки",
          cross._line_conflict("Ноутбук X1 Carbon b5 16 ГБ",
                               "Ноутбук X1 Carbon b5 512 ГБ") is False)
    check("диагональ ТВ (4F) — разное",
          not sim("Телевизор Samsung 55\" QE55Q60",
                  "Телевизор Samsung 65\" QE55Q60"))
    check("источник-аксессуар: картина с флаконом — отказ (A2)",
          cross.is_accessory("Картина Флакон духов Chanel No5 с белым") is True)
    check("источник-аксессуар: чехол для ноутбука — отказ (A2)",
          cross.is_accessory("Чехол для ноутбука Honor MagicBook X16") is True)


def main():
    case_garments()
    case_brand_and_suffix()
    case_cosmetics()
    case_no_tech_regression()
    say()
    say(f"ИТОГО падений: {len(FAILS)}")
    if FAILS:
        for f in FAILS:
            say(f"  FAIL: {f}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())