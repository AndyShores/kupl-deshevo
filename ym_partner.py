# -*- coding: utf-8 -*-
"""Яндекс Маркет — реферальная программа (API v3 affiliate), 23.12.2026.

Денежная зона: только создание реферальных ссылок (без выплат).
Выплаты и споры — в кабинете Яндекс Дистрибуции, здесь их нет.

Проверено живьём 23.12.2026 (clid=15673123, договор заключён):
  * GET /partner/link/create?url=...&clid=...&erid=...&format=json
    → status=OK, link.shortUrl вида https://market.yandex.ru/cc/<код>?erid=<токен>;
  * POST /marking создаёт креатив в ОРД Яндекса и выдаёт токен ERID
    (в рантайме не вызывается: креатив регистрируется владельцем один раз).

Ключи: YM_PARTNER_* (config.py). Выключено по умолчанию: при выключенном
модуле ссылки площадки не меняются и API не вызывается.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import urllib.parse

import aiohttp

import config
import store

log = logging.getLogger(__name__)

TABLE = "ym_partner_cache"
_last_alert = 0.0


def _alert(msg: str) -> None:
    """Предупреждение не чаще config.YM_PARTNER_ALERT_GAP_S секунд."""
    global _last_alert
    now = time.monotonic()
    if now - _last_alert < config.YM_PARTNER_ALERT_GAP_S:
        return
    _last_alert = now
    log.warning(msg)


def enabled() -> bool:
    """Модуль включён, есть OAuth-ключ, clid и токен маркировки ERID.

    Без ERID ссылки не подменяем: реклама без маркировки запрещена.
    """
    return bool(config.YM_PARTNER_ENABLED and config.YM_PARTNER_TOKEN
                and config.YM_PARTNER_CLID and config.YM_PARTNER_ERID)


def ad_mark() -> str:
    """Строка рекламной маркировки из config.YM_PARTNER_AD_MARK.

    23.12.2026 (решение владельца): по умолчанию пустая — в сообщениях бота
    не выводится; ERID остаётся в параметрах API и в реферальной ссылке.
    """
    return config.YM_PARTNER_AD_MARK if enabled() else ""


def _key(*parts) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def is_market_url(url: str) -> bool:
    """Ссылка ведёт на страницу Яндекс Маркета и ещё не реферальная."""
    try:
        p = urllib.parse.urlsplit((url or "").strip())
    except Exception:
        return False
    if p.scheme not in ("http", "https"):
        return False
    host = (p.hostname or "").lower()
    if not (host == "market.yandex.ru" or host.endswith(".market.yandex.ru")):
        return False
    if p.path.startswith("/cc/"):
        return False
    query = urllib.parse.parse_qsl(p.query, keep_blank_values=True)
    keys = {k.lower() for k, _ in query}
    if keys & {"clid", "refid", "utm_referral_context"}:
        return False
    return True


async def _get(path: str, params: dict) -> dict | None:
    """GET /v3/affiliate/<path>. Любая ошибка → None (модуль не роняет бота)."""
    if not enabled():
        return None
    url = config.YM_PARTNER_BASE.rstrip("/") + "/" + path.lstrip("/")
    query = dict(params)
    query.setdefault("format", "json")
    headers = {
        "Authorization": "OAuth " + config.YM_PARTNER_TOKEN,
        "Accept": "application/json",
        "User-Agent": config.WB_UA,
    }
    try:
        timeout = aiohttp.ClientTimeout(total=config.YM_PARTNER_TIMEOUT)
        for attempt in (1, 2):
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(url, params=query, headers=headers) as resp:
                    if resp.status == 429 and attempt == 1:
                        try:
                            wait = float(resp.headers.get("Retry-After") or 0)
                        except Exception:
                            wait = 0.0
                        await asyncio.sleep(min(max(wait, 1.0), 10.0))
                        continue
                    if resp.status == 401:
                        _alert("Яндекс Маркет: OAuth-ключ недействителен (401) "
                               "— проверь YM_PARTNER_TOKEN в .env")
                        return None
                    if resp.status != 200:
                        _alert("Яндекс Маркет: HTTP %s на /%s"
                               % (resp.status, path))
                        return None
                    data = await resp.json(content_type=None)
                    return data if isinstance(data, dict) else None
    except Exception as e:
        _alert("Яндекс Маркет: ошибка запроса /%s (%s)"
               % (path, type(e).__name__))
        return None
    return None


async def link_create(url: str, force: bool = False) -> dict | None:
    """Реферальная ссылка для страницы Маркета.

    Возвращает {"url", "full_url", "erid", "title", "ad_mark"} или None.
    Результат кэшируется на YM_PARTNER_TTL (ссылка ведёт на ту же страницу).
    """
    if not enabled():
        return None
    url = (url or "").strip()
    if not is_market_url(url):
        return None
    key = _key("link", url, config.YM_PARTNER_CLID, config.YM_PARTNER_ERID)
    if not force:
        try:
            cached = store.cache_get(TABLE, "key", key, config.YM_PARTNER_TTL)
        except Exception:
            cached = None
        if cached and isinstance(cached[1], dict):
            return cached[1]
    params = {"url": url, "clid": config.YM_PARTNER_CLID,
              "erid": config.YM_PARTNER_ERID}
    if config.YM_PARTNER_USE_DISCOUNT:
        params["isUseDiscount"] = 1
    if config.YM_PARTNER_VID:
        params["vid"] = config.YM_PARTNER_VID
    data = await _get("partner/link/create", params)
    if not data or str(data.get("status") or "").upper() != "OK":
        return None
    link = data.get("link") if isinstance(data.get("link"), dict) else {}
    href = (link.get("shortUrl") or link.get("url") or "").strip()
    if not href:
        return None
    out = {
        "url": href,
        "full_url": (link.get("url") or "").strip(),
        "erid": config.YM_PARTNER_ERID,
        "title": (data.get("title") or link.get("title") or ""),
        "ad_mark": ad_mark(),
    }
    try:
        store.cache_set(TABLE, "key", key, out)
    except Exception as e:
        log.info("Яндекс Маркет: не удалось закешировать ссылку (%s)",
                 type(e).__name__)
    return out


async def partner_for(url: str, title: str = "") -> dict | None:
    """Партнёрская ссылка под ссылку Маркета; None → оставить исходную.

    title не используется для подбора: API оборачивает ровно переданный URL
    (риска подмены товара нет). Сигнатура общая с takprodam.partner_for.
    """
    try:
        if not enabled() or not is_market_url(url):
            return None
        rec = await link_create(url)
        if not rec or not rec.get("url"):
            return None
        return rec
    except Exception as e:
        _alert("Яндекс Маркет: сбой создания ссылки (%s)" % type(e).__name__)
        return None
