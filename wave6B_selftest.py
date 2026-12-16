# -*- coding: utf-8 -*-
r"""Самотест волны 6B (16.12.2026): трёхзначные номера линеек Honor и цвет
как опция SKU в категориях без color_affects_identity.

Что вскрыли две пары Honor 600 Lite из golden_grow3_20261216.jsonl:
  1) «Смартфон 600 Lite, 8 256 Гб, золотой» (WB brand=HONOR) ↔ «Honor Смартфон
     600 Lite 8/256 ГБ…» — бот (cross._similar) пару находит, а измеритель
     нет: token_signal искал бренд только в названии, а он живёт в поле
     карточки. Починено в golden\harness.py (бренд поля — только в ветке
     «у источника нет модели»; в модельной он давал регрессию по кроссовкам).
  2) «Смартфон Хонор 600 Lite LNA-NX1 …» ↔ та же карточка — здесь причина НЕ
     цвет, а номер модели: _LINE_RE с \d{1,2} обрезал «Honor 600» до «honor60»,
     такого токена нет ни у одной карточки → шаг 5b давал ложный отказ.
     Осталась известная дырка: транслит «Хонор» не сводится к «honor», а
     артикул LNA-NX1 в карточке Ozon не указан (честный отказ, 1 пара).

Границы (ложных same быть не должно):
  Honor 60 ≠ Honor 600;
  Galaxy A55 ≡ A556S (региональный суффикс, номер линейки двузначный);
  куртка/кроссовки другого цвета — по-прежнему разные (цветокод = модель);
  цвет — опция SKU для техники/косметики.

Запуск: python wave6B_selftest.py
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
    sec("1. Трёхзначный номер линейки Honor (_LINE_RE)")
    mt = cross.model_tokens("Смартфон Honor 600 Lite 8/256 ГБ черный")
    check("Honor 600 Lite → токен honor600lite, не honor60",
          "honor600lite" in mt, str(sorted(mt)))
    check("Honor 60 → honor60", "honor60" in cross.model_tokens("Смартфон Honor 60 8/256"))
    check("Honor 600 ≠ Honor 60 (разные модели)",
          not (cross.model_tokens("Смартфон Honor 60 8/256")
               & cross.model_tokens("Смартфон Honor 600 8/256")))

    sec("2. Номер линейки Galaxy не «съедает» региональный суффикс")
    a = cross.model_tokens("Смартфон Galaxy A55 8 128 ГБ 5G синий")
    b = cross.model_tokens("Samsung Смартфон Galaxy A556S 5G 8/128 ГБ")
    check("A55 ≡ A556S по номеру линейки", bool(a & b), f"{sorted(a)} vs {sorted(b)}")
    check("A55 ≡ A556S → тот же товар",
          cross._similar("Смартфон Galaxy A55 8 128 ГБ 5G синий",
                         "Samsung Смартфон Galaxy A556S 5G Одна карта 8/128 ГБ") is True)

    sec("3. Цвет — опция SKU там, где категория не объявила color_affects_identity")
    check("телефон: чёрный ≡ синий",
          cross._similar("Смартфон Samsung Galaxy A55 8/128 черный",
                         "Samsung Galaxy A55 8/128 ГБ синий") is True)
    check("наушники: чёрные ≡ белые",
          cross._similar("Наушники Sony WH-1000XM5 черные",
                         "Sony WH-1000XM5 беспроводные наушники белые") is True)
    check("косметика: оттенок не ломает строгий гейт",
          cross._strict_title_match("Помада Maybelline Superstay красная",
                                    "Помада Maybelline Superstay розовая") is True)

    sec("4. Границы: одежда и кроссовки — цвет остаётся идентичностью")
    check("куртка: чёрная ≠ белая (цветокод = модель, решение 6A)",
          cross._similar("Куртка The North Face Nuptse черная",
                         "Куртка The North Face Nuptse белая") is False)
    check("кроссовки: чёрные ≠ белые (color_affects_identity из YAML)",
          cross._similar("Кроссовки Nike Air Force 1 черные",
                         "Кроссовки Nike Air Force 1 белые") is False)
    check("одежда: тот же цвет — не конфликт",
          cross._strict_title_match("Куртка The North Face Nuptse черная",
                                    "Пуховик The North Face Nuptse черная") is True)

    say("")
    say("ИТОГО падений: %d" % len(FAILS))
    for f in FAILS:
        say("  - " + f)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())