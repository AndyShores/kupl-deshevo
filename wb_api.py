# -*- coding: utf-8 -*-
"""Транспорт WB: curl_cffi (chrome-отпечаток) + куки из token.json + SQLite-кеш.

Эндпоинты (см. research/wb-api-factsheet-2026-12.md):
  поиск       /__internal/u-search/exactmatch/ru/common/v4/search
  карточка    /__internal/u-card/cards/v4/detail   (цен в ответе НЕТ)
  дубликаты   /__internal/meta/duplicates/ru/common/v8/search
  отзывы      статика feedbackNN.wbbasket.ru (без куки)

Волна 33 — добавочные ключи цены (существующие salePriceU/priceU не меняются):
  price_kind    — откуда реально взята цена: "salePriceU" (старый формат),
                  "sizes.product", "priceInfo.discounted", "priceInfo.price"
                  или None (цен в ответе нет вовсе — например, card-эндпоинт);
  price_source  — тот же источник подробнее (путь в JSON-ответе);
  wallet_price_u — цена «по карте/кошельку», ТОЛЬКО если поле реально
                  присутствует в ответе (sizes[].price/walletPrice и др.);
                  никогда не вычисляется как скидка — фиктивной «-3% wallet»
                  цены не существует (решение владельца).
Базовая цена остаётся в priceU (копейки), sale-цена в salePriceU.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import random
import re
import time
from urllib.parse import quote

from curl_cffi.requests import AsyncSession

import config
import store

log = logging.getLogger("wb_api")

MIN_INTERVAL = 2.0          # минимальный интервал между запросами к WB
CONCURRENCY = 2             # максимум одновременных запросов
DEAD_TOKEN_STATUSES = (498, 403, 429, 451)

_next_slot = 0.0
_slot_lock = asyncio.Lock()
_sem = asyncio.Semaphore(CONCURRENCY)
_session: AsyncSession | None = None


def _headers(ua: str) -> dict:
    return {
        "User-Agent": ua,
        "deviceid": config.DEVICEID,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "ru-RU,ru;q=0.9",
        "Origin": config.WB_BASE,
        "Referer": config.WB_BASE + "/",
    }


async def _get_session() -> AsyncSession:
    global _session
    if _session is None:
        _session = AsyncSession(impersonate="chrome", timeout=25,
                                headers=None)  # заголовки — на запрос
    return _session


async def _throttle() -> None:
    """Глобальная очередь: параллельно <= CONCURRENCY, интервал >= 2 с + джиттер."""
    global _next_slot
    async with _slot_lock:
        now = time.monotonic()
        wait = _next_slot - now
        if wait < 0:
            wait = 0.0
        _next_slot = max(now, _next_slot) + MIN_INTERVAL + random.uniform(0.0, 0.7)
    if wait:
        await asyncio.sleep(wait)


class WbError(Exception):
    """WB недоступна (нет токена / смерть токена / сеть)."""


class TokenDead(WbError):
    pass


class WbNotFound(WbError):
    """Товар снят с продажи/не найден (WB вернула пустой products)."""


async def _raw_get(url: str, *, cookies: dict | None = None,
                   use_token: bool = True) -> tuple[int, object]:
    """GET через curl_cffi. Возвращает (status, json_или_None)."""
    sess = await _get_session()
    tok = store.fresh_token() if use_token else None
    kwargs = {"headers": _headers((tok or {}).get("ua") or config.WB_UA),
              "impersonate": "chrome"}
    if cookies:
        kwargs["cookies"] = cookies
    async with _sem:
        await _throttle()
        resp = await sess.get(url, **kwargs)
    status = resp.status_code
    data = None
    if status == 200:
        try:
            data = resp.json()
        except (ValueError, json.JSONDecodeError):
            data = None
            status = 498  # HTML вместо JSON = мёртвый токен
    return status, data


async def _api_get(path_and_query: str) -> dict:
    """Запрос к __internal с куками. 498/403 → инвалидация токена + 1 повтор.

    Бросает TokenDead / WbError, если живой ответ получить не удалось.
    """
    last_err: Exception = TokenDead("нет куки-токена")
    for attempt in (1, 2):
        tok = store.fresh_token()
        if not tok and attempt == 1:
            # демон работает в другом процессе: ждём, пока он положит пару
            tok = await _fresh_token_wait()
        if not tok:
            last_err = TokenDead("нет свежего куки-токена (демон не отдал пару)")
            continue
        cookies = {
            "_wbauid": tok["wbauid"],
            "x_wbaas_token": tok["x_wbaas_token"],
        }
        try:
            status, data = await _raw_get(config.WB_BASE + path_and_query,
                                          cookies=cookies)
        except Exception as e:  # сеть/таймаут curl_cffi
            raise WbError(f"сеть: {e}") from e
        if status == 200 and isinstance(data, dict):
            return data
        if status in DEAD_TOKEN_STATUSES:
            store.invalidate_token(stale=tok)
            last_err = TokenDead(f"токен мёртв (HTTP {status})")
            log.warning("attempt %d: HTTP %s — токен инвалидирован", attempt, status)
            if attempt == 1:
                # даём демону снять новый токен и повторяем с ним (не 2 с)
                tok2 = await _fresh_token_wait()
                if not tok2:
                    last_err = TokenDead(
                        "нет свежего куки-токена (демон не отдал пару)")
            continue
        raise WbError(f"HTTP {status}")
    raise last_err


async def _fresh_token_wait(wait_sec: float | None = None) -> dict | None:
    """Дождаться свежего токена от демона (флаг refresh уже выставлен).

    18.12.2026 (прогон 999): демон проверяет флаг раз в 30 с и тратит ~8 с на
    навигацию Edge, поэтому 3-секундного ожидания не хватало — все параллельные
    запросы в окне обновления падали с «демон не отдал пару». Ждём до
    config.WB_TOKEN_WAIT_SEC (по умолчанию 45 с), опрос раз в секунду.
    """
    tok = store.fresh_token()
    if tok:
        return tok
    store.signal_refresh()
    wait = float(getattr(config, "WB_TOKEN_WAIT_SEC", 45.0)) \
        if wait_sec is None else float(wait_sec)
    deadline = time.monotonic() + max(0.0, wait)
    while time.monotonic() < deadline:
        await asyncio.sleep(1.0)
        tok = store.fresh_token()
        if tok:
            return tok
    return None


def _q(extra: str = "") -> str:
    return config.WB_QUERY + ("&" + extra if extra else "")


def _extract_products(payload: dict) -> list:
    """WB рандомно отдаёт два формата: товары в data.products или верхним уровнем."""
    d = payload.get("data")
    if isinstance(d, dict) and isinstance(d.get("products"), list) and d["products"]:
        return d["products"]
    if isinstance(payload.get("products"), list):
        return payload["products"]
    return []


# Возможные имена «цены по карте/кошельку» в ответах WB (волна 33). Проверяем
# только НАЛИЧИЕ поля; нет поля — None. Выдуманную скидку не создаём.
_WALLET_KEYS = ("walletPrice", "wallet_price", "cwalletPrice", "cardPrice",
                "card_price", "priceWithCard", "price_with_card", "wallet")


def _wallet_price_u(p: dict) -> int | None:
    """Цена «по карте/кошельку» (копейки), если WB реально вернула такое поле."""
    containers = [p]
    for sz in p.get("sizes") or []:
        if not isinstance(sz, dict):
            continue
        for key in ("price", "priceInfo"):
            if isinstance(sz.get(key), dict):
                containers.append(sz[key])
    for container in containers:
        for key in _WALLET_KEYS:
            v = container.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                return int(v)
    return None


def _normalize_price(p: dict) -> dict:
    """Привести к salePriceU/priceU (копейки). Новый формат: sizes[].price{basic,product}.

    Волна 33 — только добавочные ключи (старые salePriceU/priceU не трогаем):
    price_kind / price_source — откуда реально взята цена; wallet_price_u —
    цена «по карте», только если поле реально присутствует в ответе.
    """
    if p.get("salePriceU"):
        p.setdefault("price_kind", "salePriceU")
        p.setdefault("price_source", "salePriceU")
        p.setdefault("wallet_price_u", _wallet_price_u(p))
        return p
    best = None
    best_kind: str | None = None
    best_source: str | None = None
    for sz in p.get("sizes") or []:
        if not isinstance(sz, dict):
            continue
        pr = sz.get("price") or {}
        if isinstance(pr, dict) and pr.get("product"):
            cand = (int(pr["product"]), int(pr.get("basic") or pr["product"]))
            if best is None or cand < best:
                best = cand
                best_kind = "sizes.product"
                best_source = "sizes[].price.product"
            continue
        pi = sz.get("priceInfo") or {}
        if isinstance(pi, dict) and (pi.get("discountedPrice") or pi.get("price")):
            sale = pi.get("discountedPrice") or pi.get("price")
            basic = pi.get("originalPrice") or pi.get("price") or sale
            cand = (int(sale), int(basic))
            if best is None or cand < best:
                best = cand
                best_kind = ("priceInfo.discounted" if pi.get("discountedPrice")
                             else "priceInfo.price")
                best_source = "sizes[].priceInfo"
    if best:
        p["salePriceU"], p["priceU"] = best[0], best[1]
        p["price_kind"], p["price_source"] = best_kind, best_source
    p.setdefault("price_kind", None)
    p.setdefault("price_source", None)
    p.setdefault("wallet_price_u", _wallet_price_u(p))
    return p


def _ensure_price_keys(p: dict) -> dict:
    """Старые записи кэша могут не содержать новых полей — добавляем честно."""
    p.setdefault("price_kind", None)
    p.setdefault("price_source", None)
    p.setdefault("wallet_price_u", None)
    return p


# ---------------- поиск ----------------

def cache_key(query: str, price_min_u: int | None = None,
              price_max_u: int | None = None) -> str:
    """Ключ кэша поиска: запрос + ценовой диапазон (копейки).

    23.12.2026: выдача WB с priceU-фильтром другая — диапазон входит в ключ,
    чтобы «наушники до 15000» и «наушники» не смешивались в кэше.
    """
    price_tag = ""
    if price_min_u is not None or price_max_u is not None:
        price_tag = f"|p{int(price_min_u or 0)}-{int(price_max_u or 0)}"
    return hashlib.md5((query.strip().lower() + price_tag).encode("utf-8")).hexdigest()


async def search(query: str, force: bool = False,
                 price_min_u: int | None = None,
                 price_max_u: int | None = None) -> tuple[list[dict], float | None]:
    """Топ релевантных товаров. Возвращает (товары, ts_источника|None).

    ts=None → данные живые; ts — отдаём из кеша («данные от ЧЧ:ММ»).
    Кеш-провал при живом токene бросает WbError.

    23.12.2026: price_min_u/price_max_u (копейки) → серверный фильтр WB
    priceU=<min>;<max>. Проверено живьём: sort=popular без диапазона отдаёт
    в основном копеечные реплики («наушники» — 418–15 233 ₽, медиана 1 665 ₽),
    а priceU=300000;1500000 — товары 3 000–14 165 ₽ (Sven, JBL, AKG, Huawei).
    """
    qh = cache_key(query, price_min_u, price_max_u)
    if not force:
        hit = store.cache_get("search_cache", "query_hash", qh, config.SEARCH_TTL)
        if hit:
            return ([_ensure_price_keys(p)
                     for p in hit[1].get("products", [])
                     if isinstance(p, dict)], hit[0])
    price_q = ""
    if price_min_u is not None or price_max_u is not None:
        _lo = int(price_min_u or 0)
        _hi = int(price_max_u) if price_max_u is not None else 10 ** 12
        price_q = f"&priceU={_lo};{_hi}"
    url = "/__internal/u-search/exactmatch/ru/common/v4/search?" + _q(
        f"page=1&query={quote(query.strip())}&resultset=catalog&sort=popular"
        f"{price_q}")
    # сервер иногда отдаёт урезанный вариант (1 товар) — до 2 повторов
    products: list = []
    for attempt in range(3):
        data = await _api_get(url)
        products = [_normalize_price(p) for p in _extract_products(data)
                    if isinstance(p, dict)]
        if len(products) >= 5:
            break
    if products:
        # 17.12.2026: урезанную выдачу (1 товар — часто нерелевантный мусор,
        # «куртка зимняя» → кроссовки) в кэш не кладём.
        if len(products) > 1:
            store.cache_set("search_cache", "query_hash", qh,
                            {"products": products})
        # копим историю цен по товарам выдачи (M7, 25.12.2026: один
        # executemany на всю пачку вместо N INSERT на каждый товар).
        vals = []
        for p in products[:20]:
            try:
                vals.append((int(p["id"]), p.get("salePriceU"), None))
            except (KeyError, TypeError, ValueError):
                pass
        if vals:
            try:
                store.record_prices_batch(vals)
            except Exception:  # noqa: BLE001
                pass
        # 23.12.2026: реальная выдача с текстом запроса — для /top и контента.
        try:
            store.search_log_add(query, products, price_min_u, price_max_u)
        except Exception:  # noqa: BLE001 — лог поиска не должен ломать поиск
            pass
    return products, None


# ---------------- карточка ----------------

async def card(nm: int, force: bool = False) -> tuple[dict | None, float | None]:
    if not force:
        hit = store.cache_get("card_cache", "nm", nm, config.CARD_TTL)
        if hit:
            return hit[1], hit[0]
    url = "/__internal/u-card/cards/v4/detail?" + _q(f"mtype=257&nm={nm}")
    data = await _api_get(url)
    # ответ лежит в fields или products[0] — устойчиво к обоим
    fields = data.get("fields") or {}
    if fields:
        def f(key):
            item = fields.get(key) or {}
            return item.get("value") if isinstance(item, dict) else None
        c = {
            "nm": nm,
            "name": html.unescape(str(f("name") or "")) or None,
            "brand": html.unescape(str(f("brand") or "")) or None,
            "supplier": html.unescape(str(f("supplier") or "")) or None,
            "supplierId": f("supplierId"), "matchId": f("matchId"),
            "root": f("root"), "rating": f("rating"), "feedbacks": f("feedbacks"),
            "reviewRating": f("reviewRating"), "weight": f("weight"),
            # Волна 33: у card-эндпоинта цен в ответе НЕТ — честно None,
            # а не выдуманная цена/скидка.
            "price_kind": None, "price_source": None, "wallet_price_u": None,
        }
    else:
        prods = _extract_products(data)
        if not prods and isinstance(data.get("products"), list) \
                and not data["products"]:
            # 20.12.2026 (прогон g): WB на снятый/несуществующий nm отдаёт
            # HTTP 200 {"products": []} — это не сбой кук, а «товара нет».
            raise WbNotFound("товар не найден на Wildberries "
                             "(снят с продажи или ссылка устарела)")
        c = _normalize_price(prods[0]) if prods and isinstance(prods[0], dict) else None
        if c is not None:
            c.setdefault("nm", nm)
    if c:
        store.cache_set("card_cache", "nm", nm, c)
    return c, None


# ---------------- фото (CDN basket-NN.wbbasket.ru) ----------------

# Card API URL фото не отдаёт (только число pics). Формат URL (проверен
# живьём 11.12.2026 на трёх артикулах):
#   https://basket-{NN}.wbbasket.ru/vol{vol}/part{part}/{nm}/images/big/{i}.webp
#   vol = nm // 100_000, part = nm // 1_000
# Маппинг vol→NN WB со временем расширяет (vol 7094 → basket-34, vol 5604 →
# basket-29), поэтому хост находим пробой Range-запросом и кешируем на vol.
_PHOTO_HOST_MIN, _PHOTO_HOST_MAX = 1, 60
_PHOTO_PROBE_BATCH = 10


def photo_cdn_url(nm: int, host: int, index: int = 1) -> str:
    vol, part = nm // 100_000, nm // 1_000
    return (f"https://basket-{host:02d}.wbbasket.ru/vol{vol}/part{part}/"
            f"{nm}/images/big/{index}.webp")


async def _probe_host(nm: int, host: int) -> bool:
    try:
        sess = await _get_session()
        resp = await sess.get(photo_cdn_url(nm, host),
                              headers={"Range": "bytes=0-99"}, timeout=10)
        return resp.status_code in (200, 206)
    except Exception:
        return False


async def _discover_photo_host(nm: int) -> int | None:
    """Проба basket-хостов: начинаем с хоста ближайшего известного vol."""
    near = store.wb_photo_host_nearest(nm // 100_000)
    order = list(range(_PHOTO_HOST_MIN, _PHOTO_HOST_MAX + 1))
    if near:
        order.sort(key=lambda h: (abs(h - near), h))
    for start in range(0, len(order), _PHOTO_PROBE_BATCH):
        batch = order[start:start + _PHOTO_PROBE_BATCH]
        results = await asyncio.gather(*(_probe_host(nm, h) for h in batch))
        for h, ok in zip(batch, results):
            if ok:
                return h
    return None


async def photo_url(nm: int) -> str | None:
    """URL главного фото товара WB или None (хост не найден/нет фото)."""
    vol = nm // 100_000
    host = store.wb_photo_host_get(vol)
    if host is None:
        host = await _discover_photo_host(nm)
        if host is None:
            return None  # негатив не кешируем: возможно, у этого nm просто нет фото
        store.wb_photo_host_set(vol, host)
    return photo_cdn_url(nm, host)


# ---------------- дубликаты / минимальная цена ----------------

async def duplicates(match_id: int, nm: int, supplier_id: int,
                     force: bool = False) -> tuple[dict | None, float | None]:
    key = f"{match_id}:{nm}:{supplier_id}"
    if not force:
        hit = store.cache_get("dup_cache", "key", key, config.DUP_TTL)
        if hit:
            return hit[1], hit[0]
    url = "/__internal/meta/duplicates/ru/common/v8/search?" + _q(
        f"locale=ru&match_id={match_id}&anchor_id={nm}"
        f"&anchor_supplier_id={supplier_id}&sort=popular&page=1")
    data = await _api_get(url)
    meta = data.get("metadata") or {}
    out = {
        "minimal_price": meta.get("minimal_price"),
        "min_price_item": meta.get("min_price_item"),
        "products": [_normalize_price(p) for p in _extract_products(data)
                     if isinstance(p, dict)],
    }
    if out["minimal_price"] is None:
        priced = [p["salePriceU"] for p in out["products"] if p.get("salePriceU")]
        if priced:
            out["minimal_price"] = min(priced)
            out["min_price_item"] = min(
                (p for p in out["products"] if p.get("salePriceU")),
                key=lambda p: p["salePriceU"])
    store.cache_set("dup_cache", "key", key, out,
                    extra={"match_id": match_id,
                           "min_price_u": out.get("minimal_price")})
    return out, None


# ---------------- отзывы (статика CDN, без куки) ----------------

# Формула из официального бандля productFeedbacksService (2026-12):
# a = root % 14_400_000; vol = a // 100_000; part = a // 1_000; dir = a.
_REVIEW_MOD = 14_400_000


def _candidate_review_urls(root: int) -> list[str]:
    a = root % _REVIEW_MOD
    vol = a // 100_000
    part = a // 1_000
    return [
        f"https://feedback{i:02d}.wbbasket.ru/vol{vol}/part{part}/{a}"
        f"/reviews/v1/ru/ru/imt/list/date/{root}.json"
        for i in range(1, 6)
    ]


def _parse_reviews(payload) -> list[dict]:
    """Устойчиво к формам feedbacksList / productsList / reviews."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    buckets = []
    for key in ("feedbacksList", "productsList", "reviews", "feedbacks"):
        val = data.get(key)
        if isinstance(val, list):
            buckets = val
            break
        if isinstance(val, dict):  # productsList может быть словарём root->list
            merged = []
            for v in val.values():
                if isinstance(v, list):
                    merged.extend(v)
            buckets = merged
            break
    out = []
    for item in buckets:
        if not isinstance(item, dict):
            continue
        text = item.get("text") or item.get("comment") or ""
        if not text and isinstance(item.get("feedbacks"), list):
            sub = item["feedbacks"][0] if item["feedbacks"] else {}
            text = sub.get("text", "") if isinstance(sub, dict) else ""
            item = {**sub, **{k: v for k, v in item.items() if k == "createdDate"}}
        rate = item.get("valProductRate") or item.get("productRate") or item.get("rate")
        out.append({
            "text": re.sub(r"\s+", " ", str(text)).strip()[:400],
            "rate": rate,
            "date": item.get("createdDate") or item.get("date") or "",
        })
    return out


