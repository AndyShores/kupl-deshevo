# -*- coding: utf-8 -*-
"""Волна 8: юнит-проверки новых правил аксессуаров (ноутбуки/пылесосы)."""
import sys

sys.path.insert(0, r"C:\Users\Andy\AppData\Local\Temp\opencode\kupl-dev")
import cross  # noqa
import strategies  # noqa

CASES = [
    # (title, ожидаемый is_accessory, комментарий)
    ("Клавиатура для ноутбука HP 15S-EQ 15S-FQ топкейс белый", True, "деталь в голове"),
    ("Клавиатура HP 15s-eq2045ur ноутбука серебр. с подсветкой", True, "голова-деталь"),
    ("Набор клавиш для ноутбука MacBook Air 13.6 / Air 15 M2-M5, MacBook Pro 14", True, "набор клавиш"),
    ("Тачпад для ноутбука ASUS X1504", True, "тачпад"),
    ("Клавиатура беспроводная Logitech K380", False, "17.12.2026: клавиатура — полноценный товар (гибкие категории)"),
    ("Ноутбук ASUS Vivobook 15 с подсветкой клавиатуры", False, "характеристика товара"),
    ("Ноутбук Lenovo IdeaPad с русской раскладкой клавиатуры", False, "раскладка"),
    ("Робот-пылесос Dreame L20 Ultra", False, "товар"),
    ("Фильтры (2 шт) для пылесоса Роборок Q5 Q7 Q8", True, "фильтры"),
    ("Зарядка для пылесоса Dyson V10,V11,V12,V15", True, "зарядка"),
    # детали того же класса с другими корнями (добор 8b)
    ("Вентилятор охлаждения процессора для ноутбука Acer Aspire 5", True, "вентилятор"),
    ("Вентиляторы CPU и GPU для ASUS TUF Gaming F15 FX506, 4 pin", True, "вентиляторы"),
    ("Матрица для ноутбука MSI Modern 15 B12M-209RU", True, "матрица"),
    ("Винты ASUS TUF Gaming F15 FX506, Красный", True, "винты"),
    ("Оболочка корпуса 15.6\" для ASUS TUF Gaming F15 FX506", True, "оболочка корпуса"),
    ("Петли для LCD Lenovo IdeaPad 3, Цвет Hinges", True, "петли"),
    ("Кулер для воды с нагревом и охлаждением", False, "не ноутбучная деталь"),
]

fails = 0
for title, want, note in CASES:
    got = strategies.is_accessory(title)
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s acc=%-5s want=%-5s %s | %s" % ("OK" if ok else "FAIL", got, want, note, title[:70]))

# матчер в направлении бота: источник-товар ↔ кандидат-деталь → разное
PAIRS = [
    ("Ноутбук HP 15s Ryzen 5 4500U 16G 512GB SSD", "Клавиатура для ноутбука HP 15S-EQ 15S-FQ топкейс белый", False, "ноут ↔ клавиатура"),
    ("Ноутбук 15S Ryzen 7 5825U 16G 512GB", "Клавиатура HP 15s-eq2045ur ноутбука серебр. с подсветкой", False, "ноут ↔ клавиатура"),
    ("Ноутбук Apple MacBook Pro 14 M3 512GB", "Набор клавиш для ноутбука MacBook Air 13.6, US", False, "макбук ↔ клавиши"),
    ("Робот-пылесос Roborock Q7 Max", "Фильтры (2 шт) для пылесоса Роборок Q5 Q7 Q8", False, "пылесос ↔ фильтры"),
    # контроль: та же модель — same
    ("Робот-пылесос с Wi-Fi и влажной уборкой TR02MLBW, серый",
     "Робот-пылесос с Wi-Fi, лидаром и влажной уборкой, Tuvio TR02MLBW, HEPA-фильтр", True, "Tuvio TR02MLBW"),
    # волна 8: разные длинные коды при общем коротком токене — разные товары
    ("Вертикальный пылесос Jet 85S, VS70H25WLG EV",
     "Пылесос вертикальный Samsung Jet 85S VS70H25WFT/EV изумрудный", False, "VS70H25WLG ≠ VS70H25WFT"),
    ("Вертикальный пылесос Jet 85S, VS70H25WLG EV",
     "Вертикальный пылесос Samsung Jet 85S VS70H25WLG/EV, 250 Вт всасывания", True, "тот же код WLG"),
    # волна 8: артикул с точками
    ("Пылесос для дома VC 3, 1.198-053.0",
     "Karcher Напольный пылесос 1.198-051.0, белый", False, "артикул 053 ≠ 051"),
    ("Пылесос для дома VC 3 Plus, 1.198-060.0, без мешка, 700 Вт",
     "Пылесос для дома Karcher VC 3 Plus (1.198-060.0), без мешка, 700 Вт", True, "тот же артикул"),
]
for a, b, want, note in PAIRS:
    got = cross._similar(a, b, "")
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s sim=%-5s want=%-5s %s" % ("OK" if ok else "FAIL", got, want, note))

print("ИТОГ: падений %d из %d" % (fails, len(CASES) + len(PAIRS)))
sys.exit(1 if fails else 0)