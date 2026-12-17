# -*- coding: utf-8 -*-
"""Загрузка покатегорийных поисковых стратегий из strategies/*.yaml.

Назначение (поисковая сторона, волна 4-A): единая точка чтения машиночитаемых
правил категорий. Источник правил — kupl-research/06-strategy-synthesis.md
и 07-query-experiment-findings.md; схема контролируется strategies/_schema.yaml.

Что делает:
- загружает все *.yaml из каталога STRATEGIES_DIR (env) или <каталог-кода>/strategies;
- валидирует поля по _schema.yaml;
- кэширует в памяти (idempotent, thread-safe по факту однократной загрузки);
- graceful degradation: нет каталога / битый файл / неизвестная категория →
  глобальные правила DEFAULT_STRATEGY. НИКОГДА не бросает исключений наружу.

Все категорийные данные (subjectId, ключевые слова, стоп-слова, шаблоны
запросов) — ТОЛЬКО из YAML; в коде ничего категорийного не хардкодится.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

log = logging.getLogger("strategies")

try:
    import yaml
except ImportError:  # PyYAML отсутствует — живём без категорийных данных
    yaml = None

_MODULE_DIR = Path(__file__).resolve().parent

# Минимально обязательные ключи категории (нужны для классификации по тайтлу и
# построения запроса). Требуемость поля _schema.yaml не описывает — там только
# ТИПЫ, поэтому набор обязательных остаётся в коде как фолбэк.
REQUIRED_KEYS = ("category", "aliases", "query_template")

# Типы полей по умолчанию (graceful degradation: _schema.yaml нет/не прочитан —
# валидируем по этому договору, а при наличии схемы — по её типам).
_FALLBACK_TYPES = {
    "category": "str",
    "aliases": "list[str]",
    "wb_subject_ids": "list[int]",
    "query_template": "dict",
    "stop_patterns": "list[str]",
    "trap_patterns": "list[str]",
    "compare_params": "list[str]",
    "model_words": "list[dict]",
    "brand_aliases": "dict",
    "color_affects_identity": "bool",
}

# Глобальные ловушки «тот же тип, но другой товар» (состояние/реплика) — общие
# для всех категорий; мержатся к trap_patterns каждого YAML и к DEFAULT_STRATEGY.
_GLOBAL_TRAPS = (
    "восстановленный", "б/у", "активированный", "витринный", "уценка",
    "некомплект", "реплика", "копия", "аналог", "по мотивам", "подделка",
)

# Глобальные правила по умолчанию (применяются, когда каталога/файла/категории
# нет). Пустой query_template → вызывающая сторона использует старый generic-запрос.
DEFAULT_STRATEGY: dict = {
    "category": "generic",
    "aliases": [],
    "wb_subject_ids": [],
    "query_template": {"wb": "", "ozon": ""},
    "stop_patterns": [],
    "trap_patterns": list(_GLOBAL_TRAPS),
    "brand_validation": {"required": False, "whitelist_hint": ""},
    "honest_refusal": {"min_params_matched": 2, "min_search_results": 4},
}

# Глобальные (категорие-независимые) паттерны аксессуаров/запчастей для
# отсечения ИСТОЧНИКА. Это fallback; при загруженных YAML берётся объединение
# с stop_patterns всех категорий.
_GLOBAL_ACCESSORY = (
    # кириллица: аксессуар/запчасть (признак «это не полный товар»)
    "аккумулятор для", "фильтр для", "зарядное устройство", "зарядка для",
    "переходник", "адаптер", "чехол", "чехлы для", "накладка", "плёнка для",
    "пленка для", "стекло для", "защитное стекло", "кабель", "насадка",
    "щетка для", "щётка для", "турбощетка", "пылевой мешок", "картридж",
    "чернила", "амбушюры", "кронштейн", "пульт", "шнурки", "стельки", "hepa",
    # дополнения F2: сумки/коврики/питание/запчасти/крепёж/подставки/стилус
    "сумка для", "коврик для", "блок питания", "запчасти", "крепление для",
    "держатель для", "подставка для", "ремешок для", "стилус",
    # волна 4D: «товарные» аксессуары из середины тайтла («Корпуса для
    # Huawei…», «Запчасть для ноутбука…», «Бампер на Honor X16»)
    "корпус", "запчасть", "бампер", "защитная пленка", "защитная плёнка",
    # волна 4F (живой прогон 15.12): детали ноутбука в top WB на «Honor
    # MagicBook X16» — «Крышка ноутбука … 16 дюймов», «Крышка матрицы для…»
    "крышка",
    # латиница: аксессуарные номинации (вариации с/без « for» дают один корень)
    "case", "case for", "cable", "cable for", "cover", "cover for",
    "charger", "charger for", "adapter", "adapter for", "holder", "holder for",
    "stand", "stand for", "strap", "strap for", "stylus", "pouch",
    # НЕ САМ ТОВАР (арт-объекты/печатная продукция): «картина с флаконом Chanel»,
    # «холст Девушка Губы Chanel» — карточки-картины, а не парфюм. Голова тайтла
    # проверяется по корням (startswith + флексии), поэтому покрываются
    # «картина/картины», «холст/холстная», «постеры» и т.п.
    "картина", "холст", "постер", "плакат", "репродукция", "панно", "гобелен",
    "открытка", "наклейка", "книга",
    # волна 7 (живой сбор 16.12, тонкие категории): запчасти и расходники,
    # которые выдача Ozon подсовывает вместо самого товара —
    # «Дисплей Realme Note 50 в сборе», «Гайка (фланец) прижимная мясорубки»,
    # «Запасной нож блендера», «Силиконовая форма для фритюрницы»,
    # «Шестерня крышки редуктора блендера», «Вкладыши для фритюрницы».
    "дисплей", "тачскрин", "гайка", "фланец", "шнек", "шестерня", "муфта",
    "втулка", "нож для", "решетка для", "форма для", "вкладыши",
    # волна 7, второй проход (аудит 163 ключей кэша на утечки): запчасти,
    # которые ещё проходили как «тот же товар» — «Ручка переключателя для
    # фритюрницы Philips HD9252», «Ручка подачи пара для Delonghi ECAM21»,
    # «Портафильтр без дна для De'Longhi Dedica», «Прокладка DeLonghi EC685»,
    # «Комплект корпуса Huawei MateBook», «Пылесборник с фильтром для Dyson».
    "ручка переключателя", "ручка подачи пара", "портафильтр", "портфильтр",
    "прокладка", "крепёж", "крепеж", "пылесборник", "сменные детали",
    "комплект корпуса", "замены корпуса", "корпусных деталей",
    # волна 8 (живой сбор 16.12, пылесосы/ноутбуки): детали ноутбука, которые
    # выдача Ozon подсовывает вместо самого ноутбука — «Клавиатура для ноутбука
    # HP 15S-EQ 15S-FQ топкейс белый», «Клавиатура HP 15s-eq2045ur ноутбука»,
    # «Набор клавиш для ноутбука MacBook Air 13.6». Тачпад/топкейс — та же
    # группа деталей. Клавиатура как отдельный товар не обслуживается (нет
    # категории), поэтому в реестре аксессуаров она целиком.
    "клавиатура", "топкейс", "тачпад", "набор клавиш", "клавиши для",
    # волна 8, добор (повтор трёх сидов, где WB отдал TokenDead): детали того же
    # класса, что уже режем, но с другими корнями — «Вентилятор охлаждения
    # процессора для ноутбука Acer Aspire 5», «Матрица для ноутбука MSI Modern 15
    # B12M», «Винты ASUS TUF Gaming F15 FX506», «Оболочка корпуса 15.6" для ASUS
    # TUF Gaming F15 FX506», «Детали корпуса 15.6" для ноутбука ASUS TUF F15»,
    # «Петли для LCD Lenovo IdeaPad 3», «ЖК-экран для ноутбука Lenovo Think Book».
    "вентилятор", "матрица", "винты", "шлейф", "петли", "жк-экран",
    "жк экран", "оболочка корпуса", "детали корпуса", "экран для",
)

_cache: dict[str, dict] | None = None
_categories: list[str] = []
_accessory_patterns: tuple[str, ...] = _GLOBAL_ACCESSORY
_accessory_cores: tuple[str, ...] = ()
_schema_types: dict[str, str] | None = None


def strategies_dir() -> Path:
    """Каталог YAML-стратегий: env STRATEGIES_DIR или <каталог-кода>/strategies."""
    env = os.getenv("STRATEGIES_DIR", "")
    if env:
        return Path(env)
    return _MODULE_DIR / "strategies"


def _schema_type_of(spec) -> str | None:
    """Тип поля из schema-узла: 'str' | 'int' | 'bool' | 'dict' | 'list[…]'."""
    if isinstance(spec, str):
        s = spec.strip().lower()
        return {"string": "str", "integer": "int", "boolean": "bool"}.get(s)
    if isinstance(spec, list):
        if len(spec) == 1:
            inner = _schema_type_of(spec[0])
            if inner is not None:
                return f"list[{inner}]"
        return None
    if isinstance(spec, dict):
        return "dict"
    return None


def _load_schema_types(directory: Path) -> dict[str, str] | None:
    """{поле: тип} из _schema.yaml или None (нет схемы/yaml не доступен)."""
    if yaml is None:
        return None
    try:
        schema = directory / "_schema.yaml"
        if not schema.exists():
            return None
        data = yaml.safe_load(schema.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        types: dict[str, str] = {}
        for key, spec in data.items():
            t = _schema_type_of(spec)
            if t is not None:
                types[str(key)] = t
        return types
    except Exception as e:  # noqa: BLE001
        log.warning("strategies: _schema.yaml не прочитан: %s", e)
        return None


def _type_ok(v, typ: str) -> bool:
    if typ == "str":
        return isinstance(v, str)
    if typ == "int":
        return isinstance(v, int) and not isinstance(v, bool)
    if typ == "bool":
        return isinstance(v, bool)
    if typ == "dict":
        return isinstance(v, dict)
    if typ == "list[str]":
        return isinstance(v, list) and all(isinstance(x, str) for x in v)
    if typ == "list[int]":
        return (isinstance(v, list)
                and all(isinstance(x, int) and not isinstance(x, bool)
                        for x in v))
    if typ == "list[dict]":
        return isinstance(v, list) and all(isinstance(x, dict) for x in v)
    return True


def _valid(data, types: dict[str, str] | None = None) -> tuple[bool, str]:
    """Валидация категории по ТИПАМ из _schema.yaml (фолбэк — _FALLBACK_TYPES)."""
    if not isinstance(data, dict):
        return False, "не словарь"
    for k in REQUIRED_KEYS:
        if k not in data:
            return False, f"нет ключа {k!r}"
    cat = data.get("category")
    if not (isinstance(cat, str) and cat.strip()):
        return False, "category пуст/не строка"
    for field, typ in (types or _FALLBACK_TYPES).items():
        if field not in data:
            continue
        if not _type_ok(data[field], typ):
            return False, f"{field!r} не соответствует типу {typ}"
    return True, ""


def load() -> dict[str, dict]:
    """Загружает (однократно) и возвращает {категория: стратегия}. Не бросает."""
    global _cache, _categories, _accessory_patterns, _accessory_cores, _schema_types
    if _cache is not None:
        return _cache
    _cache = {}
    _categories = []
    directory = strategies_dir()
    _schema_types = _load_schema_types(directory)
    acc = set(_GLOBAL_ACCESSORY)
    if yaml is not None and directory.is_dir():
        for path in sorted(directory.glob("*.yaml")):
            if path.name == "_schema.yaml":
                continue
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                log.warning("strategies: пропущен %s: %s", path.name, e)
                continue
            ok, why = _valid(raw, _schema_types)
            if not ok:
                log.warning("strategies: пропущен %s (%s)", path.name, why)
                continue
            key = raw["category"].strip()
            # мёржаем глобальные ловушки (состояние/реплика) к категорийным
            raw.setdefault("trap_patterns", [])
            if isinstance(raw["trap_patterns"], list):
                merged = {str(p).strip().lower() for p in raw["trap_patterns"]
                          if isinstance(p, str) and p.strip()}
                merged |= {str(p).lower() for p in _GLOBAL_TRAPS}
                raw["trap_patterns"] = sorted(merged)
            _cache[key] = raw
            _categories.append(key)
            for p in raw.get("stop_patterns") or []:
                if isinstance(p, str) and p.strip():
                    acc.add(p.strip().lower())
    if not _cache:
        log.warning("strategies: категорийных YAML нет в %s — только глобальные правила",
                    directory)
    _accessory_patterns = tuple(sorted(acc))
    cores = set()
    for p in _accessory_patterns:
        c = _accessory_core(p)
        if c:
            cores.add(c)
    _accessory_cores = tuple(sorted(cores))
    return _cache


def categories() -> list[str]:
    load()
    return list(_categories)


def get(key: str) -> dict:
    """Стратегия категории или DEFAULT_STRATEGY (не бросает)."""
    s = load().get(key)
    return s if s is not None else DEFAULT_STRATEGY


def category_word(s: dict) -> str:
    """Категорийное слово (кириллица) для запроса: category_word или первый alias."""
    cw = s.get("category_word")
    if isinstance(cw, str) and cw.strip():
        return cw.strip()
    aliases = s.get("aliases") or []
    return str(aliases[0]).strip() if aliases else ""


def _alias_matches(title: str, alias: str) -> bool:
    if " " in alias or "-" in alias:
        return alias in title
    return bool(re.search(
        rf"(?<![a-zа-яё0-9]){re.escape(alias)}(?![a-zа-яё0-9])", title))


def classify(subject_id=None, subject_parent_id=None, title: str = "") -> str:
    """Товар → ключ категории или 'generic'.

    WB — по subjectId/subjectParentId (wb_subject_ids в YAML);
    прочие площадки — по ключевым словам тайтла (aliases в YAML).
    """
    data = load()
    if subject_id is not None or subject_parent_id is not None:
        for key, s in data.items():
            ids = set(s.get("wb_subject_ids") or [])
            if subject_id in ids or subject_parent_id in ids:
                return key
    t = (title or "").lower()
    if t:
        for key, s in data.items():
            for a in s.get("aliases") or []:
                a = str(a).lower().strip()
                if a and _alias_matches(t, a):
                    return key
    return "generic"


def _accessory_core(pattern: str) -> str:
    """Паттерн ЦЕЛИКОМ без хвоста « для»/« на»/« for» (многословные корни
    разрешены): «зарядное устройство для» → «зарядное устройство»,
    «чехол» → «чехол»."""
    w = pattern.strip().lower()
    for suf in (" для", " на", " for"):
        if w.endswith(suf):
            w = w[: -len(suf)].rstrip()
            break
    return w


# Слова-разъёмы в начале тайтла: после них «голова» — первое содержательное
# слово («USB-C кабель для iPhone» → «кабель»). «кабель» здесь НЕ разъём.
_ACC_CONNECTORS = frozenset({
    "usb", "type", "c", "rj45", "hdmi", "micro", "mini", "для",
})

# Волна 4D (приёмка): НЕОДНОЗНАЧНЫЕ корни — слово в середине тайтла может
# быть характеристикой товара («алюминиевый корпус» ноутбука, «бампер
# силиконовый в комплекте»), а не аксессуаром. В середине такие корни
# считаются аксессуаром, только если СРАЗУ после корня идёт предлог
# «для»/«на»/«под» ИЛИ слово-предмет («корпус ноутбука», «бампер на
# телефон»). Головной матч (корень в начале тайтла) — без ограничений.
_AMBIGUOUS_ACCESSORY_CORES = frozenset({"корпус", "бампер", "дисплей", "фланец"})

# Волна 7: если ГОЛОВА тайтла называет полноценный товар («Кофемашина delonghi
# dedica ec685, портфильтр с корзиной»), это товар, а не запчасть — иначе
# расширенный словарь аксессуаров выбрасывал бы честные карточки, где продавец
# перечислил комплектацию. Голова проверяется по корням с флексиями.
_PRODUCT_HEADS = (
    "кофемашина", "кофеварка", "чайник", "электрочайник", "мультиварка",
    "пылесос", "робот", "телевизор", "смартфон", "ноутбук", "наушники",
    "фен", "утюг", "блендер", "мясорубка", "тостер", "соковыжималка",
    "аэрогриль", "фритюрница", "сушилка", "миксер", "мультипечь",
    "микроволновка", "холодильник", "стиральная", "посудомоечная",
)
_AMBIGUOUS_FOLLOWERS = frozenset({
    "для", "на", "под", "ноутбука", "телефона", "смартфона", "планшета",
})

# Флексии после совпавшего корня в startswith-сравнении («кабель»→«кабеля»).
_ACC_SUFFIXES = frozenset({
    "", "а", "я", "ы", "и", "у", "ю", "е", "о", "ой", "ей", "ый", "ий",
    "ая", "ое", "ые", "ие", "ов", "ев", "ам", "ям", "ах", "ях", "ом", "ем",
    "ок", "ная", "ное", "ные", "ный",
})

_RN_WORD_RE = re.compile(r"[a-zа-яё0-9]+")
_VOWELS = frozenset("аеёиоуыэюя")


def _norm_word(w: str) -> str:
    """Слово → lower + ё→е (единая норма для слов тайтла и корней)."""
    return w.lower().replace("ё", "е")


def _title_words(title: str) -> list[str]:
    """Слова тайтла регуляркой [a-zа-яё0-9]+ (дефисы — разделители), lower, ё→е."""
    return [_norm_word(m.group(0)) for m in _RN_WORD_RE.finditer((title or "").lower())]


def _skeleton(w: str) -> str:
    """Скелет согласных: гласные аеёиоуыэюя удалены — лечит чередование о/нуль:
    «чехол»/«чехлы», «насадка»/«насадок», «сумка»/«сумок»."""
    return "".join(c for c in w if c not in _VOWELS)


def _acc_word_match(head: str, core: str) -> bool:
    """Слово тайтла против слова корня: (а) равно; (б) h.startswith(c) и остаток —
    флексия; (в) равенство скелетов согласных с одинаковым началом слова.

    Волна 7: скелет без проверки начала слова давал ЛОЖНЫЕ аксессуары —
    «Тостер для хлеба … с поддоном для крошек» считался аксессуаром, потому что
    скелет «крошек» (кршк) совпал со скелетом корня «крышка» (кршк). Теперь
    равенство скелетов принимается только при совпадении первых трёх букв:
    чередование гласных (чехол/чехлы) лечится, а разные корни — нет.
    """
    if head == core:
        return True
    if head.startswith(core) and head[len(core):] in _ACC_SUFFIXES:
        return True
    if len(core) >= 3 and head[:3] == core[:3]:
        return _skeleton(head) == _skeleton(core)
    return False


def _acc_core_matches(head_words: list[str], core_words: list[str]) -> bool:
    """Все слова корня совпадают с соответствующими словами начала тайтла."""
    if len(head_words) < len(core_words):
        return False
    return all(_acc_word_match(h, c) for h, c in zip(head_words, core_words))


def is_accessory(title: str) -> bool:
    """ИСТОЧНИК — аксессуар/запчасть? Предикат «аксессуар, а не полный товар».

    Алгоритм (F2): слова тайтла — регуляркой [a-zа-яё0-9]+ (дефисы-разделители,
    lower, ё→е); «для» в начале → аксессуар; ведущие токены-разъёмы
    (usb/type/c/rj45/hdmi/micro/mini/для) пропускаются — «голова» = первое
    содержательное слово; голова = аксессуарный корень, если ВСЕ слова корня
    совпадают с соответствующими словами начала тайтла.
    Волна 4D: кроме головы — позиционно-независимый поиск по ВСЕМ позициям
    тайтла («Прозрачный накладной чехол для ноутбуков Honor…»: прилагательное
    перед аксессуаром ломало только головной матч). Защита от комплектов:
    если слово ПЕРЕД найденным аксессуаром — «с»/«со», это комплект
    («пылесос с насадками», «ноутбук с чехлом в комплекте»), НЕ аксессуар.
    Волна 4D (приёмка): НЕОДНОЗНАЧНЫЕ корни («корпус», «бампер») в середине
    тайтла требуют сразу после себя предлог «для»/«на»/«под» или
    слово-предмет — иначе это характеристика товара, а не аксессуар.
    """
    if not title:
        return False
    load()  # гарантированно сливает stop_patterns категорий и их корни
    words = _title_words(title)
    if not words:
        return False
    if words[0] == "для":
        return True
    start = 0
    while start < len(words) and words[start] in _ACC_CONNECTORS:
        start += 1
    # Голова — полноценный товар: это карточка товара, а не запчасть (волна 7).
    head0 = words[start] if start < len(words) else ""
    for ph in _PRODUCT_HEADS:
        if _acc_word_match(head0, ph):
            return False
    # 17.12.2026 (живые тесты): «Вертикальный пылесос Weissgauff …, Настенное
    # крепление, …» — товар назван в первых 2–3 словах (прилагательное перед
    # товарным словом), а аксессуарный корень стоит в хвосте характеристик.
    # Такой товар — НЕ аксессуар. Аксессуар, стоящий ДО товарной головы
    # («Прозрачный накладной чехол для ноутбуков Honor…»), по-прежнему ловится.
    prod_idx = None
    for i in range(start, min(start + 3, len(words))):
        for ph in _PRODUCT_HEADS:
            if _acc_word_match(words[i], ph):
                prod_idx = i
                break
        if prod_idx is not None:
            break
    core_word_lists = [cw for cw in (_title_words(c) for c in _accessory_cores) if cw]
    if prod_idx is not None:
        # аксессуарный корень в начале (до товарного слова) — всё же аксессуар
        for i in range(start, prod_idx):
            for cw in core_word_lists:
                if _acc_core_matches(words[i:], cw):
                    return True
        return False
    head = words[start:]
    for cw in core_word_lists:
        if _acc_core_matches(head, cw):
            return True
    # позиционно-независимый поиск: аксессуар может стоять в середине тайтла
    for i in range(1, len(words)):
        for cw in core_word_lists:
            if not _acc_core_matches(words[i:], cw):
                continue
            if words[i - 1] in ("с", "со"):
                continue  # «с чехлом/насадками» — комплект, не аксессуар
            # волна 8: «ноутбук с подсветкой клавиатуры», «русской раскладкой
            # клавиатуры» — это характеристика товара, а не деталь.
            if words[i - 1].startswith(("подсветк", "раскладк", "блокировк")):
                continue
            if cw[0] in _AMBIGUOUS_ACCESSORY_CORES:
                # неоднозначный корень в середине: «корпус ноутбука»,
                # «бампер на телефон» — да; «алюминиевый корпус»,
                # «бампер силиконовый в комплекте» — нет
                nxt = words[i + len(cw)] if i + len(cw) < len(words) else ""
                if nxt not in _AMBIGUOUS_FOLLOWERS:
                    continue
            return True
    return False


# --- категорийные данные для мэтчинга (именованные модели / бренд-алиасы линеек) ---
# Эти данные читаются ТОЛЬКО из strategies/*.yaml; в коде — лишь агрегация.

_model_phrases_cache: list[tuple[str, tuple[str, ...]]] | None = None
_brand_aliases_cache: dict[str, str] | None = None


def model_phrases() -> list[tuple[str, tuple[str, ...]]]:
    """[(canonical_token, (фразы, …))] — именованные модели БЕЗ цифр
    («air force 1»→af1, «airpods pro 2»→airpodspro2). Объединение model_words
    всех категорий; канонический токен один на категорию-модель."""
    global _model_phrases_cache
    if _model_phrases_cache is not None:
        return _model_phrases_cache
    load()
    out: list[tuple[str, tuple[str, ...]]] = []
    seen: set[str] = set()
    for s in _cache.values():
        for mw in s.get("model_words") or []:
            if not isinstance(mw, dict):
                continue
            tok = (mw.get("token") or "").strip().lower()
            ph = mw.get("phrases") or []
            if not tok or not isinstance(ph, list):
                continue
            phs = tuple(str(p).strip().lower() for p in ph if str(p).strip())
            if tok and phs and tok not in seen:
                seen.add(tok)
                out.append((tok, phs))
    _model_phrases_cache = out
    return out


def brand_aliases() -> dict[str, str]:
    """{слово-линейки/транслита: канонический бренд} из brand_aliases всех
    категорий. Например «vivobook»→«asus» (линейка ноутбуков ASUS)."""
    global _brand_aliases_cache
    if _brand_aliases_cache is not None:
        return _brand_aliases_cache
    load()
    out: dict[str, str] = {}
    for s in _cache.values():
        ba = s.get("brand_aliases") or {}
        if isinstance(ba, dict):
            for k, v in ba.items():
                if isinstance(k, str) and isinstance(v, str) and k.strip():
                    out.setdefault(str(k).strip().lower(), str(v).strip().lower())
    _brand_aliases_cache = out
    return out