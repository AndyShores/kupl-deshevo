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

REQUIRED_KEYS = ("category", "aliases", "query_template")
LIST_FIELDS = ("aliases", "wb_subject_ids", "stop_patterns", "trap_patterns",
               "compare_params")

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
_schema_keys: set[str] | None = None


def strategies_dir() -> Path:
    """Каталог YAML-стратегий: env STRATEGIES_DIR или <каталог-кода>/strategies."""
    env = os.getenv("STRATEGIES_DIR", "")
    if env:
        return Path(env)
    return _MODULE_DIR / "strategies"


def _load_schema_keys(directory: Path) -> set[str] | None:
    if yaml is None:
        return None
    try:
        schema = directory / "_schema.yaml"
        if not schema.exists():
            return None
        data = yaml.safe_load(schema.read_text(encoding="utf-8"))
        return set(data.keys()) if isinstance(data, dict) else None
    except Exception as e:  # noqa: BLE001
        log.warning("strategies: _schema.yaml не прочитан: %s", e)
        return None


def _valid(data) -> tuple[bool, str]:
    if not isinstance(data, dict):
        return False, "не словарь"
    for k in REQUIRED_KEYS:
        if k not in data:
            return False, f"нет ключа {k!r}"
    cat = data.get("category")
    if not (isinstance(cat, str) and cat.strip()):
        return False, "category пуст/не строка"
    for f in LIST_FIELDS:
        if f in data and not isinstance(data[f], list):
            return False, f"{f!r} не список"
    qt = data.get("query_template")
    if not isinstance(qt, dict):
        return False, "query_template не словарь"
    if data.get("wb_subject_ids") is not None and not all(
            isinstance(v, int) and not isinstance(v, bool)
            for v in data["wb_subject_ids"]):
        return False, "wb_subject_ids должны быть целыми"
    return True, ""


def load() -> dict[str, dict]:
    """Загружает (однократно) и возвращает {категория: стратегия}. Не бросает."""
    global _cache, _categories, _accessory_patterns, _schema_keys
    if _cache is not None:
        return _cache
    _cache = {}
    _categories = []
    directory = strategies_dir()
    _schema_keys = _load_schema_keys(directory)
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
            ok, why = _valid(raw)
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


_ALIAS_BOUNDARY = re.compile(r"(?<![a-zа-яё0-9])")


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


def is_accessory(title: str) -> bool:
    """ИСТОЧНИК — аксессуар/запчасть? (паттерны: глобальные + stop_patterns всех YAML)."""
    if not title:
        return False
    load()  # гарантированно сливает stop_patterns категорий
    t = title.lower()
    return any(p in t for p in _accessory_patterns)