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
check("art: иероглифы ловятся", bool(verdict._has_artifacts("Цена 100 ₽ 中文")), True)
check("art: англ. вставка ловится",
      bool(verdict._has_artifacts("Vivo — recognized китайский бренд", "Vivo")), True)
check("art: бренд из входа разрешён",
      bool(verdict._has_artifacts("Vivo X300 — хороший смартфон.", "Vivo X300")), False)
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
      bool(verdict._has_artifacts(
          "Товар no-name, поддержка Android и iOS, ABS-пластик, TPE, Ethernet, LAN, 1600 dpi.",
          "Смартфон")), False)
check("art: Type-C и USB-C из входа разрешены",
      bool(verdict._has_artifacts("Кабель USB-C, разъём Type-C.", "Кабель USB-C, Type-C")), False)
check("art: выдуманное англ. слово по-прежнему ловится",
      bool(verdict._has_artifacts("Бренд recognized производитель", "Товар")), True)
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

# --- 18.12.2026 (прогон 999): аксессуары — хвостовые характеристики и
# самостоятельные товары (кабели, ремешки, штативы, автозапчасти) не отказ ---
for t in ("Тапочки домашние меховые темно-бежевые на войлочной подошве",
          "Валенки детские на подошве",
          "Мобильный кондиционер до 20 м² Midea MPPHAS-07CHN7G1, пульт ДУ, охлаждение",
          "Очиститель воздуха для дома от пыли и шерсти, HEPA H13",
          "Карта памяти Perfeo, Class10, microSD, 16ГБ, UHS-1, адаптер на SD",
          "Сумка клатч TH ICON WRISTLET POUCH MONO",
          "Герметик-прокладка черный высокотемпературный водостойкий",
          "Запонки мужские Квадрат, классический аксессуар",
          "Аккумулятор автомобильный 60Ач 12v прямая полярность, ELITIUM + зарядное устройство",
          "Аккумулятор автомобильный 60Ач 12v прямая полярность, ELITIUM + зарядное устройство в подарок"):
    check("не аксессуар (хвост/товар): " + t[:38], strategies.is_accessory(t), False)
check("источник-аккумулятор с бонусом — товар",
      strategies.is_source_accessory("Аккумулятор автомобильный 60Ач 12v прямая полярность, "
                                     "пусковой ток 500A, ELITIUM + зарядное устройство"), False)
check("принтер: «печать, копия, сканер» — не реплика",
      cross.is_replica("МФУ Canon PIXMA TS3640 струйный, цветной принтер А4, печать, "
                       "копия, сканер, фотопечать, Wi-Fi, ЖК-экран"), False)
check("реплика: «по мотивам» по-прежнему реплика",
      cross.is_replica("Духи ручной работы по мотивам 'Boss Nuit Pour Femme'"), True)
check("реплика: «Наушники копия» — реплика",
      cross.is_replica("Наушники беспроводные копия"), True)
for t in ("Быстрое зарядное устройство COMMO 65W Multi Charger Dual USB-C + USB-A",
          "Силиконовый чехол COMMO Shield Case для iPhone 14 с беспроводной зарядкой",
          "Защитное стекло с аппликатором COMMO Clear Glass для Apple iPhone 13",
          "Держатель для телефона в машину",
          "Фильтры (2 шт) для пылесоса Роборок Q5 Q7 Q8"):
    check("аксессуар (A2/связь): " + t[:38], strategies.is_accessory(t), True)
for t in ("Кабель type-c usb-a 1 метр для быстрой зарядки телефона",
          "кабель usb type c 6A 120W быстрая зарядка / шнур для зарядки телефона type c",
          "USB-C кабель для iPhone 15"):
    check("источник-кабель — товар: " + t[:38],
          strategies.is_source_accessory(t), False)
check("semantic prompt: самостоятельные товары-аксессуары категорий",
      ("штатив" in _sem._CARD_SYSTEM_RULES
       and "ремешок/браслет для часов" in _sem._CARD_SYSTEM_RULES
       and "тормозные колодки" in _sem._CARD_SYSTEM_RULES
       and "чехол на руль" in _sem._CARD_SYSTEM_RULES
       and "рюкзак/сумка (в т.ч. для ноутбука)" in _sem._CARD_SYSTEM_RULES
       and "аккумулятор автомобильный" in _sem._CARD_SYSTEM_RULES
       and "сумка или рюкзак для ноутбука" not in _sem._CARD_SYSTEM_RULES), True)
