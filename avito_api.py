# -*- coding: utf-8 -*-
"""Авито: разбор объявления и поиск похожих через DOM-релей (relay.py /dom).

Авито — SPA: каталог и карточка рисуются на клиенте, в сыром HTML данных нет.
Поэтому релей навигирует живую вкладку Edge на нужный URL и выполняет JS-сборку
полей из отрисованного DOM (data-marker'ы Авито), возвращая JSON.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from urllib.parse import quote

import aiohttp

import config
import store

log = logging.getLogger("avito_api")


class AvitoError(Exception):
    """Авито недоступен / страница не распознана."""


ITEM_JS = r"""(function(){
  var g=function(m){var e=document.querySelector('[data-marker="'+m+'"]');return e?e.innerText.trim():null;};
  var body=(document.body?document.body.innerText:'');
  return JSON.stringify({
    title: ((document.querySelector('h1')||{}).innerText||g('item-view/title-info')||'').trim(),
    price_text: g('item-view/item-price'),
    id_text: g('item-view/item-id'),
    date_text: g('item-view/item-date'),
    views_text: g('item-view/total-views'),
    seller: g('seller-info/name'),
    params: (g('item-view/item-params')||'').slice(0,600),
    desc: (g('item-view/item-description')||'').slice(0,1500),
    has_delivery: body.indexOf('\u0410\u0432\u0438\u0442\u043e \u0414\u043e\u0441\u0442\u0430\u0432\u043a\u0430')>=0,
    url: location.href
  });})()"""

SEARCH_JS = r"""(function(){
  var out=[];
  document.querySelectorAll('[data-marker="item"]').forEach(function(el){
    var a=el.querySelector('a[itemprop="url"]');
    var n=el.querySelector('[itemprop="name"]');
    var p=el.querySelector('[itemprop="price"]');
    if(!a||!p) return;
    out.push({title:((n?n.textContent:'')||'').trim().slice(0,140),
              price:(p.getAttribute('content')||p.textContent||'').trim(),
              url:a.href.split('?')[0]});
  });
  return JSON.stringify(out);})()"""


def _rub_to_u(text) -> int | None:
    """«1 369 ₽» / «1369» (рубли) → копейки."""
    if text is None:
        return None
    s = str(text)
    m = re.search(r"(\d[\d\s\u00a0]*)\s*₽", s)
    if m:
        return int(re.sub(r"\D", "", m.group(1))) * 100
    digits = re.sub(r"\D", "", s)
    if digits and len(digits) <= 8:
        return int(digits) * 100
    return None


async def _relay_dom(url: str, js: str, wait_ms: int = 8000) -> str:
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                config.RELAY_URL + "/dom",
                json={"url": url, "js": js, "wait_ms": wait_ms},
                timeout=aiohttp.ClientTimeout(
                    total=config.OZON_FETCH_TIMEOUT + wait_ms / 1000),
            ) as r:
                data = await r.json()
    except aiohttp.ClientError as e:
        raise AvitoError(f"релей недоступен ({type(e).__name__})") from e
    if not data.get("ok"):
        raise AvitoError(str(data.get("error") or "релей вернул ошибку")[:120])
    return str(data.get("value") or "")


def _clean_url(url: str) -> str:
    return url.split("?")[0].split("#")[0].rstrip("/")


async def item(url: str, force: bool = False) -> dict:
    """Разбор объявления по ссылке. Возвращает поля карточки."""
    url = _clean_url(url)
    if "avito.ru/" not in url:
        raise AvitoError("это не ссылка Авито")
    key = hashlib.md5(url.encode("utf-8")).hexdigest()
    if not force:
        hit = store.cache_get("avito_item_cache", "key", key, config.AVITO_ITEM_TTL)
        if hit:
            return hit[1]
    val = await _relay_dom(url, ITEM_JS, 8000)
    try:
        raw = json.loads(val)
    except ValueError as e:
        raise AvitoError("страница не распознана") from e
    title = (raw.get("title") or "").strip()
    if not title:
        raise AvitoError("объявление не распознано (возможно, снято)")
    data = {
        "title": title,
        "price_u": _rub_to_u(raw.get("price_text")),
        "id": re.sub(r"\D", "", raw.get("id_text") or ""),
        "date": (raw.get("date_text") or "").strip(" ·"),
        "views": raw.get("views_text") or "",
        "seller": (raw.get("seller") or "").strip(),
        "params": raw.get("params") or "",
        "desc": raw.get("desc") or "",
        "has_delivery": bool(raw.get("has_delivery")),
        "url": url,
    }
    store.cache_set("avito_item_cache", "key", key, data)
    return data


async def search(query: str, limit: int = 30, force: bool = False) -> list[dict]:
    """Поиск похожих объявлений по тексту. Возвращает [{title, price_u, url}]."""
    query = (query or "").strip()[:80]
    if not query:
        return []
    key = hashlib.md5(query.lower().encode("utf-8")).hexdigest()
    if not force:
        hit = store.cache_get("avito_search_cache", "key", key,
                              config.AVITO_SEARCH_TTL)
        if hit:
            return hit[1].get("items", [])[:limit]
    url = f"{config.AVITO_BASE}/moskva?q={quote(query)}"
    val = await _relay_dom(url, SEARCH_JS, 8000)
    try:
        arr = json.loads(val)
    except ValueError:
        arr = []
    items = []
    for it in arr:
        if not isinstance(it, dict):
            continue
        price_u = _rub_to_u(it.get("price"))
        u = _clean_url(it.get("url") or "")
        if not u or not price_u:
            continue
        items.append({"title": (it.get("title") or "")[:140],
                      "price_u": price_u, "url": u})
    store.cache_set("avito_search_cache", "key", key, {"items": items})
    return items[:limit]