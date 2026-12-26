# -*- coding: utf-8 -*-
"""Ozon: карточка, другие продавцы и отзывы через локальный браузерный релей.

Данные берутся из page API Ozon (entrypoint-api.bx) — релей выполняет
same-origin fetch из живой вкладки Edge (см. relay.py), потому что сырые
HTTP-клиенты Ozon режет по отпечатку/челленджу. Форматы — см.
research/ozon-api-factsheet-2026-12.md §5.

Волна 33 — добавочные поля карточки (существующие ключи не меняются):
  seller_name / seller_rating — продавец основной карточки (виджет продавца
    или JSON-LD offers.seller); нет данных → None (не угадываем).
  in_stock — честный признак наличия: True/False по isAvailable, None если
    поле отсутствует (старый ключ available сохранён как был).
  delivery_text / delivery_days / delivery_cost_u — доставка отдельной строкой:
    текст, срок в днях (None если не распознан), стоимость в копейках
    (0 при «бесплатно», None если неизвестно). В цену товара не сливается.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
from urllib.parse import quote

import aiohttp

import config
import store

log = logging.getLogger("ozon_api")


class OzonError(Exception):
    """Ozon недоступен / ответ не распознан."""


# ---------------- цены ----------------

def _price_to_u(value) -> int | None:
    """«1 234 ₽» / «1 234,56 ₽» / 1234 (рубли числом) → копейки."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(round(float(value) * 100))
    s = str(value)
    m = re.search(r"(\d[\d\s\u00a0\u202f]*)(?:[,.](\d{1,2}))?\s*₽", s)
    if m:
        rub = int(re.sub(r"\D", "", m.group(1)))
        kop = int((m.group(2) or "0").ljust(2, "0")[:2])
        return rub * 100 + kop
    digits = re.sub(r"\D", "", s)
    if digits and len(digits) <= 8:
        return int(digits) * 100
    return None


def _extract_price(node) -> int | None:
    """Узел цены произвольной формы: строка / {price:…} / {cardPrice:{price:…}}."""
    if node is None:
        return None
    if isinstance(node, (str, int, float)) and not isinstance(node, bool):
        return _price_to_u(node)
    if isinstance(node, dict):
        for key in ("cardPrice", "price", "card_price", "value"):
            if key in node:
                r = _extract_price(node[key])
                if r:
                    return r
    return None


# ---------------- релей ----------------

async def _page(site_path: str) -> dict:
    """Запрос page API Ozon через релей. site_path — путь сайта (/product/...)."""
    inner = quote(site_path, safe="/")
    api_path = f"/api/entrypoint-api.bx/page/json/v2?url={inner}"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(
                config.RELAY_URL + "/fetch",
                params={"site": "ozon", "path": api_path},
                timeout=aiohttp.ClientTimeout(total=config.OZON_FETCH_TIMEOUT),
            ) as r:
                if r.status != 200:
                    raise OzonError(f"релей HTTP {r.status}")
                data = await r.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        # TimeoutError — релей завис на тяжёлой странице (Edge перезапустится сам)
        raise OzonError(f"релей недоступен ({type(e).__name__})") from e
    if not data.get("ok"):
        raise OzonError(str(data.get("error") or "релей вернул ошибку")[:120])
    try:
        return json.loads(data.get("body") or "{}")
    except ValueError as e:
        raise OzonError("Ozon вернул не JSON") from e


# ---------------- короткие ссылки ----------------

SHORT_JS = r"""(function(){
  return JSON.stringify({url: location.href, title: document.title});
})()"""


async def _dom(url: str, js: str, wait_ms: int = 7000) -> str:
    """Навигация вкладки Ozon в релее + JS в отрисованном DOM."""
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                config.RELAY_URL + "/dom",
                json={"url": url, "js": js, "wait_ms": wait_ms},
                timeout=aiohttp.ClientTimeout(
                    total=config.OZON_FETCH_TIMEOUT + wait_ms / 1000),
            ) as r:
                data = await r.json()
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise OzonError(f"релей недоступен ({type(e).__name__})") from e
    if not data.get("ok"):
        raise OzonError(str(data.get("error") or "релей вернул ошибку")[:120])
    return str(data.get("value") or "")


