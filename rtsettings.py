# -*- coding: utf-8 -*-
"""Настройки времени выполнения (17.12.2026, веб-панель webadmin.py).

Зачем: владелец меняет очередь моделей, провайдеров LLM, семантику и
поведение бота из веб-панели без перезапуска контейнера. Значения хранятся
в БД (app_settings) как переопределения и применяются к модулю config; при
старте бота apply_overrides() восстанавливает их. Секреты (API-ключи) в
интерфейс не возвращаются: только маска и признак «ключ задан».

Ключи app_settings:
  "s.<NAME>"    — скаляр (см. SCALARS / CHOICES)
  "p.<name>"    — переопределение провайдера LLM (dict полей)
  "chain"       — порядок провайдеров в цепочке (list[str])
"""
from __future__ import annotations

import copy
import logging
import re

import config
import store

log = logging.getLogger("rtsettings")

# name: (type, lo, hi, group, label)
SCALARS = {
    # --- очередь моделей / LLM ---
    "LLM_TOTAL_TIMEOUT": ("float", 5, 900, "queue",
                          "Общий дедлайн цепочки, с"),
    "LLM_TIMEOUT": ("float", 5, 900, "queue",
                    "Таймаут одного запроса к провайдеру, с"),
    "LLM_QUEUE_WAIT": ("float", 0, 300, "queue",
                       "Ожидание первого чанка (fevm), с"),
    "LLM_FEVM_COOLDOWN": ("float", 0, 900, "queue",
                          "Пауза после таймаута fevm, с"),
    "LLM_REVIEW": ("bool", None, None, "queue",
                   "Проверка ответов qwen4 моделью fevm"),
    "LLM_REVIEW_TIMEOUT": ("float", 5, 300, "queue",
                           "Таймаут проверки (review), с"),
    "LLM_REVIEW_QUEUE_WAIT": ("float", 0, 60, "queue",
                              "Ожидание слота fevm для review, с"),
    "LLM_REVIEW_MAX_TOKENS": ("int", 100, 4000, "queue",
                              "Лимит токенов review-ответа"),
    # --- семантический слой и история цен ---
    "SEMANTIC_ENABLED": ("bool", None, None, "semantic",
                         "Семантический слой (LLM-карточки и память пар)"),
    "SEMANTIC_TIMEOUT": ("float", 3, 120, "semantic",
                         "Дедлайн одного вызова семантики, с"),
    "SEMANTIC_BATCH_MAX": ("int", 1, 16, "semantic",
                           "Максимум названий в одном запросе карточек"),
    "SEMANTIC_ACC_ADD_MIN": ("float", 0, 1, "semantic",
                             "Порог уверенности для отказа «не сам товар»"),
    "SEMANTIC_CARD_TTL_DAYS": ("int", 1, 3650, "semantic",
                               "TTL кэша карточек, дней"),
    "SEMANTIC_DECISION_TTL_DAYS": ("int", 1, 3650, "semantic",
                                   "TTL памяти решений LLM/семантики, дней"),
    "PRICE_HIST_MIN_N": ("int", 1, 100, "semantic",
                         "Минимум наблюдений истории цен для флага"),
    "PRICE_HIST_DAYS": ("int", 1, 3650, "semantic",
                        "Окно истории цен, дней"),
    # --- поведение бота ---
    "AUTO_COMPARE": ("bool", None, None, "bot",
                     "Автосравнение после карточки товара"),
    "SUSPICIOUS_VS_SOURCE_RATIO": ("float", 0.05, 5, "bot",
                                   "Порог «подозрительно дешево» к своей цене"),
    "AVITO_MIN_SAVING_RATIO": ("float", 0, 1, "bot",
                               "Мин. выгода для рекомендации б/у Авито"),
    "WATCH_INTERVAL_SEC": ("int", 60, 86400, "bot",
                           "Интервал проверки подписок, с"),
    "WATCH_DROP_PCT": ("float", 1, 90, "bot",
                       "Стандартный порог снижения цены, %"),
    "EVENTS_KEEP_DAYS": ("int", 1, 365, "bot",
                         "Сколько дней хранить события статистики"),
    # --- P1/P2 (22.12.2026): кэш офферов, watch, фидбек, A/B, vision ---
    "SEMANTIC_CALIBRATE": ("bool", None, None, "semantic",
                           "Калибровка порогов уверенности по фидбеку"),
    "SEMANTIC_CALIBRATE_MIN_N": ("int", 5, 100000, "semantic",
                                 "Минимум оценок для калибровки"),
    "NO_NAME_MIN_SIM": ("float", 0, 1, "semantic",
                        "Порог похожести названий для no-name"),
    "LLM_RISK_REVIEW": ("bool", None, None, "queue",
                        "LLM-ревью только рискованных ответов"),
    "REVIEW_RISK_DISCOUNT_PCT": ("float", 0, 100, "queue",
                                 "Скидка, выше которой ответ считается рискованным, %"),
    "OFFERS_CACHE_TTL_S": ("int", 0, 86400, "bot",
                           "TTL кэша офферов, с"),
    "PLATFORM_TIMEOUT_S": ("float", 1, 120, "bot",
                           "Дедлайн площадки при сравнении, с"),
    "WATCH_BATCH_SIZE": ("int", 1, 50, "bot",
                         "Размер батча watch-очереди"),
    "WATCH_NEAR_MULT": ("float", 1, 10, "bot",
                        "Во сколько раз цена выше цели — опрос чаще"),
    "WATCH_NEAR_INTERVAL_S": ("int", 60, 86400, "bot",
                              "Интервал опроса около цели, с"),
    "FEEDBACK_ENABLED": ("bool", None, None, "bot",
                         "Кнопки обратной связи 👍/👎/🤔"),
    "FEEDBACK_REVIEW_INTERVAL_S": ("int", 3600, 2592000, "bot",
                                   "Период недельного разбора фидбека, с"),
    "DIGEST_ENABLED": ("bool", None, None, "bot",
                       "Дайджест подписок"),
    "DIGEST_INTERVAL_S": ("int", 3600, 604800, "bot",
                          "Период дайджеста, с"),
    "DIGEST_MIN_PCT": ("float", 1, 90, "bot",
                       "Мин. снижение для дайджеста, %"),
    "AB_ENABLED": ("bool", None, None, "bot",
                   "A/B-тест промптов и правил"),
    "VISION_ENABLED": ("bool", None, None, "bot",
                       "Поиск по скриншоту (vision)"),
    "TAKPRODAM_ENABLED": ("bool", None, None, "bot",
                          "Партнёрские ссылки ТакПродам (только подтверждённый тот же товар)"),
    "YM_PARTNER_ENABLED": ("bool", None, None, "bot",
                           "Реферальные ссылки Яндекс Маркета (с маркировкой ЕРИР)"),
    # --- Волна 36 (26.12.2026): UX-ручки и кэш вердиктов ---
    "DELIVERY_DISPLAY": ("str", None, None, "bot",
                         "Отображение доставки: separate (отдельно) / merged"),
    "AVITO_USED_BLOCK": ("bool", None, None, "bot",
                         "Блок «дешевле, но б/у» на Авито"),
    "PLATFORM_TIMEOUT_WB": ("float", 1, 300, "bot",
                            "Таймаут WB при сравнении, с"),
    "PLATFORM_TIMEOUT_OZON": ("float", 1, 300, "bot",
                              "Таймаут Ozon при сравнении, с"),
    "PLATFORM_TIMEOUT_AVITO": ("float", 1, 300, "bot",
                               "Таймаут Авито при сравнении, с"),
    "PLATFORM_TIMEOUT_YANDEX": ("float", 1, 300, "bot",
                                "Таймаут Яндекс Маркета при сравнении, с"),
    "VERDICT_CACHE_TTL_S": ("int", 0, 86400, "bot",
                            "TTL кэша вердиктов мэтчинга «тот же товар», с"),
    "HEALTH_ALERT_ENABLED": ("bool", None, None, "bot",
                             "Алерт админу о падении /health"),
    "HEALTH_COMPARE_MIN_SHARE": ("float", 0, 1, "bot",
                                 "Мин. доля успешных сравнений для алерта"),
}

