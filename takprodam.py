# -*- coding: utf-8 -*-
"""ТакПродам (партнёрская платформа Admitad) — волна 5Б, 16.12.2026.

Только ЧТЕНИЕ: каталог офферов, категории, комиссии. Денежные операции
(вывод средств) в API нет и здесь не делается — выплаты делает владелец
в кабинете.

Особенности API (проверено живьём 16.12.2026 на source_id=26514):
  * авторизация: заголовок `Authorization: Bearer <токен>`;
  * ТЕКСТОВОГО ПОИСКА НЕТ — у /product/ есть только source_id, marketplace,
    category_id, payment_type, page, limit. Поэтому каталог категорий и
    товары категорий кэшируются, а подбор товара под запрос делается
    локально по тайтлу (`find`).
  * `marketplace` принимает нижний регистр («ozon» — работает, «Ozon» — 422);
  * в каталоге у каждого оффера есть price, commission, tracking_link,
    external_link, legal_text (маркировка рекламы).

Ключи: TAKPRODAM_ENABLED, TAKPRODAM_TOKEN, TAKPRODAM_SOURCE_ID (config.py).
Выключено по умолчанию — при выключенном модуле все функции молча возвращают
пустоту и ничего не спрашивают.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import urllib.parse

import aiohttp

import config
import store

log = logging.getLogger(__name__)

TABLE = "takprodam_cache"
_last_alert = 0.0


def _alert(msg: str) -> None:
    """Предупреждение не чаще config.TAKPRODAM_ALERT_GAP_S секунд."""
    global _last_alert
    now = time.monotonic()
    if now - _last_alert < config.TAKPRODAM_ALERT_GAP_S:
        return
    _last_alert = now
    log.warning(msg)


def enabled() -> bool:
    """Модуль включён владельцем и у него есть токен с площадкой."""
    return bool(config.TAKPRODAM_ENABLED and config.TAKPRODAM_TOKEN
                and config.TAKPRODAM_SOURCE_ID)


def _key(*parts) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


async def _get(path: str, params: dict) -> dict | None:
    """GET /v2/publisher/<path>. Любая ошибка → None (модуль не роняет бота)."""
    if not enabled():
        return None
    url = config.TAKPRODAM_BASE.rstrip("/") + "/" + path.lstrip("/")
    query = dict(params)
    query.setdefault("source_id", config.TAKPRODAM_SOURCE_ID)
    headers = {
        "Authorization": "Bearer " + config.TAKPRODAM_TOKEN,
        "Accept": "application/json",
        # WAF отбивает клиентов без нормального UA (проверено: curl 200, python 403)
        "User-Agent": config.WB_UA,
    }
    try:
        timeout = aiohttp.ClientTimeout(total=config.TAKPRODAM_TIMEOUT)
        data = None
        for attempt in (1, 2):
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(url, params=query, headers=headers) as resp:
                    if resp.status == 429 and attempt == 1:
                        # Лимит частоты: пауза и ОДИН повтор без алерта. 429 на
                        # прогреве каталога иначе оставлял парт-ссылки пустыми
                        # до следующего прогрева (проверено 16.12.2026).
                        try:
                            wait = float(resp.headers.get("Retry-After") or 0)
                        except Exception:
                            wait = 0.0
                        await asyncio.sleep(min(max(wait, 1.0), 10.0))
                        continue
                    if resp.status == 401:
                        _alert("ТакПродам: токен недействителен (401) — проверь "
                               "TAKPRODAM_TOKEN в .env")
                        return None
                    if resp.status != 200:
                        _alert("ТакПродам: HTTP %s на /%s" % (resp.status, path))
                        return None
                    data = await resp.json(content_type=None)
                    break
    except Exception as e:
        _alert("ТакПродам: ошибка запроса /%s (%s)" % (path, type(e).__name__))
        return None
    return data if isinstance(data, dict) else None


def _items(data: dict | None) -> list[dict]:
    if not data:
        return []
    items = data.get("items")
    if isinstance(items, list):
        return [i for i in items if isinstance(i, dict)]
    return []


def _norm_item(it: dict) -> dict:
    """Цена API в рублях → внутренние price_u (копейки), как в остальных модулях."""
    price = it.get("price")
    price_u = None
    if isinstance(price, (int, float)) and price > 0:
        price_u = int(round(price * 100))
    elif isinstance(price, str) and price.strip():
        # «1 299,90 ₽» → 1299.90: убираем всё, кроме цифр, точки и запятой,
        # запятая становится точкой, разделители тысяч отбрасываются
        cleaned = "".join(ch for ch in price if ch.isdigit() or ch in ".,")
        cleaned = cleaned.replace(",", ".").strip(".")
        try:
            price_u = int(round(float(cleaned) * 100))
            if price_u <= 0:
                price_u = None
        except (ValueError, TypeError):
            price_u = None
    commission = it.get("commission")
    commission_u = None
    if isinstance(commission, (int, float)) and commission > 0:
        commission_u = int(round(commission * 100))
    return {
        "title": (it.get("title") or "").strip()[:200],
        "price_u": price_u,
        "commission_u": commission_u,
        "tracking_link": it.get("tracking_link") or "",
        "external_link": it.get("external_link") or "",
        "sku": str(it.get("sku") or it.get("product_id") or ""),
        "marketplace": (it.get("marketplace_title")
                        or it.get("store_title") or ""),
        "category": it.get("product_category") or "",
        "payment_type": it.get("payment_type") or "",
        "legal_text": it.get("legal_text") or "",
    }


async def categories(force: bool = False) -> list[dict]:
    """Категории продвижения (дерево API свёрнуто в плоский список)."""
    key = _key("categories")
    if not force:
        cached = store.cache_get(TABLE, "key", key, config.TAKPRODAM_CATEGORY_TTL)
        if cached:
            data = cached[1]
            if isinstance(data, list):
                return data
    data = await _get("product-category/", {})
    out: list[dict] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("id") is not None and node.get("title"):
                out.append({"id": node.get("id"), "title": str(node.get("title"))})
            for child in node.get("children") or []:
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    try:
        if isinstance(data, dict):
            walk(data.get("items") or data.get("data") or data)
    except Exception as e:
        _alert("ТакПродам: сбой разбора категорий (%s)" % type(e).__name__)
        return []
    if out:
        try:
            store.cache_set(TABLE, "key", key, out)
        except Exception as e:
            log.info("ТакПродам: не удалось закешировать категории (%s)", type(e).__name__)
    return out


async def products(category_id: int | None = None, marketplace: str = "",
                   pages: int = 1, force: bool = False) -> list[dict]:
    """Товары офферов (нормализованные). marketplace — нижний регистр («ozon»)."""
    mp = (marketplace or "").lower()
    key = _key("products", category_id or "", mp, pages)
    if not force:
        cached = store.cache_get(TABLE, "key", key, config.TAKPRODAM_PRODUCT_TTL)
        if cached and isinstance(cached[1], list):
            return cached[1]
    out: list[dict] = []
    try:
        for page in range(1, max(1, pages) + 1):
            params = {"page": page, "limit": config.TAKPRODAM_PAGE_LIMIT}
            if category_id is not None:
                params["category_id"] = category_id
            if mp:
                params["marketplace"] = mp
            batch = _items(await _get("product/", params))
            out.extend(_norm_item(i) for i in batch)
            if len(batch) < config.TAKPRODAM_PAGE_LIMIT:
                break
    except Exception as e:  # модуль для бота: наружу — только пустота
        _alert("ТакПродам: сбой загрузки каталога (%s)" % type(e).__name__)
        return []
    if out:
        try:
            store.cache_set(TABLE, "key", key, out)
        except Exception as e:
            log.info("ТакПродам: не удалось закешировать каталог (%s)", type(e).__name__)
    return out


def _tokens(title: str) -> set[str]:
    raw = "".join(ch.lower() if ch.isalnum() else " " for ch in (title or ""))
    return {t for t in raw.split() if len(t) > 2}


def find(query: str, limit: int = 5, categories_ids: list[int] | None = None,
         marketplace: str = "") -> list[dict]:
    """Подбор офферов под запрос: локальный фильтр по тайтлу из кэша категорий."""
    if not enabled():
        return []
    q = _tokens(query)
    if not q:
        return []
    ids = categories_ids or [c["id"] for c in _categories_sync()][:20]
    best: list[tuple[int, dict]] = []
    for cid in ids:
        for it in _products_sync(cid, marketplace):
            t = _tokens(it["title"])
            if not t:
                continue
            inter = len(q & t)
            if inter == 0:
                continue
            score = inter / len(q | t)
            if it["price_u"] and it["tracking_link"]:
                score += 0.1
            best.append((score, it))
    best.sort(key=lambda kv: -kv[0])
    return [it for _, it in best[:limit]]


def _categories_sync() -> list[dict]:
    key = _key("categories")
    cached = store.cache_get(TABLE, "key", key, config.TAKPRODAM_CATEGORY_TTL)
    return cached[1] if cached and isinstance(cached[1], list) else []


def _products_sync(category_id: int, marketplace: str) -> list[dict]:
    mp = (marketplace or "").lower()
    key = _key("products", category_id, mp, 1)
    cached = store.cache_get(TABLE, "key", key, config.TAKPRODAM_PRODUCT_TTL)
    return cached[1] if cached and isinstance(cached[1], list) else []


async def commissions(status: str = "", limit: int = 50) -> list[dict]:
    """Начисления: status — pending/approved/declined (пусто = все)."""
    params = {"limit": max(1, min(limit, 1000)), "page": 1}
    if status:
        params["status"] = status
    try:
        return _items(await _get("commission/", params))
    except Exception as e:
        _alert("ТакПродам: сбой загрузки комиссий (%s)" % type(e).__name__)
        return []


async def income_summary() -> dict:
    """Сводка для владельца: сколько начислено, подтверждено и сколько до порога."""
    rows = await commissions(limit=200)
    total_u = approved_u = pending_u = 0
    for r in rows:
        amt = r.get("commission_amount")
        if isinstance(amt, (int, float)):
            u = int(round(amt * 100))
            total_u += u
            st = str(r.get("status") or "")
            if st == "approved":
                approved_u += u
            elif st == "pending":
                pending_u += u
    return {"rows": len(rows), "total_u": total_u, "approved_u": approved_u,
            "pending_u": pending_u, "payout_min_u": 3000 * 100}


# --- Волна 5В: партнёрская подмена ссылок (16.12.2026) ---------------------
# Денежная зона. Правила владельца:
#   * цену в сравнении НЕ подменяем — показываем цену площадки из выдачи;
#   * legal_text (маркировка «Реклама») обязателен — это закон;
#   * награда/доход покупателю не показываются ни в каком виде;
#   * нет подтверждённого совпадения товара → обычная ссылка площадки;
#   * всё выключено флагом TAKPRODAM_ENABLED.
# Подбор товара — ТЕМ ЖЕ ядром, что волны 5D/5E/5F (идентичность названия),
# плюс допуск по цене: парт-ссылка ведёт на другой SKU того же товара — это
# ошибка дороже упущенной комиссии.

_PLATFORM_MARKETPLACE = {"wb": "wildberries", "ozon": "ozon"}
_last_warm = 0.0


def _core_tokens(text: str) -> set[str]:
    """Стеммированное ядро названия: канон типа изделия/терминов (5D–5F)."""
    import cross

    norm = cross._syn_normalize(cross._strip_parens(text or ""))
    out: set[str] = set()
    for w in cross._sig_words(norm):
        w = w.lower().replace("ё", "е")
        if len(w) >= 3:
            out.add(cross._stem(w))
    return out


_side_cache: dict[str, tuple[set[str], set[str], set[str]]] = {}


def _side(title: str) -> tuple[set[str], set[str], set[str]]:
    """Ядро/бренды/модели названия с мемоизацией.

    Каталог партнёра перебирается на каждый вывод сравнения (до 4000 карточек),
    поэтому регекспы считаются один раз на тайтл, а не на каждый клик.
    """
    hit = _side_cache.get(title)
    if hit is not None:
        return hit
    import cross

    hit = (_core_tokens(title), cross.brand_tokens(title),
           set(cross.model_tokens(title)))
    if len(_side_cache) > 20000:
        _side_cache.clear()
    _side_cache[title] = hit
    return hit


def same_product(title: str, offer_title: str) -> bool:
    """Партнёрский оффер — тот же товар, что и наша карточка?

    Консервативно: конфликт класса изделия, формы, объёма, бренда или модели —
    отказ. Совпадение названия — по доле общих стемов ядра (порог в config).
    """
    import cross

    if not title or not offer_title:
        return False
    try:
        if cross.is_accessory(offer_title):
            return False
        if cross._type_conflict(title, offer_title):
            return False
        if cross._form_conflict(title, offer_title):
            return False
        if cross._volume_conflict(title, offer_title):
            return False
        if cross._line_conflict(title, offer_title):
            return False
        if cross._tail_extension(title, offer_title):
            return False
    except Exception:
        return False
    a, a_brand, a_model = _side(title)
    b, b_brand, b_model = _side(offer_title)
    if a_brand and not (a_brand & b_brand):
        return False
    # Числа в названиях одежды/косметики — артикул и размер (урок 5E), поэтому
    # индексы без букв не требуем: иначе «Greenland Winter Parka W 575» никогда
    # не совпадёт с партнёрской карточкой без артикула. Буквенно-цифровые
    # модели (s24, n4000) сверяются жёстко.
    a_letters = {t for t in a_model if any(ch.isalpha() for ch in t)}
    if a_letters and not (a_letters & b_model):
        return False
    if len(a) < 2 or len(b) < 2:
        return False
    inter = len(a & b)
    if inter < config.TAKPRODAM_MATCH_MIN_TOKENS:
        return False
    return (inter / len(a | b)) >= config.TAKPRODAM_MATCH_MIN_JACCARD


def _subid(platform: str, title: str) -> str:
    """Канал атрибуции владельца: <префикс><площадка>_<hash8 тайтла>."""
    raw = "%s|%s" % (platform or "", title or "")
    h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
    return "%s%s_%s" % (config.TAKPRODAM_SUBID_PREFIX, platform or "x", h)


def with_subid(url: str, subid: str) -> str:
    """Добавить subid, не перетирая уже существующий параметр."""
    if not url or not subid:
        return url
    try:
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if any(k == "subid" for k, _ in query):
            return url
        query.append(("subid", subid))
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path,
                                        urllib.parse.urlencode(query),
                                        parts.fragment))
    except Exception:
        return url


async def _catalog(marketplace: str) -> list[dict]:
    """Товары каталога из кэша; пустой кэш → один прогрев (не чаще N сек)."""
    global _last_warm

    out: list[dict] = []
    ids = [c["id"] for c in _categories_sync()[:config.TAKPRODAM_MAX_CATEGORIES]]
    if not ids:
        # пустой кэш категорий (первый запуск после деплоя) — один запрос
        try:
            await categories()
        except Exception:
            return out
        ids = [c["id"] for c in _categories_sync()[:config.TAKPRODAM_MAX_CATEGORIES]]
    for cid in ids:
        out.extend(_products_sync(cid, marketplace))
        if len(out) >= config.TAKPRODAM_CATALOG_LIMIT:
            return out[:config.TAKPRODAM_CATALOG_LIMIT]
    if out:
        return out
    now = time.monotonic()
    if now - _last_warm < config.TAKPRODAM_WARM_GAP_S:
        return out
    _last_warm = now
    for cid in ids[:config.TAKPRODAM_WARM_CATEGORIES]:
        try:
            out.extend(await products(cid, marketplace))
        except Exception:
            continue
    return out


async def partner_for(offer: dict, title: str = "") -> dict | None:
    """Партнёрский оффер под элемент сравнения — или None (обычная ссылка).

    offer — элемент из cross.offers(): platform, url, price_u, title.
    title — название товара пользователя (если у элемента своего тайтла нет).
    Возвращает {"tracking_link","legal_text","price_u","commission_u"}; цену
    сравнения не подменяет — она только для сверки идентичности SKU.
    """
    try:
        if not enabled():
            return None
        plat = (offer.get("platform") or "").lower()
        if plat not in _PLATFORM_MARKETPLACE:
            return None
        card = offer.get("title") or ""
        ref_price = offer.get("price_u") or None
        if not card and not title:
            return None
        best: tuple[float, dict] | None = None
        for it in await _catalog(_PLATFORM_MARKETPLACE[plat]):
            if not it.get("tracking_link"):
                continue
            if ref_price and it.get("price_u"):
                diff = abs(it["price_u"] - ref_price) / max(1, ref_price)
                if diff > config.TAKPRODAM_PRICE_TOL:
                    continue
            if not (same_product(card or title, it["title"])
                    or (card and same_product(title, it["title"]))):
                continue
            a, b = _core_tokens(card or title), _core_tokens(it["title"])
            score = (len(a & b) / len(a | b)) if (a | b) else 0.0
            if best is None or score > best[0]:
                best = (score, it)
        if best is None:
            return None
        it = best[1]
        sid = _subid(plat, card or title)
        return {
            "tracking_link": with_subid(it["tracking_link"], sid),
            "legal_text": it.get("legal_text") or config.TAKPRODAM_AD_MARK,
            "price_u": it.get("price_u"),
            "commission_u": it.get("commission_u"),
            "subid": sid,
        }
    except Exception as e:
        _alert("ТакПродам: сбой подбора парт-ссылки (%s)" % type(e).__name__)
        return None