async def resolve_short(url: str) -> int | None:
    """Короткая ссылка ozon.ru/t/… → SKU товара (по редиректу в живом релее)."""
    url = (url or "").strip()
    if not re.search(r"ozon\.(?:ru|by|kz)/t/", url, re.I):
        return None
    url = re.sub(r"^https?://(?:www\.)?ozon\.(?:ru|by|kz)/",
                 "https://www.ozon.ru/", url, flags=re.I)
    val = await _dom(url, SHORT_JS, 7000)
    try:
        final = str((json.loads(val) or {}).get("url") or "")
    except ValueError:
        return None
    m = re.search(r"/product/(?:[^/?#]*-)?(\d{6,})", final)
    if m:
        return int(m.group(1))
    m = re.search(r"[?&]product_id=(\d{6,})", final)
    return int(m.group(1)) if m else None


# ---------------- парсинг виджетов ----------------

def _widgets(page: dict) -> dict:
    out = {}
    for k, v in (page.get("widgetStates") or {}).items():
        try:
            out[k] = json.loads(v) if isinstance(v, str) else v
        except ValueError:
            continue
    return out


def _by_prefix(widgets: dict, *prefixes: str) -> dict | None:
    for prefix in prefixes:
        for k, v in widgets.items():
            if (k == prefix or k.startswith(prefix + "-")) and isinstance(v, dict):
                return v
    return None


def _rich_text(node) -> str:
    """Brand/название в виджетах бывает rich-text деревом/списком спанов."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        for key in ("content", "text", "title", "value"):
            if key in node:
                r = _rich_text(node[key])
                if r:
                    return r
        return ""
    if isinstance(node, (list, tuple)):
        parts = [_rich_text(x) for x in node]
        return "".join(p for p in parts if p).strip()
    return str(node)


def _unavailable_page(page: dict, widgets: dict) -> bool:
    """Ozon отдал не карточку, а заглушку «нет в наличии»/поиск по товару."""
    if any(str(k).startswith("webOutOfStock") for k in (widgets or {})):
        return True
    pi = page.get("pageInfo") or {}
    return str(pi.get("pageType") or "").lower() == "search"


def is_unavailable_error(err) -> bool:
    """Семантическая недоступность товара, а НЕ техническая ошибка релея.

    «релей недоступен (TimeoutError)» содержит подстроку «недоступен» —
    раньше из-за этого сбой релея показывался как «товар снят с продажи».
    """
    s = str(err or "").lower()
    return "товар недоступен" in s or "снят с продажи" in s


def _jsonld(page: dict) -> dict:
    for s in ((page.get("seo") or {}).get("script") or []):
        if (s.get("type") or "").lower() != "application/ld+json":
            continue
        try:
            d = json.loads(s.get("innerHTML") or "")
        except ValueError:
            continue
        items = d if isinstance(d, list) else [d]
        for it in items:
            if isinstance(it, dict) and (it.get("@type") == "Product"
                                         or "aggregateRating" in it):
                return it
    return {}


# ---------------- волна 33: продавец, наличие, доставка ----------------

_SELLER_WIDGET_PREFIXES = ("webSellerCard", "webProductSeller", "webSellerInfo",
                           "webSellerBlock", "webOfferSeller", "webSeller")

# Ключи с текстом в виджетах доставки (остальное не трогаем — не выдумываем).
_DELIVERY_TEXT_KEYS = ("text", "deliveryText", "caption", "title", "subtitle",
                       "message", "deliveryDescription")


def _num_or_none(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_seller(widgets: dict, ld: dict) -> tuple[str | None, float | None]:
    """Продавец основной карточки: (имя, рейтинг) или (None, None).

    Ищем виджет продавца и JSON-LD (offers.seller / seller). Нет данных →
    None: рейтинг товара из aggregateRating НЕ выдаём за рейтинг продавца.
    """
    name: str | None = None
    rating: float | None = None
    w = _by_prefix(widgets, *_SELLER_WIDGET_PREFIXES) or {}
    if w:
        cand = w.get("seller") if isinstance(w.get("seller"), dict) else w
        name = _rich_text(cand.get("name") or cand.get("sellerName")
                          or cand.get("title")) or None
        for rk in ("rating", "sellerRating", "totalScore", "score", "ratingValue"):
            r = cand.get(rk)
            if isinstance(r, dict):
                r = r.get("totalScore") or r.get("value") or r.get("rating")
            rt = _num_or_none(r)
            if rt is not None:
                rating = rt
                break
    if not name or rating is None:
        offers = ld.get("offers") if isinstance(ld.get("offers"), dict) else {}
        seller = offers.get("seller") or ld.get("seller")
        if isinstance(seller, dict):
            if not name:
                name = _rich_text(seller.get("name")) or None
            if rating is None:
                rating = _num_or_none(seller.get("ratingValue")
                                      or seller.get("rating"))
        elif isinstance(seller, str) and not name:
            name = seller
    return (name or None, rating)


def _collect_delivery_text(node, depth: int = 0) -> str:
    """Рекурсивно собирает текст из виджета доставки (только текстовые ключи)."""
    if depth > 4:
        return ""
    if isinstance(node, str):
        return node
    parts: list[str] = []
    if isinstance(node, dict):
        for key in _DELIVERY_TEXT_KEYS:
            if key in node:
                parts.append(_collect_delivery_text(node[key], depth + 1))
        if not parts:
            for v in node.values():
                if isinstance(v, (dict, list)):
                    parts.append(_collect_delivery_text(v, depth + 1))
    elif isinstance(node, (list, tuple)):
        for v in node:
            parts.append(_collect_delivery_text(v, depth + 1))
    return " ".join(p for p in parts if p).strip()


def _parse_delivery(text) -> tuple[int | None, int | None]:
    """Текст доставки → (дней, стоимость в копейках). Не распознано → None.

    «завтра»→1, «послезавтра»→2, «сегодня»→0, «N дней»→N;
    «бесплатно»→0 ₽, «N ₽»→копейки. Ничего не выдумываем.
    """
    s = str(text or "").lower()
    days: int | None = None
    if "послезавтра" in s:
        days = 2
    elif "завтра" in s:
        days = 1
    elif "сегодня" in s:
        days = 0
    else:
        m = re.search(r"(\d{1,2})\s*(?:[-—–]\s*\d{1,2}\s*)?(?:день|дня|дней|дн)", s)
        if m:
            days = int(m.group(1))
    cost: int | None = None
    if re.search(r"бесплатн", s):
        cost = 0
    else:
        m = re.search(r"(\d[\d\s\u00a0]*)\s*₽", s)
        if m:
            cost = int(re.sub(r"\D", "", m.group(1))) * 100
    return days, cost


def _extract_delivery(widgets: dict) -> dict:
    """Доставка из виджетов Ozon: текст/срок/стоимость. Нет данных → None'ы."""
    text = ""
    for k, v in (widgets or {}).items():
        if "delivery" not in str(k).lower():
            continue
        t = _collect_delivery_text(v)
        if t and len(t) > len(text):
            text = t
    text = re.sub(r"\s+", " ", text).strip()[:200] or None
    days, cost = _parse_delivery(text)
    return {"delivery_text": text, "delivery_days": days, "delivery_cost_u": cost}


