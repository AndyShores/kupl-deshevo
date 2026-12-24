# -*- coding: utf-8 -*-
"""23.12.2026: автогенерация контента и SEO-данных из реальных поисков.

Источники: search_log (реальная выдача WB с текстом запроса) и search_cache
(фолбэк для подборок). Никаких выдуманных скидок/цен: только фактические
цены/рейтинги/отзывы из выдачи.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from urllib.parse import quote

import config
import growth
import store

log = logging.getLogger("content_gen")


def _money(u) -> str:
    try:
        v = int(u or 0) / 100.0
        return ("{:,.0f}".format(v)).replace(",", " ") + " ₽"
    except (TypeError, ValueError):
        return "цена не указана"


def _bot_link(payload: str) -> str:
    u = str(getattr(config, "BOT_USERNAME", "") or "").strip().lstrip("@")
    if not u:
        return ""
    return f"https://t.me/{u}?start={payload}"


def _product_item(p: dict, query: str = "") -> dict | None:
    try:
        nm = int(p.get("id") or 0)
    except (TypeError, ValueError):
        nm = 0
    name = str(p.get("name") or "").strip()
    if not nm or not name:
        return None
    try:
        price = int(p.get("salePriceU") or p.get("priceU") or 0)
        old = int(p.get("priceU") or 0)
    except (TypeError, ValueError):
        price, old = 0, 0
    if price <= 0:
        return None
    discount = 0
    if old > price and price > 0:
        pct = round((1 - price / old) * 100)
        if pct >= 5:
            discount = pct
    try:
        rating = float(p.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0.0
    try:
        feedbacks = int(p.get("feedbacks") or 0)
    except (TypeError, ValueError):
        feedbacks = 0
    return {"nm": nm, "name": name[:200], "brand": str(p.get("brand") or "")[:80],
            "root": str(p.get("root") or ""),
            "price_u": price, "old_u": old if discount else None,
            "discount_pct": discount, "rating": rating,
            "feedbacks": feedbacks, "query": query[:120],
            "url": f"https://www.wildberries.ru/catalog/{nm}/detail.aspx"}


def _name_key(name: str) -> str:
    """Нормализованное имя товара для дедупа (без регистра/пунктуации/пробелов)."""
    s = str(name or "").lower().replace("ё", "е")
    s = re.sub(r"[^\w\s]+", " ", s)
    return " ".join(s.split())


def _good_products(products: list[dict], query: str = "") -> list[dict]:
    out = []
    seen = set()
    for p in products or []:
        it = _product_item(p, query) if isinstance(p, dict) else None
        if not it or it["nm"] in seen:
            continue
        if it["rating"] and it["rating"] < 4.0:
            continue
        seen.add(it["nm"])
        out.append(it)
    out.sort(key=lambda x: (-(x["rating"] * min(x["feedbacks"], 5000)),
                            x["price_u"]))
    # один товар = одна карточка: WB отдаёт один и тот же товар (root) разными
    # карточками цветов/продавцов с тем же названием, ценой, рейтингом и отзывами
    uniq: list[dict] = []
    seen_names: set[str] = set()
    seen_roots: set[str] = set()
    for it in out:
        nk = _name_key(it["name"])
        rt = str(it.get("root") or "")
        if (nk and nk in seen_names) or (rt and rt in seen_roots):
            continue
        if nk:
            seen_names.add(nk)
        if rt:
            seen_roots.add(rt)
        uniq.append(it)
    return uniq


def _recent_queries(days: int = 21, limit: int = 80) -> list[dict]:
    rows = store.search_log_recent(days, limit)
    latest: dict[str, dict] = {}
    for r in rows:
        key = " ".join(str(r.get("query") or "").lower().split())
        if not key:
            continue
        if key not in latest:
            latest[key] = r
    return list(latest.values())


def _payload_key(items: list[dict]) -> tuple[str, ...]:
    return tuple(sorted(str(it.get("nm")) for it in items))


def _used_payloads() -> set[tuple[str, ...]]:
    """Наборы товаров уже существующих постов (черновики и опубликованные)."""
    used: set[tuple[str, ...]] = set()
    for p in store.content_post_list(500):
        try:
            ids = json.loads(p.get("payload_json") or "[]")
        except (TypeError, ValueError):
            continue
        if isinstance(ids, list) and ids:
            used.add(tuple(sorted(str(x) for x in ids)))
    return used


def _rotated_queries(days: int = 21, limit: int = 80) -> list[dict]:
    """Свежие запросы с ротацией: следующий после content.last_query."""
    rows = _recent_queries(days, limit)
    last = " ".join(str(store.setting_get("content.last_query") or "")
                    .lower().split())
    if last and rows:
        keys = [" ".join(str(r.get("query") or "").lower().split())
                for r in rows]
        if last in keys:
            i = keys.index(last)
            rows = rows[i + 1:] + rows[:i + 1]
    return rows


_SEED_CAP_RE = re.compile(
    r"(?:\s|^)до\s+(\d[\d\s]{0,9}?)\s*(?:₽|руб\.?|р\.?)?\s*$", re.I)


def parse_seed_query(seed: str) -> tuple[str, int | None, int | None]:
    """Сид-запрос «наушники до 3000» → (чистый запрос, min_u, max_u).

    Бюджет отделяется от текста, чтобы «до 3000» не шло в поиск WB словами
    (как в сценарии поиска бота: полоса 60–103 % бюджета).
    """
    s = " ".join(str(seed or "").split())
    m = _SEED_CAP_RE.search(s)
    if not m:
        return s, None, None
    digits = re.sub(r"\s+", "", m.group(1))
    if not digits.isdigit():
        return s, None, None
    cap = int(digits)
    if cap <= 0 or cap > 100_000_000:
        return s, None, None
    clean = s[:m.start()].strip(" ,;:-")
    if not clean:
        return s, None, None
    lo_ratio = float(getattr(config, "SEARCH_BUDGET_FLOOR_RATIO", 0.6))
    top_ratio = float(getattr(config, "SEARCH_BUDGET_TOP_RATIO", 1.0333))
    min_cap = int(getattr(config, "SEARCH_BUDGET_FLOOR_MIN_CAP", 1000))
    lo_u = int(cap * lo_ratio) * 100 if cap >= min_cap else None
    hi_u = int(cap * top_ratio * 100)
    return clean, lo_u, hi_u


def next_seed_query() -> str | None:
    """Следующая тема из content.seed_queries (ротация по кругу)."""
    seeds = growth.content_seed_queries()
    if not seeds:
        return None
    last = " ".join(str(store.setting_get("content.seed_last") or "")
                    .lower().split())
    idx = 0
    if last:
        keys = [" ".join(s.lower().split()) for s in seeds]
        if last in keys:
            idx = (keys.index(last) + 1) % len(seeds)
    q = seeds[idx]
    store.setting_set("content.seed_last", q)
    return q


async def _seed_search_and_generate(attempts: int = 3) -> dict | None:
    """Нет свежих поисков пользователей — реальный поиск WB по сид-темам."""
    try:
        import wb_api  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        log.info("seed content: wb_api недоступен: %s", type(e).__name__)
        return None
    for _ in range(max(1, int(attempts))):
        seed = next_seed_query()
        if not seed:
            return None
        clean, lo_u, hi_u = parse_seed_query(seed)
        kw: dict = {}
        if lo_u is not None:
            kw["price_min_u"] = lo_u
        if hi_u is not None:
            kw["price_max_u"] = hi_u
        try:
            products, _ = await wb_api.search(clean, force=True, **kw)
        except Exception as e:  # noqa: BLE001
            log.warning("seed search «%s»: %s", clean, type(e).__name__)
            continue
        if not products:
            continue
        post = generate_post()
        if post:
            log.info("seed content: тема «%s» → пост #%s", seed, post.get("id"))
            return post
    return None


def collect_deals(limit: int = 6,
                  used_payloads: set[tuple[str, ...]] | None = None
                  ) -> tuple[list[dict], str]:
    """Товары из последних реальных поисков. (items, query_подписи).

    Ротация запросов и пропуск наборов, уже встречавшихся в постах
    (дедуп по payload). Нет нового набора — пустой результат.
    """
    used = used_payloads if used_payloads is not None else set()
    for r in _rotated_queries(days=21, limit=80):
        items = _good_products(r.get("products") or [], r.get("query") or "")
        if items and _payload_key(items[:limit]) not in used:
            return items[:limit], str(r.get("query") or "")
    # фолбэк: search_cache (payload содержит только товары, без текста запроса)
    try:
        con = store.db()
        try:
            rows = con.execute(
                "SELECT ts, payload_json FROM search_cache WHERE ts>=? "
                "ORDER BY ts DESC LIMIT 20",
                (time.time() - 14 * 86400,)).fetchall()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        rows = []
    for _ts, raw in rows:
        try:
            prods = json.loads(raw or "{}").get("products") or []
        except (TypeError, ValueError):
            continue
        items = _good_products(prods, "")
        if items and _payload_key(items[:limit]) not in used:
            return items[:limit], ""
    return [], ""


def build_deals_post(used_payloads: set[tuple[str, ...]] | None = None
                     ) -> dict | None:
    items, query = collect_deals(6, used_payloads=used_payloads)
    if not items:
        return None
    return format_deals_post(items, query)


def format_deals_post(items: list[dict], query: str = "") -> dict | None:
    """Текст поста-подборки из готовых уникальных товаров."""
    if not items:
        return None
    stamp = time.strftime("%Y%m%d")
    link = _bot_link(f"ch_{stamp}")
    # Волна D2 (L15): пост доставляется в Telegram с parse_mode=HTML, поэтому
    # запрос пользователя экранируем HTML-спецсимволы (<, >, &) — иначе они
    # ломают разметку <b>/...</b>. Экранивание через html.escape (тот же
    # примитив, что в bot.esc; quote=False — апострофы брендов не трогаем).
    # content_gen не может импортировать bot.esc (циклический импорт bot→content_gen).
    title = ("🔎 «%s»: находки с высоким рейтингом"
             % html.escape(str(query), quote=False)) if query \
        else "🔎 Находки с высоким рейтингом"
    lines = ["<b>" + title + "</b>", ""]
    for it in items:
        name = html.escape(it["name"][:90])
        price = _money(it["price_u"])
        extra = []
        if it["discount_pct"]:
            extra.append("было %s" % _money(it["old_u"]))
        if it["rating"]:
            extra.append("★ %s" % str(it["rating"]).replace(".0", ",0"))
        if it["feedbacks"]:
            extra.append("%d отз." % it["feedbacks"])
        tail = (" (" + ", ".join(extra) + ")") if extra else ""
        lines.append(f"• {name} — <b>{price}</b>{tail}")
        lines.append("")
    if link:
        lines.append("Сравнить цены на WB, Ozon, Авито и Яндекс Маркете: " + link)
    else:
        lines.append("Сравнить цены на WB, Ozon, Авито и Яндекс Маркете — в боте.")
    lines.append("Данные: актуальная выдача Wildberries на момент поста.")
    text = "\n".join(lines).strip()
    return {"kind": "deals", "title": title, "text": text,
            "payload": [it["nm"] for it in items], "query": query}


def generate_post(kind: str = "deals") -> dict | None:
    """Сгенерировать пост и сохранить черновик. None — нет новых данных."""
    post = build_deals_post(used_payloads=_used_payloads())
    if not post:
        return None
    pid = store.content_post_add(post["kind"], post["title"], post["text"],
                                 payload_json=post["payload"], status="draft")
    qkey = " ".join(str(post.get("query") or "").lower().split())
    if qkey:
        store.setting_set("content.last_query", qkey)
    rec = store.content_post_get(pid)
    if rec:
        return rec
    return {"id": pid, **post, "status": "draft"}


# ---------------- Instagram (24.12.2026, Meta Graph API) ----------------

def instagram_graph_url(path: str) -> str:
    base = str(getattr(config, "INSTAGRAM_GRAPH_BASE", "") or "").rstrip("/")
    ver = str(getattr(config, "INSTAGRAM_GRAPH_VERSION", "") or "").strip("/")
    uid = growth.instagram_user_id()
    return f"{base}/{ver}/{uid}/{str(path or '').lstrip('/')}"


def post_image_token(post_id: int) -> str:
    """Подпись URL картинки поста (HMAC), чтобы Meta могла забрать картинку черновика.

    Волна A (M13, 24.12.2026): HMAC-ключ = отдельный стабильный секрет
    POST_IMAGE_SECRET (env/config), а не пароль панели — ротация/генерация
    пароля панели больше не меняет подпись, старые ссылки (Дзен/Meta-кэш)
    не отваливаются. Цепочка фолбэков: webadmin_password → BOT_TOKEN →
    ярлыковая константа "kupl-deshevo".
    """
    import hashlib  # noqa: PLC0415
    import hmac  # noqa: PLC0415
    key = str(getattr(config, "POST_IMAGE_SECRET", "") or "").strip()
    if not key:
        key = str(store.setting_get("webadmin_password", "") or "")
    if not key:
        key = str(getattr(config, "BOT_TOKEN", "") or "kupl-deshevo")
    return hmac.new(key.encode("utf-8"),
                    ("post-image:%d" % int(post_id)).encode("utf-8"),
                    hashlib.sha256).hexdigest()[:32]


def post_image_url(post_id: int, fmt: str = "jpg") -> str:
    base = str(getattr(config, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    if not base:
        return ""
    ext = "jpg" if str(fmt or "").lower() in ("jpg", "jpeg") else "png"
    return "%s/post/%d/image.%s?t=%s" % (base, int(post_id), ext,
                                          post_image_token(post_id))


def public_post_image_url(post_id: int) -> str:
    """Публичный URL JPEG-карточки поста (без подписи — только для published)."""
    base = str(getattr(config, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    return "%s/post/%d/image.jpg" % (base, int(post_id)) if base else ""


def instagram_image_url(post_id: int) -> str:
    # Instagram Graph API принимает JPEG; URL подписан, чтобы черновик не светился.
    return post_image_url(post_id, "jpg")


def _tg_input_file(data: bytes, filename: str = "post.jpg"):
    """BufferedInputFile для aiogram; в тестах/без aiogram — просто bytes."""
    try:
        from aiogram.types import BufferedInputFile  # noqa: PLC0415
        return BufferedInputFile(data, filename=filename)
    except Exception:  # noqa: BLE001
        return data


async def _ig_form_post(url: str, data: dict) -> dict:
    """POST form-urlencoded в Graph API; ошибку API превращает в RuntimeError."""
    import aiohttp  # noqa: PLC0415
    timeout = float(getattr(config, "INSTAGRAM_TIMEOUT", 60) or 60)
    async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout)) as s:
        async with s.post(url, data=data) as r:
            raw = await r.text()
            status = r.status
    try:
        j = json.loads(raw)
    except (TypeError, ValueError):
        j = {}
    err = j.get("error") if isinstance(j, dict) else None
    if status >= 400 or err:
        msg = ""
        if isinstance(err, dict):
            msg = str(err.get("message") or "")
            if err.get("code") is not None:
                msg = ("%s (код %s)" % (msg, err.get("code"))).strip()
        if not msg:
            msg = str(raw or "")[:300]
        raise RuntimeError("Instagram API HTTP %s: %s" % (status, msg[:300]))
    if not isinstance(j, dict):
        raise RuntimeError("Instagram API: неожиданный ответ")
    return j


async def publish_instagram(rec: dict) -> dict:
    """Опубликовать пост в Instagram: media-контейнер с image_url → media_publish.

    Нужен Business/Creator аккаунт, привязанный к странице Facebook, и токен
    с правом instagram_content_publish. Возвращает dict (ok/target/error).
    """
    if not growth.instagram_configured():
        return {"ok": False, "skipped": True, "error": "Instagram не настроен"}
    uid = growth.instagram_user_id()
    token = growth.instagram_token()
    handle = growth.instagram_handle().lstrip("@")
    target = ("@" + handle) if handle else uid
    image_url = instagram_image_url(rec.get("id") or 0)
    if not image_url.startswith("https://"):
        return {"ok": False, "target": target,
                "error": "нужен публичный HTTPS-адрес сайта (PUBLIC_BASE_URL)"}
    caption = _strip_html(rec.get("text") or "")[:2200]
    if not caption:
        caption = str(rec.get("title") or "Подборка из бота «Купи дешевле»")[:2200]
    try:
        cont = await _ig_form_post(
            instagram_graph_url("media"),
            {"image_url": image_url, "caption": caption,
             "access_token": token})
        creation_id = str(cont.get("id") or "")
        if not creation_id:
            raise RuntimeError("Instagram API: не вернул id контейнера")
        pub = await _ig_form_post(
            instagram_graph_url("media_publish"),
            {"creation_id": creation_id, "access_token": token})
        media_id = str(pub.get("id") or "")
        if not media_id:
            raise RuntimeError("Instagram API: не вернул id публикации")
        return {"ok": True, "external_id": media_id, "target": target, "error": ""}
    except Exception as e:  # noqa: BLE001
        err = "%s: %s" % (type(e).__name__, str(e)[:300])
        log.warning("publish_instagram %s: %s", rec.get("id"), err)
        return {"ok": False, "target": target, "error": err}


def _channel_url() -> str:
    """Публичная ссылка на Telegram-канал (если он задан ником/URL)."""
    ch = str(growth.content_channel() or "").strip()
    if ch.startswith("@"):
        return "https://t.me/" + ch[1:]
    if ch.startswith("http://") or ch.startswith("https://"):
        return ch
    return ""


async def _vk_api_call(session, method: str, params: dict, token: str,
                       version: str):
    """Вызов метода VK API; ошибку API превращает в RuntimeError."""
    base = str(getattr(config, "VK_API_BASE",
                       "https://api.vk.com/method") or "").rstrip("/")
    data = dict(params)
    data["access_token"] = token
    data["v"] = version
    async with session.post(f"{base}/{method}", data=data) as r:
        raw = await r.text()
        status = r.status
    try:
        j = json.loads(raw)
    except (TypeError, ValueError):
        j = {}
    err = j.get("error") if isinstance(j, dict) else None
    if status >= 400 or err:
        msg = ""
        if isinstance(err, dict):
            msg = str(err.get("error_msg") or "")
            if err.get("error_code") is not None:
                msg = ("%s (код %s)" % (msg, err.get("error_code"))).strip()
        if not msg:
            msg = str(raw or "")[:300]
        raise RuntimeError("VK API %s HTTP %s: %s" % (method, status,
                                                      msg[:300]))
    if not isinstance(j, dict):
        raise RuntimeError("VK API %s: неожиданный ответ" % method)
    return j.get("response")


async def _vk_photo_upload(session, upload_url: str, jpeg: bytes) -> dict:
    """Загрузить JPEG на upload_url из photos.getWallUploadServer."""
    import aiohttp  # noqa: PLC0415
    form = aiohttp.FormData()
    form.add_field("photo", jpeg, filename="post.jpg",
                   content_type="image/jpeg")
    async with session.post(upload_url, data=form) as r:
        return await r.json(content_type=None)


async def publish_vk(rec: dict) -> dict:
    """Опубликовать пост на стене сообщества VK: фото + текст + ссылка на бота.

    Нужны сообщество VK и токен с правом wall/photos (content.vk_* или env
    VK_GROUP_ID/VK_TOKEN). Возвращает dict (ok/target/error).
    """
    if not growth.vk_configured():
        return {"ok": False, "skipped": True, "error": "VK не настроен"}
    gid_raw = growth.vk_group_id()
    gid_digits = re.sub(r"\D", "", gid_raw)
    try:
        gid = int(gid_digits)
    except (TypeError, ValueError):
        gid = 0
    target = f"vk.com/club{gid_digits}" if gid_digits else "VK"
    if gid <= 0:
        return {"ok": False, "target": target, "error": "VK: неверный group_id"}
    token = growth.vk_token()
    # Волна D2 (L13): версия API и таймаут VK — единственный источник config
    # (VK_API_VERSION / VK_TIMEOUT); дублирующиеся литералы убраны отсюда.
    version = str(getattr(config, "VK_API_VERSION", "") or "")
    timeout = float(getattr(config, "VK_TIMEOUT", 0) or 0)
    pid = rec.get("id") or 0
    text = _strip_html(rec.get("text") or "")
    if not text:
        text = str(rec.get("title") or "Подборка из бота «Купи дешевле»")
    # Ссылка из поста ведёт в бота с меткой vk_<post_id> — видно в /growth.
    text = re.sub(r"start=ch_[A-Za-z0-9_]+", f"start=vk_{pid}", text)
    bot_url = _bot_link(f"vk_{pid}")
    foot: list[str] = []
    if bot_url and bot_url not in text:
        foot.append("Сравнить цены в боте: " + bot_url)
    ch_url = _channel_url()
    if ch_url:
        foot.append("Больше находок — в Telegram-канале: " + ch_url)
    if foot:
        text = (text + "\n\n" + "\n".join(foot)).strip()
    text = text[:15000]
    try:
        import aiohttp  # noqa: PLC0415
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            attachment = ""
            try:
                # Волна A (H3): sync PIL-рендер вне event loop.
                jpeg = await asyncio.to_thread(render_post_image, rec, "JPEG")
                up_srv = await _vk_api_call(
                    s, "photos.getWallUploadServer",
                    {"group_id": gid}, token, version)
                upload_url = str((up_srv or {}).get("upload_url") or "")
                if upload_url:
                    up = await _vk_photo_upload(s, upload_url, jpeg)
                    saved = await _vk_api_call(
                        s, "photos.saveWallPhoto",
                        {"group_id": gid,
                         "photo": str((up or {}).get("photo") or ""),
                         "server": str((up or {}).get("server") or ""),
                         "hash": str((up or {}).get("hash") or "")},
                        token, version)
                    ph = saved[0] if isinstance(saved, list) and saved else None
                    if isinstance(ph, dict) and ph.get("id"):
                        attachment = "photo%s_%s" % (ph.get("owner_id"),
                                                    ph.get("id"))
            except Exception as e_photo:  # noqa: BLE001
                log.warning("publish_vk %s photo: %s", pid,
                            type(e_photo).__name__)
            params = {"owner_id": -gid, "from_group": 1, "message": text,
                      "guid": f"kupl_post_{pid}"}
            if attachment:
                params["attachments"] = attachment
            posted = await _vk_api_call(s, "wall.post", params, token, version)
        post_id = str((posted or {}).get("post_id") or "")
        if not post_id:
            raise RuntimeError("VK API: не вернул post_id")
        return {"ok": True, "external_id": post_id, "target": target,
                "photo": bool(attachment), "error": ""}
    except Exception as e:  # noqa: BLE001
        err = "%s: %s" % (type(e).__name__, str(e)[:300])
        log.warning("publish_vk %s: %s", pid, err)
        return {"ok": False, "target": target, "error": err}


async def publish_post(bot, post_id: int | None = None) -> dict:
    """Опубликовать пост в Telegram-канал, VK и Instagram (если настроены).

    Каждая площадка фиксируется в content_deliveries (published/error);
    статус поста published, если опубликован хотя бы на одной площадке.
    """
    rec = None
    if post_id:
        rec = store.content_post_get(int(post_id))
    else:
        drafts = store.content_post_list(1, status="draft")
        rec = drafts[0] if drafts else None
    if not rec:
        return {"ok": False, "error": "нет черновика поста"}
    results: dict[str, dict] = {}
    errors: list[str] = []
    tg_channel = growth.content_channel()

    # Telegram
    if not tg_channel:
        results["telegram"] = {
            "ok": False, "skipped": True,
            "error": "канал не настроен (content.channel_id / TG_CHANNEL_ID)"}
    elif bot is None:
        results["telegram"] = {"ok": False, "skipped": True,
                               "error": "бот недоступен"}
        errors.append("Telegram: бот недоступен")
    else:
        try:
            text = str(rec.get("text") or "")
            sent_photo = False
            send_photo = getattr(bot, "send_photo", None)
            if callable(send_photo):
                try:
                    # Волна A (H3): sync PIL-рендер вне event loop.
                    jpeg = await asyncio.to_thread(render_post_image, rec,
                                                    "JPEG")
                    photo = _tg_input_file(jpeg, "post.jpg")
                    if len(text) <= 1024:
                        await send_photo(chat_id=tg_channel, photo=photo,
                                         caption=text, parse_mode="HTML")
                    else:
                        # Лимит подписи Telegram — 1024 символа: фото + полный текст
                        short = _img_clean(rec.get("title") or
                                           "Подборка «Купи дешевле»")[:900]
                        await send_photo(chat_id=tg_channel, photo=photo,
                                         caption=short or "Купи дешевле")
                        await bot.send_message(chat_id=tg_channel, text=text,
                                               parse_mode="HTML",
                                               disable_web_page_preview=True)
                    sent_photo = True
                except Exception as e_photo:  # noqa: BLE001
                    log.warning("publish_post %s photo fallback: %s",
                                rec["id"], type(e_photo).__name__)
            if not sent_photo:
                await bot.send_message(chat_id=tg_channel, text=text,
                                       parse_mode="HTML",
                                       disable_web_page_preview=True)
            store.content_delivery_upsert(rec["id"], "telegram", tg_channel,
                                          "published")
            results["telegram"] = {"ok": True, "target": tg_channel,
                                   "photo": sent_photo}
        except Exception as e:  # noqa: BLE001
            err = "%s: %s" % (type(e).__name__, str(e)[:200])
            store.content_delivery_upsert(rec["id"], "telegram", tg_channel,
                                          "error", error=err)
            results["telegram"] = {"ok": False, "target": tg_channel,
                                   "error": err}
            errors.append("Telegram: " + err)
            log.warning("publish_post %s telegram: %s", rec["id"], err)

    # VK (если включён и настроен)
    if growth.vk_enabled() and growth.vk_configured():
        res = await publish_vk(rec)
        if res.get("ok"):
            store.content_delivery_upsert(
                rec["id"], "vk", res.get("target") or "", "published",
                external_id=res.get("external_id") or "")
        else:
            store.content_delivery_upsert(
                rec["id"], "vk", res.get("target") or "", "error",
                error=res.get("error") or "ошибка")
            errors.append("VK: " + (res.get("error") or "ошибка"))
        results["vk"] = res
    else:
        results["vk"] = {
            "ok": False, "skipped": True,
            "error": ("VK выключен" if growth.vk_configured()
                      else "VK не настроен")}

    # Instagram (если включён и настроен)
    if growth.instagram_enabled() and growth.instagram_configured():
        res = await publish_instagram(rec)
        if res.get("ok"):
            store.content_delivery_upsert(
                rec["id"], "instagram", res.get("target") or "", "published",
                external_id=res.get("external_id") or "")
        else:
            store.content_delivery_upsert(
                rec["id"], "instagram", res.get("target") or "", "error",
                error=res.get("error") or "ошибка")
            errors.append("Instagram: " + (res.get("error") or "ошибка"))
        results["instagram"] = res
    else:
        results["instagram"] = {
            "ok": False, "skipped": True,
            "error": ("Instagram выключен" if growth.instagram_configured()
                      else "Instagram не настроен")}

    any_ok = any(bool(r.get("ok")) for r in results.values())
    now = time.time()
    err_text = "; ".join(errors)
    if not any_ok and not err_text:
        err_text = "площадки не настроены (Telegram-канал / VK / Instagram)"
    if any_ok:
        tg_ok = bool(results.get("telegram", {}).get("ok"))
        channel = tg_channel if tg_ok else (
            rec.get("channel") or results.get("vk", {}).get("target")
            or results.get("instagram", {}).get("target") or "")
        store.content_post_update(
            rec["id"], status="published", channel=channel,
            published_ts=rec.get("published_ts") or now,
            error="; ".join(errors))
    else:
        store.content_post_update(rec["id"], status="error",
                                  error=err_text[:2000])
    rec = store.content_post_get(rec["id"]) or rec
    return {"ok": any_ok, "results": results, "post": rec,
            "error": err_text}


# ---------------- PNG-карточка поста (Instagram / OG) ----------------

# Волна A (H3, 24.12.2026): module-level кэш шрифтов — truetype(path,size)
# выполняется один раз на пару (path, size); конкурентные рендеры переис-
# пользуют готовые объекты. Ключ — (path, size), значение — ImageFont или
# дефолтный шрифт при ошибке.
_FONT_CACHE: dict[tuple[str, int], object] = {}

# Волна A (H3, 24.12.2026): LRU-кэш готовых байтов обложки по ключу
# (post_id, fmt) — publish/веб-хендлеры отдают картинку без пересчёта.
# Значение несёт ts поста: правка текста сбрасывает кэш для post_id.
_IMAGE_BYTES_CACHE: "OrderedDict[tuple[int, str], tuple[float, bytes]]" = \
    OrderedDict()
_IMAGE_BYTES_MAX = 16


def evict_image_cache(post_id: int) -> None:
    """Волна A-review (FIX 1): удалить кэш байтов обложки для post_id во
    всех форматах. Вызывается store.content_post_update при правке text/
    title (смена обложки) — иначе render_post_image отдаёт устаревшие bytes."""
    pid = int(post_id)
    for key in [k for k in _IMAGE_BYTES_CACHE if k[0] == pid]:
        del _IMAGE_BYTES_CACHE[key]


def _image_font_paths() -> tuple[str, str]:
    import os  # noqa: PLC0415
    bold = str(getattr(config, "INSTAGRAM_IMAGE_FONT_BOLD", "") or "")
    reg = str(getattr(config, "INSTAGRAM_IMAGE_FONT", "") or "")
    bold_list = ([bold] if bold else []) + [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
    ]
    reg_list = ([reg] if reg else []) + [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ]

    def pick(items):
        for p in items:
            if p and os.path.exists(p):
                return p
        return ""

    return (pick(bold_list) or pick(reg_list)), (pick(reg_list) or pick(bold_list))


def _wrap_text(draw, text: str, font, max_width: float) -> list[str]:
    out: list[str] = []
    cur = ""
    for word in str(text or "").split():
        while draw.textlength(word, font=font) > max_width and len(word) > 1:
            n = len(word)
            while n > 1 and draw.textlength(word[:n], font=font) > max_width:
                n -= 1
            if cur:
                out.append(cur)
                cur = ""
            out.append(word[:n])
            word = word[n:]
        test = (cur + " " + word).strip()
        if cur and draw.textlength(test, font=font) > max_width:
            out.append(cur)
            cur = word
        else:
            cur = test
    if cur:
        out.append(cur)
    return out or [""]


def _img_clean(s: str) -> str:
    """Убрать эмодзи/символы вне глифов DejaVu, чтобы в картинке не было квадратов."""
    import re  # noqa: PLC0415
    return re.sub(r"[^\w\s.,:;!?%«»—–\-+₽/@#№()…\"'=&]", "", str(s or ""))


def _plural_deals(n: int) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return "находка"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "находки"
    return "находок"


def _cover_text(rec: dict) -> dict:
    """Текст обложки-карточки: только заголовок и суть, без дубля списка поста."""
    title = _img_clean(rec.get("title") or "Купи дешевле").strip() or "Купи дешевле"
    plain = _strip_html(rec.get("text") or "")
    n = sum(1 for ln in plain.splitlines() if ln.strip().startswith("•"))
    sub = ("%d %s в подборке" % (n, _plural_deals(n))) if n else \
        "Находки и скидки из Wildberries, Ozon, Яндекс Маркета и Авито"
    return {"kick": "КУПИ ДЕШЕВЛЕ", "title": title, "sub": sub,
            "hook": "Реальные цены и отзывы — без выдуманных скидок",
            # Волна D2 (L11): домен подвала из конфига (FOOTER_DOMAIN),
            # фолбэк-значение — в config.py; раньше домен был захардкожен здесь.
            "footer": str(getattr(config, "FOOTER_DOMAIN", "") or "").strip()}


def render_post_image(rec: dict, fmt: str = "PNG") -> bytes:
    """Обложка 1080×1080 (заголовок + суть), а не копия текста поста.

    Телеграм-пост несёт полный список в подписи, поэтому карточка не повторяет
    товары; для RSS/OG/Instagram обложка самодостаточна по смыслу.

    Волна A (H3, 24.12.2026): шрифт — из module-level кэша _FONT_CACHE
    (truetype один раз на (path,size)); готовые байты — LRU-кэш
    _IMAGE_BYTES_CACHE по (post_id, fmt) со сбросом при правке текста
    (значение несёт ts поста). Синхронный рендер в async-циклах зовётся
    через asyncio.to_thread (publish_vk/publish tg + webadmin page_post).
    """
    import io as _io  # noqa: PLC0415
    from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415
    width = height = 1080

    post_id = int(rec.get("id") or 0)
    fmt_key = "jpg" if str(fmt or "").upper() in ("JPG", "JPEG") else "png"
    cache_key = (post_id, fmt_key)
    rec_ts = float(rec.get("ts") or 0.0)
    if post_id:
        hit = _IMAGE_BYTES_CACHE.get(cache_key)
        if hit is not None and abs(hit[0] - rec_ts) < 0.001:
            _IMAGE_BYTES_CACHE.move_to_end(cache_key)
            return hit[1]

    img = Image.new("RGB", (width, height), "#0b1220")
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, width, 14], fill="#38bdf8")
    draw.rectangle([0, height - 14, width, height], fill="#34d399")
    bold_path, reg_path = _image_font_paths()
    if not reg_path:
        raise RuntimeError("нет TTF-шрифта для картинки поста (INSTAGRAM_IMAGE_FONT)")

    def font(path: str, size: int):
        key = (path, size)
        f = _FONT_CACHE.get(key)
        if f is None:
            try:
                f = ImageFont.truetype(path, size)
            except Exception:  # noqa: BLE001
                f = ImageFont.load_default()
            _FONT_CACHE[key] = f
        return f

    cov = _cover_text(rec)
    pad = 76
    max_width = width - 2 * pad
    kick_font = font(bold_path, 30)
    draw.text((pad, 92), cov["kick"], font=kick_font, fill="#38bdf8")
    draw.line([(pad, 146), (pad + 118, 146)], fill="#38bdf8", width=6)

    title = cov["title"]
    title_size, wrapped = 78, []
    for size in (78, 72, 66, 60, 54, 48, 44, 40):
        f_try = font(bold_path, size)
        cand = _wrap_text(draw, title, f_try, max_width)
        if len(cand) <= 4:
            title_size, wrapped = size, cand
            break
    if not wrapped:
        f_try = font(bold_path, title_size)
        wrapped = _wrap_text(draw, title, f_try, max_width)[:4]
    f_title = font(bold_path, title_size)
    y = 214
    line_h = int(title_size * 1.2)
    for ln in wrapped:
        draw.text((pad, y), ln, font=f_title, fill="#f8fafc")
        y += line_h
    y += 36
    draw.line([(pad, y), (width - pad, y)], fill="#334155", width=2)
    y += 44
    sub_font = font(bold_path, 46)
    for ln in _wrap_text(draw, cov["sub"], sub_font, max_width)[:3]:
        draw.text((pad, y), ln, font=sub_font, fill="#a7f3d0")
        y += 58
    y += 18
    hook_font = font(reg_path, 32)
    for ln in _wrap_text(draw, cov["hook"], hook_font, max_width)[:3]:
        draw.text((pad, y), ln, font=hook_font, fill="#cbd5e1")
        y += 44

    footer_font = font(reg_path, 30)
    footer = cov["footer"]
    uname = _img_clean(str(getattr(config, "BOT_USERNAME", "") or "")).strip()
    if uname:
        footer += " · @" + uname
    draw.text((pad, height - 86), footer, font=footer_font, fill="#94a3b8")
    buf = _io.BytesIO()
    if fmt_key == "jpg":
        img.save(buf, format="JPEG", quality=90, optimize=True)
    else:
        img.save(buf, format="PNG", optimize=True)
    data = buf.getvalue()
    if post_id:
        _IMAGE_BYTES_CACHE[cache_key] = (rec_ts, data)
        _IMAGE_BYTES_CACHE.move_to_end(cache_key)
        while len(_IMAGE_BYTES_CACHE) > _IMAGE_BYTES_MAX:
            _IMAGE_BYTES_CACHE.popitem(last=False)
    return data


async def content_loop(bot) -> None:
    """Автогенерация/публикация постов по расписанию (часы МСК/локальные)."""
    await asyncio.sleep(120)
    while True:
        try:
            if growth.content_enabled():
                now = time.localtime()
                day = time.strftime("%Y-%m-%d", now)
                hours = growth.content_hours()
                due = [h for h in hours if now.tm_hour >= h]
                if due:
                    slot = f"{day} {max(due)}"
                    if store.setting_get("content.last_slot") != slot:
                        channel = growth.content_channel()
                        ig_on = (growth.instagram_enabled()
                                 and growth.instagram_configured())
                        vk_on = (growth.vk_enabled()
                                 and growth.vk_configured())
                        if channel or ig_on or vk_on:
                            post = generate_post()
                            if not post:
                                post = await _seed_search_and_generate()
                            if post:
                                await publish_post(bot, post.get("id"))
                            else:
                                log.info("content_loop %s: нет новых данных, слот пропущен",
                                         slot)
                            store.setting_set("content.last_slot", slot)
                        else:
                            # канала ещё нет — копим черновики (1 в день)
                            if store.setting_get("content.last_draft_day") != day:
                                post = generate_post()
                                if not post:
                                    post = await _seed_search_and_generate()
                                if post:
                                    store.setting_set("content.last_draft_day",
                                                      day)
                                    store.setting_set("content.last_slot", slot)
        except Exception as e:  # noqa: BLE001
            log.warning("content_loop: %s", type(e).__name__)
        await asyncio.sleep(300)


# ---------------- публичные SEO/лендинг/RSS ----------------

def top_categories(days: int = 30, limit: int = 40) -> list[dict]:
    """Список запросов из search_log с числом поисков и ценовым диапазоном."""
    agg: dict[str, dict] = {}
    for r in store.search_log_recent(days, 500):
        key = " ".join(str(r.get("query") or "").lower().split())
        if not key:
            continue
        a = agg.setdefault(key, {"query": r.get("query"), "key": key,
                                 "count": 0, "n": int(r.get("n") or 0),
                                 "min_u": None, "max_u": None,
                                 "ts": r.get("ts")})
        a["count"] += 1
        a["n"] = max(a["n"], int(r.get("n") or 0))
        for p in r.get("products") or []:
            try:
                pr = int(p.get("salePriceU") or p.get("priceU") or 0)
            except (TypeError, ValueError):
                continue
            if pr <= 0:
                continue
            if a["min_u"] is None or pr < a["min_u"]:
                a["min_u"] = pr
            if a["max_u"] is None or pr > a["max_u"]:
                a["max_u"] = pr
        a["ts"] = max(float(a.get("ts") or 0), float(r.get("ts") or 0))
    out = sorted(agg.values(), key=lambda x: (-x["count"], -x["ts"]))
    return out[:max(1, int(limit or 40))]


def top_products(query: str, days: int = 60, limit: int = 24) -> dict | None:
    """Последняя реальная выдача по запросу (для публичной страницы /top?q=).

    Сначала точное совпадение запроса, затем — самый свежий запрос, во всех
    словах которого встречается искомое (напр. «ноутбук» → «ноутбук до 50000»).
    """
    key = " ".join(str(query or "").lower().split())
    if not key:
        return None
    rows = store.search_log_recent(days, 500)
    words = [w for w in key.split() if len(w) >= 2]
    pick = None
    for r in rows:
        rk = " ".join(str(r.get("query") or "").lower().split())
        if rk != key:
            continue
        pick = r
        break
    if pick is None and words:
        for r in rows:
            rk = " ".join(str(r.get("query") or "").lower().split())
            if all(w in rk for w in words):
                pick = r
                break
    if pick is None:
        return None
    items = _good_products(pick.get("products") or [], pick.get("query") or "")
    items.sort(key=lambda x: x["price_u"])
    return {"query": pick.get("query") or query, "ts": pick.get("ts"),
            "items": items[:max(1, int(limit or 24))]}


def _rfc822(ts) -> str:
    try:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        dt = datetime.now(timezone.utc)
    return dt.strftime("%a, %d %b %Y %H:%M:%S +0000")


def _xml_escape(s) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _strip_html(s: str) -> str:
    import re  # noqa: PLC0415
    return re.sub(r"<[^>]+>", "", str(s or "")).strip()


def build_rss(base_url: str | None = None, limit: int = 20) -> str:
    """RSS 2.0 с полным текстом и обложкой (для Дзена, VK и импорта)."""
    base = str(base_url or getattr(config, "PUBLIC_BASE_URL", "")
               or "").rstrip("/")
    posts = store.content_post_list(int(limit or 20), status="published")
    items = []
    for p in posts:
        link = f"{base}/post/{p['id']}"
        desc = _strip_html(p.get("text") or "")
        img = public_post_image_url(p["id"]) or (link + "/image.jpg")
        body = str(p.get("text") or "")
        body = re.sub(r"(?i)</?(?:html|body|head|script|style)[^>]*>", "",
                      body).replace("]]>", "]]&gt;")
        html_body = (f'<img src="{_xml_escape(img)}" alt="" /><br />'
                     + body.replace("\n", "<br />"))
        items.append(
            '<item><title>%s</title><link>%s</link><guid>%s</guid>'
            '<pubDate>%s</pubDate>'
            '<description><![CDATA[%s]]></description>'
            '<content:encoded><![CDATA[%s]]></content:encoded>'
            '<enclosure url="%s" type="image/jpeg" length="0"/>'
            '<media:content url="%s" medium="image" type="image/jpeg"/>'
            '</item>'
            % (_xml_escape(p.get("title") or "Пост"), _xml_escape(link),
               _xml_escape(link), _rfc822(p.get("ts")),
               html_body, html_body, _xml_escape(img), _xml_escape(img)))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" '
        'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
        'xmlns:media="http://search.yahoo.com/mrss/"><channel>'
        '<title>Купи дешевле — находки и цены</title><link>%s</link>'
        '<description>Реальные цены и находки из Wildberries, Ozon, Яндекса '
        'и Авито</description><language>ru</language>'
        '<image><url>%s</url><title>Купи дешевле</title><link>%s</link>'
        '</image>%s</channel></rss>'
        % (_xml_escape(base + "/about"),
           _xml_escape(base + "/apple-touch-icon.png"),
           _xml_escape(base + "/about"), "".join(items)))


def build_sitemap(base_url: str | None = None) -> str:
    base = str(base_url or getattr(config, "PUBLIC_BASE_URL", "")
               or "").rstrip("/")
    urls = [base + "/about", base + "/privacy", base + "/top"]
    for c in top_categories(60, 200):
        urls.append(base + "/top?q=" + quote(c["key"]))
    # Волна A (M4): фильтр status в SQL — published не недобираются из-за
    # черновиков в выборке.
    for p in store.content_post_list(200, status="published"):
        urls.append(f"{base}/post/{p['id']}")
    try:
        con = store.db()
        try:
            for (tok,) in con.execute(
                    "SELECT token FROM shares WHERE token IS NOT NULL "
                    "ORDER BY id DESC LIMIT 500").fetchall():
                if tok:
                    urls.append(f"{base}/p/{tok}")
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        pass
    body = "".join(
        "<url><loc>%s</loc><changefreq>daily</changefreq></url>"
        % _xml_escape(u) for u in urls)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + body + "</urlset>")
