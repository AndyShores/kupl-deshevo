# -*- coding: utf-8 -*-
"""Кросс-платформенный арбитраж: один товар — цены на WB, Ozon, Авито, Яндексе.

Матчинг — по очищенному названию (модель + цифры) через avito_api.is_similar:
отсекаем другие модели и аксессуары. Для каждой площадки берём минимальное
похожее предложение, медиану похожих и флаг «подозрительно дешево»
(минимум ниже половины медианы — обычно копия/перекупщик).
"""
from __future__ import annotations

import logging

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


async def offers(title: str) -> list[dict]:
    """Лучшие цены по площадкам: [{platform,label,price_u,median_u,url,count,suspicious}]."""
    q = query_for(title)
    out: list[dict] = []

    try:
        prods, _ = await wb_api.search(q)
        matches = []
        for p in prods:
            price = p.get("salePriceU")
            name = p.get("name") or ""
            if not price or not _similar(title, name):
                continue
            matches.append((int(price), {
                "title": name,
                "url": f"https://www.wildberries.ru/catalog/{p.get('id')}/detail.aspx",
            }))
        item = _finish("wb", "Wildberries", matches)
        if item:
            out.append(item)
    except wb_api.WbError as e:
        log.info("cross wb: %s", e)

    try:
        items = await ozon_api.search(q)
        matches = [(int(it["price_u"]), it) for it in items
                   if it.get("price_u") and _similar(title, it.get("title") or "")]
        item = _finish("ozon", "Ozon", matches)
        if item:
            out.append(item)
    except ozon_api.OzonError as e:
        log.info("cross ozon: %s", e)

    try:
        items = await avito_api.search(q, 40)
        matches = [(int(it["price_u"]), it) for it in items
                   if it.get("price_u") and _similar(title, it.get("title") or "")]
        item = _finish("avito", "Авито", matches)
        if item:
            out.append(item)
    except avito_api.AvitoError as e:
        log.info("cross avito: %s", e)

    try:
        items = await yandex_api.search(q)
        matches = [(int(it["price_u"]), it) for it in items
                   if it.get("price_u") and _similar(title, it.get("title") or "")]
        item = _finish("yandex", "Яндекс Маркет", matches)
        if item:
            out.append(item)
    except yandex_api.YandexError as e:
        log.info("cross yandex: %s", e)

    return out