check("semantic prompt: патрон с датчиком — товар p, ремешок для часов — a",
      ("«совместимый с Apple Watch»" in _sem._CARD_SYSTEM_RULES
       and "патрон/адаптер с датчиком движения" in _sem._CARD_SYSTEM_RULES
       and "самостоятельный товар p, а не a" in _sem._CARD_SYSTEM_RULES
       and "чехол для мешка — тоже a" in _sem._CARD_SYSTEM_RULES), True)
check("semantic prompt: версия обновлена после правки ремешков/патронов",
      _sem._PROMPT_VERSION, "2026-12-22-1")
check("semantic cache keys: версия промпта входит в ключ",
      _sem.card_key("Кабель type-c") != "card:" + _sem._h(_sem.norm_title("Кабель type-c"))
      and _sem.kind_key("Кабель type-c") != "kind:" + _sem._h(_sem.norm_title("Кабель type-c")), True)

# --- 21.12.2026 (прогон h, 1128 новых товаров): микрофон и объектив —
# самостоятельные товары; ремешок/браслет для часов — аксессуар (решение
# владельца), отказ «не сам товар» ---
for _t in ("Микрофон USB на подставке для компьютера, длина кабеля 1м, чёрный",
           "Объектив 7Artisans AF 35mm f/1.8 Lite для Sony E (APS-C)"):
    check("не аксессуар (h): " + _t[:38], strategies.is_accessory(_t), False)
for _t in ("Кожанный ремешок 18мм для Huawei watch gt 4, Galaxy Watch белый",
           "Силиконовый браслет для Apple Watch 42 мм",
           "Ремешок для часов кожаный 20мм коричневый крокодил"):
    check("ремешок/браслет для часов — аксессуар: " + _t[:34],
          strategies.is_accessory(_t), True)
check("источник-ремешок для Huawei watch — аксессуар",
      strategies.is_source_accessory(
          "Кожанный ремешок 18мм для Huawei watch gt 4, Galaxy Watch белый"), True)
check("чехол для микрофона по-прежнему аксессуар",
      strategies.is_accessory("Чехол для микрофона"), True)
for _t in ("Беспроводная зарядка Nillkin Magic Disk 3, черный",
           "Магнитная беспроводная зарядка для iPhone. MagSafe 3"):
    check("A2 беспроводная зарядка без «для» — отказ: " + _t[:34],
          strategies.is_source_accessory(_t), True)
check("сумка для фотоаппарата по-прежнему аксессуар",
      strategies.is_accessory("Сумка для фотоаппарата компактная с перегородкой"), True)
check("semantic prompt: микрофон/объектив — товары p, фотосумка — a",
      ("микрофон (в т.ч. USB/настольный/на подставке/для компьютера)"
       in _sem._CARD_SYSTEM_RULES
       and "объектив/фотообъектив" in _sem._CARD_SYSTEM_RULES
       and "сумка/чехол для фотоаппарата и оптики — тоже a"
       in _sem._CARD_SYSTEM_RULES), True)
check("semantic prompt: ремешок для часов — аксессуар a",
      ("ремешок/браслет для часов (в т.ч. «совместимый с Apple Watch»"
       in _sem._CARD_SYSTEM_RULES), True)

# --- 18.12.2026: Ozon отдал заглушку «нет в наличии»/поиск вместо карточки ---
import ozon_api as _ozon_api  # noqa: E402
check("ozon: заглушка webOutOfStock распознаётся как недоступность",
      _ozon_api._unavailable_page({}, {"webOutOfStock-1-default-1": {}}), True)
check("ozon: редирект в поиск по товару — недоступность",
      _ozon_api._unavailable_page({"pageInfo": {"pageType": "search"}}, {}), True)
check("ozon: обычная карточка — не заглушка",
      _ozon_api._unavailable_page({"pageInfo": {"pageType": "pdp"}}, {"webPrice-1": {}}), False)
check("ozon: «релей недоступен» — техническая ошибка, не снятый товар",
      _ozon_api.is_unavailable_error(_ozon_api.OzonError("релей недоступен (TimeoutError)")), False)
check("ozon: «товар недоступен» — снятый товар",
      _ozon_api.is_unavailable_error(_ozon_api.OzonError("товар недоступен или снят с продажи")), True)

# --- 18.12.2026: карточка ЯМ снята/18+ (заглушки страницы) — понятные ошибки ---
import json as _json  # noqa: E402
import yandex_api as _ya_api  # noqa: E402
_orig_ya_relay = _ya_api._relay_dom


async def _age_relay(url, js, wait_ms=9000):
    return _json.dumps({"captcha": False, "age_gate": True, "title": None})


