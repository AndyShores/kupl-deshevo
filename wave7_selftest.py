# -*- coding: utf-8 -*-
r"""Самотест волны 7 (16.12.2026, тонкие категории: парфюмерия, смартфоны, мелкая БТ).

Живой сбор 36 модель-сидов на проде (WB+Ozon) дал 45 пар
(`golden_grow7_20261216.jsonl`, 26 same / 19 different) и вскрыл пять дефектов:

  1) Аксессуар-цель: «Дисплей Realme Note 50 в сборе», «Гайка (фланец) прижимная
     мясорубки», «Силиконовая форма для фритюрницы», «Запасной нож блендера»
     проходили как «тот же товар». В `strategies._GLOBAL_ACCESSORY` добавлены
     дисплей/тачскрин/гайка/фланец/шнек/шестерня/муфта/втулка/нож для/
     решетка для/форма для/вкладыши.
  2) Ложный аксессуар-источник: «Тостер для хлеба … с поддоном для крошек»
     считался запчастью — скелет согласных «крошек» (кршк) совпал со скелетом
     корня «крышка» (кршк). Теперь скелет сравнивается только при совпадении
     первых трёх букв.
  3) Фланкер парфюма: «Very Good Girl» ≡ «Good Girl», «Bloom Intense» ≡ «Bloom»,
     «Luna Rossa Eau Sport» ≡ «Luna Rossa Black». Старое правило искало лишнее
     слово только в хвосте кандидата и требовало «парфюмности» с обеих сторон.
     Теперь лишнее слово с ЛЮБОЙ стороны из узкого словаря фланкерной лексики
     (intense/sport/black/gold/night/elixir/ikebana/very/ocean/carbon…) — это
     другой парфюм; служебные слова (eau/parfum/edp/for/homme…) не фланкер.
  4) ОЗУ телефона не входило в жёсткие параметры: «Galaxy A15 4 128GB» ≡
     «Galaxy A15 6/128 ГБ». Новый `_ram_conflict` понимает живые форматы
     «4/128», «8+256», «6 128GB», «256+8» и активен только в контексте телефонов.
  5) Код модели, записанный по-разному: «TWK8611P» ↔ «TWK 8611P»,
     «КТ-1102-3» ↔ «KT-1102-3». Добавлена склейка «буквы+цифры»
     (`_glued_codes`) с омоглифами кириллицы; склейка через пробел — только для
     ЗАГЛАВНЫХ букв, иначе «Bloom 100 мл» давало ложный код «bloom100».

Границы (не должны регрессировать): «Ultra HD» не вариант модели; крем ≠
сыворотка; куртка другого цвета — другой товар; iPhone 13 128 ГБ ≡ 4/128 ГБ;
комплект «смартфон + часы + наушники» — тот же товар.

Запуск: python wave7_selftest.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cross  # noqa: E402
import strategies  # noqa: E402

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


# ---------------------------------------------------------------- аксессуары
sec("1. Аксессуар-цель (запчасти из выдачи Ozon)")
ACC = [
    "Дисплей Realme C51/C53/Note 50 в сборе с тачскрином, сервисный ор.100%",
    "Гайка (фланец) прижимная (запорная, накатная) мясорубки Moulinex HV2 ME208139",
    "Силиконовая форма для фритюрницы 16 см для Philips HD9252 HD",
    "Запасной нож блендера proBLend 6 3D для Philips HR3651 HR3652",
    "Шестерня крышки редуктора блендера Philips HR1637",
    "Квадратные силиконовые вкладыши для фритюрницы PHILIPS HD9252",
    "Шнек для мясорубки Moulinex и др.",
]
for t in ACC:
    check("аксессуар: " + t[:52], strategies.is_accessory(t))

sec("1б. Ложный аксессуар-источник (скелет «крошек» ≈ «крышка»)")
for t in ("Тостер для хлеба Ultra Mini TT330D30 с поддоном для крошек",
          "Смартфон Galaxy A15 4 128GB + Смарт часы + Наушники",
          "Пылесос с насадками для мебели",
          "Мультиварка RMC-M90, антипригарная чаша 5 литров"):
    check("не аксессуар: " + t[:52], not strategies.is_accessory(t))

sec("1в. Аксессуар против товара — вердикт different")
check("мясорубка ≠ гайка",
      not cross._similar("Мясорубка электрическая HV2 ME208139 белый",
                         "Гайка (фланец) прижимная мясорубки Moulinex HV2 ME208139", ""))
check("телефон ≠ дисплей",
      not cross._similar("Смартфон Note 50 4 128 ГБ + Смарт часы + Наушники",
                         "Дисплей Realme C51/C53/Note 50 в сборе с тачскрином", ""))
check("фритюрница ≠ форма для фритюрницы",
      not cross._similar("Аэрогриль Philips HD9252/90 Airfryer",
                         "Силиконовая форма для фритюрницы 16 см для Philips HD9252", ""))

# ------------------------------------------------------------------ фланкеры
sec("2. Фланкеры парфюма")
FL = [
    ("Very Good Girl женская, 30 мл", 'Духи женские "GOOD GIRL" Гуд Герл 30 мл'),
    ("женские Gucci Bloom 100 ml",
     "Gucci Bloom Intense Гуччи Блум Интенс Парфюмерная вода 100 мл"),
    ("Прада Black Luna Rossa edp for man 100 ml",
     "Прада Prada Luna Rossa Eau Sport для мужчин 100 мл"),
    ("Парфюм Eros Flame 100 мл", "Туалетная вода Versace Eros EDT 100 мл"),
]
for s, c in FL:
    check("фланкер: %s <> %s" % (s[:26], c[:26]), cross._flanker_conflict(s, c))
    check("вердикт different: %s" % s[:26], not cross._similar(s, c, ""))

sec("2б. Честные парфюмерные пары не ломаются")
OK = [
    ("унисекс Montale intense cafe 100мл", "Montale Вода парфюмерная Intense Cafe 100 мл"),
    ("Женские Духи Yves Saint Laurent Libre 50 ml",
     "Yves Saint Laurent Вода парфюмерная женская Libre EDP 50 мл"),
    ("Духи мужские Luna Rossa Ocean 100 мл", "Prada Духи Luna Rossa Ocean 100 мл"),
    ("Духи мужские Dior Homme Sport, 100 мл", "Dior Homme Sport/Мужская парфюмерная вода/100мл"),
    ("Туалетная вода Bottled, 100мл", "BOTTLED мужская туалетная вода 100 мл"),
    ("Духи Bloom 100 мл", "GUCCI Bloom Гучи Блум Парфюмерная вода 100 мл"),
]
for s, c in OK:
    check("same: %s <> %s" % (s[:24], c[:24]),
          cross._similar(s, c, "") and not cross._flanker_conflict(s, c))

# ----------------------------------------------------------------- ОЗУ телефона
sec("3. ОЗУ смартфона как жёсткий параметр")
check("4/128 ≠ 6/128",
      cross._ram_conflict("Смартфон Galaxy A15 4 128GB + Смарт часы",
                          "Samsung Смартфон Galaxy A15 Global 6/128 ГБ"))
check("8+256 ≠ 12/256",
      cross._ram_conflict("Смартфон Camon 50 8+256 ГБ титановый РОСТЕСТ",
                          "Tecno Смартфон Camon 50 Ростест (EAC) 12/256 ГБ"))
check("4/128 ≡ 4/128",
      not cross._ram_conflict("Смартфон Galaxy A15 4 128GB + Смарт часы",
                              "Samsung Смартфон Galaxy A15 4G, поддержка NFC 4/128 ГБ"))
check("256+8 ≡ 8/256",
      not cross._ram_conflict("Смартфон Note 60 256+8 ГБ серый",
                              "Infinix Смартфон NOTE 60 Ростест (EAC) 8/256 ГБ"))
check("номер модели не путается с ОЗУ: iPhone 13 128 ≡ 4/128",
      not cross._ram_conflict("Смартфон iPhone 13 128 ГБ, розовый",
                              "Восстановленный Apple Смартфон iPhone 13 4/128 ГБ"))
check("вердикт different: Galaxy A15 4/128 против 6/128",
      not cross._similar("Смартфон Galaxy A15 4 128GB + Смарт часы",
                         "Samsung Смартфон Galaxy A15 Global 6/128 ГБ, Nano-SIM, синий", ""))
check("вердикт same: Galaxy A15 4/128 ≡ 4/128",
      cross._similar("Смартфон Galaxy A15 4 128GB + Смарт часы",
                     "Samsung Смартфон Galaxy A15 4G, поддержка NFC 4/128 ГБ", ""))

# ------------------------------------------------------------- коды моделей
sec("4. Один код, разная запись (буквы+цифры, кириллица/латиница)")
check("TWK8611P ≡ TWK 8611P",
      bool(cross.model_tokens("Чайник TWK8611P")
           & cross.model_tokens("Чайник электрический Bosch TWK 8611P")))
check("TWK8611P ≠ TWK8613P",
      not (cross.model_tokens("Чайник TWK8611P")
           & cross.model_tokens("Чайник электрический Bosch TWK 8613P")))
check("КТ-1102-3 ≡ KT-1102-3",
      bool(cross.model_tokens("Соковыжималка КТ-1102-3")
           & cross.model_tokens("Kitfort KT-1102-3 Соковыжималка")))
check("KT-1914 ≡ КТ-1914 (вердикт same)",
      cross._similar("Сушка для фруктов и овощей KT-1914",
                     "Сушка для фруктов и овощей КТ-1914", ""))
check("объём в мл не превращается в код модели",
      cross._glued_codes("Духи Bloom 100 мл") == set()
      and cross._glued_codes("Крем NIVEA Soft для тела 200 мл") == set())

# ------------------------------------------- второй проход по утечкам (аудит)
sec("4б. Запчасти второго прохода (аудит 163 ключей кэша)")
ACC2 = [
    "Ручка переключателя для фритюрницы Philips HD9200 HD9252 HD9",
    "Ручка подачи пара для Delonghi ECAM21, ECAM22, 5513222441",
    "Портафильтр без дна для De'Longhi Dedica EC680 EC685",
    "Прокладка DeLonghi EC685 EC680 для головки заваривания",
    "Комплект корпуса Huawei MateBook D16 RLEF-16-22, Цвет B",
    "Комплект для замены корпуса Lenovo IdeaPad Slim 3 15IRU9",
    "Набор корпусных деталей для Lenovo IdeaPad Slim 3 Grey",
    "Пылесборник С Фильтром, Сменные Детали Для Dyson V11 V15",
    "Крепёж для Hisense до 55\" 12кг",
]
for t in ACC2:
    check("аксессуар: " + t[:52], strategies.is_accessory(t))

sec("4в. Голова тайтла называет товар — это не запчасть")
for t in ("Кофемашина delonghi dedica ec680 ec685, портфильтр с корзиной",
          "Фен для волос Supersonic HD08; Профессиональный фен для волос с насадками",
          "Пылесос Dyson V11 с насадками для мебели"):
    check("товар, а не запчасть: " + t[:48], not strategies.is_accessory(t))

# --------------------------------------------------------------- регрессии
sec("5. Прежние правила не сломаны")
check("Ultra HD не вариант модели (ТВ)",
      cross._similar('TCL телевизор 55" 55P7L QLED 4 K Ultra HD',
                     "TCL телевизор 55P7L QLED HDR10+ Dolby Vision 55\u2033", ""))
check("крем ≠ сыворотка",
      not cross._similar("Крем для лица Hyalu B5 50 мл", "Сыворотка Hyalu B5 30 мл", ""))
check("куртка другого цвета — другой товар",
      not cross._similar("Куртка The North Face McMurdo NF0A5GJF-KX7",
                         "Парка The North Face McMurdo NF0A5GJF-BRI", ""))
check("комплект «смартфон+часы+наушники» — тот же товар",
      cross._similar("Смартфон Galaxy A15 4 128GB + Смарт часы + Наушники",
                     "Samsung Смартфон Galaxy A15 4G, поддержка NFC 4/128 ГБ", ""))
check("EDP ≠ EDT (концентрация)",
      not cross._similar("Dior Sauvage Eau De Parfum 100 мл",
                         "Туалетная вода Dior Sauvage Eau de Toilette 100 мл", ""))

say("")
say("Итог: %d проверок, %d падений" % (len(TRACE) - sum(1 for l in TRACE if l.startswith("==")) - 2,
                                      len(FAILS)))
if FAILS:
    say("ПАДЕНИЯ: " + "; ".join(FAILS))
    sys.exit(1)