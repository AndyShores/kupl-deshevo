# -*- coding: utf-8 -*-
"""Волна 9: состояние товара, тип панели ТВ, комплектация «N в 1».

Матрица параметров 16.12.2026 (golden/param_matrix_20261216.md) назвала эти
три параметра самыми опасными необработанными. Правила симметричные:
срабатывают, только когда параметр назвали обе стороны.
"""
import sys

sys.path.insert(0, r"C:\Users\Andy\AppData\Local\Temp\opencode\kupl-dev")
import cross  # noqa

fails = 0

# --- 1. Состояние товара ---
STATE = [
    ("Смартфон iPhone 15 Pro Max 256 ГБ, новый", 1, "новый"),
    ("Восстановленный Apple iPhone 15 Pro Max 256 ГБ", 0, "восстановленный"),
    ("Смартфон Samsung Galaxy S24 8/256 б/у отличное", 0, "б/у"),
    ("Смартфон Xiaomi Redmi Note 13 8/256 активированный", 0, "активированный"),
    ("Смартфон Galaxy A55 8/256 ГБ", -1, "не указано"),
    ("Смартфон Honor X8b новый, активированный", 0, "восстановленный сильнее"),
]
for title, want, note in STATE:
    got = cross._state_level(title)
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s level=%-3s want=%-3s %s | %s" % ("OK" if ok else "FAIL", got, want, note, title[:60]))

# --- 2. Панель ТВ ---
PANEL = [
    ("Телевизор Samsung 55 QLED QE55Q60", {"qled"}, "qled"),
    ("Телевизор Samsung Neo QLED 65", {"qled"}, "neo qled = qled"),
    ("Телевизор LG OLED 65 C4", {"oled"}, "oled"),
    ("Телевизор LG 65 QNED81", {"qned"}, "qned"),
    ("Телевизор Xiaomi 55 Mini LED", {"miniled"}, "mini led"),
    ("Телевизор Samsung 55 Crystal UHD", set(), "панель не названа"),
]
for title, want, note in PANEL:
    got = cross._panel_kind(title)
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s panel=%-12s want=%-12s %s" % ("OK" if ok else "FAIL", sorted(got), sorted(want), note))

# --- 3. Параметры «N в 1» ---
KIT = [
    ("Блендер погружной 5 в 1", {"5"}),
    ("Мультиблендер погружной мощный 8в1", {"8"}),
    ("Дрель-шуруповёрт 12 в 1", {"12"}),
    ("Блендер погружной", set()),
]
for title, want in KIT:
    got = {m.group(1) for m in cross._KIT_RE.finditer(title)}
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s kit=%-6s want=%-6s | %s" % ("OK" if ok else "FAIL", sorted(got), sorted(want), title[:60]))