async def _gone_relay(url, js, wait_ms=9000):
    return _json.dumps({"captcha": False, "not_found": True,
                        "age_gate": True, "title": None})


def _ya_item_err(relay):
    _ya_api._relay_dom = relay
    try:
        try:
            _asyncio.run(_ya_api.item(
                "https://market.yandex.ru/card/test-card/1234567890",
                force=True))
            return ""
        except _ya_api.YandexError as _e:
            return str(_e)
    finally:
        _ya_api._relay_dom = _orig_ya_relay


_age_err = _ya_item_err(_age_relay)
_gone_err = _ya_item_err(_gone_relay)
check("yandex: детектор снятой карточки и 18+ в ITEM_JS",
      ("not_found" in _ya_api.ITEM_JS
       and "Такого товара у нас нет" in _ya_api.ITEM_JS
       and "age_gate" in _ya_api.ITEM_JS), True)
check("yandex: снятая карточка (снята важнее 18+) — понятная ошибка",
      "снят с продажи" in _gone_err, True)
check("yandex: карточка 18+ даёт понятную ошибку", "18+" in _age_err, True)

# --- 18.12.2026: подпись к фото — HTML-режим, имя экранируется ---
class _FakeMsg:
    def __init__(self):
        self.kw = None

    async def answer_photo(self, **kw):
        self.kw = kw
        return True

_fm = _FakeMsg()
_ph_ok = _asyncio.run(bot._answer_card_photo(_fm, "http://example/p.jpg",
                                            "Штатив K&F Concept MS08"))
check("photo caption: HTML-режим и & экранирован",
      bool(_ph_ok and _fm.kw and "K&amp;F" in (_fm.kw.get("caption") or "")
           and _fm.kw.get("parse_mode") == bot.ParseMode.HTML), True)

# --- 18.12.2026: токен WB — ожидание демона и compare-and-invalidate ---
import tempfile as _tempfile  # noqa: E402
import pathlib as _pathlib  # noqa: E402
import store as _store  # noqa: E402
import wb_api as _wb_api  # noqa: E402
_old_tf, _old_nf = _config.TOKEN_FILE, _config.NEED_REFRESH_FLAG
_td = _pathlib.Path(_tempfile.mkdtemp(prefix="kupl_toktest_"))
_config.TOKEN_FILE = _td / "token.json"
_config.NEED_REFRESH_FLAG = _td / "need_refresh.flag"
try:
    _store.save_token("UA1", "uid1", "tok1")
    _store.invalidate_token(stale={"wbauid": "uid1", "x_wbaas_token": "tok1"})
    _gone1 = not _config.TOKEN_FILE.exists()
    _store.save_token("UA2", "uid2", "tok2")
    _store.invalidate_token(stale={"wbauid": "uid1", "x_wbaas_token": "tok1"})
    _cur = _store.fresh_token() or {}
    _kept = _cur.get("x_wbaas_token") == "tok2"
    _tmo = _asyncio.run(_wb_api._fresh_token_wait(0.05))
    _fresh_ok = bool(_tmo and _tmo.get("x_wbaas_token") == "tok2")
    _store.invalidate_token(stale={"wbauid": "uid2", "x_wbaas_token": "tok2"})
    _gone2 = not _config.TOKEN_FILE.exists()
    _old_wait = _config.WB_TOKEN_WAIT_SEC
    _config.WB_TOKEN_WAIT_SEC = 0.05
    _tmo2 = _asyncio.run(_wb_api._fresh_token_wait(0.05))
    _config.WB_TOKEN_WAIT_SEC = _old_wait
finally:
    _config.TOKEN_FILE, _config.NEED_REFRESH_FLAG = _old_tf, _old_nf
check("token: stale-инвалидация удаляет свою пару", _gone1, True)
check("token: stale-инвалидация не стирает свежий токен", _kept, True)
check("token: ожидание видит свежий токен", _fresh_ok, True)
check("token: без токена ожидание завершается None", _tmo2, None)
check("token: сравнение пары удаляет совпавший stale", _gone2, True)

# --- 20.12.2026 (прогон g, 999): None/error в промпте, опечатка «ни-name» ---
_p_none = verdict.build_item_prompt(
    "Умный замок PS-Link", "", None, None, 1049900, None, [], "",
    "бренд CHUMKO вес error")
check("item prompt: нет None/error при пустых рейтинге/параметрах",
      ("None" not in _p_none and "error" not in _p_none
       and "Рейтинга и отзывов пока нет" in _p_none), True)
_p_zero = verdict.build_item_prompt(
    "Пижама", "Emporio Armani", None, 0, 1339000, None, [], "", "")
