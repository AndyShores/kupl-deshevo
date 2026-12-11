# -*- coding: utf-8 -*-
"""Кросс-платформенный арбитраж: один товар — цены на WB, Ozon, Авито, Яндексе.

Матчинг — по очищенному названию (модель + цифры) через avito_api.is_similar:
отсекаем другие модели и аксессуары. Для каждой площадки берём минимальное
похожее предложение, медиану похожих и флаг «подозрительно дешево»
(минимум ниже половины медианы — обычно копия/перекупщик).

Если сравнение запущено с карточки, её цена принудительно участвует в
сравнении своей площадки (source): иначе поиск может не найти именно это
предложение и площадка в отчёте окажется дороже, чем на самом деле.
"""
from __future__ import annotations

import logging
import re

import avito_api
import ozon_api
import wb_api
import yandex_api

log = logging.getLogger("cross")


def query_for(title: str) -> str:
    q = avito_api.clean_query(title, limit=8)
    return q or (title or "")[:80]


def _similar(title: str, cand: str) -> bool:
    try:
        return avito_api.is_similar(title, cand)
    except Exception:
        return False


def _median(prices: list[int]) -> int | None:
    sp = sorted(prices)
    if not sp:
        return None
    n = len(sp)
    return sp[n // 2] if n % 2 else (sp[n // 2 - 1] + sp[n // 2]) // 2


def _finish(platform: str, label: str, matches: list[tuple[int, dict]],
            title_key: str = "title") -> dict | None:
    """Собрать лучшее предложение площадки из (цена, объект)-пар."""
    if not matches:
        return None
    matches.sort(key=lambda x: x[0])
    price_u, best = matches[0]
    med = _median([p for p, _ in matches])
    return {
        "platform": platform,
        "label": label,
        "price_u": price_u,
        "median_u": med,
        "count": len(matches),
        "suspicious": bool(med and price_u * 2 < med),
        "title": best.get(title_key) or "",
        "url": best.get("url") or "",
    }


def _url_num(url: str) -> str:
    m = re.search(r"(\d{6,})", url or "")
    return m.group(1) if m else ""


def _inject_source(matches: list[tuple[int, dict]], source: dict | None,
                   platform: str) -> list[tuple[int, dict]]:
    """Добавить цену исходной карточки в матчи своей площадки (без дублей)."""
    if not source or source.get("platform") != platform:
        return matches
    price = source.get("price_u")
    if not price:
        return matches
    url = source.get("url") or ""
    src_num = _url_num(url)
    for p, obj in matches:
        obj_url = obj.get("url") or ""
        if url and (obj_url == url or (src_num and _url_num(obj_url) == src_num)):
            return matches
        if p == price and _similar(source.get("title") or "",
                                   obj.get("title") or ""):
            return matches
    matches = list(matches)
    matches.append((int(price), {
        "title": source.get("title") or "",
        "url": url,
    }))
    return matches


def _is_source(item: dict, source: dict | None, platform: str) -> bool:
    """Лучшее предложение площадки — сама исходная карточка?"""
    if not source or source.get("platform") != platform:
        return False
    if source.get("url") and _url_num(item.get("url") or "") == _url_num(
            source["url"]):
        return True
    return bool(source.get("price_u")
                and item.get("price_u") == source["price_u"])


async def offers(title: str, source: dict | None = None) -> list[dict]:
    """Лучшие цены по площадкам: [{platform,label,price_u,median_u,url,count,suspicious}].

    source — исходная карточка {"platform": wb|ozon|avito|yandex,
    "price_u": int, "url": str, "title": str}; её цена участвует в
    сравнении своей площадки.
    """
    q = query_for(title)
    out: list[dict] = []
    label = {"wb": "Wildberries", "ozon": "Ozon",
             "avito": "Авито", "yandex": "Яндекс Маркет"}

    matches: list[tuple[int, dict]] = []
    try:
        prods, _ = await wb_api.search(q)
        for p in prods:
            price = p.get("salePriceU")
            name = p.get("name") or ""
            if not price or not _similar(title, name):
                continue
            matches.append((int(price), {
                "title": name,
                "url": f"https://www.wildberries.ru/catalog/{p.get('id')}/detail.aspx",
            }))
    except wb_api.WbError as e:
        log.info("cross wb: %s", e)
    item = _finish("wb", label["wb"], _inject_source(matches, source, "wb"))
    if item:
        item["is_source"] = _is_source(item, source, "wb")
        out.append(item)

    matches = []
    try:
        items = await ozon_api.search(q)
        matches = [(int(it["price_u"]), it) for it in items
                   if it.get("price_u") and _similar(title, it.get("title") or "")]
    except ozon_api.OzonError as e:
        log.info("cross ozon: %s", e)
    item = _finish("ozon", label["ozon"], _inject_source(matches, source, "ozon"))
    if item:
        item["is_source"] = _is_source(item, source, "ozon")
        out.append(item)

    matches = []
    try:
        items = await avito_api.search(q, 40)
        matches = [(int(it["price_u"]), it) for it in items
                   if it.get("price_u") and _similar(title, it.get("title") or "")]
    except avito_api.AvitoError as e:
        log.info("cross avito: %s", e)
    item = _finish("avito", label["avito"],
                   _inject_source(matches, source, "avito"))
    if item:
        item["is_source"] = _is_source(item, source, "avito")
        out.append(item)

    matches = []
    try:
        items = await yandex_api.search(q)
        matches = [(int(it["price_u"]), it) for it in items
                   if it.get("price_u") and _similar(title, it.get("title") or "")]
    except yandex_api.YandexError as e:
        log.info("cross yandex: %s", e)
    item = _finish("yandex", label["yandex"],
                   _inject_source(matches, source, "yandex"))
    if item:
        item["is_source"] = _is_source(item, source, "yandex")
        out.append(item)

    return out