def _ensure_card_keys(data: dict) -> dict:
    """Старые записи кэша могут не содержать новых полей — добавляем честно."""
    data.setdefault("in_stock", None)
    data.setdefault("seller_name", None)
    data.setdefault("seller_rating", None)
    data.setdefault("delivery_text", None)
    data.setdefault("delivery_days", None)
    data.setdefault("delivery_cost_u", None)
    return data


# ---------------- карточка ----------------

async def card(sku: int, force: bool = False) -> dict:
    if not force:
        hit = store.cache_get("ozon_card_cache", "sku", sku, config.OZON_CARD_TTL)
        if hit:
            return _ensure_card_keys(hit[1])
    page = await _page(f"/product/{sku}/")
    w = _widgets(page)
    ld = _jsonld(page)
    heading = _by_prefix(w, "webProductHeading") or {}
    price_w = _by_prefix(w, "webPrice", "webPriceV2") or {}
    score = _by_prefix(w, "webSingleProductScore") or {}
    brand_w = _by_prefix(w, "webBrand") or {}
    offers = ld.get("offers") if isinstance(ld.get("offers"), dict) else {}
    agg = ld.get("aggregateRating") if isinstance(ld.get("aggregateRating"), dict) else {}

    name = html.unescape(str(heading.get("title") or ld.get("name") or ""))
    if not name:
        if _unavailable_page(page, w):
            raise OzonError("товар недоступен или снят с продажи")
        raise OzonError("карточка не распознана")

    price_u = _price_to_u(price_w.get("price"))
    card_price_u = _price_to_u(price_w.get("cardPrice"))
    orig_u = None
    if price_w.get("showOriginalPrice"):
        orig_u = _price_to_u(price_w.get("originalPrice"))
    if price_u is None:
        price_u = _price_to_u(offers.get("price"))

    rating = agg.get("ratingValue")
    feedbacks = agg.get("reviewCount")
    text = score.get("text") or ""
    if rating is None and text:
        m = re.search(r"([\d]+[.,]?\d*)", text)
        if m:
            try:
                rating = float(m.group(1).replace(",", "."))
            except ValueError:
                pass
    if feedbacks is None and text:
        m = re.search(r"([\d\s\u00a0]+)\s*отзыв", text)
        if m:
            feedbacks = int(re.sub(r"\D", "", m.group(1)) or 0)
    try:
        feedbacks = int(feedbacks) if feedbacks is not None else None
    except (TypeError, ValueError):
        feedbacks = None

    brand = _rich_text(((brand_w.get("content") or {}).get("title"))) if brand_w else ""
    if not brand:
        b = ld.get("brand")
        brand = (b.get("name") if isinstance(b, dict) else b) or ""

    try:
        rating = float(rating) if rating is not None else None
    except (TypeError, ValueError):
        rating = None
    try:
        feedbacks = int(feedbacks) if feedbacks is not None else None
    except (TypeError, ValueError):
        feedbacks = None
    sku_w = _by_prefix(w, "webDetailSKU") or {}
    card_sku = sku_w.get("copyText")

    # короткие характеристики (диагональ, память, материал…) — для точного
    # мэтчинга «те же параметры» (12.12.2026): берём из webShortCharacteristics
    char_w = _by_prefix(w, "webShortCharacteristics") or {}
    char_parts: list[str] = []
    for ch in char_w.get("characteristics") or []:
        title = "".join(t.get("content") or ""
                        for t in (ch.get("title") or {}).get("textRs") or [])
        vals = [v.get("text") or "" for v in ch.get("values") or []
                if v.get("text")]
        if not title or not vals or title.startswith("Обязательные программы"):
            continue
        char_parts.append(f"{title}: {', '.join(vals)}")
    characteristics = "; ".join(char_parts)

    # главное фото: webGallery.coverImage → images[0].src → JSON-LD image[0]
    gal = _by_prefix(w, "webGallery") or {}
    photo = str(gal.get("coverImage") or "")
    if not photo:
        imgs = gal.get("images") or []
        if imgs and isinstance(imgs[0], dict):
            photo = str(imgs[0].get("src") or "")
    if not photo:
        li = ld.get("image")
        if isinstance(li, list) and li:
            photo = str(li[0] or "")
        elif isinstance(li, str):
            photo = li

    # Волна 33: продавец карточки, честное наличие, доставка отдельной строкой.
    seller_name, seller_rating = _extract_seller(w, ld)
    delivery = _extract_delivery(w)
    is_available = price_w.get("isAvailable")
    in_stock = None if is_available is None else bool(is_available)

    data = {
        "sku": int(card_sku) if str(card_sku or "").isdigit() else sku,
        "name": name,
        "brand": brand,
        "price_u": price_u,
        "card_price_u": card_price_u,
        "original_price_u": orig_u,
        "available": price_w.get("isAvailable") is not False,
        "in_stock": in_stock,
        "seller_name": seller_name,
        "seller_rating": seller_rating,
        "delivery_text": delivery["delivery_text"],
        "delivery_days": delivery["delivery_days"],
        "delivery_cost_u": delivery["delivery_cost_u"],
        "rating": rating,
        "feedbacks": feedbacks,
        "photo": photo or None,
        "characteristics": characteristics,
        "url": f"{config.OZON_BASE}/product/{sku}/",
    }
    store.cache_set("ozon_card_cache", "sku", sku, data)
    return data


