# -*- coding: utf-8 -*-
"""Кросс-платформенный арбитраж: один товар — цены на WB, Ozon, Авито, Яндексе.

Матчинг — по очищенному названию (модель + цифры) через avito_api.is_similar:
отсекаем другие модели и аксессуары. Для брендовых запросов (латинский бренд
в названии) кандидат обязан содержать тот же бренд — в названии или в поле
brand площадки (названия WB часто без бренда): no-name/чужие бренды
отсекаются детерминированно, до LLM-проверки мэтчинга.
Для каждой площадки берём минимальное похожее предложение, медиану похожих,
флаг «подозрительно дешево» (минимум ниже половины медианы — обычно
копия/перекупщик) и top — до TOP_PER_PLATFORM лучших предложений (дедуп по
номеру в URL и паре цена+название).

Если сравнение запущено с карточки, её цена принудительно участвует в
сравнении своей площадки (source): иначе поиск может не найти именно это
предложение и площадка в отчёте окажется дороже, чем на самом деле.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from contextvars import ContextVar

import avito_api
import config
import ozon_api
import search_spec
import strategies
import wb_api
import yandex_api

log = logging.getLogger("cross")

# WB-выдача нестабильна (находка 0, п.07): n ≤ 3 — признак провального ответа.
# Порог «провал» и число ретраев берутся из honest_refusal.min_search_results
# категории (см. _wb_retry_cfg); ниже — фолбэк-константы, если категория generic
# или схема не задала порог.
_WB_FAIL_THRESHOLD = 3
_WB_RETRIES = 2
_WB_RETRY_PAUSE = 2.5


class Refusal(Exception):
    """Честный отказ сравнения (не ошибка сети): категорийное правило не пускает.

    Ловится в bot.py и показывается человеку как «не могу честно сравнить»,
    а не как «ничего не нашлось»."""


def _min_search_results(key: str) -> int | None:
    """honest_refusal.min_search_results категории (integer ≥1) или None."""
    s = strategies.get(key) if key and key != "generic" else strategies.DEFAULT_STRATEGY
    hr = s.get("honest_refusal") or {}
    v = hr.get("min_search_results")
    if isinstance(v, int) and not isinstance(v, bool) and v >= 1:
        return int(v)
    return None


def _wb_retry_cfg(key: str) -> tuple[int, int, float]:
    """(порог_провала, ретраи, пауза) для WB-выдачи из стратегии категории.

    Порог = min_search_results − 1 (n≤порог → переспрашиваем); фолбэк — константы.
    """
    min_results = _min_search_results(key)
    if min_results is not None:
        return min_results - 1, _WB_RETRIES, _WB_RETRY_PAUSE
    return _WB_FAIL_THRESHOLD, _WB_RETRIES, _WB_RETRY_PAUSE


def _category_from_items(items: list[dict]) -> str:
    """Категория по subjectId WB-выдачи (первое ненулевое совпадение)."""
    for p in items or []:
        sid = p.get("subjectId") if isinstance(p, dict) else None
        if sid is not None:
            k = strategies.classify(subject_id=sid)
            if k != "generic":
                return k
    return "generic"


def _category_for(prods: list[dict], title: str = "") -> str:
    """Категория для выбора порога/честного отказа (F1): subjectId выдачи;
    пустая/generic выдача → фолбэк по тайтлу, иначе «generic» замораживает
    категорию и честный отказ (Refusal) никогда не поднимается."""
    k = _category_from_items(prods)
    if not k or k == "generic":
        k = strategies.classify(title=title)
    return k


def _fallback_query(title: str) -> str:
    """Generic-запрос без категорийных данных (прежнее поведение)."""
    q = avito_api.clean_query(title, limit=8)
    return q or (title or "")[:80]


def _pick_brand(title: str, brand: str = "") -> str:
    """Бренд для запроса: явное поле brand, иначе первое латинское слово названия
    (без модификаторов модели/тех-терминов/маркетинга), как brand_tokens в _similar."""
    if brand and brand.strip():
        return re.sub(r"\s+", " ", brand.strip().lower())
    stop = (avito_api._MODEL_CRITICAL | avito_api._GENERIC
            | _TECH_NOT_BRAND | _NOT_BRAND_EXTRA)
    words = [w for w in _LATIN_WORD_RE.findall((title or "").lower())
             if w not in stop]
    return words[0] if words else ""


def _pick_model(title: str) -> str:
    """Модельный токен (латиницей) для запроса; берём самый короткий — ядро
    модели (s24, v11, 1000xm5); длинные линейки (iphone15promax) — единственный.
    Обрывки единиц/характеристик длиной <3 симв. отбрасываются — на смешанных
    тайтлах это «5l»/«4g», а не модель."""
    mt = [t for t in model_tokens(title) if len(t) >= 3]
    return sorted(mt, key=len)[0] if mt else ""


def query_for(title: str, brand: str = "", platform: str = "wb") -> str:
    """Поисковый запрос по YAML-шаблону категории: категория → бренд → модель.

    Категория определяется из названия (strategies.classify); для неё берётся
    query_template[platform] (fallback: wb; нет шаблона → generic-запрос).
    Категорийное слово — кириллицей и ПЕРВЫМ (находка 2, п.07), модель —
    латиницей (находка 5). Стоп-слова категории применяются ФИЛЬТРОМ после
    выдачи, а не в запросе (находка 3).
    """
    key = strategies.classify(title=title)
    s = strategies.get(key) if key != "generic" else strategies.DEFAULT_STRATEGY
    tmpl = ""
    try:
        qt = s.get("query_template") or {}
        tmpl = qt.get(platform) or qt.get("wb") or ""
    except Exception:  # noqa: BLE001
        tmpl = ""
    if tmpl:
        q = _render_query(tmpl, title, brand, s)
        if q and q != strategies.category_word(s):
            return q
    return _fallback_query(title)


def _render_query(tmpl: str, title: str, brand: str, s: dict) -> str:
    values = {
        "category": strategies.category_word(s),
        "brand": _pick_brand(title, brand),
        "model": _pick_model(title),
        "type": "",  # тип (робот/вертикальный/моющий) берётся из выдачи, не из тайтла
    }
    q = re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), ""), tmpl)
    return re.sub(r"\s+", " ", q).strip()


def classify_product(title: str = "", subject_id=None,
                     subject_parent_id=None) -> str:
    """Товар → ключ категории или 'generic' (поисковая сторона, A2)."""
    return strategies.classify(subject_id, subject_parent_id, title)


def is_source_accessory(title: str) -> bool:
    if strategies.is_source_accessory(title) or _extra_accessory_hit(title):
        return True
    return False


def is_accessory(title: str) -> bool:
    """ИСТОЧНИК — аксессуар/запчасть → сравнение не выполняется (A2, честный отказ)."""
    return strategies.is_accessory(title) or _extra_accessory_hit(title)


# Волна 29 (fix 7): аксессуарная голова БЕЗ предлога «для» — «Пленка
# Hydrogel iPhone 15». strategies.py требует «плёнка для»/«защитная плёнка»,
# а кандидаты Ozon/Авито пишут «Пленка Hydrogel …». Независимый слой здесь
# (strategies.py не трогает): корень «пленк*» в первых 3 словах тайтла,
# предыдущее слово не «с/со/+» (комплект «пылесос с плёнкой» — не отказ).
_EXTRA_ACC_CORES = ("пленк",)


def _extra_accessory_hit(title: str) -> bool:
    if not title:
        return False
    words = strategies._title_words(title)
    for i, w in enumerate(words[:3]):
        if not w.startswith(_EXTRA_ACC_CORES):
            continue
        if i > 0 and words[i - 1] in ("с", "со", "+"):
            continue
        return True
    return False


_OFFICE_COPY_RE = re.compile(r"(?i)(принтер|мфу|сканер|копир|печат[а-я]*)")


def is_replica(title: str) -> bool:
    """ИСТОЧНИК — реплика/«по мотивам» → сравнение с оригиналом не выполняем (A2).

    Волна 6A (grow3): «Духи Эрос EDT (по мотивам Versace Eros)» повторяет бренд
    и модель дословно, поэтому без этого правила бот выдавал бы оригинал как
    «тот же товар» — для покупателя это другой товар и другая цена.
    «Копия» в строке функций принтера/МФУ («печать, копия, сканер») — не
    признак подделки (прогон 999: ozon/printer).
    """
    n = _norm_words(title)
    if any(_trap_hit(n, p) for p in _REPLICA_PATTERNS if p != "копия"):
        return True
    return _trap_hit(n, "копия") and not _OFFICE_COPY_RE.search(title or "")


# Брендовый фильтр: латинские слова 4+ букв из названия считаем брендовыми
# (suitbase, airpods, xiaomi), кроме модификаторов модели и технических
# терминов. Технические/цветовые слова — не признак бренда (pcie, oculink…).
# Брендовые слова — МАКСИМАЛЬНЫЕ латинские буквенные отрезки длиной 4+,
# ограниченные НЕ буквой и НЕ цифрой: «ehauxpy» внутри «ue55m1ehauxpy» не берём
# (это фрагмент модельного кода), а «airpods»/«samsung»/«asus» — берём.
_LATIN_WORD_RE = re.compile(r"(?<![a-z0-9])[a-z]{4,}(?![a-z0-9])")

_TECH_NOT_BRAND = {"pcie", "egpu", "oculink", "wifi", "smart", "oled",
                   "nvme", "hdmi", "type", "size", "color", "black",
                   "white", "grey", "gray", "blue", "red", "green",
                   "google", "android", "miniled", "qled", "led", "uhd",
                   "dolby", "atmos", "hdr", "hdr10", "memc", "evo"}

# Маркетинг/тех-термины и категорийные слова, которые НЕ бренды, но часто стоят
# первым латинским словом названия («dual», «gaming», «wireless», «laptop»…).
_NOT_BRAND_EXTRA = {
    "dual", "gaming", "wireless", "stereo", "mono", "digital", "turbo",
    "speed", "original", "tempered", "magnetic", "protective",
    "shockproof", "waterproof", "universal", "portable", "charging",
    "cable", "cover", "clear", "glass", "crystal", "laptop", "notebook",
    "tablet", "phone", "watch", "buds",
}

# Тех-термины, попадающие в длинные латинские токены карточек ноутбуков/ТВ
# (intel/ryzen/graphics…) — не бренды. Дополняют _NOT_BRAND_EXTRA.
_BRAND_STOP_EXTRA = {
    "intel", "ryzen", "radeon", "geforce", "graphics", "true", "crystal",
    "tizen", "iris", "series", "global", "core", "evo", "memory", "storage",
    "ram", "ssd", "hdd", "nvidia", "amd", "qualcomm", "mediatek", "exynos",
    "snapdragon", "bionic", "dolby", "hdr10", "uhd", "qhd", "fhd", "oled",
}

# Волна 29 (fix 5): встроенные транслит-алиасы RU→LAT для частых брендовых и
# модельных слов — fallback, когда в strategies/*.yaml (brand_aliases) записи
# нет («Галакси»≡«Galaxy», «Ультра»≡«Ultra»). Применяются в brand_tokens,
# model_tokens и _syn_normalize. Кнобы: расширять эту таблицу или YAML —
# слияние односторонее (YAML вне _TRANSLIT_ALIASES не переопределяется).
# Волна 38: расширены console/audio/phone-линейки (golden FN g132–g150:
# «Эйрпотс Про 2», «Плейстейшн 5», «Икс-Бокс Series X», «Галакси Вотч6»…) —
# строгий гейт и модельные токены требуют канонической латиницы.
_TRANSLIT_ALIASES = {
    "галакси": "galaxy", "ультра": "ultra", "самсунг": "samsung",
    "эпл": "apple", "айфон": "iphone", "хуавей": "huawei",
    "ксиаоми": "xiaomi",
    # Волна 38 (кноб): бренды/линейки консолей, аудио и смартфонов.
    "эйрпотс": "airpods", "про": "pro", "макс": "max", "эйр": "air",
    "ксяоми": "xiaomi", "редми": "redmi", "нот": "note",
    "плейстейшн": "playstation", "икс": "x", "бокс": "xbox",
    "айпад": "ipad", "хонор": "honor", "нинтендо": "nintendo",
    "свитч": "switch", "вотч": "watch",
}


def _translit_words(text: str) -> str:
    """Замена кириллических транслит-слов на латинский канон (волна 29)."""
    def rep(m):
        w = m.group(0).lower().replace("ё", "е")
        return _TRANSLIT_ALIASES.get(w, m.group(0))
    return re.sub(r"[А-Яа-яёЁ]+", rep, text or "")


def brand_tokens(text: str) -> set[str]:
    """Латинские брендовые токены текста: не модификаторы/тех-термины,
    не фрагменты модельных кодов («ehauxpy» из «ue55m1ehauxpy» отсечены
    границей _LATIN_WORD_RE по цифре), с переводом алиасов линеек из YAML
    («vivobook»→«asus»)."""
    stop = (avito_api._MODEL_CRITICAL | avito_api._GENERIC | _TECH_NOT_BRAND
            | _NOT_BRAND_EXTRA | _BRAND_STOP_EXTRA)
    low = (text or "").lower()
    raw = {w for w in _LATIN_WORD_RE.findall(low) if w not in stop}
    # Слова, входящие в ИМЕНОВАННУЮ модель YAML («air force 1» → «force»),
    # — не бренд, а часть модельного наименования.
    for _tok, phrases in strategies.model_phrases():
        for phr in phrases:
            if phr and phr in low:
                raw -= set(phr.split())
    aliases = strategies.brand_aliases()
    out = {aliases.get(w, w) for w in raw}
    # Волна D win1: кириллические транслиты брендов («Хонор», «Лакоста»,
    # «Кяхер», «Адидас») — через ту же YAML-таблицу алиасов (ключ→канон).
    # Волна 29 (fix 5): фолбэк — встроенная таблица _TRANSLIT_ALIASES.
    # Волна 38: канон тоже прогоняется через алиасы и стоп-наборы —
    # «Эйрпотс»→«airpods»→алиас «apple» (иначе бренд-гейт требовал от
    # кандидата латиницу, которой у него нет: golden g150); служебные
    # слова (_LINE_NOISE) и модификаторы (_MODEL_CRITICAL: «макс»→«max»)
    # брендом не являются (golden g146: «Икс-Бокс»→{x, box}).
    for w in re.findall(r"[а-яё]{3,}", low):
        canon = aliases.get(w) or _TRANSLIT_ALIASES.get(w)
        if not canon or canon in _LINE_NOISE \
                or canon in avito_api._MODEL_CRITICAL:
            continue
        out.add(aliases.get(canon, canon))
    return out


# Модельные токены: латиница+цифры — A11, S24, X130, RTX4070. Только они
# несут модель; «64 ГБ», «8.7», «4/64» — нет. Стоп-лист — общие техно-
# обозначения, которые моделью не являются. Токен может начинаться с цифр:
# телевизор Haier 75H8GUX — это модель целиком, а не «H8».
_MODEL_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9]{2,16})(?![A-Za-z0-9])")
_MODEL_STOP = {"wifi5", "wifi6", "wifi7", "usb2", "usb3", "usb4", "ip67",
               "ip68", "5g", "4g", "3d", "uhd", "fhd", "qhd", "nvme4",
               "am4", "am5", "bt5", "gen4", "gen3", "4k", "8k", "2k",
               "hdr10", "8bit", "10bit",
               # Чипы/платформы из характеристик — не модель товара
               # (кейс 12.12.2026: iPhone 17 Pro Max «модель a19» из A19 Pro).
               "a19", "a18", "a17", "a16", "a15", "a14", "a13", "a12",
               "m1", "m2", "m3", "m4", "bionic"}
_UNIT_TOKEN_RE = re.compile(
    r"\d+(?:gb|tb|mb|mah|hz|гб|тб|гц|вт|мм|см|кг|g|w|г|мг|л)$", re.I)

# Мобильные чипы Intel/AMD (Core 5 120U, Ryzen 3 3200U, 12500H, 7945HX) в
# тайтлах ноутбуков — НЕ модель товара (иначе «X1504VA vs F1504VA» сошлись бы
# по общему чипу «120u»). Суффиксы U/H/P (+HX/HS/G) однозначно маркируют чип.
_CPU_TOKEN_RE = re.compile(r"\d{2,5}[uhp](?:[hsx0-9])?")

# Линейки телефонов: «iPhone 17 Pro Max» — это код модели целиком, хотя
# обычных алфанумерических токенов в нём нет. Без этого смартфон считался
# «без модели» и сравнение скользило в строгий гейт названия.
# Волна 7 (живой сбор 16.12): один и тот же код площадки пишут по-разному —
# WB «TWK8611P», Ozon «TWK 8611P»; «KT-1914» на одной площадке и «КТ-1914» на
# другой. Общий вид кода: буквы 2–5 + 3–5 цифр + необязательная буква. Кириллица
# сводится к латинским омоглифам (это не транслитерация слова, а те же буквы).
# Склейка через ПРОБЕЛ разрешена только для ЗАГЛАВНЫХ букв («TWK 8611P»), иначе
# «Bloom 100 мл» и «тела 200 мл» давали бы коды «bloom100»/«тела200» и ломали
# честные пары (поймано прогоном 425 пар, волна 7).
_LAT_HOMO = str.maketrans("авсенкмортух", "abcehkmoptyx")
_GLUED_ADJ = re.compile(
    r"(?<![0-9A-Za-zА-Яа-яЁё])([A-Za-zА-Яа-яЁё]{2,5})-?(\d{3,5})([A-Za-z])?"
    r"(?![0-9A-Za-zА-Яа-яЁё])")
_GLUED_SPACED = re.compile(
    r"(?<![0-9A-Za-zА-Яа-яЁё])([A-ZА-ЯЁ]{2,5})\s+(\d{3,5})([A-Z])?"
    r"(?![0-9A-Za-zА-Яа-яЁё])")


# 17.12.2026: буквенно-цифровые коды без 3+ цифр: «MCLG-X» → mclgx,
# «D 16»/«D16» → d16 (ноутбуки Huawei MateBook D 16 — один и тот же код).
_GLUED_ALPHA_DASH = re.compile(
    r"(?<![0-9A-Za-zА-Яа-яЁё])([A-Z]{2,6})-([A-Z]{1,3})(?![0-9A-Za-zА-Яа-яЁё])")
_GLUED_SINGLE = re.compile(
    r"(?<![0-9A-Za-zА-Яа-яЁё])([A-Z])\s?(\d{1,2})(?![0-9A-Za-zА-Яа-яЁё])")
_GLUED_STOP = frozenset({"usbc", "typec", "wifi", "hdmi", "nfc", "ipv", "sim",
                         "led", "oled", "lcd", "rgb", "vga", "dvi", "gpu", "cpu"})


def _glued_codes(text: str) -> set[str]:
    """Коды моделей, записанные по-разному: «TWK8611P»/«TWK 8611P» → twk8611p."""
    out: set[str] = set()
    t = text or ""
    for rx in (_GLUED_ADJ, _GLUED_SPACED):
        for m in rx.finditer(t):
            code = (m.group(1).lower().translate(_LAT_HOMO) + m.group(2)
                    + (m.group(3) or "").lower())
            out.add(code)
    for m in _GLUED_ALPHA_DASH.finditer(t):
        code = (m.group(1) + m.group(2)).lower()
        if code not in _GLUED_STOP:
            out.add(code)
    for m in _GLUED_SINGLE.finditer(t):
        code = (m.group(1) + m.group(2)).lower()
        if code not in _GLUED_STOP:
            out.add(code)
    return out
# Волна 6B (16.12.2026): у Honor \d{1,2} обрезало трёхзначные номера («Honor 600
# Lite» → «honor60»), такого токена нет ни у одной карточки → 5b давал ложный
# отказ. Для Honor номер бывает трёхзначным, поэтому там \d{2,3}. У galaxy A55
# номер строго двузначный: \d{2,3} на «Galaxy A556S» давало «galaxya556» и
# ломало честную пару A55≡A556S — остальные линейки не трогаем.
_LINE_RE = re.compile(
    r"\b(iphone\s?\d{1,2}(?:\s?(?:pro|max|plus|lite|ultra|mini|e|s)){0,2}"
    r"|redmi\s?note\s?\d{1,2}(?:\s?(?:pro|plus|lite))?"
    r"|galaxy\s?[a-z]\s?\d{1,2}(?:\s?(?:ultra|plus|fe|lite))?"
    r"|pixel\s?\d{1,2}(?:\s?(?:pro|a|xl))?"
    r"|honor\s?\d{2,3}(?:\s?(?:pro|plus|lite))?"
    r"|mate\s?\d{1,2}(?:\s?pro)?)",
    re.I)


_MODEL_SPEC_PHRASES_RE = [
    # 17.12.2026 (300 товаров): тех-характеристики не модель товара
    re.compile(r"(?i)\b(?:intel\s+)?(?:core\s+)?i[3579](?:[-\s]?\d{3,5}[a-z]{0,3})?\b"),
    re.compile(r"(?i)\b(?:amd\s+)?ryzen\s*\d(?:\s+[a-z0-9]{3,6})?\b"),
    re.compile(r"(?i)\b(?:unisoc|snapdragon|dimensity|exynos|kirin|helio|tiger)\s*[a-z]?\d{2,5}[a-z0-9]*\b"),
    re.compile(r"(?i)\b(?:geforce\s+)?(?:rtx|gtx)\s?\d{3,4}(?:\s?ti)?\b"),
    re.compile(r"(?i)\bradeon\s+[a-z0-9]{2,8}\b"),
    re.compile(r"(?i)\b(?:fhd|qhd|uhd|4k|8k|2k)\s?\d{3,4}[a-z]?\b"),
    re.compile(r"(?i)\b(?:oled|amoled)\s?\d{2,4}(?!\w)"),
    re.compile(r"(?i)\bhdr\s?\d{2,4}\b"),
    re.compile(r"(?i)\b\d{1,3}\s?ms\b"),
    re.compile(r"(?i)\b(?:windows|win|android|ios|usb|hdmi|wi-?fi|bluetooth|nfc)\s?[-]?[a-z0-9]*\b"),
    # размер шин (R16) и степень защиты (IP44) — не модель товара
    re.compile(r"(?i)\br\s?\d{2}\b"),
    re.compile(r"(?i)\bip\s?\d{2}\b"),
]
_OIL_CONTEXT_RE = re.compile(r"(?i)масло|моторн|oil\b")
_OIL_SPEC_RE = re.compile(
    r"(?i)\b\d{1,2}w-\d{2}\b|\b(?:a3|a5|b3|b4|b5|sp|sn|sm|sl|sj|sh|sg|ci-4)\b")
_MODEL_PHRASES_SPLIT_RE = re.compile(r"[\s,;()\[\]]+")


def _strip_spec_phrases(text: str) -> str:
    t = text or ""
    for rx in _MODEL_SPEC_PHRASES_RE:
        t = rx.sub(" ", t)
    return t


def model_tokens(text: str) -> set[str]:
    """Токены модели из названия: числовые (a11, s24, x130, 75h8gux,
    iphone17promax…) + ИМЕНОВАННЫЕ модели без цифр из YAML
    («air force 1»→af1, «airpods pro 2»→airpodspro2).

    Волна 29 (fix 5): текст перед токенизацией прогоняется через транслит-
    алиасы (_translit_words) — «Галакси S24 Ультра» даёт те же токены, что
    «Galaxy S24 Ultra».
    """
    out: set[str] = set()
    src = _translit_words(text or "")
    t = src.lower()
    # Именованные модели (YAML отдаёт (канонический токен, фразы)).
    for tok, phrases in strategies.model_phrases():
        for phr in phrases:
            if re.search(r"(?<![a-zа-яё0-9])" + re.escape(phr)
                         + r"(?![a-zа-яё0-9])", t):
                out.add(tok)
                break
    for m in _LINE_RE.finditer(src):
        out.add(re.sub(r"\s+", "", m.group(1)).lower())
    ct = _strip_spec_phrases(src)
    if _OIL_CONTEXT_RE.search(t):
        ct = _OIL_SPEC_RE.sub(" ", ct)
    for m in _MODEL_TOKEN_RE.finditer(ct):
        tok = m.group(1).lower()
        if not re.search(r"[a-z]", tok) or not re.search(r"\d", tok):
            continue
        if re.fullmatch(r"v\d{1,2}", tok) and m.start() > 0:
            _pre = ct[:m.start()].rstrip()
            if _pre and _pre[-1] in "-_,(":
                continue  # ревизия (MS215HQ-v1, «MS215HQ, v1») — не отдельная модель
        if tok in _MODEL_STOP or _UNIT_TOKEN_RE.fullmatch(tok):
            continue
        if re.fullmatch(r"\d+x\d+", tok) or re.fullmatch(r"\d+p", tok):
            continue  # разрешение экрана (3840x2160, 1080p) — не модель
        if _CPU_TOKEN_RE.fullmatch(tok):
            continue  # мобильный чип Intel/AMD (120u, 3200u, 12500h) — не модель
        if re.fullmatch(r"(?:rtx|gtx|gpu|hdr|fhd|qhd|uhd|win|windows|android|ios|usb|hdmi|type|bluetooth|wifi|bt|ssd|hdd|nvme|ram|ddr)\d+[a-z0-9]*", tok):
            continue
        if re.fullmatch(r"\d+(?:ms|mm|cm|in|hz|khz|mhz|mah|вт|vt|v|w)", tok):
            continue
        # вариант модели через пробел: «vivo X300 FE» → x300fe
        tail = ct[m.end():m.end() + 10].lower()
        mm = re.match(r"\s+([a-z]{2,5})(?![a-z0-9])", tail)
        if mm and mm.group(1) in ("fe", "se", "pro", "max", "plus", "lite",
                                  "ultra", "mini", "ti", "super"):
            tok = tok + mm.group(1)
        else:
            # Волна 29 (fix 1): «+» — тоже вариант-модификатор («S24+» →
            # s24plus); цифра после «+» не вариант («S24+ 256GB» — объём).
            pm = re.match(r"\s*\+(?![0-9])", tail)
            if pm:
                tok = tok + "plus"
        out.add(tok)
    # Волна 7: площадки пишут один и тот же код по-разному — WB «TWK8611P»,
    # Ozon «TWK 8611P»; кириллица и латиница смешиваются («КТ-1102-3» ↔
    # «KT-1102-3»). Без склейки у кандидата модельного токена не остаётся
    # вообще («8611P» отбрасывается как код мобильного чипа), и честная пара
    # получала отказ.
    out |= _glued_codes(ct)
    # 17.12.2026 (живые тесты): объёмы/характеристики/коды чипов не модель.
    # Раньше «SSD 256» (_glued_codes) и «2TБ»/«Win11Pro»/«660M»/«6500Y»
    # попадали в модель → ложное «модель сошлась» (ASUS Vivobook R543 A-9 ≡
    # X1652DA по «ssd256») и мусор в шапке «Сравнение по».
    _nonmodel = {t for t in out if (
        re.fullmatch(r"(ssd|hdd|nvme|emmc|ram|ddr)\d+[a-z]?", t)
        or re.fullmatch(r"\d+(t|tb|g|gb|w|hz|ml|mm|mhz)", t)
        # ТВ-модели вида OLED55G6RLA/OLED55C6RLA — реальные модели, их НЕ трогаем:
        # отсекаем только «oled144» (частота), «win11por», «usb3», «ip68» и т.п.
        or re.fullmatch(r"(oled|amoled)\d{1,3}", t)
        or re.fullmatch(r"(win|windows|android|ios|usb|hdmi|type|bluetooth|wifi|bt)\d+[a-z0-9]*", t)
        or re.fullmatch(r"\d{3,4}[a-z]", t)  # 660m (Radeon), 6500y (Pentium)
        or re.fullmatch(r"i[3579]", t)
    )}
    return out - _nonmodel


# Диагональ ТВ/монитора: «75"», «65 дюймов», «55 inch». Для телевизоров
# первые две цифры модели (75H8GUX) тоже считаем диагональю — иначе
# 65H8GUX проходит как «та же модель» и попадает в сравнение.
_TV_RE = re.compile(r"телевизор|\btv\b|smart[ -]?tv|монитор|display", re.I)
_SIZE_RE = re.compile(
    r'(?<![\d.])(\d{2,3})[-\s]*(?:"|”|″|дюйм(?:а|ов|ы)?|inch(?:es)?|in\b)',
    re.I)
_SPLIT_MODEL_SIZE_RE = re.compile(
    r"(?<![\d.])(\d{2,3})\s+(?=[A-Za-z][A-Za-z0-9]{2,})")


def _tv_like(text: str) -> bool:
    return bool(_TV_RE.search(text or ""))


def size_tokens(text: str, tv_context: bool = False) -> set[str]:
    if not (tv_context or _tv_like(text)):
        return set()
    out: set[str] = set()
    for m in _SIZE_RE.finditer(text or ""):
        value = int(m.group(1))
        if 10 <= value <= 120:
            out.add(str(value))
    # Модель с отбитой диагональю: «65 H8GUX» — тоже 65 дюймов.
    for m in _SPLIT_MODEL_SIZE_RE.finditer(text or ""):
        value = int(m.group(1))
        if 10 <= value <= 120:
            out.add(str(value))
    for tok in model_tokens(text):
        m = re.fullmatch(r"(\d{2})[a-z][a-z0-9]*", tok)
        if m:
            value = int(m.group(1))
            if 10 <= value <= 120:
                out.add(str(value))
    return out


# Волна 29 (fix 3): региональные суффиксы длинных кодов ТВ/техники —
# «55OLED85LA» ≡ «55OLED85» (LA/LARU/RU/EU/UE/EE — региональные версии).
_TV_REGION_RE = re.compile(r"(?:laru|la|ru|eu|ue|ee)$")


def _model_cores(tokens: set[str], tv: bool = False) -> set[str]:
    """Модель без ведущей диагонали: 75h8gux → h8gux (для ТВ/мониторов).

    Волна 29 (fix 3): tv=True — дополнительно срезается региональный суффикс
    длинных кодов («55OLED85LA» ≡ «55OLED85»; LA/LARU/RU/EU — региональные
    версии одной модели). Только коды длиной ≥8: короткие коды (u7s, q6) не
    режем, иначе «oled85» ≡ «oled85l» слился бы с несуществующим соседом.
    """
    out: set[str] = set()
    for tok in tokens:
        if tv and len(tok) >= 8:
            tok = _TV_REGION_RE.sub("", tok) or tok
        if len(tok) >= 4 and tok[:2].isdigit() and tok[2].isalpha():
            out.add(tok[2:])
        else:
            out.add(tok)
    return out


# Объёмы памяти/накопителя: «4/64», «128 ГБ», «1 ТБ», «8/256». Если объёмы
# указаны и в исходнике, и в кандидате, но не сходятся — это другая
# конфигурация того же товара (4/64 ≠ 8/128). Если кандидат объём не
# указывает — верим коду модели (решение владельца 12.12.2026).
_MEM_RE = re.compile(r"(\d{1,4})\s*/\s*(\d{1,4})|(\d{1,4})\s*(gb|гб|tb|тб)",
                     re.I)


def mem_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for m in _MEM_RE.finditer(text or ""):
        if m.group(1):
            out.update({m.group(1), m.group(2)})
        else:
            out.add(m.group(3))
    return out


def _mem_compatible(src: set[str], cand: str) -> bool:
    """Нет ли конфликта объёмов: кандидат не указывает — совместим;
    указывает — его объёмы должны пересекаться с исходными."""
    ct = mem_tokens(cand)
    if not src or not ct:
        return True
    return bool(src & ct)


# ---------- Волна 4F (решение владельца 15.12): жёсткий гейт ----------
# Конфигурация ноутбука (диагональ, CPU, ОЗУ, накопитель) и температурный
# вариант обуви/верхней одежды: если параметр указан у ОБЕИХ сторон и значения
# расходятся — это другой товар, независимо от совпадения бренда и модели.
# Однобокий параметр (нет у одной стороны) различием не считается — иначе
# «ноутбук N4000» отсекал бы все честные предложения без диагонали в тайтле.
# Жёсткий гейт применяется ДО проверки модели: он не должен давать ложный
# different там, где конфиг совпадает, поэтому параметры извлекаются
# консервативно (только явные маркеры: RAM/ОЗУ, SSD/M.2/накопитель, дюймы).

_LAPTOP_RE = re.compile(r"ноутбук|laptop|ультрабук|ультрабук", re.I)
_SHOE_RE = re.compile(
    r"сапог|ботинк|дутик|угг|полусапог|обув|куртк|пальто|пуховик|жилет|"
    r"snow[ -]?boot", re.I)
_DIAG_RE = re.compile(
    r"(?<![\d.])(\d{2}(?:[.,]\d)?)\s*(?:\"|”|″|дюйм(?:а|ов|ы)?|inch(?:es)?)",
    re.I)
# «14.1» без единиц — в тайтлах ноутбуков это почти всегда диагональ
# (живой прогон 15.12: цель «ноутбук 14.1 N4000», кандидат «15.6"» — гейт
# не срабатывал, потому что у цели не было единицы измерения).
_DIAG_BARE_RE = re.compile(r"(?<![\d.])(\d{2})[.,](\d)\b")
_RAM_RE = re.compile(
    r"(?:ram|озу|оперативн(?:ая|ое|ой)?\s*память|memory)\s*[:\-]?\s*"
    r"(\d{1,4})\s*(?:gb|гб)?|(\d{1,4})\s*(?:gb|гб)\s*(?:ram|озу)", re.I)
_DISK_RE = re.compile(
    r"(?:ssd|m\.?\s?2|nvme|hdd|накопитель|жёстк(?:ий|ая|ие)\s*диск)\s*[:\-]?\s*"
    r"(\d{1,4})\s*(tb|тб|gb|гб)?", re.I)
_CPU_RE = re.compile(
    r"ryzen\s*\d?\s*(\d{3,5}[uhpq]?\w*)"
    r"|(?:celeron|pentium|atom)\s*(N?\s*\d{3,4})"
    r"|core\s*[\w-]*?\s*(\d{3,6}[uhpq]?\w*)"
    r"|\b(N\d{3,4})\b|\b(\d{4,5}[uhp])\b", re.I)
_TEMP_RE = re.compile(r"(?<![\d%])-(\d{2,3})(?![\d])")


def _laptop_diag(text: str) -> set[str]:
    """Диагональ ноутбука из тайтла: «15.6"», «16 дюймов», «14.1» без единиц."""
    if not (text and _LAPTOP_RE.search(text)):
        return set()
    out: set[str] = set()
    for m in _DIAG_RE.finditer(text):
        try:
            val = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        if 10 <= val <= 20:
            out.add(f"{val:.1f}")
    for m in _DIAG_BARE_RE.finditer(text):
        val = float(f"{m.group(1)}.{m.group(2)}")
        if 10 <= val <= 20:
            out.add(f"{val:.1f}")
    return out