# Строковые настройки с фиксированным набором значений.
CHOICES = {
    "effort": ["", "off", "low", "medium", "high"],
    "busy_when": ["any", "all"],
    "DELIVERY_DISPLAY": ["separate", "merged"],
}

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
_URL_RE = re.compile(r"^https?://[^\s]+$")

_BUILTIN = copy.deepcopy(getattr(config, "LLM_DEFAULT_ENDPOINTS", {})
                         or config.LLM_ENDPOINTS)
_BUILTIN_CHAIN = list(getattr(config, "LLM_DEFAULT_CHAIN", None)
                      or config.LLM_CHAIN)

_PROVIDER_FIELDS = ("model", "base_url", "api_key", "effort", "queue_wait",
                    "busy_when", "status_url", "slots_urls")


def _coerce(name: str, value):
    """Привести значение скаляра к типу; ValueError при ошибке."""
    typ, lo, hi, _grp, _lbl = SCALARS[name]
    if typ == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        s = str(value).strip().lower()
        if s in ("1", "true", "yes", "on", "да"):
            return True
        if s in ("0", "false", "no", "off", "нет"):
            return False
        raise ValueError("ожидается да/нет")
    if typ == "int":
        try:
            v = int(float(str(value).replace(",", ".").strip()))
        except (TypeError, ValueError):
            raise ValueError("ожидается целое число")
        if lo is not None and v < lo:
            raise ValueError("минимум %s" % lo)
        if hi is not None and v > hi:
            raise ValueError("максимум %s" % hi)
        return v
    if typ == "float":
        try:
            v = float(str(value).replace(",", ".").strip())
        except (TypeError, ValueError):
            raise ValueError("ожидается число")
        if lo is not None and v < lo:
            raise ValueError("минимум %s" % lo)
        if hi is not None and v > hi:
            raise ValueError("максимум %s" % hi)
        return v
    if typ == "str":
        s = str(value).strip().lower()
        allowed = CHOICES.get(name)
        if allowed is not None and s not in allowed:
            raise ValueError("допустимо: %s" % ", ".join(allowed))
        return s
    return str(value)


