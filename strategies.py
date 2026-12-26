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
    # 21.12.2026 (прогон h, A2): беспроводная зарядка без «для» — тоже отказ
    # («Беспроводная зарядка Nillkin Magic Disk 3» ушла в сравнение).
    "беспроводная зарядка",
    "переходник", "адаптер", "чехол", "чехлы для", "накладка", "плёнка для",
    "пленка для", "стекло для", "защитное стекло", "кабель", "насадка",
    "щетка для", "щётка для", "турбощетка", "пылевой мешок", "картридж",
    "чернила", "амбушюры", "кронштейн", "пульт", "шнурки", "стельки", "hepa",
    # дополнения F2: сумки/коврики/питание/запчасти/крепёж/подставки/стилус
    # 22.12.2026 (единое правило p/a/r): «сумка для» убрана — полноценные
    # сумки/рюкзаки/портфели (в т.ч. для ноутбука) — товар p; аксессуаром
    # остаются чехол/кейс/футляр/сумка-конверт/конверт и фотосумка/фоточехол.
    "сумка-конверт", "конверт для", "кейс для", "футляр",
    "фотосумка", "фоточехол",
    "коврик для", "блок питания", "запчасти", "крепление для",
    "держатель для", "подставка для", "ремешок для", "стилус",
    # 22.12.2026 (прогон i): расходники и детали, которые уходили в сравнение.
    "тонер", "светофильтр", "венчик", "кассета", "кассеты",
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
    # Волна 38 (golden g281): геймпад/джойстик — периферия консоли; soft-ядро
    # (товар, пока нет связи с устройством: «Джойстик DualSense» — товар,
    # «Джойстик … для PlayStation 5» — аксессуар).
    "джойстик", "геймпад",
    # волна 8, добор (повтор трёх сидов, где WB отдал TokenDead): детали того же
    # класса, что уже режем, но с другими корнями — «Вентилятор охлаждения
    # процессора для ноутбука Acer Aspire 5», «Матрица для ноутбука MSI Modern 15
    # B12M», «Винты ASUS TUF Gaming F15 FX506», «Оболочка корпуса 15.6" для ASUS
    # TUF Gaming F15 FX506», «Детали корпуса 15.6" для ноутбука ASUS TUF F15»,
    # «Петли для LCD Lenovo IdeaPad 3», «ЖК-экран для ноутбука Lenovo Think Book».
    "вентилятор", "матрица", "винты", "шлейф", "петли", "жк-экран",
    "жк экран", "оболочка корпуса", "детали корпуса", "экран для",
    # Волна D win5 (FP golden 760): электроголова (насадка-половая голова
    # Dyson), h-cover (экран-крышка IdeaPad), голые щётка/щетка (аксессуар
    # при связи с устройством; самостоятельная щётка — товар, см. soft-яддра).
    "электроголова", "h-cover", "щетка", "щётка",
)

# 17.12.2026 (живой прогон 300 товаров, разные категории): «аксессуар» не должен
# отсекать полноценные товары (клавиатура, вентилятор, книга, решётка, коврик).
# Корни из этого набора считаются товаром, пока в названии нет явной связи с
# другим устройством («для ноутбука», «… ноутбука», «на iPhone» и т.п.).
_SOFT_STANDALONE_CORES = frozenset({
    "клавиатура", "вентилятор", "книга", "решетка", "коврик", "чехол",
    "сумка", "кабель", "стекло", "держатель", "крепление", "щетка", "щётка",
    "насадка",
    # Волна 38 (golden g281): периферия консоли — товар сама по себе,
    # аксессуаром становится только с явной связью «для устройства».
    "джойстик", "геймпад",
})
# Полноценные устройства-периферия: «клавиатура игровая для компьютера» и
# «вентилятор напольный» — товар, а не запчасть; деталью считаем только при
# явных маркерах запчасти/охлаждения/конкретной модели ноутбука.
_PERIPHERAL_PRODUCT_CORES = frozenset({"клавиатура", "вентилятор"})
_PART_CONTEXT_RE = re.compile(
    r"(?i)топкейс|запчаст|детал|замен|ремонт|совмест|набор\s+клавиш|"
    r"охлажден|процессор|видеокарт|материнск|\bcpu\b|\bgpu\b|термопаст|термопрокладк"
)