def _ram_gigabytes(text: str) -> set[str]:
    """Объём ОЗУ при явном маркере (RAM/ОЗУ): «RAM 16 ГБ», «6 ГБ ОЗУ»."""
    out: set[str] = set()
    for m in _RAM_RE.finditer(text or ""):
        val = m.group(1) or m.group(2)
        if val and val.isdigit():
            out.add(str(int(val)))
    return out


def _disk_gigabytes(text: str) -> set[str]:
    """Объём накопителя при явном маркере (SSD/M.2/накопитель), в ГБ."""
    out: set[str] = set()
    for m in _DISK_RE.finditer(text or ""):
        val, unit = m.group(1), (m.group(2) or "").lower()
        if not val.isdigit():
            continue
        gb = int(val) * 1000 if unit in ("tb", "тб") else int(val)
        out.add(str(gb))
    return out


def _cpu_tokens(text: str) -> set[str]:
    """Мобильные CPU в тайтле, нормализованно по номеру модели:
    «Ryzen 5 6600U»→6600u, «Celeron N4000»→n4000, «Core i5-13420H»→13420h."""
    out: set[str] = set()
    for m in _CPU_RE.finditer(text or ""):
        for tok in m.groups():
            if tok:
                out.add(re.sub(r"\s+", "", tok.lower()).replace("-", ""))
    return out


def _temp_variants(text: str) -> set[str]:
    """Температурный вариант обуви/верхней одежды: «MAGNUM -60», «-20»."""
    if not (text and _SHOE_RE.search(text)):
        return set()
    return {m.group(1) for m in _TEMP_RE.finditer(text)}


def _hard_conflicts(src: str, cand: str) -> list[str]:
    """Расхождения жёстких параметров: [] — совпали (или параметр однобокий)."""
    out: list[str] = []
    for name, getter in (("диагональ", _laptop_diag),
                         ("ОЗУ", _ram_gigabytes),
                         ("накопитель", _disk_gigabytes),
                         ("CPU", _cpu_tokens),
                         ("вариант", _temp_variants)):
        a, b = getter(src), getter(cand)
        if a and b and not (a & b):
            out.append(f"{name}: {sorted(a)} vs {sorted(b)}")
    return out


# ---------- Волна 7: ОЗУ/память телефона как жёсткий параметр ----------
# Живой сбор 16.12: «Galaxy A15 4 128GB» ≡ «Galaxy A15 6/128 ГБ» проходило как
# один товар. Причина — объём памяти брался множеством {128} с обеих сторон
# (4/128 в формате «4 128GB» разбиралось только по «128GB»), и пересечение
# непустое. Здесь ОЗУ извлекается как ПАРА чисел (ОЗУ + накопитель) в любом
# из живых форматов: «4/128», «8+256», «6 128GB», «256+8». Конфликт — когда у
# обеих сторон ОЗУ определено и наборы не пересекаются. Диапазон значений ОЗУ
# ограничен реальными (1–24 ГБ), иначе «iPhone 13 128 ГБ» читалось бы как 13/128.
_PHONE_RE = re.compile(
    r"смартфон|smartphone|iphone|galaxy|redmi|poco|camon|infinix|tecno|"
    r"realme|honor|motorola|моторола|vivo|oppo|pixel|note\s?\d", re.I)

# Волна 8A: регион смартфона (Global/Ростест/EAC) — предупреждение, НЕ отказ.
_REGION_PATTERNS = frozenset({
    "global", "ростест", "ерас", "eac",
})
# Отдельные паттерны для каждого региона (re.I не работает корректно с Unicode в Python)
_REGION_GLOBAL = re.compile(r"\bglobal\b", re.I)
_REGION_ROSTEST = re.compile(r"\b(?i:ростест|r[o0]st[e3]st)\b")
_REGION_EAC = re.compile(r"\b(eac|eras|e[aА]c|е[аа]с)\b", re.I)


def _region_level(text: str) -> str | None:
    """Определить регион поставки смартфона."""
    if _REGION_GLOBAL.search(text or ""):
        return "global"
    if _REGION_ROSTEST.search(text or ""):
        return "rostest"
    if _REGION_EAC.search(text or ""):
        return "eac"
    return None


_RAM_PAIR_FWD = re.compile(r"(?<!\d)(\d{1,2})\s*[/+]\s*(\d{2,4})(?!\d)")
_RAM_PAIR_REV = re.compile(r"(?<!\d)(\d{2,4})\s*[/+]\s*(\d{1,2})(?!\d)")
_RAM_SPACE = re.compile(r"(?<!\d)(\d{1,2})\s+(\d{2,4})\s*(?:gb|гб)(?![a-zа-яё])", re.I)
_RAM_SIZES = frozenset({1, 2, 3, 4, 6, 8, 12, 16, 18, 24})
_STORAGE_MIN = 16


def _ram_gb(text: str) -> set[int]:
    """ОЗУ (ГБ) из живых форматов пары «ОЗУ + накопитель»."""
    out: set[int] = set()
    t = text or ""
    for m in _RAM_PAIR_FWD.finditer(t):
        ram, rom = int(m.group(1)), int(m.group(2))
        if ram in _RAM_SIZES and rom >= _STORAGE_MIN:
            out.add(ram)
    for m in _RAM_PAIR_REV.finditer(t):
        rom, ram = int(m.group(1)), int(m.group(2))
        if ram in _RAM_SIZES and rom >= _STORAGE_MIN:
            out.add(ram)
    for m in _RAM_SPACE.finditer(t):
        ram, rom = int(m.group(1)), int(m.group(2))
        if ram in _RAM_SIZES and rom >= _STORAGE_MIN:
            out.add(ram)
    return out


def _ram_conflict(title: str, cand: str) -> bool:
    """Разное ОЗУ телефона (4 ГБ против 6 ГБ) — другой SKU, не «тот же товар»."""
    if not (_PHONE_RE.search(title or "") and _PHONE_RE.search(cand or "")):
        return False
    a, b = _ram_gb(title), _ram_gb(cand)
    return bool(a and b and not (a & b))


# ---------- Волна 38: накопитель из пары «ОЗУ/накопитель» ----------
# «Galaxy A55 8/128» vs «8/256»: _mem_compatible спасает общая пара (RAM 8
# совпадает), а накопитель 128≠256 — другой SKU (golden g173/g177/g190/
# g192/g194). Извлекаем ВТОРОЕ число пары как накопитель; первое — ОЗУ
# (правдоподобные границы, иначе «XPS 13 9310» читалось бы как 13/9310).
# Кнобы: _RAM_SIZES (1–24, уже есть выше) и _STOR_MIN/_STOR_MAX (32–4096 ГБ).
_STOR_MIN = 32
_STOR_MAX = 4096
# Волна 38 (кноб): ноутбуковые линейки без слова «ноутбук» в тайтле —
# контекст пары «ОЗУ/накопитель» по линейке (Dell XPS, MacBook, MagicBook…).
_LAPTOP_LINES = ("xps", "macbook", "magicbook", "vivobook", "zenbook",
                 "ideapad", "thinkpad", "aspire", "legion", "predator",
                 "inspiron", "vostro", "probook", "envy", "spectre",
                 "swift", "blade", "stealth", "modern", "creator", "zeus")


def _storage_gb(text: str) -> set[int]:
    """Объём накопителя из форм «8/128», «8+128», «8 128 ГБ»."""
    out: set[int] = set()
    t = text or ""
    for rx in (_RAM_PAIR_FWD, _RAM_PAIR_REV, _RAM_SPACE):
        for m in rx.finditer(t):
            a, b = int(m.group(1)), int(m.group(2))
            if _RAM_PAIR_REV is rx:  # «128/8» — накопитель первым
                ram, stor = b, a
            else:
                ram, stor = a, b
            if ram in _RAM_SIZES and _STOR_MIN <= stor <= _STOR_MAX:
                out.add(stor)
    return out