# ---------------- другие продавцы ----------------

async def sellers(sku: int, force: bool = False) -> dict:
    if not force:
        hit = store.cache_get("ozon_sellers_cache", "sku", sku,
                              config.OZON_SELLERS_TTL)
        if hit:
            return hit[1]
    page = await _page(f"/modal/otherOffersFromSellers?product_id={sku}&sort=price")
    w = _widgets(page)
    lst = _by_prefix(w, "webSellerList") or {}
    if not lst:
        widgets = page.get("widgets")
        if isinstance(widgets, dict):
            lst = widgets.get("webSellerList") or {}
    items = []
    for s in (lst.get("sellers") or []):
        if not isinstance(s, dict):
            continue
        rt = ((s.get("rating") or {}).get("totalScore"))
        try:
            rt = round(float(rt), 1) if rt is not None else None
        except (TypeError, ValueError):
            rt = None
        items.append({
            "sku": s.get("sku"),
            "name": s.get("name") or "",
            "price_u": _extract_price(s.get("price")),
            "rating": rt,
            "reviews": ((s.get("rating") or {}).get("reviewsCount")),
        })
    prices = [i["price_u"] for i in items if i["price_u"]]
    out = {"sellers": items, "count": len(items),
           "min_price_u": min(prices) if prices else None}
    store.cache_set("ozon_sellers_cache", "sku", sku, out)
    return out