async def reviews(root: int, limit: int = 8) -> tuple[list[dict], float | None, str | None]:
    """Тексты отзывов. Возвращает (отзывы, ts_из_кеша|None, ts_url_из_кеша|None)."""
    url_hit = store.cache_get("review_url_cache", "root", root, config.REVIEW_URL_TTL,
                              payload_col="url")
    r_hit = store.cache_get("reviews_cache", "root", root, config.REVIEWS_TTL,
                            payload_col="count_json")
    if r_hit:
        return r_hit[1].get("reviews", [])[:limit], r_hit[0], (url_hit[0] if url_hit else None)
    url = url_hit[1] if url_hit else None
    if not url:
        for cand in _candidate_review_urls(root):
            try:
                status, data = await _raw_get(cand, use_token=False)
            except WbError:
                continue
            except Exception:
                continue
            if status == 200 and isinstance(data, dict):
                url = cand
                store.cache_set("review_url_cache", "root", root, url,
                                payload_col="url")
                break
        else:
            return [], None, None
    if not url:
        return [], None, None
    try:
        status, data = await _raw_get(url, use_token=False)
    except Exception:
        return [], None, None
    if status != 200 or not isinstance(data, dict):
        return [], None, None
    parsed = _parse_reviews(data)
    # кеш отзывов пишем всегда (статика CDN токена не требует), но только если непусто
    if parsed:
        store.cache_set("reviews_cache", "root", root,
                        {"count": len(parsed), "reviews": parsed},
                        payload_col="count_json")
    return parsed, None, (url_hit[0] if url_hit else None)