def _storage_pair_conflict(title: str, cand: str) -> bool:
    """Накопитель из пары указан у обеих сторон и не совпадает — другой SKU.

    Симметрично _ram_conflict: однобокая пара конфликтом не считается.
    Контекст — смартфон, ноутбук/планшет ИЛИ известная ноутбуковая линейка
    (golden g190 «Dell XPS 13 9310 16/512» vs «16/1024» — слова «ноутбук»
    в тайтлах нет вообще). Кнобы: список линеек _LAPTOP_LINES.
    """
    def _device(t: str) -> bool:
        tl = (t or "").lower()
        return bool(_PHONE_RE.search(tl) or _LAPTOP_RE.search(tl)
                    or re.search(r"планшет|tablet", tl)
                    or any(rx in tl for rx in _LAPTOP_LINES))

    if not (_device(title) or _device(cand)):
        return False
    a, b = _storage_gb(title), _storage_gb(cand)
    return bool(a and b and not (a & b))


# Маркетинговый шум названия: не определяет товар, требовать его в кандидате
# нельзя («для дома» есть не в каждом честном заголовке того же лота).
# Волна 5E (живые кросс-площадочные пары): сюда же пол, маркетинг косметики
# (WB перегружает заголовки словами «лифтинг уход») и служебные слова.
_TITLE_FLUFF = {"дома", "дом", "квартиры", "офиса", "дачи", "подарок",
                "подарка", "купить", "недорого", "распродажа", "акция",
                # Волна 8A: слова пола убраны из fluff — они теперь определяют
                # идентичность товара через _gender_conflict (только парфюмерия).
                # В остальных категориях пол не важен → мягкий гейт.
                "лифтинг", "уход", "ухода", "уходом",
                "омоложение", "объем", "объём", "штуки", "штук",
                # Волна 5F: служебные английские слова заголовков WB. В русском
                # заголовке Ozon их не бывает, а требовать их буквально —
                # гарантированный отказ на верной паре («… with hood» vs
                # «… с капюшоном»). Смысла товара эти слова не несут.
                "with", "from", "into", "over", "without", "your", "yours",
                "more", "most", "best", "free", "only", "also", "than",
                "when", "what", "which", "while", "each", "other", "this",
                "that", "these", "those", "have", "very", "much", "many",
                "both", "about", "after", "before", "during", "made", "make",
                "using", "size", "type", "color",
                # Волна 6C (ТВ): категория и единица диагонали — не идентичность.
                # WB пишет «Телевизор смарт 55 дюймов TV S Pro…», Ozon —
                # «Xiaomi Телевизор TV S Pro…»; без этого строгий гейт требовал
                # от кандидата слова «смарт»/«дюймов» и давал ложный отказ.
                "смарт", "smart", "дюйм", "дюйма", "дюймов", "дюймах",
                "дюймовый", "дюймовой"}
_SIG_WORD_RE = re.compile(r"[a-zа-яё]{4,}", re.I)


def _sig_words(text: str) -> set[str]:
    """Значимые слова названия (без шума и общих категорий avito_api)."""
    out: set[str] = set()
    for w in _SIG_WORD_RE.findall(text or ""):
        w = w.lower()
        if w in _TITLE_FLUFF or w in avito_api._GENERIC:
            continue
        out.add(w)
    return out


def _stem(word: str) -> str:
    """Корень-подстрока, терпимая к падежам: камин→ками, аромадиффузор→аромад."""
    return word if len(word) <= 4 else word[:max(4, min(6, len(word) - 2))]


_PAREN_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")


def _strip_parens(text: str) -> str:
    """Убрать содержимое скобок: там цветовые коды и регион поставки
    («Night Sky», «(EN)», «(SV47)»), а не идентичность товара."""
    return _PAREN_RE.sub(" ", text or "")


# Слова, которые строгий гейт названия НЕ требует от кандидата: категория
# (любой смартфон назовут смартфоном), связь/спеки, цвета — их отсутствие
# не признак другого товара (кейс 12.12.2026: карточка iPhone не нашла
# ничего из-за слов «смартфон», «esim», «оранжевый»).
_GATE_SKIP = {
    "смартфон", "телефон", "ноутбук", "ультрабук", "планшет", "телевизор",
    "монитор", "наушники", "гарнитура", "часы", "смартчасы", "фотоаппарат",
    "esim", "sim", "nanosim", "bluetooth", "wifi",
    "оранжевый", "черный", "чёрный", "белый", "синий", "голубой",
    "красный", "зеленый", "зелёный", "желтый", "жёлтый", "розовый",
    "серый", "фиолетовый", "бирюзовый", "бежевый", "золотой",
    "серебристый", "прозрачный", "коричневый",
    # волна 5E: модификаторы оттенка («темно-синий» пишется через дефис и
    # попадает в значимые слова отдельным словом)
    "темно", "светло", "ярко", "нежно",
    # волна 8A: пол убран из _TITLE_FLUFF (для парфюмерии — идентичность через
    # _gender_conflict), но в строгом гейте названия его требовать по-прежнему
    # нельзя: площадки пишут по-разному или не пишут вовсе.
    "мужской", "мужские", "мужская", "мужчине", "мужчинам", "мужчин",
    "мужчины", "женский", "женские", "женская", "женщине", "женщинам",
    "женщин", "женщины", "унисекс", "unisex",
    # волна D win4-fix (25.12): описание привода/типа работы — спека, а не
    # идентичность («Кофемашина автоматическая» ↔ «Эспрессо кофемашина»).
    "автоматическая", "автоматический", "автоматическое",
}


# Синонимы ТИПА ИЗДЕЛИЯ (волна 5D, 16.12.2026): одну и ту же вещь площадки
# называют по-разному — «куртка» / «пуховик» / «jacket» у одной модели. Без
# приведения к канону строгий гейт названия требует от кандидата буквально
# «куртк», и модель Nuptse не совпадает никогда (кейс: «Куртка The North Face
# M 1996 Retro Nuptse Jacket» ↔ «Пуховик ... Nuptse Jacket» → diff).
# Группы намеренно УЗКИЕ: канон объединяет только слова, которыми реально
# называют одно изделие. Пальто/шуба/дубленка сюда НЕ входят — это отдельные
# типы, и различие между ними остаётся различием.
_GARMENT_CANON = {
    # верхняя одежда (одно изделие, разные слова)
    "куртка": "outerwear", "куртки": "outerwear", "курточка": "outerwear",
    "пуховик": "outerwear", "пуховики": "outerwear", "пуховичок": "outerwear",
    "парка": "outerwear", "парки": "outerwear",
    "ветровка": "outerwear", "ветровки": "outerwear",
    "анорак": "outerwear", "бомбер": "outerwear", "бомберы": "outerwear",
    "плащ": "outerwear", "дождевик": "outerwear",
    "jacket": "outerwear", "coat": "outerwear", "parka": "outerwear",
    "windbreaker": "outerwear", "puffer": "outerwear",
    # брюки/низ
    "брюки": "pants", "штаны": "pants", "джинсы": "pants",
    "леггинсы": "pants", "шорты": "pants",
    "pants": "pants", "trousers": "pants", "jeans": "pants", "shorts": "pants",
    # платья/юбки: РАЗНЫЕ классы (платье ≠ юбка)
    "платье": "dress", "платья": "dress", "dress": "dress",
    "юбка": "skirt", "юбки": "skirt", "skirt": "skirt",
    # обувь
    "кроссовки": "shoes", "ботинки": "shoes", "сапоги": "shoes",
    "туфли": "shoes", "сандалии": "shoes", "кеды": "shoes",
    "sneakers": "shoes", "boots": "shoes", "shoes": "shoes",
    # сумки
    "рюкзак": "backpack", "рюкзаки": "backpack", "backpack": "backpack",
    "сумка": "handbag", "сумки": "handbag", "handbag": "handbag",
    # жилет: без рукавов, отдельная вещь от куртки/пуховика
    "жилет": "gilet", "жилеты": "gilet", "gilet": "gilet", "vest": "gilet",
}

# ФОРМА/назначение косметики (волна 5D). «Крем для глаз Hyalu B5» и «Сыворотка
# Cicaplast B5» делят бренд и код B5, но это разные товары: код B5 —
# концентрация пантенола, а не модель. Формы внутри одной функции (духи /
# парфюмерная / туалетная вода) считаются одной формой намеренно.
_COSMETIC_FORM = {
    "крем": "cream", "крема": "cream", "кремом": "cream",
    "creme": "cream", "cream": "cream",
    "сыворотка": "serum", "сыворотки": "serum", "serum": "serum",
    "лосьон": "lotion", "лосьона": "lotion", "lotion": "lotion",
    "молочко": "lotion",
    "тоник": "tonic", "тоника": "tonic", "tonic": "tonic", "toner": "tonic",
    "маска": "mask", "маски": "mask", "mask": "mask", "патчи": "mask",
    "гель": "gel", "геля": "gel", "gel": "gel",
    "бальзам": "balm", "бальзама": "balm", "balm": "balm",
    "масло": "oil", "масла": "oil", "oil": "oil",
    "скраб": "scrub", "scrub": "scrub", "пилинг": "scrub", "peeling": "scrub",
    "шампунь": "shampoo", "shampoo": "shampoo",
    "кондиционер": "conditioner", "conditioner": "conditioner",
    "пенка": "foam", "пенки": "foam", "мусс": "foam", "mousse": "foam",
    "foam": "foam", "эмульсия": "emulsion", "emulsion": "emulsion",
    "спрей": "spray", "spray": "spray",
    "пудра": "powder", "тушь": "mascara", "помада": "lipstick",
    "помады": "lipstick", "тени": "eyeshadow", "карандаш": "pencil",
    "лак": "nailpolish", "консилер": "concealer", "хайлайтер": "highlighter",
    "румяна": "blush",
    "духи": "perfume", "парфюмерная": "perfume", "парфюмерный": "perfume",
    "туалетная": "perfume", "туалетный": "perfume",
}

# Служебные латинские слова карточек: не имя линейки/модели. Сюда же —
# латинские названия форм (cream/serum/…): это форма, а не линейка.
_LINE_NOISE = {"with", "from", "care", "skin", "face", "eyes", "eye", "hair",
               "body", "spf", "beauty", "flacon", "flac", "грамм"} | {
    "cream", "serum", "lotion", "tonic", "mask", "gel", "balm", "oil", "scrub",
    "shampoo", "conditioner", "foam", "mousse", "emulsion", "spray", "powder",
    "mascara", "lipstick", "eyeshadow", "pencil", "nailpolish", "concealer",
    "highlighter", "blush", "perfume"}


# Англо-русский канон значимых слов (волна 5F, 16.12.2026). Площадки пишут
# один и тот же товар на разных языках: WB — «Water for removing», Ozon —
# «Вода для снятия макияжа»; WB — «Filler Hyaluronic Acid and PDR», Ozon —
# «Филлер … с гиалуроновой кислотой и ПДРН+». Без словаря строгий гейт названия
# требует от кандидата буквально латинское слово и честно отказывается от
# верного совпадения. Канон — латинский токен; русские словоформы и латинские
# варианты написания сводятся к нему. Словарь УЗКИЙ: только термины с
# однозначным переводом (крем/сыворотка и прочие формы — в _COSMETIC_FORM).
_TERM_CANON = {
    # состав/назначение косметики
    "water": "water", "aqua": "water",
    "вода": "water", "воды": "water", "водой": "water", "воде": "water",
    "водный": "water", "водная": "water", "водное": "water",
    "removing": "removing", "remove": "removing",
    "снятия": "removing", "снятие": "removing", "снятию": "removing",
    "снять": "removing", "снимающий": "removing",
    "удаления": "removing", "удаление": "removing",
    "filler": "filler", "филлер": "filler", "филлера": "filler",
    "филлером": "filler", "филлере": "filler",
    "hyaluronic": "hyaluronic", "hyaluron": "hyaluronic",
    "hyaluronik": "hyaluronic", "hyaluronate": "hyaluronic",
    "гиалуроновой": "hyaluronic", "гиалуроновая": "hyaluronic",
    "гиалуроновый": "hyaluronic", "гиалуроновым": "hyaluronic",
    "гиалуроновое": "hyaluronic", "гиалуронат": "hyaluronic",
    "гиалуроната": "hyaluronic",
    "acid": "acid", "кислотой": "acid", "кислота": "acid",
    "кислоты": "acid", "кислотный": "acid", "кислотная": "acid",
    "pdr": "pdr", "pdrn": "pdr", "пдрн": "pdr", "пдр": "pdr",
    "micellar": "micellar", "мицеллярная": "micellar",
    "мицеллярный": "micellar", "мицеллярное": "micellar",
    "мицеллярной": "micellar", "мицеллярка": "micellar",
    "aloe": "aloe", "алоэ": "aloe",
    "moisturizing": "moisturizing", "moisturising": "moisturizing",
    "увлажняющая": "moisturizing", "увлажняющий": "moisturizing",
    "увлажняющее": "moisturizing", "увлажняющим": "moisturizing",
    "увлажнение": "moisturizing", "увлажнения": "moisturizing",
    "nourishing": "nourishing", "питательная": "nourishing",
    "питательный": "nourishing", "питательное": "nourishing",
    "питание": "nourishing", "питания": "nourishing",
    "cleansing": "cleansing", "очищающая": "cleansing",
    "очищающий": "cleansing", "очищающее": "cleansing",
    "очищение": "cleansing", "очищения": "cleansing",
    # одежда
    "hooded": "hooded", "hood": "hooded", "капюшоном": "hooded",
    "капюшон": "hooded", "капюшона": "hooded",
    "down": "down", "пух": "down", "пуховый": "down",
    "пуховая": "down", "пуховое": "down", "пухом": "down",
    "ultra": "ultra", "ультра": "ultra",
    # волна D win4-fix (25.12): «электрический чайник» ≡ «Electric Kettle»
    "electric": "electric", "электрический": "electric",
    "электрическая": "electric", "электрическое": "electric",
}


def _garment_types(text: str) -> set[str]:
    """Классы изделий, названные в тексте (outerwear/pants/dress/shoes…)."""
    out: set[str] = set()
    for w in re.findall(r"[a-zа-яё]+", (text or "").lower().replace("ё", "е")):
        g = _GARMENT_CANON.get(w)
        if g:
            out.add(g)
    return out


def _syn_normalize(text: str) -> str:
    """Тип изделия → канонический id: «куртка»/«пуховик»/«jacket» → outerwear.

    Волна 5F: плюс англо-русский канон значимых терминов (_TERM_CANON):
    «вода для снятия макияжа» → «water removing», «филлер с гиалуроновой
    кислотой и ПДРН» → «filler hyaluronic acid pdr».
    """
    def rep(m):
        w = m.group(0).lower().replace("ё", "е")
        g = _GARMENT_CANON.get(w)
        if g:
            return g
        f = _COSMETIC_FORM.get(w)
        if f:
            # форма косметики тоже двуязычна: «крем» ≡ «cream», «сыворотка» ≡
            # «serum» — иначе английский заголовок WB требует от русского
            # заголовка Ozon буквальное «cream» (данные инвентаря 16.12).
            return f
        # Волна 29 (fix 5): транслит-фолбэк — «Галакси» ≡ «Galaxy».
        return _TERM_CANON.get(w) or _TRANSLIT_ALIASES.get(w, m.group(0))
    return re.sub(r"[A-Za-zА-Яа-яЁё]+", rep, text or "")


def _type_conflict(title: str, cand: str) -> bool:
    """У обеих сторон назван тип изделия, и классы не пересекаются
    (куртка vs брюки) — заведомо другой товар. Синонимы одного класса
    (куртка/пуховик/jacket) конфликтом НЕ считаются."""
    st, ct = _garment_types(title), _garment_types(cand)
    return bool(st and ct and not (st & ct))


def _cosmetic_forms(text: str) -> set[str]:
    out: set[str] = set()
    for w in re.findall(r"[a-zа-яё]+", (text or "").lower().replace("ё", "е")):
        f = _COSMETIC_FORM.get(w)
        if f:
            out.add(f)
    return out


def _form_conflict(title: str, cand: str) -> bool:
    """Разные формы/назначения косметики (крем vs сыворотка) — другой товар.
    Пересечение форм («крем-гель» vs «крем») конфликтом не считается."""
    st, ct = _cosmetic_forms(title), _cosmetic_forms(cand)
    return bool(st and ct and not (st & ct))


def _identity_words(text: str) -> set[str]:
    """Значимые латинские слова названия (кандидаты в имя линейки/модели)."""
    stop = (avito_api._MODEL_CRITICAL | avito_api._GENERIC | _TECH_NOT_BRAND
            | _NOT_BRAND_EXTRA | _BRAND_STOP_EXTRA | _LINE_NOISE)
    low = (text or "").lower().replace("ё", "е")
    return {w for w in _LATIN_WORD_RE.findall(low) if w not in stop}


def _wordish_same(a: str, b: str) -> bool:
    """Одно и то же слово в разных написаниях площадок: hyaluronic/hyaluronik,
    moisturizing/moisturising. Совпадает первые 6 букв (длинные слова) —
    короче этого общий префикс ничего не значит."""
    if a == b:
        return True
    return len(a) >= 6 and len(b) >= 6 and a[:6] == b[:6]


def _only_in(left: set[str], right: set[str]) -> set[str]:
    """Слова left, для которых в right нет даже близкого написания."""
    return {w for w in left if not any(_wordish_same(w, x) for x in right)}


def _latin_words_ordered(text: str) -> list[str]:
    low = (text or "").lower().replace("ё", "е")
    return _LATIN_WORD_RE.findall(low)


def _identity_covered(title: str, cand: str) -> bool:
    """Латинское ядро названия (бренд + линейка/модель) полностью повторено
    кандидатом. Маркетинговые РУССКИЕ слова источника («лифтинг уход»,
    «мужской дождевик», «Night Sky» — цвет) кандидат повторять не обязан."""
    core = _identity_words(title)
    if not core:
        return False
    cw = _identity_words(cand)
    return all(any(_wordish_same(w, x) for x in cw) for w in core)


def _line_conflict(title: str, cand: str) -> bool:
    """Разные линейки косметики: у каждой стороны своё имя линейки (hyalu vs
    cicaplast) — решение владельца 13.12.2026: это разные товары.

    Гейт применим ТОЛЬКО к косметике (в названии есть слово формы): у техники
    короткий код — это настоящая модель (MacBook «m5», Galaxy «s3»),
    и «своё слово» у каждой стороны там норма (RAM/SSD/MacOS).
    """
    if not (_cosmetic_forms(title) or _cosmetic_forms(cand)):
        return False
    left = _only_in(_identity_words(title), _identity_words(cand))
    right = _only_in(_identity_words(cand), _identity_words(title))
    return bool(left and right)


def _tail_extension(title: str, cand: str) -> bool:
    """Кандидат добавляет 2+ значимых латинских слова ПОСЛЕ общего имени
    линейки — это подлинейка/уровень комплектации, а не брендовый префикс:
      «Olay Regenerist …» → «Olay Regenerist Micro Sculpting …» — разные
      товары (Micro Sculpting = отдельная линейка, решение владельца);
      «HYALU B5 …» → «La Roche-Posay Hyalu B5 …» — тот же товар (бренд стоит
      ДО линейки).
    Волна 29 (fix 2): то же правило для НЕ косметики — trim-уровень
    комплектации («Dyson V15» → «Dyson V15 Detect Absolute» — другой товар).
    Там оно срабатывает только при пересечении модельных токенов: иначе
    «Dell XPS 13 9310» ↔ «XPS 13 9310 ноутбук 13.3» (модельных токенов нет
    у обеих сторон) отсекалось бы маркетинговым хвостом кандидата.
    """
    cos = bool(_cosmetic_forms(title) or _cosmetic_forms(cand))
    if not cos:
        mt = model_tokens(title)
        if not (mt and mt & model_tokens(cand)):
            return False
    tw = set(_latin_words_ordered(title))
    cw = _latin_words_ordered(cand)
    if not tw or not cw:
        return False
    stop = (avito_api._MODEL_CRITICAL | avito_api._GENERIC | _TECH_NOT_BRAND
            | _NOT_BRAND_EXTRA | _BRAND_STOP_EXTRA | _LINE_NOISE)
    if not cos:
        # Волна 29 (fix 2, ветка техники): бренд-слова ИСТОЧНИКА и его
        # модельные токены — не подлинейка: specs-хвост кандидата
        # («…RAM 16 ГБ, SSD 512 ГБ, Apple M5, MacOS») повторяет бренд/модель,
        # а не вводит новую линейку («Dell XPS 13 9310» ↔ «XPS 13 9310 …»).
        stop |= brand_tokens(title) | set(mt)
    last = -1
    for i, w in enumerate(cw):
        if w in tw:
            last = i
    if last < 0:
        return False
    tail = [w for w in cw[last + 1:] if w not in stop and w not in tw
            and not any(_wordish_same(w, x) for x in tw)]
    if not cos:
        # Волна 29 (fix 2): повтор более раннего слова кандидата — specs-хвост
        # («…MacBook Air 13 M5 … Apple M5»: «apple» уже было в начале), а не
        # новая подлинейка.
        early = set(cw[:last + 1])
        tail = [w for w in tail if w not in early]
    return len(tail) >= 2