# ---------------- отзывы ----------------

async def reviews(sku: int, force: bool = False) -> dict:
    if not force:
        hit = store.cache_get("ozon_reviews_cache", "sku", sku,
                              config.OZON_REVIEWS_TTL)
        if hit:
            return hit[1]
    page = await _page(f"/product/{sku}/reviews/?sort=usefulness_desc")
    w = _widgets(page)
    lst = _by_prefix(w, "webListReviews") or {}
    out_items = []
    for r in (lst.get("reviews") or []):
        if not isinstance(r, dict):
            continue
        content = r.get("content") or {}
        text = content.get("comment") or ""
        if not text:
            continue
        out_items.append({
            "text": re.sub(r"\s+", " ", str(text)).strip()[:400],
            "score": content.get("score"),
        })
    out = {"total": (lst.get("paging") or {}).get("total"),
           "reviews": out_items[:8]}
    if out_items:
        store.cache_set("ozon_reviews_cache", "sku", sku, out)
    return out


# ---------------- поиск ----------------

def _tile_offer(item: dict) -> dict | None:
    """Товар из плитки поиска Ozon: sku, название, цена, ссылка."""
    if not isinstance(item, dict):
        return None
    sku = item.get("sku") or item.get("id")
    if not sku:
        return None
    link = ((item.get("action") or {}).get("link") or f"/product/{sku}/")
    if link.startswith("/"):
        link = config.OZON_BASE + link
    title, price_u = "", None
    for st in item.get("mainState") or []:
        if not isinstance(st, dict):
            continue
        t = st.get("type")
        if t == "textDS" and st.get("id") == "name":
            title = html.unescape(((st.get("textDS") or {}).get("text") or "").strip())
        elif t == "priceV2":
            for p in ((st.get("priceV2") or {}).get("price") or []):
                if isinstance(p, dict) and p.get("textStyle") == "PRICE":
                    price_u = _price_to_u(p.get("text"))
                    break
        elif t == "webPrice" and price_u is None:
            # webPrice/webPriceV2 — реальное поле цены в выдаче Ozon (там же
            # его читает карточка товара, ozon_api._by_prefix "webPrice");
            # если priceV2 не отдал цену — пробуем его, чтобы товар не терялся.
            price_u = _extract_price(st.get("webPrice"))
    if not title:
        return None
    # Цены может не быть вовсе (рекламная/спец. плитка) — товар НЕ выбрасываем:
    # price_u=None доходит до сравнения, рендер покажет «цена не указана».
    return {"sku": str(sku), "title": title[:160], "price_u": price_u,
            "url": link.split("?")[0]}


async def search(query: str, limit: int = 30,
                 force: bool = False) -> list[dict]:
    """Поиск товаров Ozon по тексту. Возвращает [{sku,title,price_u,url}]."""
    query = (query or "").strip()[:120]
    if not query:
        return []
    key = hashlib.md5(f"ozon|{query.lower()}".encode("utf-8")).hexdigest()
    if not force:
        hit = store.cache_get("ozon_search_cache", "key", key,
                              config.OZON_SEARCH_TTL)
        if hit:
            return hit[1].get("items", [])[:limit]
    page = await _page("/search/?text=" + quote(query) + "&from_global=true")
    w = _widgets(page)
    grid = None
    for k, v in w.items():
        if k.startswith("tileGridDesktop") and isinstance(v, dict):
            grid = v
            break
    items = []
    for it in (grid or {}).get("items") or []:
        offer = _tile_offer(it)
        if offer:
            items.append(offer)
    store.cache_set("ozon_search_cache", "key", key, {"items": items})
    return items[:limit]