# Слова-устройства (по основам, с флексиями) — родитель/объект для аксессуара.
# Отдельно: бренды-объекты («чехол на iPhone/для Samsung»), но НЕ бренды в роли
# самостоятельного товара («Клавиатура HP …» не должна считаться аксессуаром
# ноутбука только из-за HP).
_DEVICE_NOUN_RE = re.compile(
    r"(?i)(?:ноутбук|нетбук|ультрабук|компьютер|системн|монитор|дисплей|"
    r"телевизор|тв\b|экран|проектор|планшет|телефон|смартфон|айфон|iphone|"
    r"ipad|ipod|айпад|макбук|macbook|imac|смарт-?час|умные\s+час|часы|"
    r"наушник|гарнитур|колонк|акустик|саундбар|микрофон|плеер|"
    # Волна 38 (golden g287): AirPods — объект аксессуара («Чехол для
    # AirPods Pro 2» — аксессуар, не товар); без записи чехол для них
    # не ловился (has_device_relation не видел устройства).
    r"airpod|айрподс|"
    r"пылесос|робот-пылесос|стиральн|посудомоечн|холодильник|морозильн|"
    r"микроволнов|свч|духовк|плит|варочн|мультиварк|кофемашин|кофеварк|"
    r"чайник|блендер|миксер|мясорубк|фритюрниц|аэрогрил|тостер|соковыжималк|"
    r"электроплит|обогреват|конвектор|увлажнител|осушител|"
    r"принтер|сканер|мфу|роутер|модем|коммутатор|"
    r"камер|фотоаппарат|объектив|видеокамер|регистратор|"
    r"консол|playstation|xbox|nintendo|steam\s*deck|джойстик|геймпад|"
    r"мыш|клавиатур|процессор|видеокарт|материнск|кулер|"
    r"аккумулятор|батаре|powerbank|повербанк|зарядк|"
    r"lcd|oled|led|матриц|touchpad|"
    # Волна D win5: линейки ноутбуков — объект аксессуара («чехол MateBook»
    # без предлога: has_parent_device видит устройство, чехол — аксессуар).
    # _DEVICE_OBJ_RE строится из этого паттерна и наследует записи.
    r"matebook|magicbook|ideapad|zenbook)"
)
_DEVICE_OBJ_RE = re.compile(
    _DEVICE_NOUN_RE.pattern[:-1]
    + r"|samsung|galaxy|xiaomi|redmi|poco|honor|huawei|realme|oneplus|oppo|vivo|"
    r"tecno|infinix|nokia|motorola|lenovo|asus|acer|hp\b|dell|msi|"
    r"bosch|philips|dyson|roborock|dreame|lg\b|sony|jbl|apple|аipad|айфон)"
)
_PREP_WORDS = frozenset({"для", "на", "под", "for", "к", "от"})
# 17.12.2026: прилагательные «аккумуляторный/батарейный» — характеристика
# товара («дрель аккумуляторная»), а не отдельное устройство-родитель.
_DEVICE_ADJ_RE = re.compile(r"(?i)^(?:аккумуляторн|батарейн)")


def _is_device_word(w: str) -> bool:
    return bool(_DEVICE_NOUN_RE.match(w)) and not _DEVICE_ADJ_RE.match(w)


def _is_device_obj_word(w: str) -> bool:
    return bool(_DEVICE_OBJ_RE.match(w)) and not _DEVICE_ADJ_RE.match(w)