# Объём/вес содержимого косметики: «50 мл», «1 л», «48 г», «1,5 л». Одно
# число с единицей; в сравнение идёт каноническое значение (л→мл, кг→г), а
# не единица: «50 мл» и «50 г» у косметики — одна и та же упаковка.
_VOLUME_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(миллилитр(?:а|ов|ы)?|килограмм(?:а|ов)?|"
    r"литр(?:а|ов|ы)?|грамм(?:а|ов)?|мл|ml|мг|mg|кг|kg|гр|г|g|л|l)"
    r"(?![а-яa-z])", re.I)


def _fmt_num(val: float) -> str:
    return ("%d" % val) if abs(val - round(val)) < 1e-9 else ("%g" % val)


def _volume_tokens(text: str) -> set[str]:
    """Объём/вес содержимого в канонических числах: «1,5 л»→1500, «48 г»→48."""
    out: set[str] = set()
    for m in _VOLUME_RE.finditer(text or ""):
        try:
            val = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        unit = m.group(2).lower()
        if unit in ("л", "l") or unit.startswith("литр"):
            val *= 1000
        elif unit in ("кг", "kg") or unit.startswith("килограмм"):
            val *= 1000
        elif unit in ("мг", "mg"):
            val /= 1000
        out.add(_fmt_num(val))
    return out


def _volume_conflict(title: str, cand: str) -> bool:
    """Разный объём/вес содержимого (100 мл vs 250 мл, 200 мл vs 300 мл) — это
    другой SKU, а не «тот же товар». Единицы мл/л и г/кг сравниваются как одно
    вещество: «50 мл» ≡ «50 г» (для косметики это одна упаковка), «1 л» ≡
    «1000 мл». Объёмы памяти (ГБ/ТБ) и диагонали (дюймы/мм) сюда НЕ попадают —
    это другие единицы. Если объём указан только с одной стороны — конфликта нет.
    """
    a, b = _volume_tokens(title), _volume_tokens(cand)
    return bool(a and b and not (a & b))


# Волна 8A: набор/комплект отличается от одиночной единицы.
# 22.12.2026 (единое правило p/a/r, прогон i): «N шт/штук/пар/компл» —
# тоже количество в упаковке (кейс «лонгслив 70 шт vs 1 шт»).
_PACK_RE = re.compile(r"набор|комплект|pack\s+\d", re.I)
_QTY_RE = re.compile(
    r"(?<![\d.,])(\d{1,4})\s*(?:шт\.?|штук[аи]?|pcs|пар[аы]?|компл\.?)"
    r"(?![а-яa-z])", re.I)


def _qty_n(text: str) -> set[int]:
    out: set[int] = set()
    for m in _QTY_RE.finditer(text or ""):
        try:
            n = int(m.group(1))
        except ValueError:
            continue
        if n > 0:
            out.add(n)
    return out


def unit_price(title: str, price_u: int | None) -> tuple[str, float] | None:
    """Цена за единицу для выдачи: (единица, значение). «70 шт» → за шт,
    «1,5 л» → за л, «500 г» → за кг. None, если фасовка/объём не указаны.
    22.12.2026 (P0 точность/польза): покупатель видит реальную цену за шт/л."""
    if not price_u or not title:
        return None
    q = _qty_n(title)
    if q:
        n = max(q)
        if n > 1:
            return "шт", float(price_u) / n
    for m in _VOLUME_RE.finditer(title):
        try:
            val = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        if val <= 0:
            continue
        u = (m.group(2) or "").lower()
        if u in ("л", "l") or u.startswith("литр"):
            return "л", float(price_u) / val
        if u in ("мл", "ml"):
            return "л", float(price_u) / (val / 1000.0)
        if u in ("кг", "kg") or u.startswith("килограмм"):
            return "кг", float(price_u) / val
        if u in ("г", "гр", "g") or u.startswith("грамм"):
            return "кг", float(price_u) / (val / 1000.0)
        if u in ("мг", "mg"):
            return "кг", float(price_u) / (val / 1000000.0)
    return None


def _pack_conflict(title: str, cand: str) -> bool:
    """«Набор N шт» ≠ «одна штука» — разное количество в упаковке."""
    ts, cs = title or "", cand or ""
    tp = bool(_PACK_RE.search(ts))
    cp = bool(_PACK_RE.search(cs))
    tn, cn = _qty_n(ts), _qty_n(cs)
    # У обеих указано количество — числа должны пересечься (70 шт ≠ 1 шт).
    if tn and cn:
        return not (tn & cn)
    # Количество указано только с одной стороны: явная упаковка (>1) против
    # одиночной единицы. «1 шт» односторонне не отказ (это обычный товар),
    # и «набор/комплект» на другой стороне тоже снимает конфликт.
    if tn or cn:
        one = tn or cn
        other_pack = cp if tn else tp
        return min(one) > 1 and not other_pack
    # Асимметрия «набор/комплект» без чисел: набор ≠ одиночная единица.
    return tp != cp


# 22.12.2026 (report_i §6): диагонали/диаметры/дюймы и мощность — жёсткие
# параметры SKU. Кейс: сабвуфер 15″ vs 12″; колонка 20 Вт vs 30 Вт.
_INCH_RE = re.compile(
    r'(?<![\d.,])(\d{1,3}(?:[.,]\d{1,2})?)\s*'
    r'(?:"|”|″|дюйм(?:а|ов|ы|ах)?|inch(?:es)?)', re.I)
_DIM_RE = re.compile(
    r"(?:диаметр[а-я]*|диагонал[ьи][а-я]*|[Ø⌀ø])\s*[:\-]?\s*"
    r"(\d+(?:[.,]\d+)?)\s*(мм|см|м|mm|cm|m)(?![а-яa-z])", re.I)
_WATT_RE = re.compile(
    r"(?<![\d.,])(\d{1,5}(?:[.,]\d+)?)\s*"
    r"(?:вт|w|ватт[а-я]*)(?![а-яa-z])", re.I)


def _inch_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for m in _INCH_RE.finditer(text or ""):
        try:
            v = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        if 1 <= v <= 120:
            out.add(_fmt_num(v))
    return out


def _dim_tokens(text: str) -> set[str]:
    """Диаметр/диагональ в мм: «диаметр 15 см»→150, «Ø 200 мм»→200."""
    out: set[str] = set()
    for m in _DIM_RE.finditer(text or ""):
        try:
            v = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        unit = m.group(2).lower()
        if unit in ("м", "m"):
            v *= 1000
        elif unit in ("см", "cm"):
            v *= 10
        out.add(_fmt_num(v))
    return out


def _watt_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for m in _WATT_RE.finditer(text or ""):
        try:
            v = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        out.add(_fmt_num(v))
    return out


def _dim_conflict(title: str, cand: str) -> bool:
    """Разные дюймы/диаметр/диагональ или мощность при указании у обеих
    сторон — другой SKU. Однобокое указание конфликтом не считается."""
    for fn in (_inch_tokens, _dim_tokens, _watt_tokens):
        a, b = fn(title), fn(cand)
        if a and b and not (a & b):
            return True
    return False


_CONC_PATTERNS = (
    ("edp", re.compile(r"(?<![a-zа-яё0-9])(edp|парфюмерная\s+вода|парфюмерная)(?![a-zа-яё0-9])")),
    ("edt", re.compile(r"(?<![a-zа-яё0-9])(edt|туалетная\s+вода|туалетная)(?![a-zа-яё0-9])")),
    ("extrait", re.compile(r"(?<![a-zа-яё0-9])(extrait|парфюм\s+экстракт)(?![a-zа-яё0-9])")),
    ("cologne", re.compile(r"(?<![a-zа-яё0-9])(cologne|одеколон)(?![a-zа-яё0-9])")),
)


def _concentration(text: str) -> str:
    """Концентрация парфюма: edt / edp / extrait / cologne, иначе "".

    «Духи» намеренно НЕ маппится: в русских тайтлах это слово пишут про любую
    парфюмерию, и жёсткий конфликт по нему давал бы ложные отказы.
    """
    t = (text or "").lower()
    for name, rx in _CONC_PATTERNS:
        if rx.search(t):
            return name
    return ""


def _conc_conflict(title: str, cand: str) -> bool:
    """Разные концентрации (EDP≠EDT≠одеколон) — это другой товар, не «та же
    туалетная вода дешевле»: и цена, и стойкость у них разные. Конфликт только
    когда концентрация указана С ОБЕИХ сторон (волна 6A, grow3).
    """
    a, b = _concentration(title), _concentration(cand)
    return bool(a and b and a != b)


_CODE_SUFFIX_RE = re.compile(
    r"(?<![a-zа-яё0-9])([a-z]{1,3}\d[a-z0-9]{2,})-([a-z0-9]{2,6})(?![a-zа-яё0-9])")


def _code_suffixes(text: str) -> dict[str, set[str]]:
    """Модельные коды вида NF0A5GJF-KX7 → {база: {суффиксы-цветокоды}}."""
    out: dict[str, set[str]] = {}
    for m in _CODE_SUFFIX_RE.finditer((text or "").lower()):
        out.setdefault(m.group(1), set()).add(m.group(2))
    return out


def _code_conflict(title: str, cand: str) -> bool:
    """Одна база кода, разные суффиксы (NF0A5GJF-KX7 vs NF0A5GJF-BRI) — иная
    цветовая версия того же феномена, у курток/кроссовок это ДРУГОЙ SKU
    (colorway — часть модели, labeling_instructions.md). Срабатывает только
    при совпадении базы: разные базы — обычная проверка моделей выше.
    """
    a, b = _code_suffixes(title), _code_suffixes(cand)
    for base, sa in a.items():
        sb = b.get(base)
        if sb and not (sa & sb):
            return True
    return False


# Волна 8 (живой сбор 16.12, пылесосы): артикул с точками/дефисами
# («1.198-053.0») — это SKU производителя. У Karcher VC 3 и VC 3 Floor разные
# артикулы — разные товары, хотя оба «VC 3». Коды такого вида не попадают в
# model_tokens (там алифанумерика без точек), поэтому проверяются отдельно.
_ARTICLE_RE = re.compile(r"(?<![\d.])(\d{1,3}\.\d{3}[-.]\d{3}\.\d)(?![\d])")


def _article_codes(text: str) -> set[str]:
    return {m.group(1) for m in _ARTICLE_RE.finditer((text or "").lower())}


def _article_conflict(title: str, cand: str) -> bool:
    """У обеих сторон есть артикул-с-точками, и они разные → другой SKU."""
    a, b = _article_codes(title), _article_codes(cand)
    return bool(a and b and not (a & b))


def _long_code_conflict(mt: set[str], cmt: set[str]) -> bool:
    """У ОБЕИХ сторон есть длинный модельный код (≥6 символов, с цифрой), но
    коды не совпадают → общий короткий токен не делает товары одним.

    Волна 8, живая выдача: «Jet 85S, VS70H25WLG» ↔ «Jet 85S VS70H25WFT/EV»
    шли как тот же пылесос из-за общего «85s», хотя это разные цветовые
    версии (у них разные SKU и цена). Короткие коды вида SV46/QD132 не
    считаются различительными — они часто отсутствуют у одной стороны.

    Волна 9: для ТВ коды сравниваются БЕЗ ведущей диагонали — «55QNED82A6B»
    у WB и «55 QNED82A6B» у Ozon это та же модель: у одной стороны диагональ
    вклеена в код, у другой отбита пробелом. Сравнение сырых токенов давало
    ложный different. Для ноутбуков срез НЕ применяется: там ведущие две
    цифры — часть реального кода (82XM0116IN).
    """
    la = {t for t in mt if len(t) >= 6 and any(ch.isdigit() for ch in t)}
    lb = {t for t in cmt if len(t) >= 6 and any(ch.isdigit() for ch in t)}
    return bool(la and lb and not (la & lb))


_PERFUM_TAIL_OK = frozenset({
    "parfum", "perfume", "eau", "de", "du", "toilette", "edp", "edt",
    "extrait", "cologne", "spray", "vaporisateur", "natural", "refill",
    "refillable", "tester", "test", "unisex", "man", "men", "woman",
    "women", "femme", "homme", "pour", "for", "original", "new", "box",
    "gift", "set", "mini", "travel",
})

# Слова категории парфюма: духи/парфюм/туалетная вода — не идентичность товара.
# В каноне _syn_normalize «духи» уже превращаются в «perfume», поэтому здесь
# и русские, и канонические формы.
_PERFUM_CAT_WORDS = frozenset({
    "духи", "духов", "парфюм", "парфюма", "парфюмерия",
    "туалетная", "туалетной", "туалетные", "парфюмерная", "парфюмерной",
    "парфюмерные", "вода", "воды",
    "perfume", "parfum", "toilette", "eau", "cologne", "extrait", "edp", "edt",
})


def _perfum_like(text: str) -> bool:
    """Похоже на парфюмерию: есть концентрация или слово «духи/парфюм»."""
    n = _norm_words(text)
    return bool(_concentration(text)) or " духи " in n or " парфюм " in n


_PERFUM_FLANKER = frozenset({
    # Волна 7 (живой сбор 16.12): живая выдача приносит фланкеры, у которых
    # лишнее слово стоит И ПЕРЕД общим названием («Very Good Girl» против
    # «Good Girl») или МЕЖДУ словами имени («Luna Rossa Eau Sport» против
    # «Luna Rossa Black»). Старое правило смотрело только хвост кандидата,
    # поэтому такие пары шли как «тот же товар».
    "very", "intense", "sport", "black", "gold", "night", "extreme",
    "elixir", "energy", "flame", "ikebana", "absolu", "tonic",
    "unlimited", "blossom", "blush", "ocean", "carbon",
    # Волна 9 (живой replay 16.12): фланкеры, которые матчер склеивал с базой —
    # «L.12.12 Rouge» ↔ «Rouge Energetic», «Dylan Blue Pour Femme» ↔ «Dylan
    # Purple Pour Femme», «The One» ↔ «The Only One», «CK One» ↔ «CK All».
    "energetic", "purple", "only", "all",
})


def _flanker_conflict(title: str, cand: str) -> bool:
    """Кандидат — фланкер того же аромата («Eros» → «Eros Energy», «Eros Flame»).

    Только для парфюмерии (хотя бы одна сторона пахнет парфюмом: концентрация
    или слова «духи/парфюм»). Лишнее значимое слово с ЛЮБОЙ стороны, если оно
    из словаря фланкерной лексики, означает другой парфюм — у фланкеров своя
    цена и своё звучание. Слова концентрации/упаковки (eau, parfum, edp,
    spray, tester…) — не фланкер. Словарь намеренно узкий: он расширяется
    по живым данным, а не по догадкам (ложный отказ дороже пропуска).
    """
    if not (_perfum_like(title) or _perfum_like(cand)):
        return False
    tw = [w for w in _latin_words_ordered(title)
          if len(w) >= 4 and w not in _PERFUM_TAIL_OK]
    cw = [w for w in _latin_words_ordered(cand)
          if len(w) >= 4 and w not in _PERFUM_TAIL_OK]
    if not tw or not cw:
        return False

    def extras(a, b):
        return [w for w in a
                if w not in b and not any(_wordish_same(w, x) for x in b)]

    for w in extras(tw, cw) + extras(cw, tw):
        if w in _PERFUM_FLANKER:
            return True
    return False


_MINI_RE = re.compile(r"миниатюр|пробник|семпл|распив|тревел|travel|sample|mini\b", re.I)
_SMALL_VOL_RE = re.compile(r"(?<![\d.,])(\d{1,2})\s*(?:мл|ml)\b", re.I)


def _cosmetic_subline(text: str) -> set[str]:
    """Ключевые слова подлинейки косметики (не общее название).

    Волна 8A: «Lash Sensational Sky High» — тушь Maybelline с подлинейкой
    «Sky High». Слова «sky» и «high» не должны склеивать с обычной
    «Lash Sensational» (разные SKU, разная цена), но при этом не являются
    фланкером парфюмерии.
    """
    low = (text or "").lower().replace("ё", "е")
    words = [w for w in re.findall(r"[a-z]{3,}", low)]
    # Проверяем пары подряд для составных подлинеек («sky high»)
    out: set[str] = set()
    i = 0
    while i < len(words):
        w = words[i]
        if w == "sky":
            out.add("sky")
            # Если за «sky» идёт «high» — это единая подлинейка
            if i + 1 < len(words) and words[i + 1] == "high":
                out.add("high")
                i += 2
                continue
        elif w == "high":
            out.add("high")
        i += 1
    return out


def _subline_overlap(title: str, cand: str) -> bool:
    """Общие ключевые слова подлинейки косметики (sky/high).

    False когда у одной стороны есть подлинейка «Sky/High», а у другой нет —
    это разные SKU (разные цены и линеек). True в остальных случаях.
    """
    st = _cosmetic_subline(title)
    sc = _cosmetic_subline(cand)
    # Обе без подлинейки — ок
    if not st and not sc:
        return True
    # У одной есть подлинейка, у другой нет — конфликт (другой SKU)
    if st and not sc or sc and not st:
        return False
    # У обеих есть подлинейка — конфликт только если различаются
    return bool(st & sc)


def _beauty_like(text: str) -> bool:
    """Похоже на парфюмерию или косметику (в т. ч. мицеллярную воду).

    Волна 9, golden FP: «Вода мицеллярная Сенсибио … тревел версия» против
    «…Сенсибио H2O, 100 мл» — разные SKU, но словари парфюмерии косметическую
    подлинейку не ловят. Гейт по этой функции шире парфюмерного: словарь форм
    косметики, слова косметики в заголовке и «мицелл*». _COSMETIC_RE
    определён ниже по файлу (~строка 1901) — на момент вызова уже существует.
    """
    return (_perfum_like(text) or bool(_cosmetic_forms(text))
            or bool(_COSMETIC_RE.search(text or ""))
            or bool(re.search(r"мицелл", text or "", re.I)))


def _mini_conflict(title: str, cand: str) -> bool:
    """Миниатюра/пробник/распив против полноразмерного флакона — разные SKU.

    Волна 9, живой replay: «Духи Coco Mademoiselle 3мл» матчились с обычной
    «Coco Mademoiselle» без объёма (WB объём часто не пишет). Цена миниатюры
    в 10 раз ниже флакона, и в сравнение она попадать не должна.
    """
    if not (_beauty_like(title) or _beauty_like(cand)):
        return False

    def small(text: str) -> bool:
        if _MINI_RE.search(text or ""):
            return True
        return any(int(m.group(1)) <= 10 for m in _SMALL_VOL_RE.finditer(text or ""))

    return small(title) != small(cand)


# Волна 8A (решение владельца): пол парфюмерии = идентичность товара.
# «Pour Homme» vs «Pour Femme» — разные товары, не один аромат.
# Канон пола: male / female / unisex (словоформы сводятся к канону).
_GENDER_RU_M_RE = re.compile(
    r"(?<![а-яё])(мужск\w*|мужчин\w*|мужчин)(?![а-яё])", re.I)
_GENDER_RU_F_RE = re.compile(
    r"(?<![а-яё])(женск\w*|женщин\w*|женщин)(?![а-яё])", re.I)
_GENDER_FR_M_RE = re.compile(r"pour\s+homme|men'?s|\bman\b|\bfor\s+men\b", re.I)
_GENDER_FR_F_RE = re.compile(r"pour\s+femme|women'?s|\bwoman\b|\bfor\s+women\b", re.I)
_GENDER_UNI_RE = re.compile(r"(?<![а-яёa-z])унисекс\w*|(?<![a-z])unisex\w*", re.I)


def _gender_class(text: str) -> str | None:
    """Канон пола: 'm' | 'f' | 'u' | None (не указан)."""
    low = (text or "").lower().replace("ё", "е")
    if _GENDER_UNI_RE.search(low):
        return "u"
    if _GENDER_FR_M_RE.search(low) or _GENDER_RU_M_RE.search(low):
        return "m"
    if _GENDER_FR_F_RE.search(low) or _GENDER_RU_F_RE.search(low):
        return "f"
    return None


# Волна D review (AGE-FIX): возраст-токены для generic-target relaxation win4
# (_strict_title_match). «детские»/«взрослые»/«подростковые» — класс возраста;
# kids/children/adults/teens — латинские аналоги (включая мн. ч.). Пустое
# множество = возраст не указан (кандидат generic). Стиль как у gender-regex
# (кириллица через lookaround, латиница через word-edge) — не ловим подстроки.
_AGE_RE = re.compile(
    r"(?<![а-яё])(детск\w*|детей|дети|ребен[кч]\w*|взросл\w*|подростк\w*|малыш\w*)"
    r"(?![а-яё])|(?<![a-z])(kids?|children|child|adults?|teens?|baby)(?![a-z])",
    re.I)


def _age_tokens(text: str) -> set[str]:
    """Класс возраста в тексте (kids/adult/teen); пусто = возраст не указан."""
    low = (text or "").lower().replace("ё", "е")
    return {m.group(0).lower() for m in _AGE_RE.finditer(low)}


