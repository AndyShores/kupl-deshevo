# -*- coding: utf-8 -*-
"""Яндекс Маркет: карточка товара и поиск через DOM-релей (relay.py /dom).

Яндекс Маркет — SPA с антиботом SmartCaptcha: сырые HTTP-клиенты получают
страницу «Вы не робот?». Живой Edge релея проходит (карточки товаров —
стабильно, поиск — с переменным успехом; при капче бросаем YandexError).
Данные берём из отрисованного DOM по data-auto-маркерам Маркета.

Волна 33 — добавочные поля карточки (существующие ключи не меняются):
  delivery_text — исходный текст блока доставки (одной строкой);
  delivery_days — срок в днях, если текст распознан («завтра»→1, «3 дня»→3,
    «сегодня»→0); не распознан → None (не угадываем). Ключ delivery сохранён.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
from urllib.parse import quote

import aiohttp

import config
import store

log = logging.getLogger("yandex_api")


class YandexError(Exception):
    """Яндекс Маркет недоступен / капча / страница не распознана."""


ITEM_JS = r"""(async function(){
  var q=function(s){return document.querySelector(s);};
  var tx=function(s){var e=q(s);return e?e.innerText.trim():null;};
  var body=function(){return document.body?document.body.innerText:'';};
  var isStop=function(){
    var b=body();
    return /не робот/i.test(document.title||'') ||
      /Подтвердите, что запросы отправляли вы/i.test(b.slice(0,1500)) ||
      /Такого товара у нас нет/i.test(b.slice(0,2500)) ||
      /Вам уже есть 18 лет|Вам уже исполнилось 18|Подтвердите возраст/i.test(b) ||
      /Товар распродан|Товар закончился/i.test(b.slice(0,4000));
  };
  var isReady=function(){
    return !!(q('[data-auto="snippet-price-current"]') &&
      (q('[data-auto="default-offer-buy-now-button"]') ||
       q('[data-auto="shop-info-title"]') ||
       q('meta[itemprop="ratingValue"]') ||
       q('[data-auto="ratingValue"]')));
  };
  // SPA дорисовывает блок продавца/кнопку/рейтинг позже цены: ждём до 8 с
  // (20.12.2026, прогон g: 27 карточек получили «пустые» блоки при нагрузке).
  for(var i=0;i<8;i++){
    if(isReady() || isStop()) break;
    await new Promise(function(r){setTimeout(r,1000);});
  }
  var bodyText=body();
  var cap=/не робот/i.test(document.title||'') ||
          /Подтвердите, что запросы отправляли вы/i.test(bodyText.slice(0,1500));
  var gone=/Такого товара у нас нет/i.test(bodyText.slice(0,2500));
  var age=/Вам уже есть 18 лет|Вам уже исполнилось 18|Подтвердите возраст/i.test(bodyText);
  var soldOut=/Товар распродан|Товар закончился/i.test(bodyText.slice(0,4000));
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
    not_found: gone,
    age_gate: age,
    sold_out: soldOut,
    ready: isReady(),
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


_DAYS_RE = re.compile(
    r"(\d{1,2})\s*(?:[-—–]\s*\d{1,2}\s*)?(?:день|дня|дней|дн)", re.IGNORECASE)


def _delivery_days(text) -> int | None:
    """Срок доставки из текста: «завтра»→1, «послезавтра»→2, «сегодня»→0,
    «3 дня»/«3-5 дней»→3 (первое число). Не распознано → None: не угадываем.
    """
    s = str(text or "").lower()
    if not s:
        return None
    if "послезавтра" in s:
        return 2
    if "завтра" in s:
        return 1
    if "сегодня" in s:
        return 0
    m = _DAYS_RE.search(s)
    return int(m.group(1)) if m else None


def _ensure_item_keys(data: dict) -> dict:
    """Старые записи кэша могут не содержать новых полей — добавляем честно."""
    data.setdefault("delivery_text", None)
    data.setdefault("delivery_days", None)
    return data


def url_id(url: str) -> str | None:
    """ID товара Маркета из /card/<slug>/<id> или /product--<slug>/<id>."""
    m = re.search(r"/(?:card/[^/]+|product--[^/]+)/(\d{6,20})", url or "")
    return m.group(1) if m else None


def _clean_url(url: str) -> str:
    return url.split("?")[0].split("#")[0].rstrip("/")


# --- Share-ссылки Яндекс Маркета (волна 5C) ---

# Share-ссылка вида https://market.yandex.ru/shared/<код> — распознаём по пути.
# Коротких доменов редиректа в репозитории нет — не выдумываем: ограничиваемся
# market.yandex.ru/shared/.
_SHARE_RE = re.compile(r"market\.yandex\.ru/shared/", re.IGNORECASE)

# JS для релея: итоговый URL после всех редиректов (share-ссылка редиректит
# на карточку товара; релей ждёт wait_ms и вытаскивает location.href).
SHARE_RESOLVE_JS = r"""(function(){return location.href;})()"""

# Сколько релей ждёт редирект share-ссылки (мс) — больше обычного ожидания
# карточки (9000), т.к. ссылка сначала редиректит.
SHARE_RESOLVE_WAIT_MS = 12000


def is_share_url(url: str) -> bool:
    """Share-ссылка Яндекс Маркета (market.yandex.ru/shared/<код>) → True."""
    return bool(_SHARE_RE.search(str(url or "")))


async def resolve_share(url: str) -> str | None:
    """Разрешает share-ссылку через релей → итоговый URL после редиректов.

    Релей открывает URL в Edge и возвращает location.href после ожидания;
    из финального URL достаётся id товара (url_id). Нет id / пустой ответ /
    любая ошибка (включая YandexError) → None — наружу исключений НЕ бросаем.
    """
    try:
        href = await _relay_dom(url, SHARE_RESOLVE_JS, SHARE_RESOLVE_WAIT_MS)
    except Exception as e:  # YandexError и прочее — не распространяем наружу
        log.info("resolve_share: ошибка релея (%s): %s", type(e).__name__, e)
        return None
    href = (href or "").strip()
    if not href:
        log.info("resolve_share: пустой ответ релея (%s)", (url or "")[:120])
        return None
    if not url_id(href):
        log.info("resolve_share: в итоговом URL нет id товара (%s)", href[:160])
        return None
    return href


# --- Куки ЯМ (волна 5A, необязательные) ---

# Кэш распарсенных куки: (путь, mtime файла) → dict. Файл не менялся —
# перечитывать не нужно.
_COOKIES_CACHE: dict = {}
_COOKIES_CACHE_KEY: tuple = ("", -1.0)

# Имя куки — простой токен (буквы/цифры/_-.): отсекает бинарный мусор.
_COOKIE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-.]*$")
# Служебные атрибуты заголовка Set-Cookie — не куки.
_COOKIE_ATTRS = {"path", "domain", "expires", "max-age", "secure",
                 "httponly", "samesite"}


def _parse_cookies(text: str) -> dict:
    """HTTP-заголовок «n=v; n2=v2» или Netscape cookies.txt → dict.

    Формат определяется по содержимому: строка с ≥7 таб-колонками —
    Netscape/Chrome cookies.txt; иначе — однострочный заголовок через «;».
    Битые строки и бинарный мусор отсеиваются: имя куки должно быть токеном.
    """
    lines = [ln for ln in text.splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    if any(ln.count("\t") >= 6 for ln in lines):
        # Netscape: domain, flag, path, secure, expiry, name, value
        out = {}
        for ln in lines:
            f = ln.split("\t")
            if len(f) < 7:
                continue
            name, value = f[5].strip(), f[6].strip()
            if _COOKIE_NAME_RE.match(name):
                out[name] = value
        return out
    out = {}
    for part in text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        if name.lower() in _COOKIE_ATTRS or not _COOKIE_NAME_RE.match(name):
            continue
        out[name] = value.strip()
    return out


def _cookies() -> dict:
    """Куки ЯМ из config.YANDEX_COOKIES_FILE (необязательные).

    Путь пустой / файл отсутствует / не читается → {} (никакого падения).
    Результат кэшируется в модульной переменной; перечитывается при изменении
    mtime файла или пути.
    """
    global _COOKIES_CACHE, _COOKIES_CACHE_KEY
    path = config.YANDEX_COOKIES_FILE
    if not path:
        return {}
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    if _COOKIES_CACHE_KEY == (path, mtime):
        return _COOKIES_CACHE
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return {}
    _COOKIES_CACHE = _parse_cookies(text)
    _COOKIES_CACHE_KEY = (path, mtime)
    return _COOKIES_CACHE


async def _relay_dom(url: str, js: str, wait_ms: int = 9000) -> str:
    body = {"url": url, "js": js, "wait_ms": wait_ms}
    cookies = _cookies()
    if cookies:
        # Необязательное расширение протокола: relay на сервере пока его
        # игнорирует; при пустых куках тело запроса остаётся прежним.
        body["cookies"] = cookies
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                config.RELAY_URL + "/dom",
                json=body,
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
    if tid is None and is_share_url(url):
        # Share-ссылка: сначала через релей разрешаем её в итоговый URL,
        # затем работаем как обычно; резолв не удался — поведение как прежде.
        resolved = await resolve_share(url)
        if resolved:
            url = _clean_url(resolved)
            tid = url_id(url)
    key = tid or hashlib.md5(url.encode("utf-8")).hexdigest()
    if not force:
        hit = store.cache_get("yandex_item_cache", "key", key,
                              config.YANDEX_ITEM_TTL)
        if hit:
            return _ensure_item_keys(hit[1])
    val = await _relay_dom(url, ITEM_JS, 9000)
    try:
        raw = json.loads(val)
    except ValueError as e:
        raise YandexError("страница не распознана") from e
    if raw.get("captcha"):
        raise YandexError("капча SmartCaptcha")
    if raw.get("not_found"):
        raise YandexError("товар недоступен или снят с продажи")
    if raw.get("age_gate"):
        raise YandexError("карточка 18+ — Маркет просит подтвердить возраст")
    title = html.unescape((raw.get("title") or "").strip())
    if not title:
        raise YandexError("карточка не распознана (возможно, снята)")
    price_u = _rub_to_u(raw.get("price"))
    old_u = _rub_to_u(raw.get("old_price"))
    if not price_u:
        raise YandexError("цена на карточке не найдена")
    if raw.get("ready") is False and not raw.get("sold_out"):
        # Карточка отрисовалась частично (цена/название есть, продавец и
        # кнопка ещё нет) — один повтор; при распроданном товаре блоков нет
        # законно, его не перезапрашиваем.
        try:
            val2 = await _relay_dom(url, ITEM_JS, 9000)
            raw2 = json.loads(val2)
            if (raw2.get("title") and _rub_to_u(raw2.get("price"))
                    and not raw2.get("captcha")
                    and not raw2.get("not_found")
                    and not raw2.get("age_gate")):
                raw = raw2
                price_u = _rub_to_u(raw.get("price"))
                old_u = _rub_to_u(raw.get("old_price"))
        except (YandexError, ValueError):
            pass
    _dtext = html.unescape(_oneline(raw.get("delivery")))
    data = {
        "id": raw.get("id") or tid or "",
        "title": title,
        "brand": html.unescape((raw.get("brand") or "").strip()),
        "price_u": price_u,
        "pay_badge": bool(raw.get("pay_badge")),
        "old_price_u": old_u if (old_u and old_u > price_u) else None,
        "photo": _oneline(raw.get("photo")) or None,
        "rating": _to_float(raw.get("rating")),
        "rating_count": _to_int(raw.get("rating_count")),
        "reviews_text": html.unescape(_oneline(raw.get("reviews_text"))),
        "seller": html.unescape(_oneline(raw.get("seller"))),
        "seller_rating": _oneline(raw.get("seller_rating"))[:120],
        "delivery": _delivery_short(raw.get("delivery")),
        "delivery_text": _dtext[:200] or None,
        "delivery_days": _delivery_days(_dtext),
        "specs": html.unescape(_oneline(raw.get("specs"))),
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
        items.append({"title": html.unescape(it.get("title") or "")[:160],
                      "price_u": price_u, "url": u,
                      "reviews": it.get("reviews") or ""})
    # Пустую выдачу (непонятный DOM, провал релея без капчи) НЕ кэшируем:
    # иначе провал «залипает» на весь TTL поиска. Пишем в кэш только когда
    # есть хотя бы один товар с ценой.
    if items:
        store.cache_set("yandex_search_cache", "key", key, {"items": items})
    return items[:limit]