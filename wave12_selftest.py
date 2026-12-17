# -*- coding: utf-8 -*-
"""Волна 12 (17.12.2026, живой прогон 300 товаров, разные категории).

Регрессии: гибкий аксессуар-предикат (полноценные товары не отсекаются),
чистка «модели»/памяти в шапке, исходная карточка не «подозрительно дешева»,
противоречие own_dup, артефакты LLM (иероглифы/англ. вставки), обрезка текста.
"""
import io
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, r"C:\Users\Andy\AppData\Local\Temp\opencode\kupl-dev")
import cross  # noqa
import strategies  # noqa
import verdict  # noqa

fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s %s (got=%r want=%r)" % ("OK" if ok else "FAIL", name, got, want))


# --- аксессуар: полноценные товары больше не отсекаются ---
for t in ("Клавиатура механическая игровая 80% с подсветкой",
          "Решетка вентиляционная магнитная с вентилятором 100 125 150",
          "Книга роман детектив",
          "Коврик для йоги нескользящий",
          "Вентилятор напольный Ballu BIF-4BB",
          "Бритва мужская электрическая аккумуляторная B7000cc",
          "Клавиатура беспроводная Logitech K380"):
    check("товар, не аксессуар: " + t[:42], strategies.is_accessory(t), False)
for t in ("Клавиатура для ноутбука HP 15S-EQ 15S-FQ топкейс белый",
          "Клавиатура HP 15s-eq2045ur ноутбука серебр. с подсветкой",
          "Вентилятор охлаждения процессора для ноутбука Acer Aspire 5",
          "Вентиляторы CPU и GPU для ASUS TUF Gaming F15 FX506, 4 pin",
          "Прозрачный накладной чехол для ноутбуков Honor MagicBook X16",
          "Крышка ноутбука HONOR MagicBook X16 16 дюймов Серая",
          "Фильтры (2 шт) для пылесоса Роборок Q5 Q7 Q8",
          "Зарядка для пылесоса Dyson V10,V11,V12,V15"):
    check("аксессуар/деталь: " + t[:42], strategies.is_accessory(t), True)

# --- модель: тех-характеристики не модель, варианты моделей склеиваются ---
check("model: OLED5090 не модель",
      "oled5090" in cross.model_tokens('Мощный ноутбук для игр и работы 17" OLED 5090'), False)
check("model: 1ms/fhd1080p/hdr400 не модель",
      cross.model_tokens("Монитор 27 FHD 1080P 260Hz Fast IPS 1ms HDR400 черный"), set())
check("model: i3-6100U не модель",
      cross.model_tokens("Ноутбук Intel i3-6100U, RAM 16 GB/ 2 TB SSD, Windows 11 Pro"), set())
check("model: RTX5090/9s7 не мусор (MSI)",
      "rtx5090" in cross.model_tokens(
          'MSI Raider 18 Max HX A2WJ-1050RU Игровой ноутбук 18", Intel Core Ultra 9 290HX Plus, '
          'RAM 64 ГБ, SSD 2048 ГБ, NVIDIA GeForce RTX 5090 (24 Гб)'), False)
check("model: vivo X300 FE → x300fe",
      cross.model_tokens("vivo Смартфон x300 FE Ростест (EAC) 12/256 ГБ"), {"x300fe"})
check("model: OLED55G6RLA сохранена",
      "oled55g6rla" in cross.model_tokens("Телевизор OLED55G6RLA, 55\", Smart TV, 4K"), True)

# --- память в шапке: единицы и подписи ---
sl = cross.spec_line("Ноутбук Intel i3-6100U, RAM 16 GB/ 2 TB SSD, HD Graphics 520, Windows 11 Pro")
check("spec: 16 ГБ RAM + 2 ТБ накопитель",
      ("16 ГБ (RAM)" in sl and "2 ТБ (накопитель)" in sl), True)
sl = cross.spec_line('MSI Raider 18 Max HX A2WJ-1050RU Игровой ноутбук 18", Intel Core Ultra 9 '
                     '290HX Plus, RAM 64 ГБ, SSD 2048 ГБ, NVIDIA GeForce RTX 5090 (24 Гб)')
check("spec: GPU 24 Гб не память товара, 64 ГБ + 2 ТБ",
      ("64 ГБ (RAM)" in sl and "2 ТБ (накопитель)" in sl and "24" not in sl), True)
sl = cross.spec_line("Смартфон HONOR Play20с 4+64, черный")
check("spec: 4+64 → RAM + накопитель",
      ("4 ГБ" in sl and "64 ГБ" in sl and "(RAM)" in sl and "(накопитель)" in sl), True)

# --- исходная карточка не «подозрительно дешева» ---
m = [(200000, {"title": "Карточка", "url": "https://www.wildberries.ru/catalog/1111111/detail.aspx"}),
     (500000, {"title": "Другой лот", "url": "https://www.wildberries.ru/catalog/2222222/detail.aspx"})]
item = cross._finish("wb", "Wildberries", cross._inject_source(
    m, {"platform": "wb", "price_u": 200000,
        "url": "https://www.wildberries.ru/catalog/1111111/detail.aspx",
        "title": "Карточка"}, "wb"))
item = cross._mark_source(item, {"platform": "wb", "price_u": 200000,
                                 "url": "https://www.wildberries.ru/catalog/1111111/detail.aspx",
                                 "title": "Карточка"}, "wb")
check("source: is_source и не suspicious", (item["is_source"], item["suspicious"]), (True, False))

# --- own_dup не противоречит предупреждениям о том же оффере ---
lines = "\n".join(verdict.compare_summary(
    "Мышь", [{"platform": "wb", "label": "Wildberries", "price_u": 18800,
              "suspicious": True, "unverified": True}], 39200,
    own_dup={"platform": "wb", "label": "Wildberries", "price_u": 18800}))
check("own_dup: нет «не подтверждён» про выбранный дубль",
      "Не подтверждён как тот же товар" in lines, False)
check("own_dup: есть рекомендация другого продавца",
      "другого продавца" in lines, True)
check("own_dup: нет «подозрительно дёшево» про выбранный дубль",
      "Подозрительно дёшево" in lines, False)

# --- LLM-артефакты и обрезка ---
check("art: иероглифы ловятся", verdict._has_artifacts("Цена 100 ₽ 中文"), True)
check("art: англ. вставка ловится",
      verdict._has_artifacts("Vivo — recognized китайский бренд", "Vivo"), True)
check("art: бренд из входа разрешён",
      verdict._has_artifacts("Vivo X300 — хороший смартфон.", "Vivo X300"), False)
check("art: чистка иероглифов", verdict._FOREIGN_SCRIPT_RE.search(
    verdict._strip_foreign("Цена 100 ₽ 中文")), None)
t = "Предложение первое. " * 16
t2 = verdict._trim_clean(t + "Обрыв середины", limit=150)
check("trim: не обрывает на середине слова", t2.endswith("…") and "Обрыв" not in t2, True)
check("prompt: просит не писать про отсутствие сравнения",
      "сравнение придёт" in verdict.build_item_prompt(
          "Товар", "Бренд", 4.5, 10, 100000, None, [], "", ""), True)

print("FAILS=%d" % fails)
sys.exit(0 if fails == 0 else 1)