def _gender_conflict(title: str, cand: str) -> bool:
    """Пол парфюмерии = идентичность товара (волна 8A).

    Если ОБЕ стороны содержат указание пола И каноны разные (мужской против
    женского) → конфликт, разные товары. Если пол указан только у одной
    стороны — нет конфликта (асимметрия живого заголовка допустима).
    Унисекс нейтрален: с ним конфликта нет (продавцы часто пишут его на всё).

    Проверяем: либо _perfum_like (концентрация/«духи»), ЛИБО хотя бы одна
    сторона содержит указание пола (достаточный маркер контекста парфюмерии).
    """
    gt = _gender_class(title)
    gc = _gender_class(cand)
    if gt is None and gc is None:
        if not (_perfum_like(title) or _perfum_like(cand)):
            return False
        return False
    if gt is None or gc is None:
        return False
    if "u" in (gt, gc):
        return False
    return gt != gc


# Волна 8A: бренд-фланкер CK One ≠ CK All. Короткие ключевые слова после
# брендового префикса «CK» различают отдельные парфюмерные SKU Calvin Klein.
_CK_FLANKERS = frozenset({"one", "all", "be", "free", "ck"})


def _brand_flanker_conflict(title: str, cand: str) -> bool:
    """Бренд-фланкер (CK One ≠ CK All) — другой товар.

    Проверяем: если обе стороны содержат префикс «CK » И у каждой есть своё
    фланкерное слово из словаря (One/All/Be/Free) — это разные ароматы.
    """
    t_low = (title or "").lower()
    c_low = (cand or "").lower()
    if " ck " not in t_low and "ck " != t_low[:3]:
        return False
    if " ck " not in c_low and "ck " != c_low[:3]:
        return False

    def brand_word(text: str) -> str | None:
        words = re.findall(r"\b[a-z]{3,}\b", text)
        for w in words:
            if w in _CK_FLANKERS:
                return w
        return None

    tw = brand_word(t_low)
    cw = brand_word(c_low)
    if tw is None or cw is None:
        return False
    return tw != cw


_CORE_UNIT_WORDS = {"дюйм", "дюйма", "дюймов", "дюймах", "дюймовый",
                    "дюймовой", "inch", "inches", "см", "мм", "гц", "вт",
                    "мл", "гб", "тб"}


def _soft_core(text: str) -> str:
    """Название без маркетинга, категории и единиц — для мягкого сравнения.

    Волна 6C (ТВ): avito_api.is_similar обрезает ИСХОДНОЕ название до первых
    6 слов. У WB типовой заголовок «Телевизор смарт 55 дюймов TV S Pro Mini LED
    55 2026 черный» — в первые 6 слов попадают «телевизор смарт 55 дюймов tv
    pro», и слова модели (mini/led) теряются: мягкий гейт падал, а проверка
    «у кандидата есть критичный модификатор, у источника нет» давала ложный
    different («mini» у Ozon). Снимаем шум и единицы ДО вызова is_similar,
    тогда в шестёрку попадает модель.
    """
    words = []
    for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", _strip_parens(text)):
        lw = w.lower().replace("ё", "е")
        if lw in _TITLE_FLUFF or lw in _GATE_SKIP or lw in _CORE_UNIT_WORDS:
            continue
        words.append(w)
    return " ".join(words)


def _soft_similar(title: str, cand: str) -> bool:
    """avito_api.is_similar для товара без модели, с поправкой на одежду.

    В названиях одежды числа — артикул/размер («Parka W 575», «S (42-44)»), и
    требовать их от кандидата нельзя (в 5D-волне это давало ложный отказ на
    честной паре куртка≡парка). Но если числа есть С ОБЕИХ сторон и они
    расходятся — это разные артикулы («Nano Puff 84242» vs «84243»), разные
    товары. Техника сравнивается как раньше (там цифры и есть модель).
    """
    core = _syn_normalize(_soft_core(title))
    # Волна 38: кандидат тоже через _syn_normalize — транслит-алиасы
    # («Эйрпотс Про 2»→«airpods pro 2») и терминологический канон
    # работают в мягком гейте, а не только в строгом (golden FN g132–g150:
    # is_similar получал кириллицу и не находил латинскую модель источника).
    # Классы одежды (_garment_types) ищем по СЫРОМУ тексту — канон
    # («outerwear») ключом _GARMENT_CANON не является.
    cand_raw = cand or ""
    cand_n = _syn_normalize(cand_raw)
    if _garment_types(title) or _garment_types(cand_raw):
        bd = set(re.findall(r"\b\d{2,}\b", core))
        cd = set(re.findall(r"\b\d{2,}\b", cand_raw))
        if bd and cd and not (bd & cd):
            return False
        return avito_api.is_similar(re.sub(r"\b\d+\b", " ", core),
                                    re.sub(r"\b\d+\b", " ", cand_n))
    return avito_api.is_similar(core, cand_n)


def _head_latin(text: str) -> str:
    """Первое латинское слово названия (обычно бренд: uniqlo, nike, garnier)."""
    words = _LATIN_WORD_RE.findall((text or "").lower())
    return words[0] if words else ""


def _num_boundary_in(num: str, cl: str) -> bool:
    """Число как ЦЕЛОЕ слово в тексте (волна 38, minor a): «15» не находится
    внутри «150»/«15.6»/«315». Граница — не цифра, точка или запятая."""
    return re.search(r"(?<![\d.,])" + re.escape(num) + r"(?![\d.,])",
                     cl or "") is not None


def _modelless_title_match(title: str, cand: str, mt: set[str]) -> bool:
    """Кандидат без модели при модели у источника (W10, 23.12.2026).

    Требуем повторить все значимые слова исходного названия (как
    _strict_title_match), вычтя модельные токены и чистые числа: «Ноутбук
    Honor MagicBook X16 16/512» ≡ «Ноутбук Honor MagicBook 16/512» (бренд и
    название линейки на месте, модель на площадке потерялась в заголовке).
    Мало оставшихся значимых слов (<2) — не рискуем, отказ.
    """
    bare_t = _strip_parens(title)
    sig = _sig_words(_syn_normalize(bare_t)) - _GATE_SKIP
    if _perfum_like(title):
        sig -= _PERFUM_CAT_WORDS
    _cat = strategies.classify(title=title or "")
    if not strategies.get(_cat).get("color_affects_identity") \
            and not _garment_types(title):
        sig = {w for w in sig if w not in _COLOR_CANON}

    def _is_model_word(w: str) -> bool:
        wl = w.lower()
        if wl in mt or re.fullmatch(r"\d+", wl):
            return True
        return any(len(tok) >= 3 and (tok in wl or wl in tok) for tok in mt)

    sig = {w for w in sig if not _is_model_word(w)}
    cl = _syn_normalize(_strip_parens(cand)).lower()
    head = _head_latin(bare_t)
    if head in sig and head in brand_tokens(bare_t) and head not in cl \
            and len(sig) > 2:
        sig.discard(head)
    if len(sig) < 2:
        return False
    return all(_stem(w) in cl for w in sig)


def _strict_title_match(title: str, cand: str) -> bool:
    """Для товара БЕЗ модели: кандидат повторяет все значимые слова исходного
    названия (стемы терпят падежи), кроме категории/цветов/спеков из
    _GATE_SKIP, синонимов типа изделия (волна 5D: куртка≡пуховик≡jacket у
    одной модели) и маркетингового шума _TITLE_FLUFF. Иначе поиск скатывается
    в общую категорию: на «увлажнитель воздуха для дома камин аромадиффузор»
    выдаёт «просто увлажнитель» или «с эффектом пламени» без диффузора
    (жалоба владельца 12.12.2026 «вообще другие товары находит»).

    Волна 5E: словарный бренд-гейт здесь не дублируется: если у кандидата
    бренда в названии нет вовсе, проверить его нечем, и это не аргумент
    «другой товар» — но требовать совпадения остальных слов всё равно нужно
    (иначе «Nike Windrunner Hooded» ≡ «Nike Windrunner Loose UV» — разные
    модели одной линейки).

    Волна 5F: значимые слова сверяются после англо-русского канона
    (_TERM_CANON) — «Water for removing» ≡ «Вода для снятия макияжа»,
    «Filler Hyaluronic Acid and PDR» ≡ «Филлер … с гиалуроновой кислотой и
    ПДРН+». Бренд источника, стоящий ПЕРВЫМ латинским словом названия,
    кандидат вправе не повторять: Ozon держит бренд в поле brand, а не в
    заголовке («uniqlo Ultra Light Down Jacket» ↔ «Пуховик Ultra Light Down
    486171»). Послабка не действует, когда первое латинское слово — часть
    линейки: у Nike оно есть у обеих сторон, поэтому «Hooded» vs «Loose UV»
    по-прежнему разные товары.
    """
    bare_t = _strip_parens(title)
    sig = _sig_words(_syn_normalize(bare_t)) - _GATE_SKIP
    # Волна 9: слова категории парфюма — не идентичность. «Духи X» ≡ «Парфюм X»
    # ≡ «Туалетная вода X»: без снятия этих слов строгий гейт требовал от
    # кандидата буквально «духи» и резал честные пары живых площадок
    # («Парфюм Dylan Blue Pour Homme» ↔ «Духи Versace Dylan Blue»).
    if _perfum_like(title):
        sig -= _PERFUM_CAT_WORDS
    # Волна 6B (16.12.2026): цвет — опция SKU, а не идентичность, ВЕЗДЕ, где
    # категория не объявила color_affects_identity и товар не одежда. Иначе
    # женские формы цвета («черная», «белая») не попадали в _GATE_SKIP и
    # кандидат другого цвета отбраковывался строгим гейтом. Для одежды
    # правило прежнее: цветокод — часть модели (решение владельца по курткам
    # в волне 6A), поэтому там цвет из значимых слов НЕ снимается.
    _cat = strategies.classify(title=title or "")
    if not strategies.get(_cat).get("color_affects_identity") \
            and not _garment_types(title):
        sig = {w for w in sig if w not in _COLOR_CANON}
    # Волна D win4: кандидат — общий target без модификаторов (цвет/пол/возраст):
    # требовать от него слов-модификаторов источника нельзя — достаточно
    # бренд+тип (review §4: две цветовые версии могут совпасть с общим target —
    # принято). Гейт 4c (цвет с обеих сторон) НЕ трогаем. Если после снятия
    # модификаторов остаётся <2 слов — откат к исходному sig (не рискуем).
    # Волна D review (AGE-FIX): relaxation срабатывает только если у кандидата
    # НЕТ color/gender/age — иначе «детские» источника снимались при generic-
    # кандидате «взрослые» и kids матчились со взрослыми (ложный same).
    if not _color_cores(cand) and _gender_class(cand) is None \
            and not _age_tokens(cand):
        _brand_t = brand_tokens(bare_t)
        _type_ids = set(_GARMENT_CANON.values()) | set(_COSMETIC_FORM.values())
        _aliases = strategies.brand_aliases()

        def _is_identity(w: str) -> bool:
            return (w in _brand_t or _aliases.get(w, w) in _brand_t
                    or w in _type_ids)

        _kept = {w for w in sig if _is_identity(w)}
        # Волна D win4-fix (25.12): кандидат — именно ОБЩИЙ target, без своих
        # новых значимых слов (линейки/модели/объёма). Если кандидат вводит
        # слово или цифро-буквенный код, которых нет у источника («Olay ночной
        # крем regenerist retinol24», «SAMBA OG B75807», «Товар уцен»),
        # relaxation не даём. Бренд кандидата, отсутствующий в заголовке
        # источника (Nivea/Xiaomi/DeLonghi), — не признак другого товара.
        _cand_sig = (_sig_words(_syn_normalize(_strip_parens(cand)))
                     - _GATE_SKIP)
        if _perfum_like(cand):
            _cand_sig -= _PERFUM_CAT_WORDS
        _src_norm = _syn_normalize(bare_t).lower()
        _cand_brand = brand_tokens(cand)
        _cand_extra = {w for w in _cand_sig
                       if _stem(w) not in _src_norm
                       and w not in _cand_brand}
        _c_low = (cand or "").lower().replace("ё", "е")
        _s_low = (bare_t or "").lower().replace("ё", "е")
        _cand_codes = {tok for tok in re.findall(r"[a-zа-яё0-9]+", _c_low)
                       if len(tok) >= 4 and re.search(r"\d", tok)
                       and re.search(r"[a-zа-яё]", tok)
                       and tok not in _s_low}
        if len(_kept) >= 2 and not _cand_extra and not _cand_codes:
            sig = _kept
    if len(sig) < 2:
        return True
    cl = _syn_normalize(_strip_parens(cand)).lower()
    head = _head_latin(bare_t)
    # Волна 38: бренд-хвост снимаем и при len(sig)==2 (было >2): «Dell XPS 13
    # Plus 9320» ≡ «XPS 13 Plus 9320 ноутбук 13.4» — brand-голова из двух
    # значимых слов кандидат вправе не повторять (Ozon/YM держат бренд в
    # поле). При len(sig)==1 правило и так не играло (выше: len < 2 → True).
    if head in sig and head in brand_tokens(bare_t) and head not in cl \
            and len(sig) >= 2:
        sig.discard(head)
    # Волна D win1: бренд-алиасы YAML работают и в строгом гейте — каждое
    # значимое слово сверяется по всем формам одного канонического бренда
    # («Lacoste»≡«Лакоста», «Yves Saint Laurent»≡«YSL»). Таблица из YAML,
    # не хардкод; учтены оба направления записей (setdefault-агрегатор).
    aliases = strategies.brand_aliases()

    def _word_in_cl(w: str) -> bool:
        if _stem(w) in cl:
            return True
        if not aliases:
            return False
        canon = aliases.get(w)
        if canon is None:
            # w — канон: подходят и его транслит-ключи (обратное направление)
            return any(_stem(k) in cl for k, v in aliases.items() if v == w)
        if _stem(canon) in cl:
            return True
        return any(_stem(k) in cl for k, v in aliases.items() if v == canon)

    return all(_word_in_cl(w) for w in sig)


# Вариант-модификаторы модели: асимметрия «S40» vs «S40 Pro» — ДРУГАЯ модель.
# «mini»/«gen» исключены — «Mini-LED»/«Gen 4» это тех-шум, а не вариант.
# Волна 29 (fix 1): добавлены «ti»/«super»/«fe» (RTX 4070 ≠ 4070 Ti,
# Tab S9 ≠ S9 FE); «+» handled separately (_PLUS_MARK_RE → «plus»).
_VARIANT_MODS = {"pro", "plus", "ultra", "max", "lite", "se", "slim", "neo",
                 "ti", "super", "fe"}

# «+» как вариант-модификатор: «S24+» — plus-версия. «+» ПРИКЛЕЕН к коду
# (без пробела): «128GB + Смарт часы» — разделитель комплекта, не вариант.
# Цифра/буква сразу после «+» не вариант («S24+256» — склейка с объёмом).
# Тех-хвосты («HDR10+», «Dolby Vision+») — не вариант: слово перед «+»
# ∈ стоп-сету или тех-префиксу (волна 6C: «Ultra HD»/«HDR10+» — разрешение).
_PLUS_MARK_RE = re.compile(r"([a-z0-9]+)\+(?![0-9a-z])")
_TECH_PLUS_SKIP_RE = re.compile(
    r"^(?:hdr|dolby|atmos|vision|uhd|fhd|qhd|oled|amoled|qled|miniled|"
    r"mini|led|wifi|usb|hdmi|ip|bt|ddr|gddr|pci|pcie|type|gen|core|"
    r"i[3579]|rtx|gtx)\d*$")

# Цвет как SKU-вариант. Слова-цвета → канонический ключ (белы* ≡ white). Только
# для категорий, где YAML говорит color_affects_identity (кроссовки/куртки).
_COLOR_CANON = {
    "black": "black", "черный": "black", "черная": "black", "черное": "black",
    "черные": "black", "черного": "black", "черную": "black", "черном": "black",
    "white": "white", "белый": "white", "белая": "white", "белое": "white",
    "белые": "white", "белых": "white", "белого": "white", "белую": "white",
    "белом": "white", "белой": "white",
    "grey": "grey", "gray": "grey", "серый": "grey", "серая": "grey",
    "серое": "grey", "серые": "grey", "серого": "grey",
    "blue": "blue", "синий": "blue", "синяя": "blue", "синее": "blue",
    "синие": "blue", "голубой": "lightblue", "голубая": "lightblue",
    "голубое": "lightblue", "голубые": "lightblue",
    "red": "red", "красный": "red", "красная": "red", "красное": "red",
    "красные": "red", "rose": "red",
    "green": "green", "зеленый": "green", "зеленая": "green",
    "зеленое": "green", "зеленые": "green", "зелёный": "green",
    "yellow": "yellow", "желтый": "yellow", "жёлтый": "yellow",
    "pink": "pink", "розовый": "pink", "розовая": "pink", "розовое": "pink",
    "розовые": "pink", "purple": "purple", "фиолетовый": "purple",
    "фиолетовая": "purple", "фиолетовые": "purple", "brown": "brown",
    "коричневый": "brown", "коричневая": "brown", "beige": "beige",
    "бежевый": "beige", "бежевая": "beige", "orange": "orange",
    "silver": "silver", "серебристый": "silver", "серебристая": "silver",
    "gold": "gold", "золотой": "gold", "золотая": "gold", "золотое": "gold",
    "titanium": "titanium", "титановый": "titanium", "graphite": "graphite",
    "графитовый": "graphite", "графит": "graphite",
}


def _color_cores(text: str) -> set[str]:
    """Канонические цвета из названия (русские флексии ≡ английским)."""
    if not text:
        return set()
    out: set[str] = set()
    for w in re.findall(r"[a-zа-яё]+", (text or "").lower().replace("ё", "е")):
        c = _COLOR_CANON.get(w)
        if c:
            out.add(c)
    return out


_ULTRA_HD_RE = re.compile(r"\bultra[\s-]*hd\b", re.I)

# Буквенные серии ТВ: «Xiaomi TV S», «TV X Mini LED». Одна буква после «TV» —
# это имя линейки (A/S/X/Q), а не шум, и S ≠ X. Только ТВ-контекст: у одежды
# одиночные S/M/L — размеры, там правило не нужно и опасно.
_SERIES_RE = re.compile(r"\b(?:tv|series|серия)\s+([a-z])(?![a-z0-9])", re.I)


def _series_letters(text: str) -> set[str]:
    """Буквы серий ТВ из названия («TV S» → {'s'})."""
    return {m.group(1).lower() for m in _SERIES_RE.finditer(text or "")}


def _variant_mods_of(text: str) -> set[str]:
    """Вариант-модификаторы текста: слова из _VARIANT_MODS + «plus» для
    «+»-маркера (волна 29, fix 1). «Ultra HD» — разрешение, не вариант.
    Волна 29 (fix 5): текст прогоняется через транслит-алиасы — кириллица
    «Ультра» ≡ латинице «Ultra»."""
    t = _translit_words(text or "").lower()
    mods = {w for w in re.findall(r"[a-zа-яё]+", _ULTRA_HD_RE.sub(" ", t))
            if w in _VARIANT_MODS}
    _plus_stop = (_TECH_NOT_BRAND | _BRAND_STOP_EXTRA | _NOT_BRAND_EXTRA
                  | avito_api._GENERIC | avito_api._MODEL_CRITICAL)
    for m in _PLUS_MARK_RE.finditer(t):
        w = m.group(1)
        if w in _plus_stop or _TECH_PLUS_SKIP_RE.match(w):
            continue  # «HDR10+»/«Dolby Vision+» — тех-хвост, не вариант
        mods.add("plus")
        break
    return mods


def _modifier_conflict(title: str, cand: str) -> bool:
    """Асимметрия вариант-модификаторов (pro/plus/ultra/max/ti/fe/«+»…) —
    другая модель.

    Волна 6C: «ultra» — вариант только вне фразы «Ultra HD» (это разрешение).
    На ТВ половина карточек идёт с «4K Ultra HD», и старая логика давала
    ложный different, когда «Ultra HD» было лишь у одной стороны.
    """
    return bool(_variant_mods_of(title) - _variant_mods_of(cand)
                or _variant_mods_of(cand) - _variant_mods_of(title))


# Волна 38: сетевое поколение (4G/5G) как маркер варианта смартфона.
_NET_GEN_RE = re.compile(r"(?<![a-z0-9])([45])g(?![a-z0-9])", re.I)


def _net_gen_tokens(text: str) -> set[str]:
    return {m.group(1).lower() for m in _NET_GEN_RE.finditer(text or "")}


def _net_gen_conflict(title: str, cand: str) -> bool:
    """Разное сетевое поколение при указании у обеих сторон — другой SKU
    («Galaxy A15 5G» vs «Galaxy A15 4G»; golden g248 — асимметрия 5G/—)."""
    a, b = _net_gen_tokens(title), _net_gen_tokens(cand)
    return bool(a and b and not (a & b))


# ---------- Волна 9: состояние, панель ТВ, комплектация «N в 1» ----------
# Матрица параметров 16.12.2026 (golden/param_matrix_20261216.md) назвала три
# параметра, которые в живых парах решают «тот же товар или другой», а гейтом
# не покрывались. Все три правила СИММЕТРИЧНЫЕ: срабатывают, только когда
# параметр назвали ОБЕ стороны. Однобокость в живых заголовках — норма (WB не
# пишет «новый», Ozon не пишет панель у QLED-серии), и отказ по ней дал бы
# ложный different на верной паре.
_STATE_USED_RE = re.compile(
    r"восстановленн|востановленн|refurbish|refurb|подержан|"
    r"б\s*/\s*у\b|активированн|"
    # Волна D win5: «уцен/уцененный/уценка» — состояние б/у (раньше в
    # _GLOBAL_TRAPS был только «уценка», FP-текст — «уцен», подстрока не ловилась).
    r"уцен\w*", re.I)
