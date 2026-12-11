# -*- coding: utf-8 -*-
"""Яндекс Маркет: карточка товара и поиск через DOM-релей (relay.py /dom).

Яндекс Маркет — SPA с антиботом SmartCaptcha: сырые HTTP-клиенты получают
страницу «Вы не робот?». Живой Edge релея проходит (карточки товаров —
стабильно, поиск — с переменным успехом; при капче бросаем YandexError).
Данные берём из отрисованного DOM по data-auto-маркерам Маркета.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from urllib.parse import quote

import aiohttp

import config
import store

log = logging.getLogger("yandex_api")


class YandexError(Exception):
    """Яндекс Маркет недоступен / капча / страница не распознана."""


ITEM_JS = r"""(function(){
  var q=function(s){return document.querySelector(s);};
  var tx=function(s){var e=q(s);return e?e.innerText.trim():null;};
  var body=document.body?document.body.innerText:'';
  var cap=/не робот/i.test(document.title||'') ||
          /Подтвердите, что запросы отправляли вы/i.test(body.slice(0,1500));
  var rateMeta=q('meta[itemprop="ratingValue"]');
  var id=null, m=location.pathname.match(/\/(\d{6,20})(?:\/|$)/);
  if(m) id=m[1];
  var pc=q('[data-auto="snippet-price-current"]'), payBadge=false;
  if(pc){
    var box=pc;
    for(var i=0;i<4 && box.parentElement;i++) box=box.parentElement;
    payBadge=Array.prototype.some.call(box.querySelectorAll('span'), function(s){
      return (s.innerText||'').trim()==='Пэй';});
  }
  var ogi=q('meta[property="og:image"]');
  return JSON.stringify({
    captcha: cap,
    id: id,
    title: (q('h1')||{}).innerText || null,
    photo: ogi ? (ogi.getAttribute('content')||null) : null,
    price: tx('[data-auto="snippet-price-current"]'),
    pay_badge: payBadge,
    old_price: tx('[data-auto="snippet-price-old"]'),
    rating: rateMeta ? rateMeta.getAttribute('content')
                     : tx('[data-auto="ratingValue"]'),
    rating_count: tx('[data-auto="ratingCount"]') ||
                  tx('[data-auto="rating-and-review-count-text"]'),
    reviews_text: tx('[data-auto="review-count-text"]'),
    seller: tx('[data-auto="shop-info-title"]'),
    seller_rating: tx('[data-auto="shop-info-rating"]'),
    delivery: tx('[data-auto="snippet-delivery-options"]') ||
              tx('[data-auto="snippet-delivery-options-title"]'),
    specs: (tx('[data-auto="specs-list-minimal"]') || '').slice(0, 800),
    brand: tx('[data-auto="product-card-vendor"]'),
    buy_now: !!q('[data-auto="default-offer-buy-now-button"]'),
    url: location.href
  });})()"""

SEARCH_JS = r"""(async function(){
  var body=function(){return document.body?document.body.innerText:'';};
  var isCap=function(){return /не робот/i.test(document.title||'') ||
    /Подтвердите, что запросы отправляли вы/i.test(body().slice(0,1500));};
  for(var i=0;i<10;i++){
    if(document.querySelectorAll('[data-auto="searchOrganic"]').length>0 || isCap()) break;
    await new Promise(function(r){setTimeout(r,1000);});
  }
  if(isCap()) return JSON.stringify({captcha:true, items:[]});
  var out=[], seen={};
  document.querySelectorAll('[data-auto="searchOrganic"]').forEach(function(card){
    var a=card.querySelector('[data-auto="snippet-link"]');
    if(!a) return;
    var href=a.getAttribute('href')||'';
    var m=href.match(/\/(?:card\/[^\/]+|product--[^\/]+)\/(\d{6,20})/);
    if(!m || seen[m[1]]) return;
    seen[m[1]]=1;
    var t=card.querySelector('[data-auto="snippet-title"]');
    var p=card.querySelector('[data-auto="snippet-price-current"]');
    var r=card.querySelector('[data-auto="reviews"]');
    out.push({
      id: m[1],
      href: href.split('?')[0],
      title: (t?t.innerText:'').trim().slice(0,160),
      price: p?p.innerText.trim():'',
      reviews: r?r.innerText.replace(/\s+/g,' ').slice(0,80):''
    });
  });
  return JSON.stringify({captcha:false, items:out});})()"""


def _rub_to_u(text) -> int | None:
    """«21 838 ₽» → копейки."""
    if text is None:
        return None
    s = str(text)
    m = re.search(r"(\d[\d\s\u00a0]*)\s*₽", s)
    if m:
        return int(re.sub(r"\D", "", m.group(1))) * 100
    digits = re.sub(r"\D", "", s)
    if digits and len(digits) <= 9:
        return int(digits) * 100
    return None


def _to_float(value) -> float | None:
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _to_int(value) -> int | None:
    digits = re.sub(r"\D", "", str(value or ""))
    return int(digits) if digits else None


def _oneline(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _delivery_short(text) -> str:
    """Из блока доставки — только способ/срок/цена, без хвоста про регион."""
    s = _oneline(text)
    s = re.split(r"Москва|Укажите адрес|О возвратах|7 дней на возврат", s)[0]
    return s.strip(" ·")[:140]


def url_id(url: str) -> str | None:
    """ID товара Маркета из /card/<slug>/<id> или /product--<slug>/<id>."""
    m = re.search(r"/(?:card/[^/]+|product--[^/]+)/(\d{6,20})", url or "")
    return m.group(1) if m else None


def _clean_url(url: str) -> str:
    return url.split("?")[0].split("#")[0].rstrip("/")


async def _relay_dom(url: str, js: str, wait_ms: int = 9000) -> str:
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
        # TimeoutError — релей завис (например, на капче); Edge перезапустится сам
        raise YandexError(f"релей недоступен ({type(e).__name__})") from e
    if not data.get("ok"):
        raise YandexError(str(data.get("error") or "релей вернул ошибку")[:120])
    return str(data.get("value") or "")


async def item(url: str, force: bool = False) -> dict:
    """Карточка товара по ссылке Маркета. Возвращает поля карточки."""
    url = _clean_url(url)
    if "market.yandex.ru/" not in url:
        raise YandexError("это не ссылка Яндекс Маркета")
    tid = url_id(url)
    key = tid or hashlib.md5(url.encode("utf-8")).hexdigest()
    if not force:
        hit = store.cache_get("yandex_item_cache", "key", key,
                              config.YANDEX_ITEM_TTL)
        if hit:
            return hit[1]
    val = await _relay_dom(url, ITEM_JS, 9000)
    try:
        raw = json.loads(val)
    except ValueError as e:
        raise YandexError("страница не распознана") from e
    if raw.get("captcha"):
        raise YandexError("капча SmartCaptcha")
    title = (raw.get("title") or "").strip()
    if not title:
        raise YandexError("карточка не распознана (возможно, снята)")
    price_u = _rub_to_u(raw.get("price"))
    old_u = _rub_to_u(raw.get("old_price"))
    if not price_u:
        raise YandexError("цена на карточке не найдена")
    data = {
        "id": raw.get("id") or tid or "",
        "title": title,
        "brand": (raw.get("brand") or "").strip(),
        "price_u": price_u,
        "pay_badge": bool(raw.get("pay_badge")),
        "old_price_u": old_u if (old_u and old_u > price_u) else None,
        "photo": _oneline(raw.get("photo")) or None,
        "rating": _to_float(raw.get("rating")),
        "rating_count": _to_int(raw.get("rating_count")),
        "reviews_text": _oneline(raw.get("reviews_text")),
        "seller": _oneline(raw.get("seller")),
        "seller_rating": _oneline(raw.get("seller_rating"))[:120],
        "delivery": _delivery_short(raw.get("delivery")),
        "specs": _oneline(raw.get("specs")),
        "buy_now": bool(raw.get("buy_now")),
        "url": url,
    }
    store.cache_set("yandex_item_cache", "key", key, data)
    return data


async def search(query: str, limit: int = 30, force: bool = False) -> list[dict]:
    """Поиск товаров Маркета по тексту. Возвращает [{title, price_u, url}]."""
    query = (query or "").strip()[:120]
    if not query:
        return []
    key = hashlib.md5(f"ym|{query.lower()}".encode("utf-8")).hexdigest()
    if not force:
        hit = store.cache_get("yandex_search_cache", "key", key,
                              config.YANDEX_SEARCH_TTL)
        if hit:
            return hit[1].get("items", [])[:limit]
    url = f"{config.YANDEX_BASE}/search?text={quote(query)}"
    val = await _relay_dom(url, SEARCH_JS, 10000)
    try:
        raw = json.loads(val)
    except ValueError:
        raw = {}
    if raw.get("captcha"):
        raise YandexError("капча SmartCaptcha")
    items = []
    for it in raw.get("items") or []:
        if not isinstance(it, dict):
            continue
        price_u = _rub_to_u(it.get("price"))
        u = _clean_url(it.get("href") or "")
        if not u:
            continue
        if u.startswith("/"):
            u = config.YANDEX_BASE + u
        if not price_u:
            continue
        items.append({"title": (it.get("title") or "")[:160],
                      "price_u": price_u, "url": u,
                      "reviews": it.get("reviews") or ""})
    store.cache_set("yandex_search_cache", "key", key, {"items": items})
    return items[:limit]