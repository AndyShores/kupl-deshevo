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
          "Клавиатура беспроводная Logitech K380",
          "Шуруповерт аккумуляторный, Дрель шуруповерт ударный 24 насадки и кейс в наборе",
          "Бесщеточная аккумуляторная дрель-шуруповерт ИНТЕРСКОЛ ДА-10/12В 36 минимакс (Li-ion, картон, 2 аккум, 1,5Ач) 687.1.2.70",
          "Кастрюля Pragma Loten из эмалированной стали 6.5 л крышка в комплекте",
          "Повербанк 20000 mAh, внешний аккумулятор для телефона, быстрая зарядка PD 22.5W, Power Bank"):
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
check("model: шины R16 не модель, WST3 — модель",
      cross.model_tokens("Sailun Ice Blazer WST3 Шины зимние 175/70 R13 82T Шипованные"),
      {"wst3"})
check("model: масло A3 B4 не модель",
      cross.model_tokens("Акция 4+1 Масло моторное ULTRA 5W-40, SP, A3 B4 5 л"), set())
check("model: Audi A3 — модель сохранена",
      "a3" in cross.model_tokens("Автомобиль Audi A3 седан"), True)
check("model: IP44 не модель",
      cross.model_tokens("Светильник потолочный 12 Вт, 125 мм, IP44, чёрный"), set())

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
for _t in ("Автокресло Odri 0+ 1 2 3 (0-36 кг), 360°, серый",
           "Акция 4+1 Масло моторное ULTRA 5W-40, SP, A3 B4 5 л",
           "Автономный дизельный отопитель HIMERS ADO12000B, 12/24/220 В, бак 5 л",
           "TP-Link Archer C54 Wi-Fi Роутер, AC1200, 2,4/5ГГц",
           "Sailun Ice Blazer WST3 Шины зимние 175/70 R13 82T Шипованные",
           "Комплекс мультивитаминов VITASPECTRUM, 60+60 таблеток",
           "Бесщеточная аккумуляторная дрель-шуруповерт ИНТЕРСКОЛ ДА-10/12В",
           "Защитное стекло COMMO Clear Glass для Apple iPhone 13 / 13 Pro / 14 / 16e",
           "Шины зимние кордиант WINTER DRIVE PW-1 205/55 R16 94T"):
    check("spec: нет выдуманной памяти: " + _t[:36],
          "память" in cross.spec_line(_t), False)
check("spec: 1 ТБ флешка → накопитель",
      "1 ТБ" in cross.spec_line("1 ТБ USB-флеш-накопитель REMAX, USB 2.0"), True)
check("spec: HDD 500 ГБ",
      "500 ГБ" in cross.spec_line('Toshiba 500 ГБ Внешний жесткий диск Внешний HDD 2.5" USB 3.0'), True)
check("model: MateBook D 16 ≡ D16 (MCLG-X)",
      cross._similar('Ноутбук D16 MCLG-X 16" i5 13420H 16ГБ SSD 1ТБ',
                     'HUAWEI MateBook D 16 MCLG-X Ноутбук 16", Intel Core i5-13420H, '
                     'RAM 16 ГБ, SSD 1000 ГБ, Intel UHD Graphics'), True)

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
_sf = verdict._strip_foreign(
    "Бренд — recognized производитель, хотя (Dead Pixel) опыт.", "Товар Vivo X300")
check("art: чистка латиницы не из входа",
      ("recognized" in _sf or "Dead" in _sf or "Pixel" in _sf), False)
check("art: латиница из входа/единицы остаётся",
      verdict._strip_foreign("Bluetooth 5.3 и Vivo X300 — Type-C", "Товар Vivo X300 Bluetooth"),
      "Bluetooth 5.3 и Vivo X300 — Type-C")
t = "Предложение первое. " * 16
t2 = verdict._trim_clean(t + "Обрыв середины", limit=150)
check("trim: не обрывает на середине слова", t2.endswith("…") and "Обрыв" not in t2, True)
check("prompt: просит не писать про отсутствие сравнения",
      "сравнение придёт" in verdict.build_item_prompt(
          "Товар", "Бренд", 4.5, 10, 100000, None, [], "", ""), True)

check("model: ревизия MS215HQ-v1 не отдельный токен",
      cross.model_tokens('Монитор Abr W View 21 MS215HQ-v1 21.5" черный'), {"ms215hq"})
check("model: ревизия «MS215HQ, v1» не отдельный токен",
      cross.model_tokens('Монитор Abr W View 21 MS215HQ, v1 21.5" черный'), {"ms215hq"})
check("model: Dreame V10 через пробел сохранён",
      "v10" in cross.model_tokens("Вертикальный пылесос Dreame V10"), True)

# --- «подозрительно дешево» без противоречивой медианы ---
import bot  # noqa: E402
n = bot._suspicious_note({"price_u": 134900, "median_u": 134900})
check("suspicious: медиана == цене → без «медиана»",
      ("медиана" in n, "твоей карточки" in n), (False, True))