_STATE_NEW_RE = re.compile(
    r"(?<![а-яё])(?:нов(?:ый|ая|ое|ые|ого|ому)|запечатан\w*|sealed)", re.I)
_PANEL_RULES = (
    # Маркеры панели ищем как подстроки: у LG панель вклеена в код модели
    # («55QNED82A6B»), и граница слова \b там не срабатывает.
    ("qled", re.compile(r"qled", re.I)),
    ("oled", re.compile(r"oled", re.I)),
    ("qned", re.compile(r"qned", re.I)),
    ("miniled", re.compile(r"mini\s*-?\s*led", re.I)),
    ("plasma", re.compile(r"plasma", re.I)),
)
_KIT_RE = re.compile(r"(?<!\d)(\d{1,2})\s*в\s*1(?!\d)", re.I)


def _state_level(text: str) -> int:
    """Состояние товара: 0 — б/у/восстановленный/активированный, 1 — новый.

    Признак «восстановленный» сильнее «как новый»: если в заголовке есть оба,
    считаем товар восстановленным (0), иначе пара «восстановленный как новый»
    против «восстановленный» давала бы разное по пустяку.
    """
    t = text or ""
    if _STATE_USED_RE.search(t):
        return 0
    if _STATE_NEW_RE.search(t):
        return 1
    return -1


_UNCEN_RE = re.compile(r"уцен\w*", re.I)


def _state_conflict(title: str, cand: str) -> bool:
    """Новый против восстановленного/б/у — другой товар, не вариация.

    Плюс асимметричный маркер «уцен*: товар уценённый дешевле нового —
    другой SKU даже когда состояние второй стороны не объявлено. Волна 9,
    golden FP: «Вертикальный пылесос Jet 85S» (уровень -1) против
    «…Товар уценённый» (уровень 0). Симметричные правила (активированный/
    восстановленный) не трогаем.
    """
    a, b = _state_level(title), _state_level(cand)
    if a >= 0 and b >= 0 and a != b:
        return True
    return bool(_UNCEN_RE.search(title or "")) != bool(_UNCEN_RE.search(cand or ""))


def _panel_kind(text: str) -> set[str]:
    t = text or ""
    return {name for name, rx in _PANEL_RULES if rx.search(t)}


def _panel_conflict(title: str, cand: str) -> bool:
    """Разные типы панели ТВ (QLED против OLED) — разные телевизоры.

    Только в ТВ-контексте: у смартфонов «OLED» в заголовке — характеристика
    экрана, и там сравнение панелей шум. Срабатывает лишь когда панель
    названа у обеих сторон.
    """
    if not (_tv_like(title) or _tv_like(cand)):
        return False
    a, b = _panel_kind(title), _panel_kind(cand)
    return bool(a and b and not (a & b))


def _kit_conflict(title: str, cand: str) -> bool:
    """Комплектация «N в 1»: блендер 5 в 1 ≠ 8 в 1 — другой набор, другой SKU."""
    a = {m.group(1) for m in _KIT_RE.finditer(title or "")}
    b = {m.group(1) for m in _KIT_RE.finditer(cand or "")}
    return bool(a and b and not (a & b))


# ---------- Волна 9, продолжение: тон косметики и номер серии телефона ----------
# Обе находки — из живого replay 16.12 (27 сидов): матчер склеивал помаду
# «тон 20» с «тон 03» и «Note 50» с «Note 60». Оба параметра у обеих сторон
# читаются явно, поэтому правила симметричные.
_SHADE_RES = (
    re.compile(r"(?:тон|оттенок|shade)\s*[№#]?\s*(\d{1,2}(?:[.,]\d)?)", re.I),
    re.compile(r"[№#]\s*(\d{1,2}(?:[.,]\d)?)"),
)


def _shades(text: str) -> set[str]:
    """Тон/оттенок косметики: «тон 07», «#09», «№3». Только числа."""
    out: set[str] = set()
    for rx in _SHADE_RES:
        for m in rx.finditer(text or ""):
            v = m.group(1).replace(",", ".")
            if re.fullmatch(r"\d+", v):
                v = str(int(v))
            else:
                v = v.rstrip("0").rstrip(".")
            out.add(v)
    return out


_COSMETIC_RE = re.compile(
    r"помад|тушь|туш[ьи]|тональн|блеск для губ|карандаш (?:для|д[л]я) (?:бров|глаз)|"
    r"палетк|сыворотк|крем для (?:лиц|рук|ног)|пудр|хайлайтер|консилер|"
    r"румян|тинт|mascara|lipstick|foundation|eyeshadow|blush|concealer", re.I)


def _shade_conflict(title: str, cand: str) -> bool:
    """Разные тона одной помады/основы — разные SKU (цена и вид разные).

    Только косметика: у обуви «№ 42» — размер, и путать его с тоном нельзя.
    Гейт по словарю косметики в самом заголовке, а не по classify: YAML-алиасы
    категорий косметику по этим словам не ловят и отдают «generic».
    """
    if not (_COSMETIC_RE.search(title or "") or _COSMETIC_RE.search(cand or "")):
        return False
    a, b = _shades(title), _shades(cand)
    return bool(a and b and not (a & b))


_SERIES_NUM_RE = re.compile(
    r"(?<![\d.,/])(\d{1,2})(?![\d])(?!\s*(?:мп|мпкс|гб|тб|гц|вт|мач|мл|мм|см|"
    r"шт|г|кг|mp|hz|w|ml|gb|tb|mah|mm|cm))", re.I)


def _series_nums(text: str) -> set[str]:
    """Номер серии телефона: 10..99 без единиц измерения («Note 50», «A35»)."""
    out: set[str] = set()
    for m in _SERIES_NUM_RE.finditer(text or ""):
        value = int(m.group(1))
        if 10 <= value <= 99:
            out.add(str(value))
    return out


def _series_conflict(title: str, cand: str) -> bool:
    """Note 50 ≠ Note 60: у телефонов номер серии — идентичность модели.

    Сравниваются наборы чисел 10..99: если оба набора непусты и не
    пересекаются, это разные серии. Общее число (совпавшая модель или
    совпавшая память «12/256») конфликт снимает.
    """
    if not (_PHONE_RE.search(title or "") and _PHONE_RE.search(cand or "")):
        return False
    a, b = _series_nums(title), _series_nums(cand)
    return bool(a and b and not (a & b))


# ---------- Волна 10 (kurtki): капюшон, год модели, вариант модели ----------
_HOOD_ABSENT_RE = re.compile(r"без\s+капюшон|without\s+(?:a\s+)?hood", re.I)
_HOOD_PRESENT_RE = re.compile(r"капюшон|hooded|with\s+hood", re.I)


def _hood_state(text: str) -> int:
    """Капюшон куртки: 1 — есть, 0 — нет («без капюшона»), -1 — не указан."""
    t = text or ""
    if _HOOD_ABSENT_RE.search(t):
        return 0
    if _HOOD_PRESENT_RE.search(t):
        return 1
    return -1


def _hood_conflict(title: str, cand: str) -> bool:
    """Куртка с капюшоном ≠ без капюшона — разные SKU (только куртки).

    Симметрично: конфликт, только если капюшон явно назван у обеих сторон.
    """
    if not (strategies.classify(title=title or "") == "kurtki"
            or strategies.classify(title=cand or "") == "kurtki"):
        return False
    a, b = _hood_state(title), _hood_state(cand)
    return bool(a >= 0 and b >= 0 and a != b)


_KURTKI_YEAR_RE = re.compile(r"(?<![\d.,])((?:19|20)\d{2}|[89]\d)(?![\d])")


def _kurtki_years(text: str) -> set[str]:
    """Год/серия модели куртки: «1996», «92» → 1992."""
    out: set[str] = set()
    for m in _KURTKI_YEAR_RE.finditer(text or ""):
        v = m.group(1)
        if len(v) == 2:
            v = "19" + v
        out.add(v)
    return out


def _kurtki_year_conflict(title: str, cand: str) -> bool:
    """Nuptse 1996 Retro ≠ Nuptse 92 Low-Fi Hi-Tek: разные год-версии модели.

    Только для курток: 2-значные 80..99 и 4-значные 19xx/20xx — это модельные
    годы (92 ≡ 1992), а не размер/объём. Если у обеих сторон такой год есть
    и он разный — другой товар.
    """
    if not (strategies.classify(title=title or "") == "kurtki"
            or strategies.classify(title=cand or "") == "kurtki"):
        return False
    a, b = _kurtki_years(title), _kurtki_years(cand)
    return bool(a and b and not (a & b))


# Варианты моделей курток: если у одной стороны назван «бомбер», а у другой
# нет (или другой вариант), это другой SKU той же модели (McMurdo Bomber ≠
# McMurdo Parka). Проверка только когда у сторон совпал модельный токен.
_KURTKI_VARIANT_RE = re.compile(r"\b(bomber|бомбер|парка|parka|жилет|vest)\b", re.I)


def _kurtki_variants(text: str) -> set[str]:
    out: set[str] = set()
    for m in _KURTKI_VARIANT_RE.finditer(text or ""):
        w = m.group(1).lower()
        out.add("bomber" if w in ("bomber", "бомбер") else
                "parka" if w in ("парка", "parka") else "vest")
    return out


def _kurtki_variant_conflict(title: str, cand: str) -> bool:
    """McMurdo Bomber ≠ McMurdo Parka — разные варианты одной модели."""
    if not (strategies.classify(title=title or "") == "kurtki"
            or strategies.classify(title=cand or "") == "kurtki"):
        return False
    a, b = _kurtki_variants(title), _kurtki_variants(cand)
    return bool(a and b and not (a & b))


_WORD_SPLIT_RE = re.compile(r"[^0-9a-zа-я]+")

_YEAR_RE = re.compile(r"(?<!\d)(20[12]\d)(?!\d)")


def _model_year_conflict(title: str, cand: str) -> bool:
    """Год-версия модели в названии (2024/2025/2026): если у обеих сторон год
    указан и он разный — это другое поколение (живые тесты 17.12.2026:
    Honor MagicBook X16 2026 ≡ Avito Honor MagicBook X16 2024)."""
    cat = strategies.classify(title=title or "")
    if cat == "generic":
        cat = strategies.classify(title=cand or "")
    if cat not in ("noutbuki", "smartfony", "naushniki", "pylesosy"):
        return False
    a = set(_YEAR_RE.findall(title or ""))
    b = set(_YEAR_RE.findall(cand or ""))
    return bool(a and b and not (a & b))


def _norm_words(text: str) -> str:
    """Нормализованная строка с пробелами по краям: lower, ё→е, разделители → пробел.

    Нужна для матчинга ловушек ЦЕЛЫМИ СЛОВАМИ: подстрочный поиск ловил
    «неактивированный» по «активированный» и «аналоговый» по «аналог».
    """
    t = (text or "").lower().replace("ё", "е")
    return " " + " ".join(_WORD_SPLIT_RE.sub(" ", t).split()) + " "


def _trap_hit(norm: str, pattern: str) -> bool:
    """Ловушка сработала: фраза найдена целыми словами и не отрицается.

    norm — уже нормализованный текст (_norm_words). Отрицание «не …»/«без …»
    непосредственно перед фразой («не активированный», «без уценки») ловушку
    не поднимает.
    """
    p = _norm_words(pattern).strip()
    if not p:
        return False
    needle = " " + p + " "
    i = norm.find(needle)
    while i != -1:
        prefix = norm[:i].rstrip()
        if not (prefix.endswith(" не") or prefix.endswith(" без")):
            return True
        i = norm.find(needle, i + 1)
    return False


_REPLICA_PATTERNS = ("по мотивам", "реплика", "replica", "копия бренда", "копия")


def _replica_side(cand: str, title: str) -> bool:
    """Реплика заявлена в кандидате и НЕ заявлена в источнике → другой товар.

    Ограничение: «копия» проверяется целыми словами и не срабатывает на
    «копировальная»/«копия карты» из-за границ слов в _trap_hit.
    """
    nt, nc = _norm_words(title), _norm_words(cand)
    for p in _REPLICA_PATTERNS:
        if _trap_hit(nc, p) and not _trap_hit(nt, p):
            return True
    return False


def _category_gate(title: str, cand: str) -> bool:
    """True → «разное»: категорийная ловушка (состояние/реплика/аксессуар)
    сработала на кандидате, а не на источнике. Паттерны — ТОЛЬКО из YAML
    (trap_patterns категории + глобальный предикат аксессуара); generic-фолбэк
    — DEFAULT_STRATEGY (пустые списки = gate выключен).

    Матчинг — по границам слов (_trap_hit), т.к. подстрока давала ложные
    different на «неактивированный»/«аналоговый».
    """
    key = strategies.classify(title=title or "")
    if key == "generic":
        key = strategies.classify(title=cand or "")
    s = strategies.get(key)
    nt = _norm_words(title)
    nc = _norm_words(cand)
    for p in s.get("trap_patterns") or []:
        if _trap_hit(nc, p) and not _trap_hit(nt, p):
            return True
    # Волна 38: тот же кросс-слой аксессуара, что и у is_source_accessory
    # (strategies + _extra_accessory_hit «пленк*» в первых 3 словах).
    # strategies.is_accessory требует «плёнка для», а кандидаты Ozon/Авито
    # пишут «Пленка Hydrogel Galaxy A54» без предлога (golden g031) —
    # головной аксессуар проходил как «тот же товар».
    if is_accessory(cand or ""):
        return True
    # Глобальная ловушка «реплика» (волна 6A): YAML-паттерны есть не у всех
    # категорий, а «по мотивам Versace Eros» — заведомо не тот товар, даже
    # когда сам бренд/модель повторены дословно.
    if _replica_side(cand, title):
        return True
    return False


def _similar(title: str, cand: str, cand_brand: str = "",
             src_spec_text: str = "") -> bool:
    """Покатегорийный фильтр «тот же товар» (precision-ориентированный).

    Порядок гейтов — от самых дешёвых детерминированных к мягким:
    1) категорийные ловушки (состояние/реплика/аксессуар, YAML) → разное;
    2) конфликт объёмов памяти;
    3) бренд (с алиасами линеек из YAML; если бренд источника не определён —
       решение по модели);
    4) диагональ;
    5) ТОЧНОЕ совпадение модельного индекса → same (мягкая is_similar, режущая
       модификаторы «Mini-LED»/«pro», здесь не применяется — она давала ложные
       отказы на ТВ/пылесосах с идентичной моделью);
    6) без точного совпадения модели — is_similar + строгая проверка названия.
    """
    # 1. категорийные ловушки (состояние/реплика/аксессуар кандидата)
    if _category_gate(title, cand):
        return False
    # 1а. волна 8A: регион смартфона — предупреждение, НЕ отказ.
    rt = _region_level(title)
    rc = _region_level(cand)
    if rt and rc and rt != rc:
        _register_warning(f"разные регионы ({rt.capitalize()}/{rc.capitalize()})")
    # 1б. разные классы изделий (куртка vs брюки) — заведомо другой товар;
    # синонимы одного класса (куртка/пуховик/jacket) сюда не попадают.
    if _type_conflict(title, cand):
        return False
    # 1в. разные формы косметики (крем vs сыворотка) — тоже другой товар.
    if _form_conflict(title, cand):
        return False
    # 1г. разные линейки косметики (Hyalu vs Cicaplast) и подлинейки
    # («Olay Regenerist» vs «Olay Regenerist Micro Sculpting») — решение
    # владельца: это разные товары.
    if _line_conflict(title, cand) or _tail_extension(title, cand):
        return False
    # 1г. бренд-фланкер (CK One ≠ CK All) — вариант названия бренда = другой товар.
    # Волна 8A: короткие ключевые слова после брендового префикса «CK» различают
    # отдельные парфюмерные SKU Calvin Klein (One, All, Be, Free).
    if _brand_flanker_conflict(title, cand):
        return False
    # 17.12.2026 (живые тесты): год-версия модели (Honor MagicBook X16 2026 ≠
    # X16 2024; OnePlus 15 2025 ≠ 2024) — разные поколения одного названия.
    if _model_year_conflict(title, cand):
        return False
    # 1д. разный объём/вес косметики (100 мл vs 250 мл) — другой SKU.
    if _volume_conflict(title, cand):
        return False
    # 1д. набор/комплект ≠ одиночная единица — разное количество (волна 8A).
    if _pack_conflict(title, cand):
        return False
    # 1д2. разные дюймы/диаметр/мощность — другой SKU (22.12.2026).
    if _dim_conflict(title, cand):
        return False
    # 1е. разная концентрация парфюма (EDP vs EDT) — другой SKU (волна 6A).
    if _conc_conflict(title, cand):
        return False
    # 1ж. тот же базовый код, другая цветовая версия (NF0A5GJF-KX7 vs -BRI).
    if _code_conflict(title, cand):
        return False
    # 1и. артикул с точками (1.198-053.0) у обеих сторон и он разный — другой SKU.
    if _article_conflict(title, cand):
        return False
    # 1з. фланкер аромата (Eros → Eros Energy/Flame) — другой парфюм.
    if _flanker_conflict(title, cand):
        return False
    full = " ".join(x for x in (title, src_spec_text) if x)
    # 1д3. волна 38: явные конфликты атрибутов (search_spec.query_conflict —
    # диагональ/ёмкость/частота/пол/возраст/4K/семейства; та же функция, что
    # фильтрует поиск в bot.py, без дублирования логики). «телевизор 55 4k»
    # vs «Телевизор 50 4K» (golden g026) проходили: у _similar не было
    # гейта диагоналей БЕЗ единиц измерения (size_tokens требует дюйм/").
    if search_spec.query_conflict(full, cand):
        return False
    # 2. объёмы памяти (конфликт явных параметров — другая конфигурация)
    if not _mem_compatible(mem_tokens(full), cand):
        return False
    # 2а. жёсткий гейт конфигурации (волна 4F, решение владельца 15.12):
    # диагональ, CPU, ОЗУ и накопитель ноутбука, температурный вариант обуви —
    # расхождение при указанном параметре у обеих сторон = другой товар.
    if _hard_conflicts(full, cand):
        return False
    # 2б. ОЗУ телефона как жёсткий параметр (волна 7): «4/128 ГБ» ≠ «6/128 ГБ».
    if _ram_conflict(full, cand):
        return False
    # 2б2. накопитель из пары «ОЗУ/накопитель» (волна 38): «8/128» ≠ «8/256»,
    # «16/512» ≠ «16/1024» — RAM совпадает и спасает _mem_compatible,
    # а накопитель — другой SKU.
    if _storage_pair_conflict(full, cand):
        return False
    # 3. бренд: если источник заявляет бренд (латиницей), кандидат обязан
    # его содержать (в названии или в поле brand). Кириллические бренды и
    # нерознанные линейки (vivobook→asus) — через алиасы YAML / LLM.
    bt = brand_tokens(full)
    mt = model_tokens(title)
    cmt = model_tokens(cand)
    tv = _tv_like(title)
    if bt and not (bool(bt & brand_tokens(cand))
                   or bool(bt & brand_tokens(cand_brand))):
        # Волна D win3: бренд не совпал, но точный модельный код идентичен —
        # гейт пропускаем (warning), шаг 5 вернёт same. Иначе честная пара
        # «43NU800B6LC у источника без бренда» ↔ «LG 43NU800B6LC» отсекалась
        # брендом. Зеркало исключения — kupl-research/golden/harness.py.
        _code_same = bool(mt & cmt) or (
            tv and mt and bool(_model_cores(mt, tv) & _model_cores(cmt, tv)))
        # Волна 29 (fix 4): у кандидата бренда нет вовсе — Ozon/Avito/YM
        # держат бренд в поле или не пишут его в тайтле (2975/3006/3032
        # передают cand_brand=""), и модельных токенов у обеих сторон нет
        # («Dell XPS 13 9310» ↔ «XPS 13 9310 ноутбук 13.3»). Тогда бренд не
        # аргумент «другой товар»: решение по содержательной части названия —
        # все значимые слова и все числа источника должны быть в кандидате.
        if not _code_same and not (mt or cmt) \
                and not brand_tokens(cand) and not brand_tokens(cand_brand):
            sig = _sig_words(_syn_normalize(_strip_parens(title))) - _GATE_SKIP
            cl = _syn_normalize(_strip_parens(cand)).lower()
            # Бренд-хвост источника кандидат вправе не повторять (Ozon/YM
            # держат бренд в поле): «Dell XPS 13 9310» ↔ «XPS 13 9310 …».
            sig = {w for w in sig if w != _head_latin(title)}
            nums = set(re.findall(r"\d+(?:[.,]\d+)?", title or ""))
            # Волна 38 (minor a): числа — целыми токенами, иначе «15»
            # находилось внутри «150»/«15.6» и бренд-эскейп пропускал
            # ложные пары. Слово-корни (_stem) — как раньше (подстрока).
            if (sig or nums) and all(_stem(w) in cl for w in sig) \
                    and all(_num_boundary_in(n, cl) for n in nums):
                _code_same = True
        if _code_same:
            _register_warning("бренд не совпал, но модельный код идентичен")
        else:
            return False
    # 4. модель и диагональ (модель — из названия; диагональ ТВ — отдельно)
    model_match = bool(mt & cmt)
    if not model_match and tv and mt:
        model_match = bool(_model_cores(mt, tv) & _model_cores(cmt, tv))
    # 4в. волна 8: длинные модельные коды у обеих сторон и они разные —
    # короткое общее («85s») не делает это тем же товаром. Волна 9: у ТВ
    # ведущая диагональ из кода вырезается («55QNED82A6B» ≡ «55 QNED82A6B»).
    # Волна 38: tv-контекст берётся с ЛЮБОЙ стороны (golden g152: у источника
    # «LG 48OLED83» слова «телевизор» нет, а региональный суффикс LA — версия
    # того же кода).
    _tv_any = tv or _tv_like(cand)
    if model_match and _long_code_conflict(
            _model_cores(mt, _tv_any) if _tv_any else mt,
            _model_cores(cmt, _tv_any) if _tv_any else cmt):
        model_match = False
    # 4г. волна 38: региональный суффикс длинного кода ТВ (48OLED83 ≡
    # 48OLED83LA) — и БЕЗ слова «телевизор» в тайтле: если у обеих сторон
    # есть длинный кодовый токен (≥8, с цифрой) и ОДИНАКОВЫЕ после среза
    # ТОЛЬКО регионального суффикса — это та же модель (golden g152).
    # Ведущую диагональ НЕ срезаем: у ноутбуков первые цифры — часть кода
    # (wave9: «82XM0116IN» ≠ «XM0116IN»). ПОСЛЕ 4в: 4в режет сырые коды,
    # это спасение — срез региона (иначе 4в отменял бы).
    if not model_match and mt and cmt:
        def _region_cut(tokens):
            return {(_TV_REGION_RE.sub("", t) or t)
                    for t in tokens if len(t) >= 8
                    and any(ch.isdigit() for ch in t)}
        _rc_t, _rc_c = _region_cut(mt), _region_cut(cmt)
        if _rc_t and _rc_c and (_rc_t & _rc_c):
            model_match = True
            _register_warning("код модели совпал после среза региона")
    st = size_tokens(title, tv)
    if st:
        cs = size_tokens(cand, tv)
        if cs and not (st & cs):
            return False
    # 4а. буквенные серии ТВ: «Xiaomi TV S Mini LED» ≠ «TV X Mini LED» —
    # в ТВ-названиях одиночная буква после TV это имя линейки, а остальные
    # значимые слова («mini», «led») у серий общие, и мягкий гейт их путал.
    if tv or _tv_like(cand):
        sl_t, sl_c = _series_letters(title), _series_letters(cand)
        if sl_t and sl_c and not (sl_t & sl_c):
            return False
    # 4б. ТВ-модель с ведущей диагональю («55U7S» ≡ «U7S 55″») уже покрыта
    # шагом 4 через _model_cores; дублировать не нужно.
    # 4b. вариант-модификаторы (pro/plus/ultra/max…) — асимметрия = другая модель.
    # Только для КОРОТКИХ модельных кодов (S40 vs S40 Pro): у длинного уникального
    # индекса (VS20B75ADR5 ≡ «Jet 75B pro VS20B75ADR5») «pro» — маркетинг, не вариант.
    # Волна 38: если модельных токенов нет У ОБЕИХ сторон (RTX 4070 vs Ti —
    # «rtx4070»tech-фильтр, кода в токенах нет), асимметрия модификатора —
    # единственный различитель, гейт применяется и без mt (golden g004).
    if ((mt and min(len(x) for x in mt) <= 8) or (not mt and not cmt)) \
            and _modifier_conflict(title, cand):
        return False
    # 4b2. сетевое поколение как маркер варианта (волна 38): «Galaxy A15 5G»
    # ≠ «Galaxy A15» — другой SKU (golden g248). Однобокое указание не
    # конфликтует (кандидат без 5G — обычная потеря площадки).
    if _net_gen_conflict(full, cand):
        return False
    # 4c. цвет как SKU/идентичность: для категорий с color_affects_identity
    # (кроссовки/куртки) разные цвета — разные модели (правило из YAML).
    key = strategies.classify(title=title or "")
    s = strategies.get(key)
    if s.get("color_affects_identity") and _color_cores(title) and _color_cores(cand):
        if _color_cores(title) != _color_cores(cand):
            return False
    # 4d. волна 9 (матрица параметров 16.12): состояние товара, тип панели ТВ
    # и комплектация «N в 1» — разные SKU. Правила симметричные (см. их
    # определения): однобокое указание параметра отказом не считается.
    # Волна 8A: пол парфюмерии = идентичность товара (разные товары).
    # Волна 10 (kurtki): капюшон, год-версия модели, вариант (бомбер/парка).
    if (_state_conflict(title, cand) or _panel_conflict(title, cand)
            or _kit_conflict(title, cand) or _shade_conflict(title, cand)
            or _series_conflict(title, cand) or _mini_conflict(title, cand)
            or _gender_conflict(title, cand)
            or _hood_conflict(title, cand)
            or _kurtki_year_conflict(title, cand)
            or _kurtki_variant_conflict(title, cand)):
        return False
    # 5. точное совпадение модельного индекса — сильнейший сигнал «same»
    if model_match:
        return True
    # 5b. у источника ЕСТЬ модель, а кандидат несёт ДРУГУЮ модель — другой
    # товар. Если у кандидата модели нет вовсе (частая потеря на Ozon/ЯМ),
    # 23.12.2026 (W10): допускаем совпадение только при общем бренде и
    # повторении всех остальных значимых слов названия (модель вычтена).
    if mt:
        if cmt:
            return False
        if not (bt and (bt & (brand_tokens(cand)
                              | brand_tokens(cand_brand)))):
            return False
        if not _modelless_title_match(title, cand, mt):
            return False
        return True
    # 6. модели у источника нет — мягкая проверка названия
    try:
        if not _soft_similar(title, cand):
            return False
    except Exception:
        return False
    # 6а. русские служебные слова источника (цветовой код в скобках, пол,
    # маркетинг) кандидат повторять не обязан — их снимаем ДО строгого гейта.
    if not _strict_title_match(title, cand):
        return False
    return True


