# -*- coding: utf-8 -*-
"""Вердикты: LLM (gptoss20b, прямой HTTP) + шаблонный фолбэк без LLM."""
from __future__ import annotations

import logging
import re

import aiohttp

import config

log = logging.getLogger("verdict")

SYS_PROMPT = ("ты аналитик цен на маркетплейсах (Wildberries, Ozon, Авито, Яндекс Маркет), отвечай по-русски, "
              "до 900 символов, без воды, давай конкретные рекомендации по цифрам. "
              "Не выдумывай цены, площадки и статистику, которых нет во входных данных: "
              "если сравнения нет — так и скажи. "
              "Отвечай только обычным текстом без markdown-разметки "
              "(без звёздочек и других символов форматирования)")


def money(price_u) -> str:
    """Копейки → «1 234 ₽»."""
    try:
        return f"{round(int(price_u) / 100):,}".replace(",", " ") + " ₽"
    except (TypeError, ValueError):
        return "?"


async def llm_chat(prompt: str, temperature: float = 0.4,
                   max_tokens: int = 500) -> str | None:
    """OpenAI-совместимый чат. Без прокси, прямой HTTP. None при ошибке."""
    if not config.GPT_API_KEY:
        return None
    url = config.LLM_BASE_URL.rstrip("/") + "/chat/completions"
    body = {
        "model": config.LLM_MODEL,
        "messages": [
            {"role": "system", "content": SYS_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                url, json=body,
                headers={"Authorization": f"Bearer {config.GPT_API_KEY}"},
                timeout=aiohttp.ClientTimeout(total=config.LLM_TIMEOUT),
            ) as r:
                if r.status != 200:
                    log.warning("LLM HTTP %s", r.status)
                    return None
                data = await r.json()
        choices = data.get("choices") or []
        if not choices:
            return None
        content = (choices[0].get("message") or {}).get("content") or ""
        content = content.strip()
        # gpt-oss иногда оборачивает в служебные теги — чистим
        for tag in ("<|end|>", "<|channel|>analysis<|message|>"):
            content = content.replace(tag, "")
        return content[:1200] or None
    except Exception as e:
        log.warning("LLM ошибка: %s", e)
        return None


# ---------------- вердикт «стоит ли брать сейчас» ----------------

def build_item_prompt(name: str, brand: str, rating, feedbacks,
                      price_u: int | None, min_price_u: int | None,
                      history: list[tuple], reviews_txt: str) -> str:
    parts = [
        f"Товар: {name} (бренд {brand or 'нет данных'}).",
        f"Рейтинг {rating}, отзывов {feedbacks}.",
    ]
    if price_u:
        parts.append(f"Цена сейчас: {money(price_u)}.")
    elif min_price_u:
        parts.append("У основного продавца товар сейчас недоступен, "
                     f"минимальная цена у дубликатов: {money(min_price_u)}.")
    if min_price_u and price_u and min_price_u < price_u:
        diff = round((1 - min_price_u / price_u) * 100)
        parts.append(f"Минимум по дубликатам того же товара: "
                     f"{money(min_price_u)} (дешевле на {diff}%).")
    if history:
        old = [p for _, p, _ in history if p]
        if old:
            parts.append("История наших наблюдений за ценой (свежие→старые): "
                         f"{', '.join(money(p) for p in old[:8])}.")
    if reviews_txt:
        parts.append("Отзывы: " + reviews_txt[:600])
    parts.append("Дай вердикт: брать сейчас или подождать, почему. "
                 "Отметь риски если мало отзывов или no-name бренд.")
    return " ".join(parts)


def fallback_item_verdict(name, brand, rating, feedbacks, price_u, min_price_u,
                          history, flags: list[str]) -> str:
    lines = [f"📉 {name} ({brand or 'no-name'})"]
    if price_u:
        lines.append(f"Цена сейчас: {money(price_u)}")
    elif min_price_u:
        lines.append("💤 У основного продавца сейчас нет наличия.")
        lines.append(f"💰 У дубликатов этот товар есть от {money(min_price_u)}.")
    if min_price_u and price_u and min_price_u < price_u:
        diff = round((1 - min_price_u / price_u) * 100)
        lines.append(f"💡 Тот же товар у других продавцов: {money(min_price_u)} — "
                     f"дешевле на {diff}%.")
    elif min_price_u and price_u and min_price_u >= price_u:
        lines.append("✅ Это уже минимальная цена среди дубликатов — "
                     "брать можно.")
    if history:
        old = [p for _, p, _ in history if p and p != price_u]
        if old:
            lo = min(old)
            if price_u and price_u > lo:
                lines.append(f"📊 Наша история: ранее бывало {money(lo)} — "
                             f"сейчас на {round((price_u / lo - 1) * 100)}% дороже.")
            else:
                lines.append("📊 По нашей истории цена не выше прежней — "
                             "сейчас хороший момент.")
    if rating is not None:
        lines.append(f"⭐ Рейтинг {rating}, отзывов {feedbacks or 0}.")
    for f in flags:
        lines.append("⚠️ " + f)
    return "\n".join(lines)


async def item_verdict(name, brand, rating, feedbacks, price_u, min_price_u,
                       history, reviews_list, flags) -> str:
    reviews_txt = " / ".join(r.get("text", "") for r in (reviews_list or [])[:4])
    prompt = build_item_prompt(name, brand, rating, feedbacks, price_u,
                               min_price_u, history, reviews_txt)
    text = await llm_chat(prompt)
    if text:
        return text
    return fallback_item_verdict(name, brand, rating, feedbacks, price_u,
                                 min_price_u, history, flags)


# ---------------- вердикт «что выбрать» по подбору ----------------

def build_search_prompt(query: str, rows: list[dict]) -> str:
    lines = [f"Запрос покупателя: «{query}». Варианты с WB:"]
    for r in rows:
        lines.append(
            f"- {r['name'][:60]} ({r['brand'] or 'no-name'}): {money(r['price_u'])}, "
            f"рейтинг {r.get('rating')}, отзывов {r.get('feedbacks')}")
    lines.append("Посоветуй 1-2 лучших варианта под типичную задачу и объясни выбор "
                 "по цифрам. Кратко.")
    return "\n".join(lines)


def fallback_search_verdict(query: str, rows: list[dict]) -> str:
    if not rows:
        return "Нечего посоветовать — поиск ничего не дал."
    best_price = min(rows, key=lambda r: r["price_u"] or 10**12)
    rated = [r for r in rows if (r.get("feedbacks") or 0) >= 50
             and (r.get("rating") or 0) > 0]
    lines = [f"🧭 По запросу «{query}» (без LLM, по цифрам):"]
    lines.append(f"💸 Дешевле всех: {best_price['name'][:50]} — "
                 f"{money(best_price['price_u'])} (арт. {best_price['nm']}).")
    if rated:
        top = max(rated, key=lambda r: (r.get("rating") or 0, r.get("feedbacks") or 0))
        lines.append(f"⭐ Лучшее качество: {top['name'][:50]} — рейтинг "
                     f"{top.get('rating')}, {top.get('feedbacks')} отв., "
                     f"{money(top['price_u'])} (арт. {top['nm']}).")
    return "\n".join(lines)


async def search_verdict(query: str, rows: list[dict]) -> str:
    text = await llm_chat(build_search_prompt(query, rows))
    if text:
        return text
    return fallback_search_verdict(query, rows)


# ---------------- вердикт «стоит ли брать» для объявления Авито ----------------

def build_avito_prompt(title: str, price_u, median_u, min_u, cnt: int,
                       flags: list[str], params: str, desc: str) -> str:
    parts = [f"Объявление на Авито: «{title}»."]
    if price_u:
        parts.append(f"Цена: {money(price_u)}.")
    if median_u:
        parts.append(f"Похожих объявлений на Авито: {cnt} шт., медиана "
                     f"{money(median_u)}, минимум {money(min_u)}.")
    if flags:
        parts.append("Риск-флаги: " + "; ".join(flags) + ".")
    if params:
        parts.append("Характеристики: " + params[:300].replace("\n", " "))
    if desc:
        parts.append("Описание: " + desc[:400].replace("\n", " "))
    parts.append("Дай вердикт: брать, торговаться или пропустить — и что "
                 "обязательно проверить у продавца до оплаты. Не упоминай "
                 "другие маркетплейсы и не выдумывай цифры.")
    return " ".join(parts)


def fallback_avito_verdict(title, price_u, median_u, min_u, cnt, flags) -> str:
    lines = [f"📉 {title}"]
    if price_u:
        lines.append(f"Цена: {money(price_u)}")
    if median_u:
        lines.append(f"Медиана похожих: {money(median_u)} (минимум "
                     f"{money(min_u)}, {cnt} шт.)")
    for f in flags:
        lines.append("⚠️ " + f)
    lines.append("Проверь профиль продавца и оплачивай только через Авито Доставку.")
    return "\n".join(lines)


async def avito_verdict(title: str, price_u, median_u, min_u, cnt: int,
                        flags: list[str], params: str = "",
                        desc: str = "") -> str:
    text = await llm_chat(build_avito_prompt(title, price_u, median_u, min_u,
                                             cnt, flags, params, desc))
    if text:
        return text
    return fallback_avito_verdict(title, price_u, median_u, min_u, cnt, flags)


# ---------------- проверка мэтчинга «тот ли это товар» ----------------

def _parse_bool_list(text: str, n: int) -> list[bool | None]:
    """Из ответа LLM — список true/false/null нужной длины (устойчиво к мусору)."""
    out: list[bool | None] = [None] * n
    if not text:
        return out
    m = re.search(r"\[[^\[\]]*\]", text, re.S)
    if not m:
        return out
    toks = [t.strip().lower() for t in m.group(0)[1:-1].split(",")]
    for i, t in enumerate(toks[:n]):
        if t.startswith("true"):
            out[i] = True
        elif t.startswith("false"):
            out[i] = False
    return out


async def match_check(name: str, candidates: list[dict]) -> list[bool | None]:
    """Тот ли товар в каждом кандидате: [{label,title},…] → [True/False/None].

    None — LLM недоступна или не смогла определить по названию (маркер
    «возможно, другой товар» в этом случае не ставим).
    """
    n = len(candidates)
    if not n or not config.GPT_API_KEY:
        return [None] * n
    lines = [f"{i}. [{c.get('label') or ''}] «{str(c.get('title') or '')[:120]}»"
             for i, c in enumerate(candidates, 1)]
    prompt = (
        f"Исходный товар: «{str(name)[:150]}».\n"
        "Кандидаты из поиска на маркетплейсах:\n" + "\n".join(lines) + "\n"
        "Для каждого кандидата ответь: это ТОТ ЖЕ товар? Совпадать должны "
        "модель, поколение и объём памяти/размер (4/64 ≠ 8/128; A11 ≠ A9, "
        "A16, S6 Lite). Аксессуары (чехол, плёнка, кабель, сумка, стилус), "
        "запчасти, реплики/копии и товары в комплекте с другим — это ДРУГОЙ "
        "товар (false), даже если модель в названии упомянута.\n"
        "true — тот же товар, false — другой товар/аксессуар/копия, "
        "null — по названию нельзя определить.\n"
        f"Ответь ТОЛЬКО JSON-массивом длиной {n} из true/false/null, "
        "без пояснений. Пример: [true,false,null]")
    # max_tokens с запасом: gptoss20b — reasoning-модель, на коротком бюджете
    # всё уходит в внутренние размышления и контент приходит пустым (проверено).
    # На большой батч (топы площадок — до 12 кандидатов) бюджет растёт.
    mt = max(500, min(1600, 300 + 100 * n))
    text = await llm_chat(prompt, temperature=0.0, max_tokens=mt)
    return _parse_bool_list(text, n)


# ---------------- вердикт «где дешевле» (кросс-платформенный) ----------------

def fallback_compare_verdict(name: str, offers: list[dict]) -> str:
    if not offers:
        return ("Похожих предложений на других площадках не нашлось — "
                "возможно, товар там называется иначе. Проверь вручную.")
    safe = [o for o in offers
            if not o.get("suspicious") and not o.get("mismatch")] or offers
    best = min(safe, key=lambda o: o["price_u"])
    parts = [f"Дешевле всего без подозрительных лотов — {best['label']}: "
             f"{money(best['price_u'])}."]
    susp = [o for o in offers if o.get("suspicious")]
    if susp:
        parts.append("Подозрительно дешёвые: " + ", ".join(
            f"{o['label']} {money(o['price_u'])}" for o in susp)
            + " — вероятно копии, проверь продавца.")
    mism = [o for o in offers if o.get("mismatch")]
    if mism:
        parts.append("Возможно, другой товар: " + ", ".join(
            o["label"] for o in mism) + " — сверь название перед покупкой.")
    worst = max(safe, key=lambda o: o["price_u"])
    if worst["price_u"] > best["price_u"]:
        diff = round((1 - best["price_u"] / worst["price_u"]) * 100)
        parts.append(f"Разброс без флагов — до {diff}%.")
    return " ".join(parts)


def _tops_text(o: dict) -> str:
    """Остальные топ-предложения площадки — строка для промпта LLM-вердикта."""
    parts = []
    for t in (o.get("top") or [])[1:]:
        s = money(t.get("price_u"))
        if t.get("suspicious"):
            s += " (подозрительно дешево)"
        if t.get("mismatch"):
            s += " (возможно, другой товар)"
        if t.get("is_source"):
            s += " (исходная карточка)"
        parts.append(s)
    if not parts:
        return ""
    return ", ещё варианты: " + ", ".join(parts)


async def compare_verdict(name: str, offers: list[dict]) -> str:
    if not offers:
        return fallback_compare_verdict(name, offers)
    rows = "\n".join(
        f"- {o['label']}: минимум {money(o['price_u'])}, "
        f"медиана {money(o['median_u']) if o.get('median_u') else '—'}"
        f"{' (подозрительно дешево, похоже на копию)' if o.get('suspicious') else ''}"
        f"{' (возможно, другой товар)' if o.get('mismatch') else ''}"
        f" ({o.get('title', '')[:70]})"
        f"{_tops_text(o)}"
        for o in sorted(offers, key=lambda x: x["price_u"]))
    prompt = (f"Товар: {name}\nЦены на площадках (живые данные):\n{rows}\n"
              "Скажи, где покупать и почему — 2–4 предложения. Учитывай цену, "
              "медиану, риски площадки, подозрительно низкие цены и пометки "
              "«возможно, другой товар». Не выдумывай других цен.")
    text = await llm_chat(prompt)
    if text:
        return text
    return fallback_compare_verdict(name, offers)