n = bot._suspicious_note({"price_u": 165800, "median_u": 439300})
check("suspicious: реально ниже медианы → медиана",
      "медиана" in n, True)

# --- 18.12.2026: ретест 206: стандартные термины не артефакты ---
check("art: no-name/Android/iOS/ABS/TPE разрешены",
      verdict._has_artifacts(
          "Товар no-name, поддержка Android и iOS, ABS-пластик, TPE, Ethernet, LAN, 1600 dpi.",
          "Смартфон"), False)
check("art: Type-C и USB-C из входа разрешены",
      verdict._has_artifacts("Кабель USB-C, разъём Type-C.", "Кабель USB-C, Type-C"), False)
check("art: выдуманное англ. слово по-прежнему ловится",
      verdict._has_artifacts("Бренд recognized производитель", "Товар"), True)
_sf2 = verdict._strip_foreign(
    "Бренд no-name, Android и iOS, Ethernet, recognised качество.", "Товар")
check("art: чистка сохраняет термины, убирает мусор",
      ("no-name" in _sf2, "Android" in _sf2, "Ethernet" in _sf2, "recognised" in _sf2),
      (True, True, True, False))
import semantic as _sem  # noqa: E402
check("semantic prompt: мышь/кабель/клавиатура — товары",
      ("компьютерная мышь" in _sem._CARD_SYSTEM_RULES
       and "USB-кабель" in _sem._CARD_SYSTEM_RULES
       and "мышь или клавиатура ДЛЯ ноутбука" not in _sem._CARD_SYSTEM_RULES), True)
check("semantic prompt: A2-аксессуары остались аксессуарами",
      ("чехол, стекло, плёнка" in _sem._CARD_SYSTEM_RULES
       and "зарядное устройство/адаптер" in _sem._CARD_SYSTEM_RULES
       and "держатель" in _sem._CARD_SYSTEM_RULES), True)
check("semantic prompt: вентрешётка с вентилятором и дворники — товары",
      ("вентиляционная решётка" in _sem._CARD_SYSTEM_RULES
       and "щётки стеклоочистителя" in _sem._CARD_SYSTEM_RULES), True)

# --- 18.12.2026: ретест2: кавычки/апострофы в тексте не превращаются в сущности ---
_esc = bot.esc("O'STIN \"Q'bit\" <b>&")
check("html: esc не кодирует апостроф/кавычки, но экранирует < > &",
      ("&#x27;" in _esc, "&quot;" in _esc, "O'STIN" in _esc, "Q'bit" in _esc,
       "&lt;b&gt;" in _esc, "&amp;" in _esc),
      (False, False, True, True, True, True))
_ms = bot.md_safe("Бренд O'STIN и коляска Q'bit — **жирный** текст")
check("html: md_safe сохраняет апострофы и разметку **",
      ("&#x27;" in _ms, "O'STIN" in _ms, "Q'bit" in _ms, "<b>жирный</b>" in _ms),
      (False, True, True, True))
check("html: md_safe экранирует угловые скобки",
      "&lt;script&gt;" in bot.md_safe("x <script> y"), True)

# --- 18.12.2026: провокационная фраза без товарных слов — не поиск ---
check("search: «Как бэ ало» — не запрос товара",
      bot._search_query_ok("Как бэ ало"), False)
check("search: «наушники до 3000» — запрос товара",
      bot._search_query_ok("наушники до 3000"), True)
check("search: «кроссовки мужские для бега» — запрос товара",
      bot._search_query_ok("кроссовки мужские для бега"), True)
check("search: «Как бэ ало» не матчится с любым товаром WB",
      bot._search_relevant("Как бэ ало", "Топы спортивные Ribbed Prosper Tank"), False)
check("search: промпт подбора не выдумывает бренд",
      "не выдумывай бренд" in verdict.build_search_prompt(
          "наушники", [{"name": "Наушники X", "brand": "", "price_u": 100000,
                        "rating": 4.5, "feedbacks": 10}]).lower(), True)

# --- 18.12.2026: системные алерты token_daemon не шлются в Telegram ---
import asyncio as _asyncio  # noqa: E402
import config as _config  # noqa: E402
import token_daemon as _token_daemon  # noqa: E402
_old_flag = _config.WB_ADMIN_ALERTS_TELEGRAM
_old_cs = _token_daemon.aiohttp.ClientSession


class _BoomSession:
    def __init__(self, *a, **k):
        raise AssertionError("telegram session must not be created")


_token_daemon.aiohttp.ClientSession = _BoomSession
_config.WB_ADMIN_ALERTS_TELEGRAM = False
try:
    _asyncio.run(_token_daemon.alert_admin("проверка"))
    _alert_ok = True
except Exception:  # noqa: BLE001
    _alert_ok = False
finally:
    _token_daemon.aiohttp.ClientSession = _old_cs
    _config.WB_ADMIN_ALERTS_TELEGRAM = _old_flag
check("alert: по умолчанию только лог, Telegram не вызывается", _alert_ok, True)
check("alert: флаг выключен по умолчанию", _old_flag, False)

print("FAILS=%d" % fails)
sys.exit(0 if fails == 0 else 1)
