# -*- coding: utf-8 -*-
"""Вердикты: локальная LLM (Qwen4-35B-A3B, роутер qwen4-bel-scout) + шаблонный фолбэк."""
from __future__ import annotations

import logging
import re

import aiohttp

import config
import cross
import strategies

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


def price_label(price_u) -> str:
    """Цена для строк итога: None — «цена не указана», а не «?» (волна 4E)."""
    return money(price_u) if price_u is not None else "цена не указана"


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
    effort = (getattr(config, "LLM_REASONING_EFFORT", "") or "").strip()
    if effort:
        body["reasoning_effort"] = effort
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                url, json=body,
                headers={"Authorization": f"Bearer {config.GPT_API_KEY}"},
                timeout=aiohttp.ClientTimeout(total=config.LLM_TIMEOUT),
            ) as r:
                if r.status != 200:
                    try:
                        err_txt = (await r.text())[:200].replace("\n", " ")
                    except Exception:  # noqa: BLE001
                        err_txt = ""
                    log.warning("LLM HTTP %s %s (model=%s): %s",
                                r.status, url, config.LLM_MODEL, err_txt)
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
                      history: list[tuple], reviews_txt: str,
                      params_text: str = "") -> str:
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
    if params_text:
        parts.append("Параметры из карточки: " + params_text[:400])
    parts.append("Опиши товар по фактам: качество из отзывов, история цены, "
                 "риски (мало отзывов, no-name бренд, признаки копии). "
                 "Рекомендацию «покупать или нет» НЕ давай — она будет "
                 "отдельно, после сравнения цен на площадках.")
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
        lines.append("✅ Это уже минимальная цена среди дубликатов.")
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
                       history, reviews_list, flags, params_text="") -> str:
    reviews_txt = " / ".join(r.get("text", "") for r in (reviews_list or [])[:4])
    prompt = build_item_prompt(name, brand, rating, feedbacks, price_u,
                               min_price_u, history, reviews_txt, params_text)
    text = await llm_chat(prompt, max_tokens=420)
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
    text = await llm_chat(build_search_prompt(query, rows), max_tokens=320)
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
    parts.append("Опиши по фактам: насколько объявление честное и выгодно ли "
                 "оно относительно похожих лотов, что обязательно проверить "
                 "у продавца до оплаты. Рекомендацию «покупать или нет» НЕ "
                 "давай — она будет отдельно, после сравнения цен. "
                 "Не упоминай другие маркетплейсы и не выдумывай цифры.")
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


async def match_check(name: str, candidates: list[dict],
                      src_params: str = "") -> list[bool | None]:
    """Тот ли товар в каждом кандидате: [{label,title},…] → [True/False/None].

    None — LLM недоступна или не смогла определить по названию (маркер
    «возможно, другой товар» в этом случае не ставим).
    """
    n = len(candidates)
    if not n or not config.GPT_API_KEY:
        return [None] * n
    # Покатегорийный блок правил (из strategies/*.yaml): обязательные параметры
    # идентичности и ловушки. Для generic — общий текст без категорийных полей.
    cat = strategies.classify(title=name or "")
    s = strategies.get(cat) if cat != "generic" else strategies.DEFAULT_STRATEGY
    cat_block = ""
    trap_txt = ", ".join(str(p) for p in (s.get("trap_patterns") or [])[:12]) or "—"
    if cat != "generic":
        cat_block = (
            f"\nКатегория: {cat}. Обязательные параметры идентичности "
            f"(все должны совпасть): "
            + ", ".join(p.get("name", "") for p in (s.get("identification_params") or [])) + ".\n"
            f"Не путать (ловушки «другой товар»): {trap_txt}.\n"
            "Цвет как SKU: разные цвета — одна модель;"
            + (" для кроссовок/курток цвет — отдельная модель (false)." if s.get("color_affects_identity") else ".")
            + "\n")
    lines = [f"{i}. [{c.get('label') or ''}] «{str(c.get('title') or '')[:140]}»"
             for i, c in enumerate(candidates, 1)]
    prompt = (
        f"Исходный товар: «{str(name)[:160]}».\n"
        + (f"Его параметры из карточки: {src_params[:500]}\n" if src_params else "")
        + cat_block
        + "Кандидаты из поиска на маркетплейсах:\n" + "\n".join(lines) + "\n"
        "Для каждого кандидата реши: это ТОТ ЖЕ товар? Приоритет проверки:\n"
        "1) Модель/код (A11, S24, 75H8GUX, 1000XM5) — если в исходнике есть "
        "модель, кандидат с другой моделью или без неё — false. Диагональ "
        "телевизора — часть модели: 65H8GUX ≠ 75H8GUX.\n"
        "2) Обязательные параметры категории (выше) — если хоть один из них "
        "не совпал явно (бренд/модель/поколение/тип), ответ false; если "
        "модель/индекс не подтверждён ни у одной стороны — null (uncertain), "
        "а не true.\n"
        "3) Характеристики из карточки (объём памяти 4/64 ≠ 8/128, диагональ, "
        "разрешение, материал) — явное расхождение = false.\n"
        "4) Если модели нет и характеристик мало — смотри назначение и "
        "базовые размеры из названия (плошка/тряпка/браслет/флешка — это "
        "разные товары).\n"
        "5) Вид и категория: если в исходном названии есть слова вида/"
        "функции (камин, пламя/огонь, аромадиффузор, ночник, подсветка, "
        "музыка, складной, ретро…), у кандидата должны быть они же. "
        "Кандидат шире категорией без специфики исходника («увлажнитель "
        "воздуха» против «увлажнитель-камин аромадиффузор») — false.\n"
        "Аксессуары (чехол, плёнка, кабель, сумка, стилус), запчасти, "
        "реплики/копии и товары в комплекте — это ДРУГОЙ товар (false), "
        "даже если модель в названии упомянута.\n"
        "true — тот же товар, false — другой товар/аксессуар/копия, "
        "null — по названию нельзя определить.\n"
        f"Ответь ТОЛЬКО JSON-массивом длиной {n} из true/false/null, "
        "без пояснений. Пример: [true,false,null]")
    # 17.12.2026: ответ — короткий JSON-массив (≤ ~8 токенов на кандидата);
    # прежние 300+100*n токенов на 4070 (~20 ток/с) давали 30–80 с генерации.
    mt = max(120, min(400, 60 + 14 * n))
    text = await llm_chat(prompt, temperature=0.0, max_tokens=mt)
    return _parse_bool_list(text, n)


