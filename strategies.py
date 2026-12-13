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
}

# Глобальные правила по умолчанию (применяются, когда каталога/файла/категории
# нет). Пустой query_template → вызывающая сторона использует старый generic-запрос.
DEFAULT_STRATEGY: dict = {
    "category": "generic",
    "aliases": [],
    "wb_subject_ids": [],
    "query_template": {"wb": "", "ozon": ""},
    "stop_patterns": [],
    "trap_patterns": [],
    "brand_validation": {"required": False, "whitelist_hint": ""},
    "honest_refusal": {"min_params_matched": 2, "min_search_results": 4},
}

# Глобальные (категорие-независимые) паттерны аксессуаров/запчастей для
# отсечения ИСТОЧНИКА. Это fallback; при загруженных YAML берётся объединение
# с stop_patterns всех категорий.
_GLOBAL_ACCESSORY = (
    "аккумулятор для", "фильтр для", "зарядное устройство", "зарядка для",
    "переходник", "адаптер", "чехол", "накладка", "плёнка для", "пленка для",
    "стекло для", "защитное стекло", "кабель", "насадка", "щетка для",
    "щётка для", "турбощетка", "пылевой мешок", "картридж", "чернила",
    "амбушюры", "кронштейн", "пульт", "шнурки", "стельки", "hepa",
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
    """Первое существительное паттерна аксессуара: «чехол для»→«чехол»,
    «зарядное устройство»→«зарядное». Второе слово («для/на») — уточнение."""
    w = pattern.strip().lower()
    for suf in (" для", " на"):
        if w.endswith(suf):
            w = w[: -len(suf)].rstrip()
            break
    m = re.match(r"[a-zа-яё0-9][a-zа-яё0-9\-]*", w)
    return m.group(0) if m else w


def _acc_head_token(title: str) -> str:
    """Первое слово тайтла (кириллица/латиница/цифры/дефис)."""
    t = title.strip().lower()
    m = re.match(r"[a-zа-яё0-9][a-zа-яё0-9\-]*", t)
    return m.group(0) if m else ""


def _acc_matches(head: str, core: str) -> bool:
    """Голова тайтла = аксессуарный корень (точное совпадение или общий корень
    5+ букв — терпимо к падежам: «насадки»/«насадка»)."""
    if not core:
        return False
    if head == core:
        return True
    return len(head) >= 5 and len(core) >= 5 and head[:5] == core[:5]


def is_accessory(title: str) -> bool:
    """ИСТОЧНИК — аксессуар/запчасть? Предикат «аксессуар, а не полный товар»:

    решает ГОЛОВА тайтла (товар НАЧИНАЕТСЯ с аксессуарного слова) или форма
    «для <модель>» в начале. Полный товар с аксессуаром внутри названия
    («…с насадками», «…с зарядным устройством в комплекте», «…чехол в подарок»)
    НЕ отбрасывается — сравниваем только первое слово, а не любую подстроку.
    """
    if not title:
        return False
    load()  # гарантированно сливает stop_patterns категорий и их корни
    t = title.strip().lower()
    if not t:
        return False
    if t.startswith("для ") or t == "для":
        return True
    head = _acc_head_token(t)
    return any(_acc_matches(head, core) for core in _accessory_cores)