def _validate_provider_fields(name: str, fields: dict) -> dict:
    """Проверить и привести поля провайдера к каноническому виду."""
    out = {}
    if "model" in fields:
        m = str(fields.get("model") or "").strip()
        if not m or len(m) > 120:
            raise ValueError("модель: обязательное поле, до 120 символов")
        out["model"] = m
    if "base_url" in fields:
        u = str(fields.get("base_url") or "").strip().rstrip("/")
        if not _URL_RE.match(u):
            raise ValueError("base_url: нужен адрес http(s)://…")
        out["base_url"] = u
    if "api_key" in fields:
        k = str(fields.get("api_key") or "").strip()
        if len(k) > 300:
            raise ValueError("api_key слишком длинный")
        out["api_key"] = k
    if "effort" in fields:
        e = str(fields.get("effort") or "").strip().lower()
        if e not in CHOICES["effort"]:
            raise ValueError("effort: допустимо %s" % ", ".join(
                x or "(пусто)" for x in CHOICES["effort"]))
        out["effort"] = e
    if "queue_wait" in fields:
        try:
            q = float(str(fields.get("queue_wait") or 0).replace(",", "."))
        except (TypeError, ValueError):
            raise ValueError("queue_wait: ожидается число")
        if q < 0 or q > 300:
            raise ValueError("queue_wait: 0..300 с")
        out["queue_wait"] = q
    if "busy_when" in fields:
        b = str(fields.get("busy_when") or "any").strip().lower()
        if b not in CHOICES["busy_when"]:
            raise ValueError("busy_when: any или all")
        out["busy_when"] = b
    if "status_url" in fields:
        u = str(fields.get("status_url") or "").strip()
        if u and not _URL_RE.match(u):
            raise ValueError("status_url: нужен адрес http(s)://… или пусто")
        out["status_url"] = u
    if "slots_urls" in fields:
        raw = fields.get("slots_urls")
        if isinstance(raw, str):
            raw = re.split(r"[\s,;]+", raw)
        urls = []
        for u in (raw or []):
            u = str(u).strip().rstrip("/")
            if not u:
                continue
            if not _URL_RE.match(u):
                raise ValueError("slots_urls: адрес %r не http(s)://…" % u[:60])
            urls.append(u)
        out["slots_urls"] = urls
    return out


def _stored_scalars() -> dict:
    out = {}
    for k, v in store.settings_prefix("s.").items():
        name = k[2:]
        if name in SCALARS:
            try:
                out[name] = _coerce(name, v)
            except ValueError:
                continue
    return out


_ALIASES = dict(getattr(config, "LLM_PROVIDER_ALIASES", {}) or {})


def _norm_name(name: str) -> str:
    """Старое имя провайдера (scout) → актуальное (tesla4070)."""
    n = str(name or "")
    return _ALIASES.get(n, n)


def _stored_providers() -> dict:
    out = {}
    for k, v in store.settings_prefix("p.").items():
        if isinstance(v, dict):
            n = _norm_name(k[2:])
            out.setdefault(n, v)
    return out