def _mem_unit(u: str | None) -> str:
    u = (u or "gb").lower().replace("ё", "е")
    if u in ("tb", "тб", "t", "т"):
        return "ТБ"
    return "ГБ"


def _mem_line(txt: str) -> str:
    """Строка «память …» для шапки: RAM/накопитель подписаны и не путаются,
    ТБ не превращается в «2 ГБ», видеопамять GPU не считается памятью товара."""
    t = txt or ""
    # выкинуть видеопамять GPU: «RTX 5090 для ноутбуков (24 Гб)»
    def _drop_gpu(m):
        s = m.group(0)
        pre = t[max(0, m.start() - 80):m.start()].lower()
        if re.search(r"rtx|gtx|geforce|radeon|видеокарт|видеопамят|vram|\bgpu\b", pre):
            return " "
        return s
    t = re.sub(r"(?i)\(\s*\d{1,2}\s*(?:gb|гб|g|г)\s*\)", _drop_gpu, t)
    def _fmt_mem(n: str, u: str) -> str:
        try:
            iv = int(n)
        except ValueError:
            return f"{n} {u}"
        if u == "ГБ" and iv >= 1024 and iv % 1024 == 0:
            return f"{iv // 1024} ТБ"
        return f"{iv} {u}"

    ram = sto = None
    for rx in (
        re.compile(r"(?i)(\d{1,3})\s*(gb|гб|g|г)?\s*(?:ram|озу|оперативн\w*)\b"),
        re.compile(r"(?i)\b(?:ram|озу|оперативн\w*)\b[^0-9]{0,12}(\d{1,3})\s*(gb|гб|g|г)?"),
    ):
        m = rx.search(t)
        if m:
            ram = (m.group(1), _mem_unit(m.group(2)))
            break
    for rx in (
        re.compile(r"(?i)(\d{1,4})\s*(gb|гб|tb|тб)\s*(?:ssd|hdd|emmc|накопител\w*|rom)\b"),
        re.compile(r"(?i)\b(?:ssd|hdd|emmc|накопител\w*|пзу|rom)\b[^0-9]{0,12}(\d{1,4})\s*(gb|гб|tb|тб)\b"),
        re.compile(r"(?i)встроенн\w*\s+памят\w*[^0-9]{0,12}(\d{1,4})\s*(gb|гб|tb|тб)\b"),
    ):
        m = rx.search(t)
        if m:
            sto = (m.group(1), _mem_unit(m.group(2)))
            break
    if not ram and not sto:
        # 17.12.2026: пара «12/256 ГБ» — только с явной единицей, иначе
        # «12/24 В» (отопитель), «205/55 R16» (шины), «60+60 таблеток»,
        # «iPhone 13/14» превращались в «память 205 ГБ (RAM)».
        m = re.search(r"(?i)(\d{1,3})\s*[/+]\s*(\d{1,4})\s*(gb|гб|tb|тб)\b", t)
        if m:
            n1, n2 = int(m.group(1)), int(m.group(2))
            u = _mem_unit(m.group(3))
            scale = 1024 if u == "ТБ" else 1
            if n1 <= 64 and 16 <= n2 * scale and n2 > n1:
                return f"память {n1} {u} (RAM) + {n2} {u} (накопитель)"
        # «HONOR Play20с 4+64» — пара без единиц, только у устройств и с
        # правдоподобными границами (RAM 2–32, накопитель 32+).
        if re.search(r"(?i)смартфон|телефон|планшет|ноутбук|нетбук|моноблок|"
                     r"компьютер|телевизор|\bтв\b", t):
            m = re.search(r"(?i)\b(\d{1,2})\s*[+/]\s*(\d{2,4})\b", t)
            if m:
                n1, n2 = int(m.group(1)), int(m.group(2))
                if 2 <= n1 <= 32 and 32 <= n2 <= 4096 and n2 > n1:
                    return f"память {n1} ГБ (RAM) + {n2} ГБ (накопитель)"
        vals = []
        for m in re.finditer(r"(?i)(\d{1,4})\s*(gb|гб|tb|тб)", t):
            n = int(m.group(1))
            u = _mem_unit(m.group(2))
            norm = n * 1024 if u == "ТБ" else n
            if 1 <= norm <= 4096:
                vals.append((norm, n, u))
        if len(vals) == 1:
            _norm, n, u = vals[0]
            line = f"память {_fmt_mem(str(n), u)}"
            if re.search(r"(?i)ssd|hdd|флеш|накопител|пзу|\brom\b", t):
                line += " (накопитель)"
            return line
        if len(vals) >= 2:
            vals.sort()
            ram = (str(vals[0][1]), vals[0][2])
            sto = (str(vals[-1][1]), vals[-1][2])
    if ram and sto:
        return (f"память {_fmt_mem(*ram)} (RAM) + "
                f"{_fmt_mem(*sto)} (накопитель)")
    if ram:
        return f"память {_fmt_mem(*ram)} (RAM)"
    if sto:
        return f"память {_fmt_mem(*sto)} (накопитель)"
    return ""


def spec_line(title: str, extra: str = "", warnings: list[str] | None = None) -> str:
    """Одна строка «что понял из карточки» для шапки сравнения.

    Даёт владельцу прозрачную структуру: по каким параметрам ищем.
    Optional `warnings` — список замечаний (разные регионы, пол и т.п.).
    """
    txt = " ".join(x for x in (title, extra) if x)
    mt = model_tokens(title)
    st = size_tokens(title)
    mem_line = _mem_line(txt)
    parts: list[str] = []
    if mt:
        parts.append("модель " + ", ".join(sorted(mt)))
    if st:
        parts.append("диагональ " + ", ".join(sorted(st, key=int)) + "″")
    if mem_line:
        parts.append(mem_line)
    if parts:
        line = "Сравнение по: " + " · ".join(parts)
    else:
        line = "Модели в карточке нет — сравнение по характеристикам и названию"
    if warnings:
        line += "  ⚠ " + "; ".join(warnings)
    return line