_cache: dict[str, dict] | None = None
_categories: list[str] = []
_accessory_patterns: tuple[str, ...] = _GLOBAL_ACCESSORY
_accessory_cores: tuple[str, ...] = ()
_accessory_specs: tuple[tuple[tuple[str, ...], bool, str], ...] = ()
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
    global _accessory_specs
    _accessory_patterns = tuple(sorted(acc))
    cores = set()
    specs = []
    for p in _accessory_patterns:
        c = _accessory_core(p)
        if not c:
            continue
        cores.add(c)
        cw = tuple(_title_words(c))
        if not cw:
            continue
        pl = p.strip().lower()
        needs_prep = any(pl.endswith(s) for s in (" для", " на", " for"))
        specs.append((cw, needs_prep, pl))
    _accessory_cores = tuple(sorted(cores))
    _accessory_specs = tuple(specs)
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
# 18.12.2026: сильные A2-аксессуары, которые можно узнать в хвосте тайтла
# без предлога «для» (после прилагательного: «Силиконовый чехол …»).
_TAIL_STRONG_ACCESSORY = frozenset({
    "чехол", "чехлы", "стекло", "защитное стекло",
    "зарядное устройство", "зарядка", "беспроводная зарядка",
    "charger", "держатель",
    "замены корпуса", "комплект корпуса", "корпусных деталей",
    "сменные детали",
    # Волна D win5: накладка и h-cover — хвостовой матч без предлога «для»
    # («Защитная накладка д я клавиатуры…», «…15IRU8 A B H-Cover» — опечатка
    # в предлоге ломала has_device_relation, FP golden).
    "накладка", "h cover",
})
# 18.12.2026 (прогон 999): источники-кабели — самостоятельный товар категории
# (семантика относит USB-кабель/провод к p, в A2 его нет). Для фильтрации
# кандидатов is_accessory прежняя (кабель-аксессуар для ноутбука/телефона),
# а для карточки-источника бот спрашивает is_source_accessory.
_SOURCE_PRODUCT_HEADS = frozenset({"кабель", "шнур", "провод", "cable"})


def is_source_accessory(title: str) -> bool:
    """Отказ «не сам товар» для КАРТОЧКИ-ИСТОЧНИКА (политика A2 + правила)."""
    if not is_accessory(title):
        return False
    words = _title_words(title)
    start = 0
    while start < len(words) and words[start] in _ACC_CONNECTORS:
        start += 1
    head0 = words[start] if start < len(words) else ""
    return head0 not in _SOURCE_PRODUCT_HEADS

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
    # 21.12.2026 (прогон h): микрофон и объектив — самостоятельные товары,
    # даже если в названии есть «на подставке для компьютера» / «для Sony E».
    "микрофон", "объектив",
    # 22.12.2026: сам фитнес-браслет — товар (ремешок для него — аксессуар).
    "фитнес",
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

_RN_WORD_RE = re.compile(r"[a-zа-яё0-9+]+")
_VOWELS = frozenset("аеёиоуыэюя")


def _norm_word(w: str) -> str:
    """Слово → lower + ё→е (единая норма для слов тайтла и корней)."""
    return w.lower().replace("ё", "е")


# Склейка «ALLCAPS + Слово» (MAHOOСумка, ТЕЛОДВИЖЕНИЯЛонгслив): две подряд
# заглавные перед границей, чтобы не резать CamelCase-бренды (proBLend, iPhone).
_GLUED_SPLIT_RE = re.compile(
    r"(?<=[A-ZА-ЯЁ]{2})(?=[A-ZА-ЯЁ][a-zа-яё])")


def _split_glued(title: str) -> str:
    """Склеенные «бренд+слово» («MAHOOСумка», «ТЕЛОДВИЖЕНИЯЛонгслив») —
    граница CamelCase, чтобы голова тайтла была настоящим словом товара."""
    return _GLUED_SPLIT_RE.sub(" ", title or "")