def _build_providers() -> dict:
    eps = copy.deepcopy(_BUILTIN)
    for name, ov in _stored_providers().items():
        if not _NAME_RE.match(name) or not isinstance(ov, dict):
            continue
        cur = eps.get(name) or {"name": name, "api_key": "",
                                "status_url": "", "slots_urls": [],
                                "busy_when": "any", "effort": "",
                                "queue_wait": 0.0, "base_url": "", "model": ""}
        cur = dict(cur)
        for f in _PROVIDER_FIELDS:
            if f in ov:
                cur[f] = copy.deepcopy(ov[f])
        cur["name"] = name
        cur.setdefault("slots_urls", [])
        eps[name] = cur
    return eps


def apply_overrides() -> None:
    """Применить сохранённые переопределения к config (старт и после правок)."""
    eps = _build_providers()
    config.LLM_ENDPOINTS = eps
    stored_chain = store.setting_get("chain", None)
    if isinstance(stored_chain, list):
        chain = [_norm_name(n) for n in stored_chain
                 if isinstance(n, str) and _norm_name(n) in eps]
        if not chain:
            chain = [n for n in _BUILTIN_CHAIN if n in eps] or \
                    [n for n in eps if eps[n].get("api_key")]
    else:
        chain = [n for n in _BUILTIN_CHAIN if n in eps] or list(eps)
    config.LLM_CHAIN = chain
    for name, val in _stored_scalars().items():
        try:
            setattr(config, name, _coerce(name, val))
        except ValueError:
            continue


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "••••"
    return key[:3] + "…" + key[-3:]


def get_state() -> dict:
    """Текущее состояние для UI: скаляры (с метаданными), провайдеры
    (ключи замаскированы), порядок цепочки, значения по умолчанию."""
    eps = getattr(config, "LLM_ENDPOINTS", {}) or {}
    chain = list(getattr(config, "LLM_CHAIN", []) or [])
    providers = []
    for name, ep in eps.items():
        providers.append({
            "name": name,
            "builtin": name in _BUILTIN,
            "enabled": name in chain,
            "model": ep.get("model") or "",
            "base_url": ep.get("base_url") or "",
            "api_key_masked": _mask_key(ep.get("api_key") or ""),
            "has_api_key": bool(ep.get("api_key")),
            "effort": ep.get("effort") or "",
            "queue_wait": float(ep.get("queue_wait") or 0),
            "busy_when": ep.get("busy_when") or "any",
            "status_url": ep.get("status_url") or "",
            "slots_urls": list(ep.get("slots_urls") or []),
        })
    meta = {}
    for k, (typ, lo, hi, grp, lbl) in SCALARS.items():
        meta[k] = {"type": typ, "min": lo, "max": hi, "group": grp,
                   "label": lbl, "value": getattr(config, k, None)}
        if typ == "str" and k in CHOICES:
            meta[k]["choices"] = list(CHOICES[k])
    return {
        "scalars": {k: getattr(config, k, None) for k in SCALARS},
        "meta": meta,
        "providers": providers,
        "chain": chain,
        "choices": CHOICES,
        "defaults": {
            "chain": list(_BUILTIN_CHAIN),
            "providers": list(_BUILTIN.keys()),
        },
    }


def update_scalars(values: dict) -> tuple[bool, str]:
    """Сохранить и применить скаляры. Все проверяются до записи."""
    if not isinstance(values, dict):
        return False, "ожидается объект настроек"
    checked = {}
    for k, v in values.items():
        if k not in SCALARS:
            return False, "неизвестная настройка: %s" % k
        try:
            checked[k] = _coerce(k, v)
        except ValueError as e:
            return False, "%s: %s" % (k, e)
    for k, v in checked.items():
        store.setting_set("s." + k, v)
    for k, v in checked.items():
        setattr(config, k, v)
    return True, ""


def reset_scalars(names: list | None = None) -> tuple[bool, str]:
    """Сбросить скаляры к значениям из .env (всем или перечисленным)."""
    names = list(SCALARS) if not names else list(names)
    for k in names:
        if k not in SCALARS:
            continue
        store.setting_delete("s." + k)
    # Значения по умолчанию: перечитываем .env-файл заново, не трогая
    # уже изменённые переменные окружения процесса.
    import os  # noqa: PLC0415
    from dotenv import dotenv_values  # noqa: PLC0415
    defaults = dotenv_values(config.PROJECT_DIR / ".env")
    for k in names:
        if k not in SCALARS:
            continue
        typ, lo, hi, _g, _l = SCALARS[k]
        raw = os.getenv(k, defaults.get(k))
        if raw is None:
            # в .env не задано — берём значение, зафиксированное при импорте
            raw = _IMPORT_DEFAULTS.get(k)
        try:
            setattr(config, k, _coerce(k, raw))
        except ValueError:
            pass
    return True, ""