# ---------------- итог сравнения (детерминированный, без второй LLM) ----------------

def avito_small_saving(best: dict | None, source_price_u: int | None) -> bool:
    """Лучший оффер — б/у Авито, а выгода против своей карточки мала:
    не даём ему 🏆 и не рекомендуем (порог AVITO_MIN_SAVING_RATIO)."""
    if not best or best.get("is_source") or best.get("platform") != "avito":
        return False
    p = best.get("price_u")
    if not source_price_u or p is None or p >= source_price_u:
        return False
    save_ratio = (source_price_u - p) / float(source_price_u)
    return save_ratio < float(getattr(config, "AVITO_MIN_SAVING_RATIO", 0.15))


def compare_summary(name: str, offers: list[dict],
                    source_price_u: int | None = None,
                    own_dup: dict | None = None,
                    src_flags: list[str] | None = None) -> list[str]:
    """Единый итог сравнения: цифры, а не мнение. Вторая LLM-версия убрана,
    чтобы итог не противоречил карточке (жалоба владельца 12.12.2026:
    «покупайте», а потом «не покупайте»).

    own_dup — подтверждённый дубликат той же площадки из карточки
    ({"label", "platform", "price_u", "who"}): если он дешевле всего
    найденного, итог не «остаться на своей», а «дешевле у дубликата».
    src_flags — предупреждения исходной карточки (no-name, противоречие
    в отзыве): при них «брать можно» не пишем, только «сверь вручную».
    """
    src_flags = src_flags or []
    low_flags = " ".join(str(f) for f in src_flags).lower()
    caution = ("no-name" in low_flags or "неизвестен" in low_flags
               or "противореч" in low_flags or "обман" in low_flags)
    if not offers and not own_dup:
        return ["Похожих предложений на других площадках не нашлось — "
                "возможно, товар там называется иначе. Проверь вручную."]
    susp = [o for o in offers if o.get("suspicious")]
    mism = [o for o in offers if o.get("mismatch")]
    unv = [o for o in offers if o.get("unverified") and not o.get("mismatch")]
    safe = [o for o in offers if not o.get("suspicious")
            and not o.get("mismatch") and not o.get("unverified")]
    # Площадка без цены (все офферы с price_u=None) не может быть «лучшим».
    priced_safe = [o for o in safe if o.get("price_u") is not None]
    best = min(priced_safe, key=lambda o: o["price_u"]) if priced_safe else None
    # Дубликат из карточки той же площадки (Ozon «у других продавцов»,
    # WB «дешевле у дубликата») — тоже кандидат, если он дешевле.
    own_p = (own_dup or {}).get("price_u")
    own_is_best = False
    if own_p and (best is None or int(own_p) < best["price_u"]):
        if source_price_u is None or int(own_p) < source_price_u:
            best = {"label": (own_dup.get("label") or "своя площадка"),
                    "platform": own_dup.get("platform") or "",
                    "price_u": int(own_p), "own_dup": True,
                    "who": own_dup.get("who") or ""}
            own_is_best = True
    # Б/у Авито не рекомендуем, если выгода против своей карточки мала.
    avito_small = avito_small_saving(best, source_price_u)
    lines: list[str] = []
    if best:
        if best.get("is_source"):
            lines.append("✅ Твоя карточка и так лучшая из надёжных: "
                         f"{money(best['price_u'])}.")
        elif best.get("own_dup"):
            lines.append(f"🏆 Дешевле у другого продавца на {best['label']}: "
                         f"{money(best['price_u'])}.")
            if source_price_u and best["price_u"] < source_price_u:
                save = source_price_u - best["price_u"]
                pct = max(1, round(save / source_price_u * 100))
                lines.append(f"💡 Против твоей карточки "
                             f"({money(source_price_u)}) экономия "
                             f"{money(save)} (−{pct}%).")
        else:
            if avito_small:
                lines.append(f"🔎 На Авито встречается дешевле — "
                             f"{money(best['price_u'])}.")
            else:
                lines.append(f"🏆 Лучший вариант без предупреждений: "
                             f"{best['label']} — {money(best['price_u'])}.")
            if best["platform"] == "avito":
                lines.append("ℹ️ Авито — в основном частые и б/у объявления: "
                             "низкая цена может означать б/у состояние, "
                             "проверь лот и продавца перед покупкой.")
            if source_price_u:
                if best["price_u"] < source_price_u:
                    save = source_price_u - best["price_u"]
                    pct = max(1, round(save / source_price_u * 100))
                    lines.append(f"💡 Против твоей карточки "
                                 f"({money(source_price_u)}) экономия "
                                 f"{money(save)} (−{pct}%).")
                else:
                    lines.append("💡 Твоя карточка не дороже лучшего "
                                 "найденного.")
    else:
        lines.append("🤔 Все найденные предложения с предупреждениями — "
                     "надёжного среди них нет.")
        if source_price_u:
            lines.append(f"Пока ориентир — твоя карточка: "
                         f"{money(source_price_u)}.")
    # Дубликат из карточки мог быть дешевле, но площадка помечена флагом —
    # всё равно скажем о нём отдельной строкой, если он не попал в best.
    if own_p and not own_is_best and source_price_u \
            and int(own_p) < source_price_u and best is not None \
            and int(own_p) < best["price_u"]:
        lines.append(f"🔻 У другого продавца на {(own_dup or {}).get('label', 'своей площадке')} "
                     f"дешевле: {money(own_p)}.")
    if susp:
        lines.append("⚠️ Подозрительно дёшево, возможно копии: " + ", ".join(
            f"{o['label']} {price_label(o.get('price_u'))}" for o in susp) + ".")
    if mism:
        lines.append("⚠️ Похоже, другой товар (не учитываю в итоге): "
                     + ", ".join(f"{o['label']} {price_label(o.get('price_u'))}"
                                 for o in mism) + ".")
    if unv:
        lines.append("⚠️ Не подтверждён как тот же товар (не учитываю "
                     "в итоге): "
                     + ", ".join(f"{o['label']} {price_label(o.get('price_u'))}"
                                 for o in unv) + ".")
    if best and best.get("is_source"):
        lines.append("📋 Итог: остаться на своей карточке — надёжнее и "
                     "дешевле пока не нашлось.")
    elif best:
        bl, bp = best["label"], money(best["price_u"])
        if best.get("platform") == "avito":
            if avito_small:
                lines.append(f"📋 Итог: дешевле на Авито — {bp}, но это чаще "
                             "б/у и выгода небольшая: надёжнее взять новый "
                             "товар на своей карточке.")
            else:
                lines.append(f"📋 Итог: дешевле на Авито — {bp}; но это чаще "
                             "б/у — проверь лот и продавца перед покупкой.")
        elif caution:
            lines.append(f"📋 Итог: дешевле — {bl} {bp}; но у карточки есть "
                         "предупреждения (no-name/отзывы) — сверь состав, "
                         "продавца и характеристики вручную.")
        elif best.get("own_dup"):
            lines.append(f"📋 Итог: брать можно — {bl} {bp} (другой продавец); "
                         "сверь продавца и комплектацию перед оплатой.")
        elif best.get("match_ok"):
            if cross.model_tokens(name):
                lines.append(f"📋 Итог: брать можно — {bl} {bp}; модель и "
                             "характеристики сверены.")
            else:
                lines.append(f"📋 Итог: брать можно — {bl} {bp}; название и "
                             "характеристики сверены моделью — сверь фото "
                             "вручную.")
        elif cross.model_tokens(name):
            lines.append(f"📋 Итог: брать можно — {bl} {bp}; модель совпала "
                         "по названию — сверь характеристики и фото.")
        else:
            lines.append(f"📋 Итог: брать можно — {bl} {bp}; совпало по "
                         "названию и характеристикам; фото сверь вручную.")
    elif unv or mism:
        lines.append("📋 Итог: точного совпадения не нашлось — ссылки выше "
                     "ближайшие по названию, сверь вручную перед покупкой.")
    else:
        lines.append("📋 Итог: не спешить — сначала сверь подозрительные "
                     "лоты вручную.")
    return lines