def _title_words(title: str) -> list[str]:
    """Слова тайтла регуляркой [a-zа-яё0-9]+ (дефисы — разделители), lower, ё→е."""
    return [_norm_word(m.group(0))
            for m in _RN_WORD_RE.finditer(_split_glued(title).lower())]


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
        # 17.12.2026: длинные слова — требуем совпадение первых 5 букв, иначе
        # «картон» ловился как «картина» (одинаковый скелет согласных кртн).
        if len(core) >= 6 and len(head) >= 6 and head[:5] != core[:5]:
            return False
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
    # 22.12.2026 (единое правило p/a/r, report_i §6): граница «сумка vs чехол»
    # по главному слову: сумка/рюкзак/портфель → товар p (в т.ч. для ноутбука);
    # чехол/кейс/футляр/накладка/сумка-конверт/конверт → аксессуар a.
    # Исключения: сумка-конверт и фотосумка/фоточехол/сумка для фотоаппарата.
    # Смотрим первые 3 слова (прилагательное/бренд перед «сумка»).
    _before_acc = False
    for _i in range(start, min(start + 3, len(words))):
        _w = words[_i]
        if _before_acc:
            break
        if _acc_word_match(_w, "сумка"):
            _nxt = words[_i + 1] if _i + 1 < len(words) else ""
            if _acc_word_match(_nxt, "конверт"):
                return True
            if _nxt in ("для", "под") and any(
                    w.startswith(("фотоаппарат", "фотокамер", "камер",
                                  "объектив", "оптик", "фото"))
                    for w in words[_i + 1:_i + 4]):
                return True
            return False
        if _acc_word_match(_w, "рюкзак") or _acc_word_match(_w, "портфель"):
            return False
        if any(_acc_word_match(_w, _acc) for _acc in
               ("чехол", "кейс", "футляр", "накладка")):
            _before_acc = True
    # 22.12.2026: «Зарядка …» / «Зарядное устройство …» как головное слово —
    # аксессуар (зарядка для пылесоса, для iPhone и т.п.).
    if head0.startswith(("зарядка", "зарядное")):
        return True
    # 21.12.2026 (решение владельца): ремешок/браслет для часов — аксессуар
    # (отказ «не сам товар»), даже «для Huawei watch gt 4» / «совместимый с
    # Apple Watch». Голова бывает прилагательным («Кожанный ремешок …») —
    # смотрим первые 3 слова. Фитнес-браслет — самостоятельный прибор, не сюда.
    if any(_acc_word_match(w, "ремешок") or
           (_acc_word_match(w, "браслет")
            and not w.startswith(("фитнес", "смарт-браслет", "смартбраслет")))
           for w in words[start:start + 3]) and any(
            w == "watch" or w.startswith(("watch", "смарт-час"))
            or w in ("часы", "часов", "часам") for w in words):
        return True
    # 22.12.2026: ремешок/браслет для фитнес-браслета — аксессуар a.
    # Сам прибор («Xiaomi Фитнес-браслет Smart Band») — товар: «браслет»
    # здесь главное слово, без связки «для фитнес-браслета».
    if any(w.startswith("фитнес") for w in words):
        if any(_acc_word_match(w, "ремешок") for w in words[start:start + 3]):
            return True
        if any(w == "для" for w in words) and any(
                _acc_word_match(w, "браслет") for w in words[start:start + 3]):
            return True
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
    specs = [(cw, needs_prep, pat) for (cw, needs_prep, pat) in _accessory_specs if cw]
    if not specs:
        specs = [((cw), False, "") for cw in ()]

    def has_device_relation(pos: int) -> bool:
        # предлог «для/на/под/…» + устройство в следующих словах
        for j in range(pos, min(len(words), pos + 5)):
            if words[j] in _PREP_WORDS:
                for k in range(j + 1, min(len(words), j + 3)):
                    if _is_device_obj_word(words[k]):
                        return True
        return False

    def has_parent_device(span_start: int, span_len: int) -> bool:
        for idx, w in enumerate(words):
            if span_start <= idx < span_start + span_len:
                continue
            if _is_device_word(w):
                return True
        return False

    def hit(i: int, cw: tuple[str, ...], needs_prep: bool) -> bool:
        if cw == ("аккумулятор",) and words[i].startswith("аккумуляторн"):
            return False
        if not _acc_core_matches(words[i:], cw):
            return False
        soft = cw[0] in _SOFT_STANDALONE_CORES
        pos = i + len(cw)
        if cw[0] in _PERIPHERAL_PRODUCT_CORES:
            txt_all = " ".join(words)
            if _PART_CONTEXT_RE.search(txt_all):
                return True
            # «Клавиатура HP 15s-eq2045ur ноутбука» — деталь конкретного ноутбука
            if has_parent_device(i, len(cw)) and re.search(
                    r"(?i)ноутбук|лэптоп|laptop|нетбук", txt_all) \
                    and re.search(r"[a-z]{2,}[-\s]?\d|\d[-\s]?[a-z]{2,}", txt_all):
                return True
            return False
        if needs_prep:
            # «чехол для …, коврик для …»: нужен предлог + устройство-объект;
            # «коврик для йоги», «решётка для вентиляции» — самостоятельный товар
            return has_device_relation(pos)
        if soft:
            # клавиатура/вентилятор/книга/чехол без связи с другим устройством —
            # это сам товар (17.12.2026: гибкость под разные категории)
            return has_device_relation(pos) or has_parent_device(i, len(cw))
        return True

    if prod_idx is not None:
        # аксессуарный корень в начале (до товарного слова) — всё же аксессуар
        for i in range(start, prod_idx):
            for cw, needs_prep, _pat in specs:
                if hit(i, cw, needs_prep):
                    return True
        return False
    # 17.12.2026 (300 товаров): «внешний аккумулятор»/повербанк — полноценный
    # товар, а не аксессуар «аккумулятор для …»; «Дрель аккумуляторная»
    # (прилагательное) — тоже товар.
    head3 = words[start:start + 4]
    if any(w.startswith(("повербанк", "powerbank")) for w in head3):
        return False
    if "power" in head3 and "bank" in head3:
        return False
    if "внешний" in head3 and any(w.startswith("аккумулятор") for w in head3):
        return False
    head = words[start:]
    for cw, needs_prep, _pat in specs:
        if _acc_core_matches(head, cw) and hit(start, cw, needs_prep):
            return True
    # позиционно-независимый поиск: аксессуар может стоять в середине тайтла
    for i in range(1, len(words)):
        for cw, needs_prep, _pat in specs:
            if not hit(i, cw, needs_prep):
                continue
            if words[i - 1] in ("с", "со", "+"):
                continue  # «с чехлом/насадками» или «+ зарядное устройство» — комплект/бонус, не аксессуар
            # «кастрюля … крышка в комплекте» — перечисление комплектации
            _nxt = words[i + len(cw): i + len(cw) + 2]
            if len(_nxt) == 2 and _nxt[0] == "в" and _nxt[1] in (
                    "комплекте", "наборе", "подарке", "подарок", "коробке"):
                continue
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
            # 18.12.2026 (прогон 999): хвостовое слово-характеристика/комплект
            # («…на войлочной подошве», «…пульт ДУ», «…HEPA H13», «…адаптер на
            # SD», «…подставка для яиц») — не аксессуар. Хвостовой матч без
            # явной связи «для/на + устройство» оставляем только для сильных
            # A2-аксессуаров (чехол/стекло/зарядное устройство/держатель),
            # которые идут после прилагательного («Силиконовый чехол … для
            # iPhone», «Быстрое зарядное устройство …»).
            if " ".join(cw) not in _TAIL_STRONG_ACCESSORY \
                    and not has_device_relation(i + len(cw)) \
                    and not needs_prep:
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