def update_provider(name: str, fields: dict) -> tuple[bool, str]:
    """Изменить провайдера (встроенного или добавленного)."""
    name = _norm_name(name)
    if not isinstance(name, str) or not _NAME_RE.match(name):
        return False, "имя провайдера: латиница/цифры, 2–32 символа"
    if not isinstance(fields, dict):
        return False, "ожидается объект полей"
    eps = getattr(config, "LLM_ENDPOINTS", {}) or {}
    if name not in eps:
        return False, "провайдер не найден: %s" % name
    try:
        upd = _validate_provider_fields(name, fields)
    except ValueError as e:
        return False, str(e)
    # Пустой api_key из формы = «не менять». Снять ключ можно reset-ом.
    if "api_key" in upd and not upd["api_key"]:
        upd.pop("api_key")
    stored = _stored_providers().get(name, {})
    stored = dict(stored)
    stored.update(upd)
    store.setting_set("p." + name, stored)
    if "enabled" in fields:
        chain = list(getattr(config, "LLM_CHAIN", []) or [])
        flag = _coerce("LLM_REVIEW", fields.get("enabled"))
        if flag and name not in chain:
            chain.append(name)
        elif not flag and name in chain:
            chain = [n for n in chain if n != name]
        store.setting_set("chain", chain)
    apply_overrides()
    return True, ""


def add_provider(fields: dict) -> tuple[bool, str]:
    """Добавить нового провайдера LLM (OpenAI-совместимый endpoint)."""
    if not isinstance(fields, dict):
        return False, "ожидается объект полей"
    name = str(fields.get("name") or "").strip().lower()
    if not _NAME_RE.match(name):
        return False, "имя: латиница/цифры/дефис, 2–32 символа"
    if name in (getattr(config, "LLM_ENDPOINTS", {}) or {}):
        return False, "провайдер с именем %s уже есть" % name
    base = {"name": name, "model": "", "base_url": "", "api_key": "",
            "effort": "", "queue_wait": 0.0, "busy_when": "any",
            "status_url": "", "slots_urls": []}
    merged = dict(base)
    merged.update({k: v for k, v in fields.items() if k != "name"})
    if not str(merged.get("model") or "").strip():
        return False, "модель: обязательное поле"
    if not str(merged.get("base_url") or "").strip():
        return False, "base_url: обязательное поле"
    try:
        upd = _validate_provider_fields(name, merged)
    except ValueError as e:
        return False, str(e)
    spec = dict(base)
    spec.update(upd)
    store.setting_set("p." + name, spec)
    chain = list(getattr(config, "LLM_CHAIN", []) or [])
    enabled = fields.get("enabled", True)
    try:
        enabled = _coerce("LLM_REVIEW", enabled)
    except ValueError:
        enabled = True
    if enabled and name not in chain:
        chain.append(name)
    store.setting_set("chain", chain)
    apply_overrides()
    return True, ""


def delete_provider(name: str) -> tuple[bool, str]:
    """Удалить добавленного провайдера (встроенные можно только отключить)."""
    name = _norm_name(name)
    if name in _BUILTIN:
        return False, "встроенного провайдера нельзя удалить — только отключить"
    eps = getattr(config, "LLM_ENDPOINTS", {}) or {}
    if name not in eps:
        return False, "провайдер не найден"
    store.setting_delete("p." + name)
    chain = [n for n in (getattr(config, "LLM_CHAIN", []) or []) if n != name]
    store.setting_set("chain", chain)
    apply_overrides()
    return True, ""


def set_chain(chain: list) -> tuple[bool, str]:
    """Задать порядок очереди моделей (провайдеров)."""
    eps = getattr(config, "LLM_ENDPOINTS", {}) or {}
    if not isinstance(chain, list):
        return False, "chain: ожидается список имён"
    out = []
    for n in chain:
        n = _norm_name(str(n).strip())
        if n not in eps:
            return False, "неизвестный провайдер: %s" % n
        if n not in out:
            out.append(n)
    if not out:
        return False, "цепочка не может быть пустой"
    store.setting_set("chain", out)
    apply_overrides()
    return True, ""


def reset_provider(name: str) -> tuple[bool, str]:
    """Вернуть встроенному провайдеру значения из .env."""
    name = _norm_name(name)
    if name not in _BUILTIN:
        return delete_provider(name)
    store.setting_delete("p." + name)
    apply_overrides()
    return True, ""


def reset_chain() -> tuple[bool, str]:
    store.setting_delete("chain")
    apply_overrides()
    return True, ""


_IMPORT_DEFAULTS = {k: getattr(config, k, None) for k in SCALARS}