# --- 4. Матчер в направлении бота ---
PAIRS = [
    # состояние названо у обеих сторон и разное → другой товар
    ("Смартфон iPhone 15 Pro Max 256 ГБ, новый",
     "Восстановленный Apple iPhone 15 Pro Max 256 ГБ", False, "новый ↔ восстановленный"),
    ("Смартфон Galaxy S24 8 256 ГБ",
     "Samsung Смартфон Galaxy S24 8/256 ГБ б/у", False, "новый? ↔ б/у"),
    # состояние у одной стороны → не отказ (однобокость — норма живых заголовков)
    ("Смартфон Samsung Galaxy A55 8/256 ГБ",
     "Samsung Смартфон Galaxy A55 8/256 ГБ, новый", True, "состояние однобоко"),
    # панель ТВ у обеих сторон и разная → разные телевизоры
    ("Телевизор Samsung 55 QLED QE55Q60",
     "Телевизор Samsung 55 OLED QE55Q60", False, "qled ↔ oled"),
    # панель у одной стороны → не отказ
    ("Телевизор LG 55 55U7S",
     "Телевизор LG 55U7S OLED", True, "панель однобоко"),
    ("Телевизор Samsung 55 QLED QE55Q60",
     "Samsung Телевизор QE55Q60 55 QLED", True, "qled у обеих — тот же"),
    # комплектация «N в 1»
    ("Блендер погружной 5 в 1",
     "Мультиблендер погружной 8в1", False, "5в1 ↔ 8в1"),
    ("Блендер погружной 5 в 1",
     "Блендер погружной, 5 в 1, 800 Вт", True, "5в1 у обеих"),
    # контроль: телефоны не должны сравниваться по панели экрана
    ("Смартфон Xiaomi Redmi Note 13 Pro OLED 8/256",
     "Xiaomi Смартфон Redmi Note 13 Pro 8/256 ГБ", True, "OLED только у источника-телефона не ТВ"),
    # волна 9, ТВ-коды: диагональ вклеена в код у одной стороны
    ("Телевизор LG 55QNED82A6B",
     "LG Телевизор 55 QNED82A6B", True, "диагональ вклеена в код"),
    ("Телевизор Samsung 55QNED82A6B",
     "Samsung Телевизор 55QNED80B6B", False, "разные ТВ-коды"),
    # и обратная защита: у ноутбуков ведущие цифры — часть кода, не диагональ
    ("Ноутбук ASUS 82XM0116IN",
     "ASUS Ноутбук XM0116IN", False, "код ноутбука не срезается"),
    # волна 9, тон косметики — SKU
    ("Смартфон Samsung Galaxy A35 6/128",
     "Samsung Смартфон Galaxy A35 8/256 ГБ", False, "разная память — другой SKU"),
    # волна 9, номер серии телефона — идентичность модели
    ("Смартфон Note 50 8 256 + Смарт-часы",
     "Infinix Смартфон NOTE 60 8/256 ГБ", False, "Note 50 ↔ Note 60 в паре"),
    # волна 9, фланкеры парфюмерии (живой replay 16.12)
    ("Lacoste L.12.12 Rouge 100 мл",
     "Lacoste Туалетная вода L.12.12 Rouge Energetic 100 мл", False, "Rouge ↔ Rouge Energetic"),
    ("Духи женские Versace Pour Femme Dylan Blue",
     "Versace Dylan Purple Pour Femme, 30 мл", False, "Dylan Blue ↔ Dylan Purple"),
    ("Духи Dolce & Gabbana The Only One 100 мл",
     "Вода парфюмерная DOLCE & GABBANA The One 100 мл", False, "The One ↔ The Only One"),
    ("Духи Versace Dylan Blue 100 мл",
     "Versace Pour Homme Dylan Blue 100 мл", True, "Dylan Blue у обеих"),
    ("Парфюм Dylan Blue Pour Homme 100мл",
     "Духи Versace Pour Homme Dylan Blue 100 мл", True, "парфюм ≡ духи по категории"),
    # волна 9, миниатюра/распив против флакона
    ("Chanel \"Coco Mademoiselle\"",
     "Духи Coco Mademoiselle 3мл", False, "3 мл миниатюра"),
    ("Духи Coco Mademoiselle 50 мл",
     "Chanel Coco Mademoiselle, 50 ml", True, "50 мл у обеих"),
]

# волна 9, тон косметики и номер серии телефона — проверки на уровне правил
# (в паре эти заголовки разводит и мягкий гейт, поэтому нужен юнит).
RULES = [
    (cross._shade_conflict, "Bourjois матовая помада тон 20",
     "Bourjois матовая помада тон 03", True, "тон 20 ↔ тон 03"),
    (cross._shade_conflict, "Bourjois матовая помада тон 07",
     "Bourjois матовая помада, тон 7", False, "тон 07 = тон 7"),
    (cross._shade_conflict, "Bourjois Rouge Edition Velvet",
     "Bourjois матовая помада тон 03", False, "тон однобоко"),
    (cross._shade_conflict, "Кроссовки Nike Air № 42",
     "Кроссовки Nike Air № 43", False, "размер обуви — не тон"),
    (cross._series_conflict, "Смартфон Note 50 8 256",
     "Infinix Смартфон NOTE 60 8/256 ГБ", True, "Note 50 ↔ Note 60"),
    (cross._series_conflict, "Смартфон Samsung Galaxy A35 6/128",
     "Samsung Смартфон Galaxy A35 8/256 ГБ", False, "A35 = A35, память разная"),
    (cross._series_conflict, "Смартфон iPhone 14 128",
     "Apple Смартфон iPhone 14 128 ГБ", False, "iPhone 14 = iPhone 14"),
    (cross._series_conflict, "Смартфон iPhone 14 128",
     "Apple Смартфон iPhone 15 128 ГБ", True, "iPhone 14 ↔ iPhone 15"),
]
for fn, a, b, want, note in RULES:
    got = fn(a, b)
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s rule=%-5s want=%-5s %-24s | %s <-> %s" % (
        "OK" if ok else "FAIL", got, want, note, a[:38], b[:38]))

for src, cand, want, note in PAIRS:
    got = cross._similar(src, cand)
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s same=%-5s want=%-5s %s | %s <-> %s" % (
        "OK" if ok else "FAIL", got, want, note, src[:45], cand[:45]))

print("FAILS=%d" % fails)
sys.exit(1 if fails else 0)