def _median(prices: list[int]) -> int | None:
    sp = sorted(prices)
    if not sp:
        return None
    n = len(sp)
    return sp[n // 2] if n % 2 else (sp[n // 2 - 1] + sp[n // 2]) // 2


# Сколько лучших предложений площадки показывать в сравнении (топ-1 + строки
# «ещё варианты»). Не хардкод в сценариях — bot.py берёт top из результата.
TOP_PER_PLATFORM = 3

# Волна 4E (аудит C): алерт о мёртвом токене WB не должен приходить админу на
# каждый запрос. Интервал — config.WB_TOKEN_ALERT_GAP_S (env, по умолчанию
# 30 мин): log.warning пишется всегда, в Telegram уходит не чаще интервала.
_last_token_alert = 0.0

# Волна 5A: честный сигнал о недоступном Яндекс Маркете. Пустая выдача поиска
# или YandexError → log.warning «ЯМ: нет выдачи (проверь куки/релей)», но НЕ
# чаще одного раза в config.YANDEX_STALE_ALERT_S секунд (тот же образец
# троттлинга, что у _last_token_alert выше). Текст пользователю НЕ показывается:
# блок ЯМ в сравнении просто остаётся пустым, как и раньше.
_last_ym_alert = 0.0

# Волна 8A: предупреждения о расхождениях параметров (регион смартфонов).
# Заполняется в _similar(), читается через matching_warnings() и очищается.
# Волна A (H1, 24.12.2026): per-compare список через ContextVar — два
# конкурентных сравнения больше не делят и не очищают один глобальный
# список (паттерн _review_var из verdict.py). Без контекста — фолбэк
# _match_warnings (старая семантика, как в тестах/служебных вызовах).
_match_warnings: list[str] = []
_match_warnings_var: ContextVar[list[str] | None] = ContextVar(
    "kupl_match_warnings", default=None)


def matching_warnings() -> list[str]:
    """Прочитать и очистить предупреждения мэтчинга текущего сравнения."""
    s = _match_warnings_var.get()
    lst = _match_warnings if s is None else s
    out = list(lst)
    lst.clear()
    return out


def _register_warning(warning: str) -> None:
    """Добавить предупреждение к результатам текущего сравнения."""
    s = _match_warnings_var.get()
    lst = _match_warnings if s is None else s
    if warning not in lst:
        lst.append(warning)


def _ym_unavailable_alert() -> None:
    global _last_ym_alert
    now = time.monotonic()
    if now - _last_ym_alert >= config.YANDEX_STALE_ALERT_S:
        _last_ym_alert = now
        log.warning("ЯМ: нет выдачи (проверь куки/релей)")


def _num_or_none(v) -> float | None:
    """Число из поля rating/reviews («4,8», «1 234», 0) или None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().lower().replace(",", ".").replace("\u00a0", "")
    s = s.replace(" ", "")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def _offer_rank_key(price, obj) -> tuple:
    """Ключ сортировки офферов: цена + мягкий бонус за отзывы/рейтинг.

    23.12.2026 (W9): _finish ранжировал только ценой. Теперь лот с явным
    «0 отзывов» не выигрывает у проверенного в пределах ~5% цены, а рейтинг
    ≥4.5 / <3.5 сдвигает оценку на −2% / +2%. Это не фильтр: при заметной
    разнице цен выбор по-прежнему за ценой.
    """
    if price is None:
        return (1, 0.0, 0)
    p = float(price)
    mult = 1.0
    if isinstance(obj, dict):
        rev = _num_or_none(obj.get("reviews"))
        if rev is not None and rev <= 0:
            mult += 0.05
        rat = _num_or_none(obj.get("rating"))
        if rat is not None and rat > 0:
            if rat >= 4.5:
                mult -= 0.02
            elif rat < 3.5:
                mult += 0.02
    return (0, p * mult, int(price))


def _finish(platform: str, label: str,
            matches: list[tuple[int | None, dict]],
            title_key: str = "title") -> dict | None:
    """Собрать лучшее предложение площадки из (цена, объект)-пар.

    Цена может быть None (оффер без цены) — такие офферы НЕ выбрасываются:
    сортировка ставит цены первыми, None — в конец; медиана/минимум/
    suspicious считаются только по ценам; count — по всем офферам,
    count_priced — только с ценой.

    Кроме лучшего (по _offer_rank_key: цена + мягкий бонус за отзывы/рейтинг)
    возвращает top — до TOP_PER_PLATFORM лучших предложений (без дублей по
    номеру в URL и по паре цена+название), каждое со своим флагом suspicious
    (цена ниже половины медианы похожих).
    """
    if not matches:
        return None
    matches.sort(key=lambda x: _offer_rank_key(x[0], x[1]))
    priced = [p for p, _ in matches if p is not None]
    price_u = priced[0] if priced else None
    best = next((obj for p, obj in matches if p is not None),
                matches[0][1])
    med = _median(priced)
    top: list[dict] = []
    # Дедуп одного и того же товара на площадке: уже отсортировано по цене →
    # первый (дешевле) остаётся, дороже-при-равном-ключе отбрасывается. Ключи:
    # номер в URL / id-карточки (root/matchId) и нормализованный тайтл БЕЗ цвета.
    seen_num: set[str] = set()
    seen_title: set[str] = set()
    for p, obj in matches:
        t = str(obj.get(title_key) or "").strip()
        u = obj.get("url") or ""
        num = _url_num(u) or str(obj.get("id") or obj.get("matchId")
                              or obj.get("root") or "").strip()
        norm_t = _norm_title_no_color(t)
        if num and num in seen_num:
            continue
        if norm_t and norm_t in seen_title:
            continue
        if num:
            seen_num.add(num)
        if norm_t:
            seen_title.add(norm_t)
        top_item = {
            "price_u": p,
            "title": t,
            "url": u,
            "no_price": p is None,
            "suspicious": bool(med and p is not None and p * 2 < med),
        }
        top_item.update(_offer_extra(obj))
        top.append(top_item)
        if len(top) >= TOP_PER_PLATFORM:
            break
    item = {
        "platform": platform,
        "label": label,
        "price_u": price_u,
        "median_u": med,
        "count": len(matches),
        "count_priced": len(priced),
        "suspicious": bool(med and price_u is not None and price_u * 2 < med),
        "title": best.get(title_key) or "",
        "url": best.get("url") or "",
        "top": top,
    }
    item.update(_offer_extra(best))
    return item


def _offer_extra(obj: dict) -> dict:
    """Доставка/кешбэк/продавец из оффера площадки, если они есть (P1).
    Ничего не выдумываем: отсутствующие поля не добавляются."""
    if not isinstance(obj, dict):
        return {}
    out: dict = {}
    for k in ("delivery_u", "delivery_days", "delivery_text", "card_price_u",
              "wallet_price_u", "seller", "rating", "reviews", "old_price_u"):
        v = obj.get(k)
        if v is not None and v != "":
            out[k] = v
    if "delivery_text" not in out:
        d = obj.get("delivery")
        if isinstance(d, str) and d.strip():
            out["delivery_text"] = d.strip()
    if "delivery_text" not in out and obj.get("has_delivery"):
        out["delivery_text"] = "есть доставка"
    if "rating" not in out and obj.get("seller_rating") is not None:
        out["rating"] = obj.get("seller_rating")
    if "seller" not in out and obj.get("shop"):
        out["seller"] = obj.get("shop")
    if "reviews" not in out:
        for k in ("reviews_text", "rating_count", "seller_reviews"):
            v = obj.get(k)
            if v not in (None, ""):
                out["reviews"] = v
                break
    return out


def _url_num(url: str) -> str:
    m = re.search(r"(\d{6,})", url or "")
    return m.group(1) if m else ""


def _norm_title_no_color(title: str) -> str:
    """Нормализованный тайтл БЕЗ цветовых слов (для дедупа: «S24 белый» ≡
    «S24 чёрный» — один товар, разные SKU-варианты)."""
    if not title:
        return ""
    words = [w for w in re.findall(r"[a-zа-яё0-9]+",
                                    title.lower().replace("ё", "е"))
             if w not in _COLOR_CANON]
    return re.sub(r"\s+", " ", " ".join(words)).strip()


def _inject_source(matches: list[tuple[int, dict]], source: dict | None,
                   platform: str) -> list[tuple[int, dict]]:
    """Добавить цену исходной карточки в матчи своей площадки (без дублей)."""
    if not source or source.get("platform") != platform:
        return matches
    price = source.get("price_u")
    if not price:
        return matches
    url = source.get("url") or ""
    src_num = _url_num(url)
    for i, (p, obj) in enumerate(matches):
        obj_url = obj.get("url") or ""
        if url and (obj_url == url or (src_num and _url_num(obj_url) == src_num)):
            # Поиск нашёл ту же самую карточку: верим свежей цене из карточки,
            # а не кэшу поиска (иначе ссылка та же, а цена другая —
            # жалоба владельца 12.12.2026 «предложил мою же ссылку»).
            matches = list(matches)
            matches[i] = (int(price), obj)
            return matches
    # 17.12.2026 (живые тесты): если поиск НЕ нашёл карточку пользователя по
    # URL/SKU — добавляем её саму, а не помечаем «исходной» случайный оффер
    # с той же ценой (так «исходной карточкой» становился другой цвет/SKU:
    # JBL Live Beam 4 синие → серебристые 6259618987).
    matches = list(matches)
    matches.append((int(price), {
        "title": source.get("title") or "",
        "url": url,
    }))
    return matches


def _is_source(item: dict, source: dict | None, platform: str) -> bool:
    """Лучшее предложение площадки — сама исходная карточка?"""
    if not source or source.get("platform") != platform:
        return False
    src_url = source.get("url") or ""
    it_url = item.get("url") or ""
    if src_url and it_url:
        if it_url == src_url:
            return True
        a, b = _url_num(it_url), _url_num(src_url)
        if a and b:
            return a == b
        return False
    # URL нет у одной из сторон — только тогда сравниваем по цене.
    return bool(source.get("price_u")
                and item.get("price_u") == source["price_u"])


def _mark_source(item: dict | None, source: dict | None,
                 platform: str) -> dict | None:
    """Пометить is_source на уровне площадки и на каждом предложении топа.
    Исходная карточка (цена пользователя) не может быть «подозрительно
    дешевой»/фейком — флаг suspicious на ней снимаем (17.12.2026: свой
    товар помечался «возможно копия» из-за медианы чужих лотов)."""
    if not item:
        return None
    item["is_source"] = _is_source(item, source, platform)
    if item["is_source"]:
        item["suspicious"] = False
    for t in item.get("top") or []:
        t["is_source"] = _is_source(t, source, platform)
        if t["is_source"]:
            t["suspicious"] = False
    return item


# ---------------- P1/P2 (22.12.2026): breaker, кэш офферов, параллельный сбор ----------------

# Circuit breaker площадок: N подряд отказов → пауза cooldown сек.
# R2 (22.12.2026): состояния closed → open → half-open. По истечении
# cooldown разрешён ОДИН probe-запрос (half-open): успех → closed
# (fails=0); отказ → open с cooldown*2 (кап 3600 с). Пока probe не
# разрешился, остальные конкурентные запросы ждут (open).
_BREAKER: dict[str, dict] = {}
# Волна A (H1, 24.12.2026): per-compare degraded-список через ContextVar;
# _last_degraded оставлен кросс-контекстным фолбэком — webadmin /health
# читает его из своей задачи (last-writer-wins, как раньше).
_last_degraded: list[str] = []
_last_degraded_var: ContextVar[list[str] | None] = ContextVar(
    "kupl_last_degraded", default=None)


def _set_degraded(degraded) -> None:
    """Зафиксировать degraded-список текущего сравнения: fresh-список в
    ContextVar + in-place копия в кросс-контекстный фолбэк."""
    _last_degraded_var.set([str(x) for x in degraded])
    _last_degraded[:] = [str(x) for x in degraded]
PLATFORMS = ("wb", "ozon", "avito", "yandex")
_BREAKER_COOLDOWN_CAP_S = 3600


def breaker_reset(platform: str | None = None) -> None:
    """Сбросить breaker площадки (или всех). Нужен тестам и админке."""
    if platform:
        _BREAKER.pop(platform, None)
    else:
        _BREAKER.clear()


def _breaker_open(platform: str) -> bool:
    st = _BREAKER.get(platform)
    if not st:
        return False
    ou = float(st.get("open_until") or 0.0)
    if ou:
        if time.monotonic() < ou:
            return True                      # open: ждём cooldown
        # cooldown истёк → half-open: разрешён один probe
        st["open_until"] = 0.0
        st["probe"] = True
        return False
    if st.get("probe"):
        return True                          # probe в полёте — остальные ждут
    return False                             # closed


def _breaker_ok(platform: str) -> None:
    st = _BREAKER.setdefault(platform, {"fails": 0, "open_until": 0.0,
                                         "probe": False, "cooldown": 0.0})
    st["fails"] = 0
    st["open_until"] = 0.0
    st["probe"] = False


def _breaker_fail(platform: str) -> None:
    st = _BREAKER.setdefault(platform, {"fails": 0, "open_until": 0.0,
                                         "probe": False, "cooldown": 0.0})
    st["fails"] = int(st.get("fails", 0)) + 1
    if st["fails"] >= max(1, int(getattr(config, "PLATFORM_BREAKER_FAILS", 3))):
        base = float(getattr(config, "PLATFORM_BREAKER_COOLDOWN_S", 600))
        prev = float(st.get("cooldown") or 0.0)
        if prev > 0 and st.get("probe"):
            # half-open probe провалился → удваиваем cooldown (кап 3600)
            base = min(prev * 2, float(_BREAKER_COOLDOWN_CAP_S))
        st["cooldown"] = base
        st["open_until"] = time.monotonic() + base
        st["probe"] = False


def breaker_status() -> dict:
    """Состояние breaker по площадкам (для /health и дашборда).
    R2: state = closed|open|half-open. READ-ONLY: отображаемое состояние
    вычисляется из probe/fails/open_until БЕЗ мутаций — lazy-переход в
    half-open живёт только в запросном пути (_breaker_open), поэтому
    повторный опрос /health не потребляет единственный probe."""
    now = time.monotonic()
    out: dict = {}
    for p in PLATFORMS:
        st = _BREAKER.get(p) or {}
        ou = float(st.get("open_until") or 0.0)
        probe = bool(st.get("probe"))
        is_open = bool(ou and now < ou)
        if is_open:
            state = "open"
        elif ou:
            # cooldown истёк, probe ещё не захвачен запросом → eligible
            state = "half-open"
        elif probe:
            # probe захвачен, запрос в полёте
            state = "half-open"
        else:
            state = "closed"
        out[p] = {"open": is_open,
                  "state": state,
                  "probe": probe,
                  "fails": int(st.get("fails", 0) or 0),
                  "cooldown_left_s": int(max(0.0, ou - now))}
    return out


def last_degraded() -> list[str]:
    s = _last_degraded_var.get()
    return list(_last_degraded if s is None else s)


def _platform_metric(pname: str, seconds: float, ok: bool) -> None:
    """R3 (22.12.2026): метрика площадки одного сбора офферов →
    stage_timings(offers:<platform>) + platform_metrics (мс). Не бросает."""
    try:
        import store  # noqa: PLC0415
        ms = max(0.0, float(seconds)) * 1000.0
        store.stage_timing_add({f"offers:{pname}": ms}, None, None)
        store.platform_metric_add(pname, ms, ok)
    except Exception:  # noqa: BLE001
        pass


def _offers_cache_key(title: str, source: dict | None, city: str | None) -> str:
    try:
        import semantic  # noqa: PLC0415
        ck = semantic.concept_key((source or {}).get("title") or title)
    except Exception:  # noqa: BLE001
        ck = _norm_title_no_color((source or {}).get("title") or title)
    sig = ""
    if source:
        sig = json.dumps({
            "p": source.get("platform") or "",
            "u": source.get("url") or "",
            "t": source.get("title") or "",
            "pr": source.get("price_u"),
            "par": source.get("params") or "",
        }, ensure_ascii=False, sort_keys=True)
        sig = hashlib.md5(sig.encode("utf-8")).hexdigest()[:10]
    c = (city or "").strip().lower()
    return f"off:{ck}:{c}:{sig}"


def _wb_item_fields(p: dict) -> dict:
    """Доп. поля оффера WB из сырого товара (доставка/рейтинг/продавец)."""
    out: dict = {}
    try:
        d1 = int(p.get("time1") or 0)
        d2 = int(p.get("time2") or 0)
        days = [x for x in (d1, d2) if x > 0]
        if days:
            out["delivery_days"] = min(days)
    except (TypeError, ValueError):
        pass
    if p.get("reviewRating") is not None:
        out["rating"] = p.get("reviewRating")
    elif p.get("rating") is not None:
        out["rating"] = p.get("rating")
    if p.get("feedbacks") is not None:
        out["reviews"] = p.get("feedbacks")
    if p.get("supplier"):
        out["seller"] = p.get("supplier")
    return out


async def _wb_offers(title: str, source: dict | None, src_spec: str,
                     cmp_name: str, label: dict) -> tuple[dict | None, bool, bool]:
    """WB: (item, degraded, wb_bust)."""
    matches: list[tuple[int, dict]] = []
    wb_bust = False
    category_key = "generic"
    if _breaker_open("wb"):
        return None, True, False
    q_wb = query_for(title, platform="wb")
    try:
        prods, _ = await wb_api.search(q_wb)
        category_key = _category_for(prods, title)
        fail_threshold, retries, pause = _wb_retry_cfg(category_key)
        for _ in range(retries):
            if len(prods) > fail_threshold:
                break
            await asyncio.sleep(pause)
            try:
                prods, _ = await wb_api.search(q_wb, force=True)
            except wb_api.WbError:
                break
        category_key = _category_for(prods, title)
        fail_threshold, _, _ = _wb_retry_cfg(category_key)
        if len(prods) <= fail_threshold and category_key != "generic":
            wb_bust = True
        for p in prods:
            price = p.get("salePriceU")
            name = p.get("name") or ""
            if not price or not _similar(cmp_name, name, p.get("brand") or "",
                                         src_spec):
                continue
            obj = {
                "title": name,
                "url": f"https://www.wildberries.ru/catalog/{p.get('id')}/detail.aspx",
                "id": p.get("id"),
                "matchId": p.get("matchId"),
                "root": p.get("root"),
            }
            obj.update(_wb_item_fields(p))
            matches.append((int(price), obj))
        _breaker_ok("wb")
    except wb_api.TokenDead as e:
        # TokenDead — подкласс WbError: без этой ветки глотался общим
        # обработчиком и админ не узнавал о мёртвом токене WB. Поведение
        # пользователя не меняем: сравнение продолжается по другим площадкам.
        # Штатный канал алерта админу — token_daemon.alert_admin, но НЕ на
        # каждый запрос: при мёртвом токене это спам (волна 4E, аудит C).
        # P2: TokenDead breaker'ом НЕ считаем (иначе после 3 отказов
        # перестанут приходить троттлированные алерты).
        global _last_token_alert
        log.warning("cross wb: токен WB мёртв: %s", e)
        _wb_st = _BREAKER.get("wb")
        if _wb_st and _wb_st.get("probe"):
            _wb_st["probe"] = False   # R2: half-open probe разрешён (TokenDead
            # не отказ площадки), чтобы breaker не залип в half-open
        now = time.monotonic()
        if now - _last_token_alert >= config.WB_TOKEN_ALERT_GAP_S:
            _last_token_alert = now
            import token_daemon
            await token_daemon.alert_admin(f"токен WB мёртв: {e}")
        return None, True, False
    except wb_api.WbError as e:
        log.info("cross wb: %s", e)
        _breaker_fail("wb")
        return None, True, False
    except Exception as e:  # noqa: BLE001
        log.info("cross wb: %s", type(e).__name__)
        _breaker_fail("wb")
        return None, True, False
    item = _mark_source(
        _finish("wb", label["wb"], _inject_source(matches, source, "wb")),
        source, "wb")
    if item and item.get("price_u"):
        wd = float(getattr(config, "WB_WALLET_DISCOUNT_PCT", 0) or 0)
        if wd > 0 and not item.get("wallet_price_u"):
            item["wallet_price_u"] = int(round(item["price_u"] * (1 - wd / 100.0)))
    return item, False, wb_bust


async def _ozon_offers(q_oz: str, source: dict | None, src_spec: str,
                       cmp_name: str, label: dict) -> tuple[dict | None, bool]:
    if _breaker_open("ozon"):
        return None, True
    matches: list[tuple[int | None, dict]] = []
    try:
        items = await ozon_api.search(q_oz)
        matches = [(int(it["price_u"]) if it.get("price_u") else None, it)
                   for it in items
                   if _similar(cmp_name, it.get("title") or "", "", src_spec)]
        _breaker_ok("ozon")
    except ozon_api.OzonError as e:
        log.info("cross ozon: %s", e)
        _breaker_fail("ozon")
        return None, True
    except Exception as e:  # noqa: BLE001
        log.info("cross ozon: %s", type(e).__name__)
        _breaker_fail("ozon")
        return None, True
    item = _mark_source(
        _finish("ozon", label["ozon"], _inject_source(matches, source, "ozon")),
        source, "ozon")
    return item, False


async def _avito_offers(q_other: str, source: dict | None, city: str | None,
                        src_spec: str, cmp_name: str,
                        label: dict) -> tuple[dict | None, bool]:
    if _breaker_open("avito"):
        return None, True
    matches: list[tuple[int | None, dict]] = []
    avito_region = "moskva"
    if source and source.get("platform") == "avito" and source.get("url"):
        avito_region = avito_api.region_from_url(source["url"])
    elif city:
        avito_region = city
    try:
        items = await avito_api.search(q_other, 40, region=avito_region)
        matches = [(int(it["price_u"]) if it.get("price_u") else None, it)
                   for it in items
                   if _similar(cmp_name, it.get("title") or "", "", src_spec)]
        _breaker_ok("avito")
    except avito_api.AvitoError as e:
        log.info("cross avito: %s", e)
        _breaker_fail("avito")
        return None, True
    except Exception as e:  # noqa: BLE001
        log.info("cross avito: %s", type(e).__name__)
        _breaker_fail("avito")
        return None, True
    item = _mark_source(
        _finish("avito", label["avito"],
                _inject_source(matches, source, "avito")),
        source, "avito")
    return item, False


async def _yandex_offers(q_other: str, source: dict | None, src_spec: str,
                         cmp_name: str, label: dict) -> tuple[dict | None, bool]:
    if _breaker_open("yandex"):
        return None, True
    matches: list[tuple[int | None, dict]] = []
    try:
        items = await yandex_api.search(q_other)
        matches = [(int(it["price_u"]) if it.get("price_u") else None, it)
                   for it in items
                   if _similar(cmp_name, it.get("title") or "", "", src_spec)]
        if not items:
            _ym_unavailable_alert()
        _breaker_ok("yandex")
    except yandex_api.YandexError as e:
        log.info("cross yandex: %s", e)
        _ym_unavailable_alert()
        _breaker_fail("yandex")
        return None, True
    except Exception as e:  # noqa: BLE001
        log.info("cross yandex: %s", type(e).__name__)
        _ym_unavailable_alert()
        _breaker_fail("yandex")
        return None, True
    item = _mark_source(
        _finish("yandex", label["yandex"],
                _inject_source(matches, source, "yandex")),
        source, "yandex")
    return item, False


async def offers(title: str, source: dict | None = None,
                 city: str | None = None, use_cache: bool = False,
                 force: bool = False, meta: dict | None = None) -> list[dict]:
    """Лучшие цены по площадкам: [{platform,label,price_u,median_u,url,count,
    suspicious,top:[{price_u,title,url,suspicious,is_source}]}].

    source — исходная карточка {"platform": wb|ozon|avito|yandex,
    "price_u": int, "url": str, "title": str, "params": str}; её цена
    участвует в сравнении своей площадки, params — характеристики карточки
    (модель/диагональ/память) для точного мэтчинга.
    city — город пользователя (для региона поиска Авито; невалидный слаг
    avito_api.search сам очистит до фолбэка).

    P1/P2: площадки опрашиваются параллельно с таймаутом
    PLATFORM_TIMEOUT_S; use_cache=True включает кэш офферов
    (concept+город+источник, force=True — обход кэша); meta (если передан)
    получает meta["degraded"] — список недоступных площадок.

    S3 (22.12.2026): частичные результаты тоже кэшируются (список
    деградировавших площадок хранится в payload). Если свежая запись
    протухла, но есть устаревшая (возраст <= 3x TTL) и все площадки,
    которых в ней не хватало, сейчас недоступны (breaker открыт или они
    в последнем деградированном наборе) — отдаётся устаревший кэш с
    meta["stale"]=True и meta["degraded"].

    Волна A (H1, 24.12.2026): точка входа сравнения — fresh
    ContextVar-список предупреждений мэтчинга (конкурентные compare не
    смешивают warnings).
    """
    _match_warnings_var.set([])
    q_wb = query_for(title, platform="wb")
    q_oz = query_for(title, platform="ozon")
    q_other = q_wb
    src_spec = (source or {}).get("params") or ""
    cmp_name = (source or {}).get("title") or title
    label = {"wb": "Wildberries", "ozon": "Ozon",
             "avito": "Авито", "yandex": "Яндекс Маркет"}
    ck = None
    if use_cache and not force and int(getattr(config, "OFFERS_CACHE_TTL_S", 0)) > 0:
        ck = _offers_cache_key(title, source, city)
        try:
            raw = store_offers_cache_get(ck)
        except Exception:  # noqa: BLE001
            raw = None
        if raw:
            pl = raw.get("payload") or {}
            age = time.time() - float(raw.get("ts") or 0)
            ttl = float(getattr(config, "OFFERS_NEG_TTL_S", 120)
                        if pl.get("neg") else getattr(config, "OFFERS_CACHE_TTL_S", 600))
            if age <= ttl:
                if pl.get("refusal"):
                    raise Refusal(pl.get("message") or
                                  "Wildberries отдал слишком мало результатов — "
                                  "не могу честно сравнить. Попробуй чуть позже.")
                if meta is not None:
                    # S3: частичная запись может лежать в кэше — честно
                    # отдаём её degraded-список.
                    meta["degraded"] = [str(x) for x in
                                        (pl.get("degraded") or [])]
                    meta["cached"] = True
                _set_degraded(pl.get("degraded") or [])
                return list(pl.get("offers") or [])
            elif (age <= 3 * ttl and not pl.get("refusal")
                    and list(pl.get("degraded") or [])):
                # S3: запись протухла, но устаревшая ещё годна (<= 3x TTL).
                # Отдаём её, если все площадки, которых в ней не хватало,
                # сейчас недоступны — свежий сбор всё равно даст деградацию.
                stale_deg = [str(x) for x in (pl.get("degraded") or [])]
                cur_deg = _last_degraded_var.get() or []
                if all(_breaker_open(p) or p in cur_deg
                       for p in stale_deg):
                    if meta is not None:
                        meta["degraded"] = stale_deg
                        meta["cached"] = True
                        meta["stale"] = True
                    _set_degraded(stale_deg)
                    return list(pl.get("offers") or [])

    timeout = float(getattr(config, "PLATFORM_TIMEOUT_S", 25) or 25)

    async def _run(pname: str, coro):
        st = time.monotonic()
        ok = True
        deg = False
        cancelled = False
        try:
            r = await asyncio.wait_for(coro, timeout=timeout)
            if isinstance(r, tuple) and len(r) >= 2:
                deg = bool(r[1])
        except asyncio.TimeoutError:
            # wait_for отменил задание: probe не разрешён запросом → отказ
            r = None
            ok = False
        except asyncio.CancelledError:
            r = None
            ok = False
            cancelled = True
        except Exception as e:  # noqa: BLE001
            log.info("cross: площадка упала (%s)", type(e).__name__)
            r = None
            ok = False
        if not ok:
            # FIX2: очистка probe + учёт отказа (иначе breaker залипает)
            _breaker_fail(pname)
        _platform_metric(pname, time.monotonic() - st, ok and not deg)
        if cancelled:
            # gather-семантика: отмена пробрасывается после очистки
            raise asyncio.CancelledError
        return r

    res = await asyncio.gather(
        _run("wb", _wb_offers(title, source, src_spec, cmp_name, label)),
        _run("ozon", _ozon_offers(q_oz, source, src_spec, cmp_name, label)),
        _run("avito", _avito_offers(q_other, source, city, src_spec,
                                    cmp_name, label)),
        _run("yandex", _yandex_offers(q_other, source, src_spec, cmp_name,
                                      label)),
        return_exceptions=False,
    )
    degraded: list[str] = []
    items: list[dict] = []
    wb_bust = False
    # WB: (item, degraded, bust); остальные: (item, degraded)
    wb_item, wb_deg, wb_bust = (res[0] if res[0] else (None, True, False))
    if wb_deg:
        degraded.append("wb")
    if wb_item:
        items.append(wb_item)
    for pname, r in (("ozon", res[1]), ("avito", res[2]), ("yandex", res[3])):
        if not r:
            degraded.append(pname)
            continue
        it, deg = r
        if deg:
            degraded.append(pname)
        if it:
            items.append(it)

    if not items and wb_bust:
        msg = ("Wildberries отдал слишком мало результатов — не могу честно "
               "сравнить. Попробуй чуть позже.")
        if use_cache and ck:
            try:
                store_offers_cache_set(ck, {"neg": True, "refusal": True,
                                            "message": msg, "offers": []})
            except Exception:  # noqa: BLE001
                pass
        if meta is not None:
            meta["degraded"] = degraded
        _set_degraded(degraded)
        raise Refusal(msg)

    _set_degraded(degraded)
    if meta is not None:
        meta["degraded"] = degraded
        meta["cached"] = False
    if use_cache and ck:
        try:
            # S3: частичные результаты тоже кэшируются — degraded-список
            # хранится в payload для последующего serve-stale.
            store_offers_cache_set(ck, {"neg": not items, "offers": items,
                                        "degraded": degraded})
        except Exception:  # noqa: BLE001
            pass
    return items


def store_offers_cache_get(key: str):
    import store  # noqa: PLC0415
    return store.offers_cache_get(key)


def store_offers_cache_set(key: str, payload) -> None:
    import store  # noqa: PLC0415
    store.offers_cache_set(key, payload)