check("item prompt: рейтинг None + отзывов 0 без заглушек",
      ("None" not in _p_zero and "отзывов 0" in _p_zero), True)
check("llm text: «ни-name» → «no-name»",
      "no-name" in verdict._clean_llm_text("Бренд ни-name, бюджетный."), True)

# --- 20.12.2026: WB {"products": []} — товар снят, не сбой кук ---
_orig_wb_get = _wb_api._api_get


async def _wb_empty_get(path_and_query):
    return {"products": []}


_wb_api._api_get = _wb_empty_get
try:
    try:
        _asyncio.run(_wb_api.card(301392582, force=True))
        _nf_ok = False
    except _wb_api.WbNotFound:
        _nf_ok = True
finally:
    _wb_api._api_get = _orig_wb_get
check("wb: пустой products → WbNotFound", _nf_ok, True)


class _FakeMsgSent:
    def __init__(self):
        self.sent = []

    async def answer(self, text, **kw):
        self.sent.append(text)


_orig_wb_card = _wb_api.card


async def _wb_nf_card(nm, force=False):
    raise _wb_api.WbNotFound("товар не найден на Wildberries")


_wb_api.card = _wb_nf_card
try:
    _nf_msg = _FakeMsgSent()
    _asyncio.run(bot.scenario_item(_nf_msg, 301392582))
finally:
    _wb_api.card = _orig_wb_card
check("wb: снятый товар — понятное сообщение, не про куки",
      (any("не найден на Wildberries" in s for s in _nf_msg.sent)
       and not any("Демон обновляет" in s for s in _nf_msg.sent)), True)

# --- 20.12.2026: ЯМ — ожидание поздних блоков SPA и один повтор ---
check("yandex ITEM_JS: async-ожидание блоков и признак «распродан»",
      ("async function" in _ya_api.ITEM_JS
       and "await new Promise" in _ya_api.ITEM_JS
       and "Товар распродан" in _ya_api.ITEM_JS
       and "sold_out" in _ya_api.ITEM_JS), True)

_orig_ya_relay2 = _ya_api._relay_dom
_orig_ya_cache_set = _ya_api.store.cache_set
_ya_calls = {"n": 0}


async def _ya_partial_then_full(url, js, wait_ms=9000):
    _ya_calls["n"] += 1
    if _ya_calls["n"] == 1:
        return _json.dumps({
            "captcha": False, "not_found": False, "age_gate": False,
            "sold_out": False, "ready": False, "title": "Проектор",
            "price": "6 722 ₽", "buy_now": False, "seller": "",
            "rating": None, "rating_count": None})
    return _json.dumps({
        "captcha": False, "not_found": False, "age_gate": False,
        "sold_out": False, "ready": True, "title": "Проектор",
        "price": "7 705 ₽", "buy_now": True, "seller": "Всё Электро Плюс",
        "rating": "5.0", "rating_count": "5 оценок"})


_ya_api._relay_dom = _ya_partial_then_full
_ya_api.store.cache_set = lambda *a, **k: None
try:
    _ya_it = _asyncio.run(_ya_api.item(
        "https://market.yandex.ru/card/test-projector/258642966279639040",
        force=True))
finally:
    _ya_api._relay_dom = _orig_ya_relay2
    _ya_api.store.cache_set = _orig_ya_cache_set
check("yandex: частичная карточка перезапрашивается один раз",
      (_ya_calls["n"] == 2 and _ya_it.get("seller") == "Всё Электро Плюс"
       and _ya_it.get("buy_now") is True), True)

_ya_calls2 = {"n": 0}


async def _ya_soldout(url, js, wait_ms=9000):
    _ya_calls2["n"] += 1
    return _json.dumps({
        "captcha": False, "not_found": False, "age_gate": False,
        "sold_out": True, "ready": False, "title": "Зарядка",
        "price": "2 111 ₽", "buy_now": False, "seller": "",
        "rating": None, "rating_count": None})


_ya_api._relay_dom = _ya_soldout
_ya_api.store.cache_set = lambda *a, **k: None
try:
    _ya_it2 = _asyncio.run(_ya_api.item(
        "https://market.yandex.ru/card/test-charger/4757679162", force=True))
finally:
    _ya_api._relay_dom = _orig_ya_relay2
    _ya_api.store.cache_set = _orig_ya_cache_set
check("yandex: распроданная карточка не перезапрашивается",
      (_ya_calls2["n"] == 1 and _ya_it2.get("price_u") == 211100), True)

print("FAILS=%d" % fails)
sys.exit(0 if fails == 0 else 1)
