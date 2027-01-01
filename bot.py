# -*- coding: utf-8 -*-
"""aiogram-бот «Купить дешевле» (Wildberries).

Сценарии:
  • ссылка/артикул → «стоит ли брать сейчас» (дубликаты, своя история цен,
    рейтинг/отзывы, риск-флаги);
  • текст → подбор топ-5 по цене + топ-3 по рейтингу + вердикт LLM;
  • /цена <артикул> — подписка на отслеживание (watch loop, 30 мин,
    падение >10% → уведомление).
"""
from __future__ import annotations

import asyncio
import base64
from contextvars import ContextVar
import html
import io
import logging
import secrets
import socket
import os
import re
import time
from datetime import datetime
from urllib.parse import quote

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import Command, CommandObject
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery,
                           InlineKeyboardButton, InlineKeyboardMarkup,
                           LabeledPrice, Message, PreCheckoutQuery)
from curl_cffi.requests import AsyncSession as CurlSession

import avito_api
import yandex_api
import content_gen
import cross
import config
import growth
import ozon_api
import rtsettings
import search_spec
import semantic
import store
import takprodam
import tbank_api
import verdict
import wb_api
import ym_partner
from verdict import money

log = logging.getLogger("bot")

TEST = os.getenv("TEST") == "1"

NM_RE = re.compile(r"wildberries\.ru/catalog/(\d+)", re.I)
ART_RE = re.compile(r"^\d{6,12}$")
OZON_RE = re.compile(
    r"ozon\.(?:ru|by|kz)/product/[^\s/?#]*?(\d{6,12})(?=[/?#\s]|$)", re.I)
OZON_SHORT_RE = re.compile(r"ozon\.(?:ru|by|kz)/t/[A-Za-z0-9_-]+", re.I)
AVITO_RE = re.compile(r"(?:https?://)?(?:www\.)?avito\.ru/[^\s]+", re.I)
YANDEX_RE = re.compile(
    r"(?:https?://)?(?:www\.)?market\.yandex\.ru/(?:card|product--)[^\s]+", re.I)
URL_RE = re.compile(r"https?://\S+", re.I)

CACHE_NOTE = "🕒 Данные на {t} (кеш), точность может отставать."


# 21.12.2026: трассировка последнего решения (карточка + причина отказа) для
# живых прогонов и метрик eval_gate. На прод-логику не влияет: трасса
# сбрасывается в начале on_text и заполняется по ходу сценария.
# R1 (22.12.2026): per-compare трасса через contextvars — одновременные
# сравнения больше не смешиваются в один словарь. LAST_TRACE — обратная
# совместимость: dict-вид, делегирующий в get_trace() (старые тесты и
# ручные прогоны не меняем). Фолбэк без контекста — _FALLBACK_TRACE.
BOT_USERNAME = ""

_trace_var: ContextVar[dict | None] = ContextVar("kupl_trace", default=None)


class _ReadOnlyTrace(dict):
    """Волна A (M12, 24.12.2026): IMMUTABLE-фолбэк трассы — прямые
    мутации общего контейнера запрещены; per-compare контекст
    инициализируется _trace_reset() в точке входа сравнения."""

    def __setitem__(self, key, value):
        raise KeyError("kupl_trace: fallback immutable")

    def setdefault(self, key, default=None):
        raise KeyError("kupl_trace: fallback immutable")

    def update(self, *a, **k):
        raise KeyError("kupl_trace: fallback immutable")

    def pop(self, *a, **k):
        raise KeyError("kupl_trace: fallback immutable")

    def clear(self):
        raise KeyError("kupl_trace: fallback immutable")


_FALLBACK_TRACE: dict = _ReadOnlyTrace()


def get_trace() -> dict:
    """Трасса текущего сравнения: словарь из contextvar; без контекста —
    фолбэк _FALLBACK_TRACE. Все чтения/записи стадий идут через неё."""
    t = _trace_var.get()
    return _FALLBACK_TRACE if t is None else t


def set_stage(name: str, seconds: float) -> None:
    """R1 (22.12.2026): длительность стадии сценария (сек) в трассу
    текущего сравнения."""
    stages = get_trace().setdefault("stages", {})
    stages[name] = round(max(0.0, float(seconds)), 3)


class _TraceProxy:
    """Dict-вид трассы: каждое чтение/запись делегирует в get_trace(),
    поэтому конкурентные сравнения видят только свою трассу."""

    __slots__ = ()

    def __getitem__(self, k):
        return get_trace()[k]

    def __setitem__(self, k, v):
        get_trace()[k] = v

    def __delitem__(self, k):
        del get_trace()[k]

    def __contains__(self, k):
        return k in get_trace()

    def __len__(self):
        return len(get_trace())

    def __iter__(self):
        return iter(get_trace())

    def __bool__(self):
        return bool(get_trace())

    def get(self, k, default=None):
        return get_trace().get(k, default)

    def setdefault(self, k, default=None):
        return get_trace().setdefault(k, default)

    def pop(self, k, *default):
        return get_trace().pop(k, *default)

    def keys(self):
        return get_trace().keys()

    def values(self):
        return get_trace().values()

    def items(self):
        return get_trace().items()

    def copy(self):
        return dict(get_trace())

    def to_dict(self):
        """24.12.2026: настоящий dict для JSON-сериализации трассы
        (probe: trace.card, trace.reject.source). _TraceProxy сам по себе
        не dict — json.dumps(..., default=str) давал repr-строку вместо
        трассы; прогон использует to_dict()/dict(LAST_TRACE)."""
        return dict(get_trace())

    def clear(self):
        get_trace().clear()


LAST_TRACE = _TraceProxy()


def _trace_reset() -> None:
    """Начать новую трассу сравнения: свежий пустой словарь в контексте."""
    _trace_var.set({})


def _trace_card(platform: str, title: str, brand: str = "",
                params: str = "", price_u: int | None = None) -> None:
    get_trace()["card"] = {
        "platform": platform, "title": title or "",
        "brand": brand or "", "params": (params or "")[:4000],
        "price_u": price_u,
    }


def _trace_reject(kind: str, **data) -> None:
    rec = {"kind": kind}
    rec.update(data)
    get_trace()["reject"] = rec


def _trace_stage(name: str, seconds: float) -> None:
    """22.12.2026 (P0 скорость): длительность стадии сценария в трассе
    текущего сравнения."""
    set_stage(name, seconds)


def _timing_save(uid) -> None:
    """P1 (22.12.2026): длительности стадий трассы сравнения →
    stage_timings (мс). Не бросает и не влияет на ответ пользователю."""
    try:
        stages = get_trace().get("stages") or {}
        if not stages:
            return
        ms = {}
        total = None
        for k, v in stages.items():
            try:
                f = float(v) * 1000.0
            except (TypeError, ValueError):
                continue
            if k == "total":
                total = f
            else:
                ms[k] = f
        store.stage_timing_add(ms, total, uid)
    except Exception:  # noqa: BLE001
        pass


# P1: короткий кэш последнего сравнения для кнопки «🔄 Пересчитать» (force).
_RECOMPUTE: dict[str, dict] = {}


def _recompute_put(name: str, source_platform: str | None,
                   source_price_u: int | None, source_url: str,
                   specs_text: str, watch_cb: str | None,
                   own_dup: dict | None, src_flags: list[str] | None,
                   uid_override: int | None) -> str:
    """Запомнить параметры сравнения под коротким токеном для callback."""
    tok = secrets.token_hex(4)
    if len(_RECOMPUTE) > 200:
        for k in list(_RECOMPUTE.keys())[:100]:
            _RECOMPUTE.pop(k, None)
    _RECOMPUTE[tok] = {
        "name": name, "source_platform": source_platform,
        "source_price_u": source_price_u, "source_url": source_url,
        "specs_text": specs_text, "watch_cb": watch_cb,
        "own_dup": own_dup, "src_flags": src_flags,
        "uid_override": uid_override, "ts": time.time(),
    }
    return tok


def _recompute_get(tok: str) -> dict | None:
    rec = _RECOMPUTE.get(tok)
    if rec and time.time() - float(rec.get("ts") or 0) > 3600:
        _RECOMPUTE.pop(tok, None)
        return None
    return rec


# 26.12.2026 (wave 37): повтор поиска / снятие фильтра бюджета (sb:<tok>).
_SEARCH_RETRY: dict[str, dict] = {}


def _search_retry_put(query: str) -> str:
    """Запомнить запрос под коротким токеном для кнопки повтора."""
    tok = secrets.token_hex(4)
    if len(_SEARCH_RETRY) > 200:
        for k in list(_SEARCH_RETRY.keys())[:100]:
            _SEARCH_RETRY.pop(k, None)
    _SEARCH_RETRY[tok] = {"query": query, "ts": time.time()}
    return tok


def _search_retry_get(tok: str) -> dict | None:
    rec = _SEARCH_RETRY.get(tok)
    if rec and time.time() - float(rec.get("ts") or 0) > 3600:
        _SEARCH_RETRY.pop(tok, None)
        return None
    return rec


def _bot_username(src_bot=None) -> str:
    u = (getattr(src_bot, "username", None) or BOT_USERNAME
         or getattr(config, "BOT_USERNAME", ""))
    return str(u or "").strip().lstrip("@")


def _deep_link(src_bot, payload: str) -> str:
    u = _bot_username(src_bot)
    return f"https://t.me/{u}?start={payload}" if u else ""


def _channel_url() -> str:
    """Публичная ссылка на канал с находками (для кнопок продвижения)."""
    ch = str(getattr(config, "TG_CHANNEL_ID", "") or "").strip()
    if ch.startswith("@"):
        return "https://t.me/" + ch[1:]
    if ch.startswith("http://") or ch.startswith("https://"):
        return ch
    return "https://t.me/kupl_deshevo"


def cache_note(ts: float | None) -> str:
    if not ts:
        return ""
    return CACHE_NOTE.format(t=datetime.fromtimestamp(ts).strftime("%H:%M"))

def md_safe(text: str) -> str:
    """Текст LLM -> безопасный HTML для Telegram: пары ** и * превращаем в
    теги, битые/одиночные звёздочки вычищаем полностью (они не должны быть
    видны пользователю).
    22.12.2026: обратные кавычки внутри слова/бренда (JAGUAR`S GRIP) не
    открывают <code> — экранируем как &#96;, иначе пары кавычек из разных
    мест текста ломали разметку и склеивали слова (JAGUARS)."""
    out = html.escape(text or "", quote=False)
    out = out.replace("***", "")                       # тройные — в корзину сразу
    out = re.sub(r"(?<=[A-Za-zА-Яа-яЁё0-9])`(?=[A-Za-zА-Яа-яЁё0-9])",
                 "&#96;", out)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out, flags=re.S)
    out = re.sub(r"(?<!\*)\*([^*\s][^*\n]*?)\*(?!\*)", r"<i>\1</i>", out)
    out = re.sub(r"(?<![A-Za-zА-Яа-яЁё0-9])`([^`\n]+)`"
                 r"(?![A-Za-zА-Яа-яЁё0-9])", r"<code>\1</code>", out)
    out = out.replace("`", "&#96;")                    # остатки — безопасно
    out = out.replace("*", "")                         # любые остатки звёздочек
    out = re.sub(r"^#{1,6}\s*", "", out, flags=re.M)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out



def esc(s) -> str:
    # Только <, >, &: кавычки в тексте Telegram HTML не требуют экранирования,
    # иначе апострофы брендов (O'STIN, Q'bit) приходят как &#x27;. Обратная
    # кавычка — в &#96;, чтобы бренд JAGUAR`S не ломал разметку.
    return html.escape(str(s or ""), quote=False).replace("`", "&#96;")


def catalog_url(nm) -> str:
    # Волна D2 (L12): шаблон из конфига (CATALOG_URL_WB), фолбэк-значение —
    # в config.py; раньше URL был захардкожен здесь.
    return str(getattr(config, "CATALOG_URL_WB", "")).format(nm=nm)


def buy_kb(nm) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🛒 Купить на WB", url=catalog_url(nm))]])


def buy_watch_kb(nm, subscribed: bool = False) -> InlineKeyboardMarkup:
    """Кнопки карточки: следить за ценой (callback) + купить (ссылка)."""
    # Волна C1 (P2-9): «✅ В подписке» — переключатель отписки через
    # существующий обработчик s:unsub (раньше был no-op w_done).
    watch_btn = (InlineKeyboardButton(text="✅ В подписке",
                                      callback_data=f"s:unsub:wb:{nm}")
                 if subscribed else
                 InlineKeyboardButton(text="🔔 Следить за ценой",
                                      callback_data=f"w:{nm}"))
    return InlineKeyboardMarkup(inline_keyboard=[
        [watch_btn,
         InlineKeyboardButton(text="🛒 Купить на WB", url=catalog_url(nm))],
        _nav_row("s:home")])


def ozon_url(sku) -> str:
    # Волна D2 (L12): шаблон из конфига (CATALOG_URL_OZON); раньше URL был
    # захардкожен здесь.
    return str(getattr(config, "CATALOG_URL_OZON", "")).format(sku=sku)


def ozon_kb(sku, subscribed: bool = False) -> InlineKeyboardMarkup:
    """Кнопки карточки Ozon."""
    watch_btn = (InlineKeyboardButton(text="✅ В подписке",
                                      callback_data=f"s:unsub:oz:{sku}")
                 if subscribed else
                 InlineKeyboardButton(text="🔔 Следить за ценой",
                                      callback_data=f"oz:{sku}"))
    return InlineKeyboardMarkup(inline_keyboard=[
        [watch_btn,
         InlineKeyboardButton(text="🛒 Купить на Ozon", url=ozon_url(sku))],
        _nav_row("s:home")])


def avito_kb(url: str, item_id: int | None = None,
             subscribed: bool = False) -> InlineKeyboardMarkup:
    """Кнопки карточки Авито: следить за ценой (если знаем id) + открыть."""
    rows = []
    if item_id:
        watch_btn = (InlineKeyboardButton(text="✅ В подписке",
                                          callback_data=f"s:unsub:av:{item_id}")
                     if subscribed else
                     InlineKeyboardButton(text="🔔 Следить за ценой",
                                          callback_data=f"av:{item_id}"))
        rows.append([watch_btn])
    rows.append([InlineKeyboardButton(text="🛒 Открыть на Авито", url=url)])
    rows.append(_nav_row("s:home"))
    return InlineKeyboardMarkup(inline_keyboard=rows)


def yandex_kb(url: str, item_id: str | None = None,
              subscribed: bool = False) -> InlineKeyboardMarkup:
    """Кнопки карточки Яндекс Маркета."""
    rows = []
    if item_id:
        watch_btn = (InlineKeyboardButton(text="✅ В подписке",
                                          callback_data=f"s:unsub:ym:{item_id}")
                     if subscribed else
                     InlineKeyboardButton(text="🔔 Следить за ценой",
                                          callback_data=f"ym:{item_id}"))
        rows.append([watch_btn])
    rows.append([InlineKeyboardButton(text="🛒 Открыть", url=url)])
    rows.append(_nav_row("s:home"))
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _plural(n, one: str, few: str, many: str) -> str:
    """Склонение числительных: 1 отзыв, 2 отзыва, 5 отзывов."""
    try:
        n = abs(int(n))
    except (TypeError, ValueError):
        n = 0
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return few
    return many


def _suspicious_note(o: dict) -> str:
    """Пояснение к флагу suspicious у площадки: медиана — только если причина
    в ней (цена < половины медианы), иначе сравнение с ценой исходной
    карточки (17.12.2026: «подозрительно дешево (медиана 1 349 ₽)» при цене
    1 349 ₽ выглядело противоречиво)."""
    med = o.get("median_u")
    p = o.get("price_u")
    if med and p is not None and p * 2 < med:
        return f" ⚠️ подозрительно дешево (медиана {money(med)})"
    return " ⚠️ подозрительно дешево (вдвое дешевле цены твоей карточки)"


def _short(text: str, limit: int) -> str:
    """Обрезка названия по границе слова с многоточием (17.12.2026: раньше
    резали ровно 40 символов без «…» — «…дышащие лет»)."""
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    cut = s[:max(1, limit - 1)].rstrip()
    sp = cut.rfind(" ")
    if sp >= limit * 0.6:
        cut = cut[:sp].rstrip()
    return cut.rstrip(" ,;:-—–") + "…"


def risk_flags(brand, rating, feedbacks) -> list[str]:
    flags = []
    fb = feedbacks or 0
    try:
        rt = float(rating or 0)
    except (TypeError, ValueError):
        rt = 0.0
    suspicious_rating = rt >= 4.7 and fb < 20
    if suspicious_rating:
        # 17.12.2026: склонение + один флаг вместо дубля «рейтинг 5.0 при
        # всего 3 отзывах» и «мало отзывов (3)» (было в каждом сравнении).
        flags.append(f"подозрительно: рейтинг {rt} при {fb} "
                     f"{_plural(fb, 'отзыве', 'отзывах', 'отзывах')}")
    if fb < 10 and not suspicious_rating:
        flags.append(f"мало отзывов ({fb}) — риск непредсказуемого качества")
    b = (brand or "").strip()
    if not b or (len(b) <= 4 and not b.isalpha()):
        flags.append("бренд no-name/неизвестен — сверь состав и продавца")
    return flags


def _image_ok(data: bytes) -> bool:
    """Целостность картинки по структуре: CDN Авито нестабилен и иногда
    отдаёт обрезанный JPEG (Telegram на такой отвечает IMAGE_PROCESS_FAILED)."""
    if data[:3] == b"\xff\xd8\xff":                     # JPEG — должен кончаться EOI
        return data[-2:] == b"\xff\xd9"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":   # WEBP — размер RIFF сходится
        riff = int.from_bytes(data[4:8], "little")
        return abs(riff - (len(data) - 8)) <= 1
    if data[:8] == b"\x89PNG\r\n\x1a\n":                # PNG — есть IEND
        return data[-8:-4] == b"IEND"
    return False


def _image_ext(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF":
        return ".webp"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    return ".jpg"


async def _download_photo(url: str) -> tuple[bytes, str] | None:
    """Скачать картинку самим: CDN Авито для Telegram закрыт (проверено
    11.12.2026: «failed to get HTTP URL content»), а прямой HTTP с машины
    до российских CDN работает без прокси.

    Важно: img.avito.st режет ответы клиентам с не-браузерным TLS-отпечатком
    (aiohttp получает обрезанный JPEG/WEBP → IMAGE_PROCESS_FAILED), поэтому
    качаем curl_cffi c имперсонацией Chrome и проверяем целостность файла."""
    try:
        async with CurlSession(impersonate="chrome", timeout=25) as s:
            resp = await s.get(url)
    except Exception as e:  # noqa: BLE001
        log.info("скачивание фото %s не удалось: %s", url[:80], e)
        return None
    if resp.status_code != 200:
        return None
    data = resp.content
    if len(data) > 8 * 1024 * 1024 or not _image_ok(data):
        log.info("фото %s повреждено/велико (%d байт) — не отправляем",
                 url[:80], len(data))
        return None
    return data, _image_ext(data)


def avito_new_account_flag(seller_since, now_year: int | None = None) -> str | None:
    """Риск-флаг «свежий аккаунт» для Авито: регистрация в текущем году.

    seller_since — текст вида «2019», «2019 года», «мая 2023»; берём год.
    """
    m = re.search(r"(20\d{2})", str(seller_since or ""))
    if not m:
        return None
    year = int(m.group(1))
    if now_year is None:
        now_year = datetime.now().year
    if year >= now_year:
        return (f"продавец на Авито с {year} года — аккаунт совсем новый, "
                "особая осторожность с предоплатой")
    return None


async def _answer_card_photo(message, photo_url: str | None, name: str,
                             download_first: bool = False) -> bool:
    """Фото товара отдельным сообщением перед текстом карточки.

    Обычно Telegram сам скачивает картинку по URL; если CDN для него закрыт
    (Авито) или случился сбой — качаем сами и шлём файлом. download_first —
    сразу файлом, без попытки URL. Любой сбой молча пропускаем: фото —
    украшение, карточка приедет текстом.
    """
    if not photo_url:
        return False
    # 18.12.2026 (прогон 999): подпись к фото — HTML-режим, поэтому имя
    # товара экранируем (иначе «K&F», «Mum&Baby», «LYNK & CO» — сырой &).
    caption = f"🛍 {esc(str(name or '')[:180])}"
    if not download_first:
        try:
            await message.answer_photo(photo=photo_url, caption=caption,
                                       parse_mode=ParseMode.HTML)
            return True
        except Exception as e:  # noqa: BLE001
            log.info("фото по URL не прошло (%s): %s — пробую файлом",
                     str(photo_url)[:80], e)
    got = await _download_photo(photo_url)
    if not got:
        return False
    data, ext = got
    try:
        await message.answer_photo(
            photo=BufferedInputFile(data, filename=f"photo{ext}"),
            caption=caption, parse_mode=ParseMode.HTML)
        return True
    except Exception as e:  # noqa: BLE001
        log.info("фото файлом не отправлено (%s): %s",
                 str(photo_url)[:80], e)
        return False


# ---------------- сценарий «артикул» ----------------

def _wallet_price(price_u: int | None) -> int | None:
    """Цена с WB Кошельком: анонимная скидка оплаты (по умолчанию 3%).

    Сайт WB показывает для 4 114 ₽ цену 3 990 ₽ (floort до целых рублей).
    """
    if not price_u:
        return None
    pct = config.WB_WALLET_DISCOUNT_PCT
    if pct <= 0 or pct >= 100:
        return None
    val = int(price_u * (100.0 - pct) / 100.0)
    val = (val // 100) * 100  # целые рубли, как на витрине WB
    return val if 0 < val < price_u else None


def _pick_price(nm: int, card_data: dict | None) -> int | None:
    """Цена товара: сначала из самой карточки (salePriceU либо размеры),
    потом из кеша поиска по id, при промахе — поиск по названию товара."""
    if card_data:
        p = card_data.get("salePriceU")
        if p:
            return int(p)
        # WB v4: цена лежит в sizes[].price.product — берём минимум по размерам в наличии
        best = None
        for sz in card_data.get("sizes") or []:
            if not isinstance(sz, dict):
                continue
            pr = sz.get("price") or {}
            if not isinstance(pr, dict):
                continue
            val = pr.get("product")
            if not val:
                continue
            qty = 0
            for st in sz.get("stocks") or []:
                try:
                    qty += int((st or {}).get("qty") or 0)
                except (TypeError, ValueError):
                    pass
            if qty <= 0:
                continue
            val = int(val)
            if best is None or val < best:
                best = val
        if best:
            return best
    import json
    con = store.db()
    try:
        rows = con.execute(
            "SELECT payload_json FROM search_cache ORDER BY ts DESC LIMIT 30"
        ).fetchall()
    finally:
        con.close()
    for (raw,) in rows:
        try:
            prods = json.loads(raw).get("products", [])
        except ValueError:
            continue
        for p in prods:
            if p.get("id") == nm:
                return p.get("salePriceU")
    return None


async def find_live_price(nm: int, name: str | None) -> int | None:
    """Живая цена: поиск по названию (релевантный топ ищет сам артикул)."""
    if not name:
        return None
    prods, _ = await wb_api.search(name)
    for p in prods:
        if p.get("id") == nm and p.get("salePriceU"):
            return p["salePriceU"]
    return None


async def scenario_item(message: Message, nm: int) -> None:
    # 26.12.2026 (wave 37): «пустого экрана не бывает» — один статус-якорь,
    # стадии правят его; карточка/вердикт/сравнение — отдельные сообщения со
    # своими клавиатурами. Флаг выключен → stage-правки не работают.
    progress_on = bool(getattr(config, "PROGRESS_ENABLED", True))
    status_text = "🔎 Смотрю карточку на Wildberries…"
    status_msg = await message.answer(status_text,
                                      reply_markup=_nav_kb("s:home"))
    st = _StatusEdit(message, status_msg, status_text)
    card_data, card_ts = None, None
    err = None
    try:
        card_data, card_ts = await wb_api.card(nm)
    except wb_api.WbNotFound:
        await st.done(
            "😕 Этот товар не найден на Wildberries — возможно, снят с "
            "продажи или ссылка устарела. Сравнивать не с чем.",
            reply_markup=_nav_kb("s:home"))
        return
    except wb_api.WbError as e:
        err = e
        cached = store.cache_get_any("card_cache", "nm", nm)
        if cached:
            card_data, card_ts = cached
    if not card_data:
        store.signal_refresh()
        log.warning("WB card %s: %s", nm, err)
        await st.done(
            "😕 Не удалось получить карточку. Попробуй через пару минут — "
            "данные обновляются автоматически. "
            f"Карточка: {catalog_url(nm)}",
            disable_web_page_preview=True, reply_markup=_nav_kb("s:home"))
        return

    name = card_data.get("name") or f"Товар {nm}"
    brand = card_data.get("brand") or ""
    rating = card_data.get("rating")
    feedbacks = card_data.get("feedbacks")
    match_id = card_data.get("matchId")
    supplier_id = card_data.get("supplierId")
    root = card_data.get("root")

    # фото товара (CDN WB; хост basket ищется один раз на vol и кешируется)
    if progress_on:
        await st.set("📷 Достаю фото и цену…")
    has_photo = False
    if (card_data.get("pics") or 0) > 0:
        try:
            photo = await wb_api.photo_url(nm)
        except Exception:  # noqa: BLE001
            photo = None
        has_photo = await _answer_card_photo(message, photo, name)

    # цена: из кеша поиска, иначе живым поиском по названию
    price_u = _pick_price(nm, card_data)
    price_live = False
    if not price_u:
        try:
            price_u = await find_live_price(nm, name)
            price_live = bool(price_u)
        except wb_api.WbError:
            pass
    if price_u:
        store.record_price(nm, price_u, None)

    # дубликаты → минимальная цена
    dup, dup_ts = None, None
    dup_err = None
    if match_id and supplier_id:
        if progress_on:
            await st.set("🔁 Проверяю, нет ли дешевле у других продавцов…")
        try:
            dup, dup_ts = await wb_api.duplicates(match_id, nm, supplier_id)
            if dup and dup.get("minimal_price") and price_u:
                store.record_price(nm, price_u, dup["minimal_price"])
        except wb_api.WbError as e:
            dup_err = e
    min_price_u = (dup or {}).get("minimal_price")
    min_item = (dup or {}).get("min_price_item") or {}

    # отзывы
    rv_list, rv_ts, _ = [], None, None
    if root:
        if progress_on:
            await st.set("💬 Читаю отзывы…")
        try:
            rv_list, rv_ts, _ = await wb_api.reviews(root)
        except wb_api.WbError:
            pass

    history = store.last_own_prices(nm, limit=20)
    flags = risk_flags(brand, rating, feedbacks)

    head = ([] if has_photo else [f"🛍 <b>{esc(name)}</b>"])
    if rating:
        rt_txt = f"⭐ {esc(rating)}, отзывов {esc(feedbacks or 0)}"
    elif feedbacks is not None:
        rt_txt = f"отзывов {int(feedbacks)}"
    else:
        rt_txt = ""
    head += [f"Артикул: <code>{nm}</code> · бренд: {esc(brand or '—')}"
             + (f" · {rt_txt}" if rt_txt else "")]
    wallet_u = _wallet_price(price_u)
    if price_u and min_price_u and min_price_u < price_u:
        diff = round((1 - min_price_u / price_u) * 100)
        who = esc(min_item.get("name") or min_item.get("supplier") or "другой продавец")
        line = f"💰 Цена сейчас: <b>{money(price_u)}</b>"
        if wallet_u:
            line += f" · с WB Кошельком: <b>{money(wallet_u)}</b>"
        head.append(line)
        head.append(f"🔻 Дешевле у дубликата: {money(min_price_u)} (−{diff}%) — {who}")
    elif price_u:
        line = f"💰 Цена сейчас: <b>{money(price_u)}</b>"
        if wallet_u:
            line += f" · с WB Кошельком: <b>{money(wallet_u)}</b>"
        head.append(line)
        if min_price_u:
            head.append("✅ Это минимальная цена среди дубликатов товара.")
    elif min_price_u:
        head.append("💤 У основного продавца сейчас нет в наличии.")
        line = f"💰 Минимальная цена у дубликатов: <b>{money(min_price_u)}</b>"
        wallet_min = _wallet_price(min_price_u)
        if wallet_min:
            line += f" · с WB Кошельком: <b>{money(wallet_min)}</b>"
        head.append(line)
    else:
        head.append("💰 Цены сейчас не видно: в карточке WB её нет, и поиск "
                    "не дал совпадения — похоже, товар снят с продажи.")
    if dup_err:
        head.append("⚠️ Дубликаты сейчас недоступны — проверю позже.")
    _ts_alive = [t for t in (card_ts, dup_ts, rv_ts) if t]
    if _ts_alive:
        head.append(cache_note(min(_ts_alive)))
    for f in flags:
        head.append("⚠️ " + esc(f))
    if rv_list:
        sample = ((rv_list[0] or {}).get("text") or "").strip()
        if sample:
            head.append(f"💬 Отзыв покупателей: «{esc(sample[:200])}»")

    # Карточка — сразу (с кнопками); вердикт отдельным сообщением: LLM может
    # думать десятки секунд, пользователь не должен ждать ради него карточку.
    wb_params_parts = [brand or ""]
    for sz in card_data.get("sizes") or []:
        v = str(sz.get("origName") or sz.get("name") or "").strip()
        if v and v != "0":
            wb_params_parts.append(v)
    for col in card_data.get("colors") or []:
        v = str(col.get("name") or "").strip()
        if v:
            wb_params_parts.append(v)
    w = card_data.get("weight")
    if w:
        # WB отдаёт weight в килограммах (0.456, 2.4, 11) — переводим в г/кг,
        # иначе LLM видит «0,456 г» и пишет в отзыве про ошибку веса карточки.
        try:
            wf = float(str(w).replace(",", "."))
            if wf < 1:
                wb_params_parts.append(f"вес {round(wf * 1000)} г")
            else:
                wb_params_parts.append(f"вес {wf:g} кг".replace(".", ","))
        except (TypeError, ValueError):
            wb_params_parts.append(f"вес {w}")
    wb_params = " ".join(p for p in wb_params_parts if p)
    _trace_card("wb", name, brand, wb_params, price_u or min_price_u)
    subscribed = bool(store.watch_get(message.from_user.id, nm))
    await message.answer("\n".join(head), parse_mode=ParseMode.HTML,
                         reply_markup=buy_watch_kb(nm, subscribed))
    store.event_log(message.from_user.id, "card", platform="wb")
    if progress_on:
        await st.set("📋 Пишу вердикт о товаре…")
    text = await verdict.item_verdict(name, brand, rating, feedbacks, price_u,
                                      min_price_u, history, rv_list, flags,
                                      params_text=wb_params)
    await message.answer("📋 <b>О товаре</b>\n" + md_safe(text),
                         parse_mode=ParseMode.HTML,
                         reply_markup=_nav_kb("s:home"))
    own_dup = None
    if price_u and min_price_u and min_price_u < price_u:
        own_dup = {"label": "Wildberries", "platform": "wb",
                   "price_u": int(min_price_u),
                   "who": min_item.get("name") or min_item.get("supplier") or ""}
    if progress_on:
        await st.set("🔀 Ищу этот товар на других площадках…")
    await _auto_compare(message, name, "wb", price_u, catalog_url(nm),
                        wb_params, f"w:{nm}", own_dup=own_dup, src_flags=flags)


# ---------------- сценарий «карточка Ozon» ----------------

async def scenario_ozon_item(message: Message, sku: int) -> None:
    # 26.12.2026 (wave 37): тот же паттерн «пустого экрана не бывает».
    progress_on = bool(getattr(config, "PROGRESS_ENABLED", True))
    status_text = "🔎 Смотрю товар на Ozon…"
    status_msg = await message.answer(status_text,
                                      reply_markup=_nav_kb("s:home"))
    st = _StatusEdit(message, status_msg, status_text)
    try:
        card_data = await ozon_api.card(sku)
    except ozon_api.OzonError as first_err:
        if ozon_api.is_unavailable_error(first_err):
            await st.done(
                "😕 Этот товар сейчас недоступен на Ozon — снят с продажи или нет в наличии. "
                "Сравнивать не с чем.", reply_markup=_nav_kb("s:home"))
            return
        # Транзиент: релей мог перезапускать Edge (тяжёлая страница/зависший
        # рендерер). Даём ему 4 секунды и пробуем ещё раз — обычно проходит.
        if progress_on:
            await st.set("🔁 Ozon не ответил — пробую ещё раз…")
        await asyncio.sleep(4)
        try:
            card_data = await ozon_api.card(sku, force=True)
        except ozon_api.OzonError:
            log.warning("ozon card %s: %s", sku, first_err)
            await st.done(
                "😕 Ozon сейчас не отвечает. Попробуй через пару минут.",
                reply_markup=_nav_kb("s:home"))
            return

    name = card_data.get("name") or f"Товар {sku}"
    brand = card_data.get("brand") or ""
    rating = card_data.get("rating")
    feedbacks = card_data.get("feedbacks")
    price_u = card_data.get("price_u")
    card_price = card_data.get("card_price_u")
    # Эффективная цена — сколько реально заплатишь: с картой Ozon, если она
    # выгоднее обычной. Вердикт и сравнение считаем от неё (жалоба владельца
    # 12.12.2026: вердикт игнорировал цену с картой и занижал/завышал экономию).
    eff_u = min((p for p in (price_u, card_price) if p), default=None)

    has_photo = await _answer_card_photo(message, card_data.get("photo"), name)

    sellers = None
    try:
        # Ограничение 15 с: «другие продавцы» — украшение карточки, а релей
        # мог зависнуть на минуту на зависшем рендерере (кейс 12.12 01:10 —
        # карточка пришла только через 73 с).
        sellers = await asyncio.wait_for(ozon_api.sellers(sku), 15)
    except (ozon_api.OzonError, asyncio.TimeoutError):
        pass
    min_u = (sellers or {}).get("min_price_u")
    cnt = (sellers or {}).get("count") or 0

    rv = []
    try:
        rv = (await asyncio.wait_for(ozon_api.reviews(sku), 15)
              ).get("reviews") or []
    except (ozon_api.OzonError, asyncio.TimeoutError):
        pass

    head = ([] if has_photo else [f"🛍 <b>{esc(name)}</b>"])
    if rating:
        rt_txt = f"⭐ {esc(rating)}, отзывов {esc(feedbacks or 0)}"
    elif feedbacks is not None:
        rt_txt = f"отзывов {int(feedbacks)}"
    else:
        rt_txt = ""
    head += [f"Ozon · артикул <code>{sku}</code> · бренд: {esc(brand or '—')}"
             + (f" · {rt_txt}" if rt_txt else "")]
    if price_u:
        line = f"💰 Цена сейчас: <b>{money(price_u)}</b>"
        if card_price and card_price < price_u:
            line += f" · с картой Ozon: {money(card_price)}"
        head.append(line)
    elif card_price:
        head.append(f"💰 Цена с картой Ozon: <b>{money(card_price)}</b>")
    else:
        head.append("💰 Цену сейчас Ozon не показывает.")
    if card_data.get("available") is False:
        head.append("⚠️ Сейчас нет в наличии.")
    if min_u and price_u and min_u < price_u:
        head.append(f"🔻 У других продавцов: {money(min_u)} ({cnt} предл.)")
    elif min_u and cnt:
        head.append(f"🔻 Ещё {cnt} {_plural(cnt, 'предложение', 'предложения', 'предложений')} "
                    f"от {money(min_u)}")
    flags = risk_flags(brand, rating, feedbacks)
    for f in flags:
        head.append("⚠️ " + esc(f))
    if rv:
        sample = (rv[0].get("text") or "")[:200]
        if sample:
            head.append(f"💬 Отзыв покупателя: «{esc(sample)}»")

    subscribed = bool(store.ozon_watch_get(message.from_user.id, sku))
    await message.answer("\n".join(head), parse_mode=ParseMode.HTML,
                         reply_markup=ozon_kb(sku, subscribed))
    store.event_log(message.from_user.id, "card", platform="ozon")
    specs_text = card_data.get("characteristics") or ""
    _trace_card("ozon", name, brand, specs_text, eff_u)
    if progress_on:
        await st.set("📋 Пишу вердикт о товаре…")
    text = await verdict.item_verdict(name, brand, rating, feedbacks, eff_u,
                                      min_u, [], rv, flags,
                                      params_text=specs_text)
    await message.answer("📋 <b>О товаре</b>\n" + md_safe(text),
                         parse_mode=ParseMode.HTML,
                         reply_markup=_nav_kb("s:home"))
    own_dup = None
    if eff_u and min_u and min_u < eff_u:
        own_dup = {"label": "Ozon", "platform": "ozon",
                   "price_u": int(min_u), "who": "другой продавец"}
    if progress_on:
        await st.set("🔀 Ищу этот товар на других площадках…")
    await _auto_compare(message, name, "ozon", eff_u, ozon_url(sku),
                        specs_text, f"oz:{sku}", own_dup=own_dup, src_flags=flags)


# ---------------- сценарий «карточка Яндекс Маркета» ----------------

async def scenario_yandex_item(message: Message, url: str) -> None:
    await message.answer("🔎 Смотрю товар на Яндекс Маркете…",
                         reply_markup=_nav_kb("s:home"))
    try:
        it = await yandex_api.item(url)
    except yandex_api.YandexError as e:
        err = str(e)
        if "капча" in err.lower():
            await message.answer(
                "😕 Яндекс Маркет сейчас просит подтвердить, что я не робот. "
                "Пришли ссылку чуть позже — попробую снова.",
                reply_markup=_nav_kb("s:home"))
        elif "снят с продажи" in err or "товар недоступен" in err:
            await message.answer(
                "😕 Этот товар сейчас недоступен на Яндекс Маркете — снят "
                "с продажи или нет в наличии. Сравнивать не с чем.",
                reply_markup=_nav_kb("s:home"))
        elif "18+" in err:
            await message.answer(
                "🔞 Карточка Яндекс Маркета помечена 18+: Маркет просит "
                "подтвердить возраст, поэтому цену и характеристики не вижу. "
                "Открой ссылку в браузере.", reply_markup=_nav_kb("s:home"))
        else:
            log.warning("yandex card: %s", err)
            await message.answer(
                "😕 Не смог разобрать карточку Яндекс Маркета. "
                "Попробуй позже или пришли ссылку ещё раз.",
                reply_markup=_nav_kb("s:home"))
        return

    name = it["title"]
    if it.get("id"):
        store.yandex_link_remember(it["id"], it["url"])
    subscribed = bool(it.get("id")
                      and store.yandex_watch_get(message.from_user.id,
                                                 it["id"]))
    brand = it.get("brand") or ""
    rating = it.get("rating")
    rating_count = it.get("rating_count")
    price_u = it.get("price_u")
    old_u = it.get("old_price_u")
    specs_text = " ".join(x for x in (brand, it.get("specs") or "") if x)
    _trace_card("yandex", name, brand, specs_text, price_u)

    has_photo = await _answer_card_photo(message, it.get("photo"), name)

    head = ([] if has_photo else [f"🛍 <b>{esc(name)}</b>"])
    head += [f"Яндекс Маркет · артикул <code>{esc(it.get('id') or '—')}</code> · "
             f"⭐ {esc(rating or '—')}, оценок {esc(rating_count or '—')}"]
    line = f"💰 Цена сейчас: <b>{money(price_u)}</b>"
    if it.get("pay_badge"):
        line += " (при оплате картой Яндекс Пэй)"
    if old_u:
        diff = round((1 - price_u / old_u) * 100)
        line += f" · было {money(old_u)} (−{diff}%)"
    head.append(line)
    if not it.get("buy_now"):
        head.append("⚠️ Кнопки «Купить сейчас» не видно — уточни наличие у продавца.")
    if it.get("seller"):
        s = f"👤 Продавец: {esc(it['seller'])}"
        if it.get("seller_rating"):
            s += f" · {esc(it['seller_rating'])}"
        head.append(s)
    if it.get("delivery"):
        head.append(f"🚚 {esc(it['delivery'])}")
    flags = risk_flags(brand, rating, rating_count)
    for f in flags:
        head.append("⚠️ " + esc(f))

    # 23.12.2026: ссылка на Яндекс Маркете — реферальная (ym_partner);
    # при ошибке API — исходная ссылка; маркировку в текст не выводим.
    # 26.12.2026: кнопки карточки (слежка/открыть/в меню) есть всегда.
    ym_href, ym_ad = await _ym_link(it["url"], name, log_event=True)
    if ym_ad:
        head.append(f"<i>{esc(ym_ad)}</i>")
    kb = yandex_kb(ym_href or it["url"], it.get("id"), subscribed)
    await message.answer("\n".join(head), parse_mode=ParseMode.HTML,
                         reply_markup=kb)
    store.event_log(message.from_user.id, "card", platform="yandex")
    text = await verdict.item_verdict(name, brand, rating, rating_count,
                                      price_u, None, [], [], flags,
                                      params_text=specs_text)
    await message.answer("📋 <b>О товаре</b>\n" + md_safe(text),
                         parse_mode=ParseMode.HTML,
                         reply_markup=_nav_kb("s:home"))
    await _auto_compare(message, name, "yandex", price_u, url, specs_text,
                        f"ym:{it['id']}" if it.get("id") else None)


# ---------------- сценарий «карточка Авито» ----------------

async def scenario_avito_item(message: Message, url: str) -> None:
    await message.answer("🔎 Разбираю объявление на Авито…",
                         reply_markup=_nav_kb("s:home"))
    try:
        it = await avito_api.item(url)
    except avito_api.AvitoError as e:
        log.warning("avito item %s: %s", url, e)
        await message.answer(
            "😕 Не смог разобрать объявление. "
            "Попробуй через пару минут или пришли ссылку ещё раз.",
            reply_markup=_nav_kb("s:home"))
        return

    has_photo = await _answer_card_photo(message, it.get("photo"), it["title"],
                                         download_first=True)  # CDN Авито для Telegram закрыт

    price_u = it.get("price_u")
    prices, med, mn, cnt = [], None, None, 0
    try:
        region = avito_api.region_from_url(it["url"])
        query = avito_api.clean_query(it["title"]) or it["title"][:80]
        comps = await avito_api.search(query, 40, region=region)
        prices = avito_api.similar_prices(it["title"], comps,
                                          self_url=it["url"])
        cnt = len(prices)
        if prices:
            sp = sorted(prices)
            mn = sp[0]
            med = sp[len(sp) // 2] if len(sp) % 2 else \
                (sp[len(sp) // 2 - 1] + sp[len(sp) // 2]) // 2
    except avito_api.AvitoError:
        pass

    head = ([] if has_photo else [f"🛍 <b>{esc(it['title'])}</b>"])
    head += ["Авито" + (f" · № {esc(it['id'])}" if it.get("id") else "")
             + (f" · {esc(it['date'])}" if it.get("date") else "")]
    if it.get("seller"):
        seller_line = f"👤 Продавец: {esc(it['seller'])}"
        if it.get("seller_rating"):
            rating_txt = str(it["seller_rating"]).replace(".", ",")
            seller_line += f" · ⭐ {esc(rating_txt)}"
        if it.get("seller_reviews"):
            seller_line += f", отзывов {esc(it['seller_reviews'])}"
        if it.get("seller_since"):
            seller_line += f" · на Авито с {esc(it['seller_since'])}"
        head.append(seller_line)
    if price_u:
        head.append(f"💰 Цена сейчас: <b>{money(price_u)}</b>")
        old_u = it.get("old_price_u")
        if old_u and old_u > price_u:
            pct = it.get("discount_pct") or max(
                1, round((1 - price_u / old_u) * 100))
            head.append(f"📉 Продавец снизил цену: было {money(old_u)} "
                        f"(−{pct}%).")
    else:
        head.append("💰 Цену не видно (или «договорная»).")
    if med:
        head.append(f"📊 Похожих объявлений: {cnt}, медиана {money(med)}, "
                    f"минимум {money(mn)}.")
        if price_u:
            if price_u * 100 < med * 70:
                head.append(
                    f"⚠️ Цена на {round((1 - price_u / med) * 100)}% ниже медианы "
                    "похожих — проверь оригинальность товара и продавца.")
            elif price_u > med * 130 // 100:
                head.append(
                    f"💬 Цена выше медианы на {round((price_u / med - 1) * 100)}% — "
                    "есть смысл торговаться.")
            else:
                head.append("✅ Цена в рынке — медиана похожих рядом.")
    elif cnt == 0:
        head.append("📊 Похожих объявлений не нашлось — сравнивать не с чем.")
    if it.get("has_delivery"):
        head.append("🚚 Авито Доставка доступна — оплата с защитой.")
    else:
        head.append("⚠️ Авито Доставки не видно — безопасной оплаты через сервис нет.")

    aid = avito_api.item_id(it["url"])
    if not aid and str(it.get("id") or "").isdigit():
        aid = int(it["id"])
    if aid:
        store.avito_link_remember(aid, it["url"])
    subscribed = bool(aid and store.avito_watch_get(message.from_user.id, aid))

    flags = []
    blob = ((it.get("title") or "") + " " + (it.get("desc") or "")).lower()
    if re.search(r"whatsapp|ватсап|вотсап|телеграм|telegram|писать в лс|"
                 r"перевод на карту|предоплат", blob):
        flags.append("в тексте уводят в мессенджер/на предоплату — красный флаг")
    if re.search(r"копия|реплика|люкс|premium|1[:\s]1", blob):
        flags.append("признаки копии/реплики в названии или описании")
    new_acc = avito_new_account_flag(it.get("seller_since"))
    if new_acc:
        flags.append(new_acc)
    for f in flags:
        head.append("⚠️ " + esc(f))

    verdict_flags = flags + ([] if it.get("has_delivery")
                             else ["нет Авито Доставки"])
    await message.answer("\n".join(head), parse_mode=ParseMode.HTML,
                         reply_markup=avito_kb(it["url"], aid, subscribed))
    store.event_log(message.from_user.id, "card", platform="avito")
    text = await verdict.avito_verdict(it["title"], price_u, med, mn, cnt,
                                       verdict_flags,
                                       it.get("params") or "",
                                       it.get("desc") or "")
    await message.answer("📋 <b>О товаре</b>\n" + md_safe(text),
                         parse_mode=ParseMode.HTML,
                         reply_markup=_nav_kb("s:home"))
    avito_params = " ".join(x for x in (it.get("params") or "",
                                        it.get("desc") or "") if x)
    await _auto_compare(message, it["title"], "avito", price_u, it["url"],
                        avito_params, f"av:{aid}" if aid else None)


# ---------------- сценарий «подбор» ----------------

def norm_product(p: dict) -> dict:
    price = p.get("salePriceU") or 0
    full = p.get("priceU") or price
    disc = 0
    if full and price and full > price:
        disc = round((1 - price / full) * 100)
    return {
        "nm": p.get("id"),
        "name": p.get("name") or "",
        "brand": p.get("brand") or "",
        "price_u": price,
        "disc": disc,
        "rating": p.get("reviewRating") or p.get("rating"),
        "feedbacks": p.get("feedbacks") or 0,
    }


# Служебные слова, местоимения, частицы и междометия: не товарный запрос.
_SEARCH_STOP = frozenset({
    "и", "в", "на", "с", "по", "для", "от", "до", "за", "из", "к", "о", "об",
    "у", "не", "ни", "да", "нет", "но", "а", "или", "как", "что", "чтобы",
    "это", "этот", "эта", "эти", "то", "же", "бы", "ли", "ну", "вот", "уже",
    "еще", "так", "там", "тут", "здесь", "меня", "мне", "тебя", "тебе",
    "его", "ее", "их", "мы", "вы", "они", "я", "ты", "он", "она", "оно",
    "мой", "твой", "свой", "наш", "ваш", "какой", "какая", "какое", "какие",
    "где", "куда", "когда", "почему", "зачем", "сколько", "можно", "нужно",
    "надо", "есть", "будет", "был", "была", "было", "были", "привет",
    "здравствуйте", "здравствуй", "добрый", "день", "вечер", "утро", "пока",
    "спасибо", "пожалуйста", "извини", "извините", "прости", "простите",
    "алло", "ало", "але", "эй", "хай", "лол", "хах", "хаха", "ахах", "бэ",
    "бе", "ага", "угу", "ок", "окей", "хорошо", "понял", "понятно", "ясно",
    "давай", "плиз", "вау", "ого", "ужас", "кошмар", "блин", "черт",
})


def _search_query_ok(text: str) -> bool:
    """18.12.2026: «как бэ ало» — не запрос товара.

    Свободный текст ищем на WB, только если в нём есть хотя бы одно
    значимое слово (>=3 букв, не служебное/междометие). Иначе — вежливая
    просьба прислать ссылку/артикул/название товара, без поиска и LLM.
    """
    ws = re.findall(r"[a-zа-яё0-9]+", (text or "").lower().replace("ё", "е"))
    toks = [w for w in ws if len(w) >= 3 and not w.isdigit()
            and w not in _SEARCH_STOP]
    if not toks:
        return False
    # «аааа», «ыыы» и прочие протяжные возгласы — не запрос
    if all(len(set(w)) <= 1 for w in toks):
        return False
    return True


# Простые реплики новичка, которые не надо отправлять в поиск товаров.
_RE_GREET = re.compile(
    r"^(?:привет|прив|здравствуй(?:те)?|здрасьте|добрый\s+(?:день|вечер)|"
    r"доброе\s+утро|хай|салют|hello|hi)"
    r"(?:[\s,]*(?:бот|друг|как\s+дела))?[\s!.)]*$")
_RE_THANKS = re.compile(
    r"^(?:(?:большое\s+)?спасибо|спс|благодарю|пасиб(?:о)?|thanks|"
    r"thank\s+you)[\s!.)]*$")
_RE_BYE = re.compile(
    r"^(?:пока|до\s+свидания|досвидос|прощай(?:те)?|bye)[\s!.)]*$")
_RE_HELP = re.compile(
    r"^(?:помощь|помоги(?:те)?|справка|хелп|help|"
    r"что\s+ты\s+(?:умеешь|можешь)|что\s+умеешь|"
    r"как\s+(?:пользоваться|это\s+работает|искать|купить|заказать|"
    r"сравнивать)|инструкция|команды|меню|\?+)[\s!?.)]*$")


def _smalltalk_intent(text: str) -> str | None:
    """Приветствие/благодарность/прощание/просьба о помощи → интент."""
    t = " ".join((text or "").strip().split()).lower().replace("ё", "е")
    if not t or len(t) > 40:
        return None
    if _RE_HELP.match(t):
        return "help"
    if _RE_GREET.match(t):
        return "greet"
    if _RE_THANKS.match(t):
        return "thanks"
    if _RE_BYE.match(t):
        return "bye"
    return None


def _search_stems(s: str) -> set[str]:
    """Значимые корни слова: только буквы, длина >=4.

    22.12.2026 (wave F2): чисто цифровые корни («15000») не считаются —
    релевантность только по буквенным корням.
    """
    ws = re.findall(r"[a-zа-яё]+", (s or "").lower().replace("ё", "е"))
    return {w[:4] for w in ws if len(w) >= 4}


def _search_relevant(query: str, name: str) -> bool:
    """Есть ли в названии товара хоть один значимый корень из запроса.

    17.12.2026 (дефект G): WB на «куртка зимняя мужская» вернул 1 товар
    «Высокие кроссовки для девочки» — такие результаты отбрасываем.
    18.12.2026: если в запросе нет корней >=4 букв (например «как бэ ало»),
    это НЕ повод считать любые результаты подходящими: пропускаем только
    осмысленный товарный запрос, остальное — отказ.
    22.12.2026 (wave F2): digit-only пересечение не засчитывается.
    25.12.2026: корни — необходимое, но не достаточное условие: явный
    конфликт атрибутов (ddr5 vs ddr4, 64gb vs 2x16, мужские vs женские,
    55" vs 50") отбрасывает товар даже при общем корне (search_spec).
    """
    q = _search_stems(query)
    if not q:
        ok = _search_query_ok(query)
    else:
        ok = bool(q & _search_stems(name))
    if ok and search_spec.query_conflict(query, name):
        return False
    return ok


_PRICE_CAP_RE = re.compile(
    r"до\s+(\d[\d\s]{2,})\s*(?:руб(?:ля|лей|ов|а)?|₽|р\.)?", re.I)
# Двойная страховка (review round 2): единицы НЕ-цены сразу после цифр —
# «до 20000 mah», «до 800 Вт», «до 50 л» — не бюджет.
_NON_PRICE_PREFIXES = ("mah", "мач", "wh", "вт", "w", "ватт", "л", "мл",
                       "литр", "кг", "г", "грамм", "см", "мм", "м", "дюйм",
                       "inch", "об", "rpm", "гц", "hz", "kwh", "квт")
# После цифр (и опциональной ценовой единицы) — конец строки или пунктуация.
_CAP_TAIL_PUNCT = ".,!?)]"


def _split_price_cap(query: str) -> tuple[str, int | None]:
    """22.12.2026 (wave F1): бюджет «до 15 000» / «до 15000 руб» — отдельным
    полем. Токены бюджета не идут ни в поиск WB, ни в корни релевантности.

    Строгий разбор (review round 2): после цифр — опциональная ценовая
    единица (руб/₽/р.), затем конец строки или пунктуация; иначе cap не
    берётся. Двойная страховка: текст сразу после цифр начинается с
    единицы НЕ-цены (mah/Вт/л/кг/дюйм/…) → cap не берётся.

    Возвращает (запрос без токенов бюджета, cap в рублях | None).
    """
    s = (query or "").strip()
    m = _PRICE_CAP_RE.search(s)
    if not m:
        return s, None
    digits = re.sub(r"\s+", "", m.group(1))
    if not digits.isdigit():
        return s, None
    cap = int(digits)
    if cap <= 0 or cap > 100_000_000:
        return s, None
    after = s[m.end():].lstrip().lower()
    for p in _NON_PRICE_PREFIXES:
        if after.startswith(p):
            return s, None
    if after and after[0] not in _CAP_TAIL_PUNCT:
        return s, None
    rest = re.sub(r"\s+", " ", s[:m.start()] + " " + s[m.end():]).strip()
    return rest, cap


# 23.12.2026 (wave F7): бюджет «до 15000» — это осмысленная полоса, а не
# «ищи от нуля». Без нижней границы WB по популярности отдаёт копеечные
# реплики; решение владельца (23.12.2026): «до 15000» → искать ~9000–15500.
# Низ — 60% бюджета, верх — +3,33% (коэффициенты в config/env).
_BUDGET_FLOOR_RATIO = float(getattr(config, "SEARCH_BUDGET_FLOOR_RATIO", 0.6))
_BUDGET_TOP_RATIO = float(getattr(config, "SEARCH_BUDGET_TOP_RATIO", 1.0333))
_BUDGET_FLOOR_MIN_CAP = int(getattr(config, "SEARCH_BUDGET_FLOOR_MIN_CAP", 1000))


def _budget_band(price_cap: int | None) -> tuple[int, int] | None:
    """(низ, верх) бюджета в рублях для серверного фильтра WB priceU."""
    if not price_cap:
        return None
    floor = int(round(price_cap * _BUDGET_FLOOR_RATIO))
    top = int(round(price_cap * _BUDGET_TOP_RATIO))
    if price_cap >= _BUDGET_FLOOR_MIN_CAP and floor >= 100 and floor < top:
        return floor, top
    return None


def _no_reviews(r: dict) -> bool:
    """22.12.2026 (wave F7): лот без отзывов/рейтинга помечаем, не прячем."""
    return (r.get("feedbacks") or 0) < 10 or not (r.get("rating") or 0)


# 26.12.2026: текстовый запрос ищется сразу на ВСЕХ 4 площадках (WB, Ozon,
# Авито, Яндекс Маркет): параллельный gather, детерминированный «лучший
# вариант», сводка «по площадкам» и кнопки прямых поисков по площадкам.

_PLATFORM_ORDER = ("wb", "ozon", "avito", "yandex")
_PLATFORM_LABELS = {"wb": "WB", "ozon": "Ozon",
                    "avito": "Авито", "yandex": "Яндекс Маркет"}


def _platform_label(platform: str) -> str:
    return _PLATFORM_LABELS.get(platform, str(platform or ""))


def _row_key(r: dict) -> str:
    """Ключ дедупа/исключения строк: url, иначе нижний title[:80]."""
    url = str(r.get("url") or "").strip()
    if url:
        return url.lower()
    return str(r.get("name") or "").lower()[:80]


def _norm_platform_rows(platform: str, items) -> list[dict]:
    """Выдача площадки (Ozon/Авито/Яндекс) → единый вид строк поиска.

    Ключи: platform, platform_label, name/title, brand, price_u, rating,
    feedbacks, disc, url, nm (sku). Дедуп внутри площадки по url или
    нижнему названию; строки без цены/ссылки отбрасываются.
    """
    out: list[dict] = []
    seen: set[str] = set()
    for it in items or []:
        title = str(it.get("title") or "").strip()
        url = str(it.get("url") or "").strip()
        try:
            price_u = int(it.get("price_u") or 0)
        except (TypeError, ValueError):
            continue
        if not title or not url or price_u <= 0:
            continue
        key = url.lower() if url else title.lower()[:80]
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "platform": platform,
            "platform_label": _platform_label(platform),
            "name": title,
            "brand": str(it.get("brand") or "").strip(),
            "price_u": price_u,
            "rating": it.get("rating") or 0,
            "feedbacks": it.get("feedbacks") or 0,
            "disc": int(it.get("disc") or 0),
            "url": url,
            "nm": str(it.get("sku") or ""),
        })
    return out


def _fmt_search_url(tpl: str, **kw) -> str:
    """Безопасно подставить параметры в URL-шаблон; битый env → пустая
    ссылка (кнопка площадки пропускается, сценарий поиска не падает)."""
    try:
        return str(tpl or "").format(**kw).strip()
    except (KeyError, IndexError, ValueError):
        return ""


def _search_result_kb(query: str,
                      city: str | None = None) -> InlineKeyboardMarkup:
    """Кнопки прямых поисков по 4 площадкам (2 в ряд) + «В меню».

    Ссылки — из env-шаблонов config.SEARCH_URL_*; {region} Авито — слаг
    города пользователя (фолбэк: DEFAULT_CITY → moskva).
    """
    q = quote(query.strip(), safe="")
    region = avito_api.city_slug(city or config.DEFAULT_CITY) or "moskva"
    btn = {
        "wb": ("🔎 WB", _fmt_search_url(
            getattr(config, "SEARCH_URL_WB", ""), q=q)),
        "ozon": ("🔎 Ozon", _fmt_search_url(
            getattr(config, "SEARCH_URL_OZON", ""), q=q)),
        "avito": ("🔎 Авито", _fmt_search_url(
            getattr(config, "SEARCH_URL_AVITO", ""), region=region, q=q)),
        "yandex": ("🔎 Яндекс Маркет", _fmt_search_url(
            getattr(config, "SEARCH_URL_YANDEX", ""), q=q)),
    }
    rows = []
    for i in range(0, len(_PLATFORM_ORDER), 2):
        row = [InlineKeyboardButton(text=btn[p][0], url=btn[p][1])
               for p in _PLATFORM_ORDER[i:i + 2] if btn[p][1]]
        if row:
            rows.append(row)
    rows.append(_nav_row("s:home"))
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _search_deadend_kb(query: str, city: str | None,
                       retry_cb: str | None,
                       label: str = "🔁 Повторить поиск") -> InlineKeyboardMarkup:
    """26.12.2026 (wave 37): клавиатура тупика поиска — кнопки площадок +
    кнопка повтора/снятия фильтра + строка s:home последней (контракт
    «_nav_row("s:home") всегда последняя строка»)."""
    kb = _search_result_kb(query, city)
    rows = [list(r) for r in kb.inline_keyboard]
    if rows and rows[-1] and rows[-1][0].callback_data == "s:home":
        rows = rows[:-1]
    if retry_cb:
        rows.append([InlineKeyboardButton(text=label,
                                          callback_data=retry_cb)])
    rows.append(_nav_row("s:home"))
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------------- 26.12.2026 (wave 37): «пустого экрана не бывает» ----------
# Прогресс-UX: одно статус-сообщение на сценарий; правки вместо новых
# отправок; троттлинг правок (~2 с); дедуп одинакового текста; фолбэк на
# answer() если сообщение пропало; безопасность на исключениях. Всё под
# флагом PROGRESS_ENABLED (выключен → текущее поведение: done()-правки
# плейсхолдер/финал/тупик остаются, stage-правки и heartbeat не работают).

class _StatusEdit:
    """Один редактируемый статус-якорь сценария."""

    def __init__(self, message, status_msg, text: str, *,
                 clock=time.monotonic, min_s=None):
        self._msg = message
        self._sm = status_msg
        self._text = text
        self._sent_t = clock()
        self._edit_t = None
        self._clock = clock
        try:
            self._min_s = float(min_s if min_s is not None
                                else getattr(config, "PROGRESS_EDIT_MIN_S", 2))
        except (TypeError, ValueError):
            self._min_s = 2.0
        self.enabled = bool(getattr(config, "PROGRESS_ENABLED", True))

    def current(self) -> str:
        return self._text

    async def set(self, text: str, **kw) -> None:
        """Правка с троттлингом: пропуск, если текст совпадает или прошло
        меньше min_s с последней правки (иначе Telegram 429 / дёрганье)."""
        if not self.enabled:
            return
        if text == self._text:
            return
        now = self._clock()
        ref = self._edit_t if self._edit_t is not None else self._sent_t
        if now - ref < self._min_s:
            return
        await self._apply(text, kw)

    async def done(self, text: str, **kw) -> None:
        """Финальная правка без троттлинга (существующее поведение:
        плейсхолдер/финал/тупик доединяются всегда)."""
        if text == self._text:
            return
        await self._apply(text, kw)

    async def _apply(self, text: str, kw) -> None:
        try:
            if self._sm is not None:
                await self._sm.edit_text(text, **kw)
                self._text = text
                self._edit_t = self._clock()
                return
        except Exception:  # noqa: BLE001
            pass
        # Сообщение пропало/старое → фолбэк новой отправкой (как _edit 1438).
        try:
            await self._msg.answer(text, **kw)
            self._text = text
            self._edit_t = self._clock()
        except Exception:  # noqa: BLE001
            pass


class _ProgressState:
    """Реальные данные прогресса для статус-правки: строки площадок
    (счётчики/деградации) + текущая стадия. Ничего не выдумывается — только
    счётчики из ответов площадок и честные стадии."""

    def __init__(self, base: str):
        self._base = base
        self._lines: list[str] = []
        self._stage = ""

    def platform(self, platform: str, count: int, failed: bool) -> None:
        label = _platform_label(platform)
        if failed:
            self._lines.append(f"⚠️ {label} не ответил")
            return
        n = int(count or 0)
        if n <= 0:
            return
        self._lines.append(
            f"{label}: {n} {_plural(n, 'товар', 'товара', 'товаров')}")

    def stage(self, text: str) -> None:
        self._stage = text

    def text(self) -> str:
        parts = [self._base]
        if self._lines:
            parts.append("\n".join(self._lines))
        if self._stage:
            parts.append(self._stage)
        return "\n".join(parts)


def _heartbeat(status: _StatusEdit, get_text, *, slow_line=None,
               interval=None, sleep=asyncio.sleep, clock=time.monotonic,
               max_s: float = 300.0):
    """Фоновая задача: правит статус только когда появились новые данные.

    Выдуманных строк не ротирует; после ~15 с без событий один раз добавляет
    честную slow_line. Возвращает Task или None (прогресс выключен).
    Отменять на выходах сценария (_cancel_task); max_s — страховка от утечки.
    """
    if not status.enabled:
        return None
    try:
        interval = float(interval if interval is not None
                        else getattr(config, "PROGRESS_HEARTBEAT_S", 5))
    except (TypeError, ValueError):
        interval = 5.0
    if interval <= 0:
        return None
    start_t = clock()

    async def _loop():
        last_event_t = clock()
        slow_added = False
        while clock() - start_t < max_s:
            await sleep(interval)
            text = get_text()
            cur = status.current()
            # Уже показываем slow_line поверх тех же данных — не откатывать.
            if slow_added and cur == text + "\n" + slow_line:
                continue
            if text != cur:
                await status.set(text)
                if status.current() == text:
                    last_event_t = clock()
            elif (slow_line and not slow_added
                  and clock() - last_event_t >= 15.0
                  and slow_line not in text):
                before = status.current()
                await status.set(text + "\n" + slow_line)
                if status.current() != before:
                    slow_added = True

    return asyncio.create_task(_loop())


def _cancel_task(task) -> None:
    if task is not None:
        try:
            task.cancel()
        except Exception:  # noqa: BLE001
            pass


async def scenario_search(message: Message, query: str) -> None:
    # 22.12.2026 (wave F1/F8): бюджет «до N» отделяем от запроса.
    # 26.12.2026: поиск идёт сразу по всем 4 площадкам параллельно;
    # кросс-сравнение по ссылке/карточке больше не отдельная оговорка.
    q_clean, price_cap = _split_price_cap(query)
    # 22.12.2026 (review round 2): запрос был только бюджетом («до 15000») —
    # не ищем по мусору, честно просим название товара.
    if price_cap and not q_clean:
        await message.answer(
            "😕 Напиши, какой товар искать — например, «наушники до 3000».",
            reply_markup=_nav_kb("s:home"))
        return
    search_q = q_clean or query
    band = _budget_band(price_cap)
    lo_rub = band[0] if band else None
    hi_rub = band[1] if band else price_cap

    # uid для города Авито: тестовые фейки message могут не иметь from_user.
    uid = None
    try:
        uid = message.from_user.id
    except Exception:  # noqa: BLE001
        uid = None
    city = store.user_city_get(uid) if uid else None

    async def _wb_fetch(force: bool = False, with_floor: bool = True):
        """23.12.2026 (wave F7): поиск WB в ценовом диапазоне бюджета."""
        kw: dict = {}
        if price_cap:
            kw["price_max_u"] = int(hi_rub) * 100
            if with_floor and lo_rub:
                kw["price_min_u"] = int(lo_rub) * 100
        res = await wb_api.search(search_q, force=force, **kw)
        # 26.12.2026: прод отдаёт (товары, ts); тестовые заглушки — список.
        if isinstance(res, tuple):
            return res
        return res, None

    def _norm_rows(prods) -> list[dict]:
        return [norm_product(p) for p in prods
                if p.get("id") and p.get("salePriceU")]

    def _rel(rs: list[dict]) -> list[dict]:
        return [r for r in rs if _search_relevant(search_q, r["name"])]

    # Кнопки поисков по площадкам доступны сразу, ещё до готовности выдачи.
    progress_on = bool(getattr(config, "PROGRESS_ENABLED", True))
    kb = _search_result_kb(search_q, city)
    status = f"🔎 Ищу на WB, Ozon, Авито и Яндекс Маркете: «{esc(search_q)}»…"
    if price_cap:
        status += f"\n💰 Бюджет: до {money(price_cap * 100)}"
    status_msg = await message.answer(status, parse_mode=ParseMode.HTML,
                                      reply_markup=kb)
    # 26.12.2026 (wave 37): один статус-якорь, правки вместо новых отправок
    # (контракт wave18 F6: ≤2 сообщения на подбор, статус переиспользуется).
    st = _StatusEdit(message, status_msg, status)
    prog = _ProgressState(status) if progress_on else None

    async def _edit(text: str, **kw) -> None:
        # 22.12.2026 (wave F6): статусное сообщение переиспользуется —
        # правки вместо новых отправок. Финальные правки (плейсхолдер/финал/
        # тупик) доединяются всегда (done без троттлинга).
        await st.done(text, **kw)

    # ---------------- все 4 площадки параллельно ----------------------
    async def _wb_first():
        """WB: первый запрос + кэш-фолбэк при ошибке (деградация как раньше)."""
        try:
            prods, ts = await _wb_fetch()
            return prods, ts, False
        except wb_api.WbError as e:
            store.signal_refresh()
            # деградация к любому закешированному ответу по этому запросу
            # (сначала с тем же ценовым диапазоном, затем шире)
            cached = None
            attempts: list[tuple[int | None, int | None]] = []
            if price_cap:
                attempts.append((lo_rub, hi_rub))
                attempts.append((None, hi_rub))
            attempts.append((None, None))
            for _lo, _cap in attempts:
                kw: dict = {}
                if _cap is not None:
                    kw["price_max_u"] = int(_cap) * 100
                if _lo:
                    kw["price_min_u"] = int(_lo) * 100
                cached = store.cache_get_any(
                    "search_cache", "query_hash",
                    wb_api.cache_key(search_q, **kw))
                if cached:
                    break
            if cached:
                return cached[1].get("products", []), cached[0], False
            # 23.12.2026: технические подробности — только в лог.
            log.warning("WB-поиск недоступен: %s", e)
            return [], None, True
        except Exception as e:  # noqa: BLE001
            # 26.12.2026: любая техническая ошибка WB — деградация, не крах
            # сценария (остальные площадки работают параллельно).
            store.signal_refresh()
            log.warning("WB-поиск недоступен: %s: %s", type(e).__name__, e)
            return [], None, True

    async def _fetch_platform(platform: str, coro):
        """Одна площадка под таймаутом; ошибка → деградация (пусто + флаг).

        Возвращает (platform, items, failed): пустая выдача — НЕ деградация
        («ничего не нашлось»), деградация — только ошибка/таймаут.
        """
        try:
            items = await asyncio.wait_for(
                coro, timeout=float(getattr(config, "PLATFORM_TIMEOUT_S", 25)))
            return platform, list(items or []), False
        except Exception as e:  # noqa: BLE001
            log.info("search %s: %s", platform, type(e).__name__)
            return platform, [], True

    # 26.12.2026 (wave 37): as_completed + счётчики площадок в статус-якоре;
    # heartbeat только пока идут площадки (данные реальные, ничего не
    # выдумывается). Результат площадки приходит как (platform, result) —
    # без зависимости от идентичности футуров.
    async def _wb_task():
        return "wb", await _wb_first()

    async def _plat_task(_p: str, _coro):
        return _p, await _fetch_platform(_p, _coro)

    _tasks = [asyncio.ensure_future(_wb_task())]
    for _p, _coro in (
            ("ozon", ozon_api.search(search_q)),
            ("avito", avito_api.search(
                search_q, region=city or config.DEFAULT_CITY)),
            ("yandex", yandex_api.search(search_q))):
        _tasks.append(asyncio.ensure_future(_plat_task(_p, _coro)))
    hb = (_heartbeat(st, prog.text,
                     slow_line="Обычно это занимает до минуты.")
          if progress_on else None)
    wb_result = None
    fetched: list = []
    try:
        for _fut in asyncio.as_completed(_tasks):
            _plat, _res = await _fut
            if _plat == "wb":
                wb_result = _res
                _prods, _ts, _failed = _res
                if prog is not None:
                    prog.platform("wb", len(_prods or []), _failed)
                    await st.set(prog.text())
            else:
                fetched.append(_res)
                _pf, _items, _failed = _res
                if prog is not None:
                    prog.platform(_pf, len(_items or []), _failed)
                    await st.set(prog.text())
    finally:
        _cancel_task(hb)
    products, src_ts, wb_degraded = wb_result
    other_results = {p: items for p, items, _failed in fetched}
    degraded = {p: failed for p, _items, failed in fetched}

    rows_wb = _norm_rows(products)
    rel_wb = _rel(rows_wb)
    if rows_wb and not rel_wb:
        # WB вернул мусор (1 нерелевантный товар из кэша/выдачи) — пробуем
        # живой запрос в обход кэша, затем честный отказ.
        try:
            products, src_ts = await _wb_fetch(force=True)
            rows_wb = _norm_rows(products)
            rel_wb = _rel(rows_wb)
        except Exception:  # noqa: BLE001
            pass
    if price_cap and lo_rub and not rel_wb:
        # 23.12.2026 (wave F7): в бюджетной полосе пусто (товар дешевле
        # полосы, напр. «чехол до 15000») — ищем по всему бюджету.
        try:
            products, src_ts = await _wb_fetch(with_floor=False)
            rows_wb = _norm_rows(products)
            rel_wb = _rel(rows_wb)
        except Exception:  # noqa: BLE001
            pass

    plat_rows = {p: _norm_platform_rows(p, other_results.get(p))
                 for p in ("ozon", "avito", "yandex")}
    wb_rows = [dict(r, platform="wb", platform_label="WB", url="",
                    nm=r.get("nm")) for r in rows_wb]
    all_raw = (wb_rows
               + [r for p in ("ozon", "avito", "yandex") for r in plat_rows[p]])
    any_raw = bool(all_raw)
    all_rel = [r for r in all_raw if _search_relevant(search_q, r["name"])]
    any_rel = bool(all_rel)

    # ---------------- пустые случаи ------------------------------------
    if not any_rel:
        # 26.12.2026 (wave 37): тупик с альтернативой + кнопка повтора
        # (sb:<tok>, повтор по search_q). Флаг выключен → старый текст.
        retry_cb = (f"sb:{_search_retry_put(search_q)}"
                    if progress_on else None)
        if any_raw:
            # 22.12.2026 (wave F3): вердикт релевантности ДО рендера топов —
            # мусор не показываем, только отказ с уточнением.
            if progress_on:
                await _edit(
                    f"😕 По запросу «{esc(search_q)}» на площадках вернулись "
                    f"только неподходящие товары. Возможно, название слишком "
                    f"общее — попробуй добавить модель или бренд, или пришли "
                    f"ссылку на карточку — сравню цены по площадкам.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=_search_deadend_kb(
                        search_q, city, retry_cb,
                        label="🔁 Повторить поиск"))
            else:
                await _edit(
                    f"😕 По запросу «{esc(search_q)}» на площадках вернулись "
                    f"только неподходящие товары — попробуй другие слова или "
                    f"пришли ссылку на карточку.",
                    parse_mode=ParseMode.HTML, reply_markup=_nav_kb("s:home"))
        elif wb_degraded or any(degraded.values()):
            if progress_on:
                await _edit("😕 Не получилось получить цены прямо сейчас. "
                            "Попробуй ещё раз — или пришли ссылку на товар, "
                            "сравню цены по площадкам.",
                            reply_markup=_search_deadend_kb(
                                search_q, city, retry_cb,
                                label="🔁 Повторить поиск"))
            else:
                await _edit("😕 Не получилось получить цены прямо сейчас. "
                            "Попробуй ещё раз через пару минут или пришли "
                            "ссылку на товар — сравню цены по площадкам.",
                            reply_markup=_nav_kb("s:home"))
        else:
            if progress_on:
                await _edit(
                    f"Ничего не нашлось по запросу «{esc(search_q)}». "
                    f"Возможно, название слишком общее — попробуй добавить "
                    f"модель или бренд, или пришли ссылку на карточку — "
                    f"сравню цены по площадкам.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=_search_deadend_kb(
                        search_q, city, retry_cb,
                        label="🔁 Повторить поиск"))
            else:
                await _edit("Ничего не нашлось по этому запросу. "
                            "Попробуй другими словами.",
                            reply_markup=_nav_kb("s:home"))
        return

    # ---------------- бюджет и чистка ----------------------------------
    hi_u = int(hi_rub) * 100 if price_cap else None
    lo_u = int(lo_rub) * 100 if lo_rub else None
    in_budget = [r for r in all_rel
                 if not hi_u or (r["price_u"] or 0) <= hi_u]
    if not in_budget:
        # 26.12.2026 (wave 37): ближайшие предложения выше бюджета + кнопка
        # «снять фильтр» (повтор без cap). Флаг выключен → старый текст.
        if progress_on:
            nearest = sorted(all_rel,
                             key=lambda r: r["price_u"] or 0)[:3]
            lines = [f"😕 В бюджете до {money(price_cap * 100)} по запросу "
                     f"«{esc(search_q)}» ничего нет."]
            if nearest:
                lines.append("Ближе всего:")
                for r in nearest:
                    over = (r["price_u"] or 0) - (price_cap * 100)
                    lbl = _platform_label(r["platform"])
                    nm_txt = esc(_short(r.get("name") or "", 64))
                    lines.append(f"• {lbl}: {nm_txt} — {money(r['price_u'])} "
                                 f"({money(over)} сверх бюджета)")
            lines.append("Сними фильтр бюджета — покажу всё, или пришли "
                         "ссылку на карточку.")
            await _edit("\n".join(lines), parse_mode=ParseMode.HTML,
                        reply_markup=_search_deadend_kb(
                            search_q, city,
                            f"sb:{_search_retry_put(search_q)}",
                            label="💰 Снять фильтр бюджета"))
        else:
            await _edit(
                f"😕 В бюджете до {money(price_cap * 100)} по запросу "
                f"«{esc(search_q)}» ничего нет — попробуй другие слова или "
                f"пришли ссылку на карточку.",
                parse_mode=ParseMode.HTML, reply_markup=_nav_kb("s:home"))
        return
    # 23.12.2026: не-WB preferring ≥ lo_rub при наличии таких (как раньше
    # в _other_market_search); WB уже отфильтрован серверным priceU.
    if lo_u:
        pref = [r for r in in_budget
                if r["platform"] == "wb" or r["price_u"] >= lo_u]
        if pref:
            in_budget = pref

    # 17.12.2026: отсекаем мусорные «скидки −80%» и подозрительно дешёвые
    # лоты (цена ниже 40% медианы выдачи) — только для WB-строк.
    wb_prices = sorted(r["price_u"] for r in in_budget if r["platform"] == "wb")
    med_p = wb_prices[len(wb_prices) // 2] if wb_prices else 0
    clean = [r for r in in_budget
             if r["platform"] != "wb"
             or (r["disc"] < 70 and (not med_p or r["price_u"] * 5 >= med_p * 2))]
    clean = clean or in_budget
    # 22.12.2026 (wave F7): лоты без отзывов идут после оценённых, с пометкой.
    ordered = sorted(clean,
                     key=lambda r: (1 if r["platform"] == "wb"
                                    and _no_reviews(r) else 0, r["price_u"]))
    best = ordered[0]
    rest = ordered[1:6]

    def _row_line(r: dict) -> str:
        # 22.12.2026 (wave F5): в ссылке — бренд+модель человеческим текстом,
        # артикул скрыт; поля цена/скидка/рейтинг сохранены.
        label = esc(_short(r["name"], 64))
        brand = (r.get("brand") or "").strip()
        if brand:
            label = f"{esc(_short(brand, 24))} — {label}"
        mark = " ⚠️ нет отзывов" if _no_reviews(r) else ""
        return (f"<a href=\"{catalog_url(r['nm'])}\">{label}</a> | "
                f"{money(r['price_u'])} | −{r['disc']}% | ⭐{r['rating']} | "
                f"{r['feedbacks']} отв.{mark}")

    def _plat_line(r: dict) -> str:
        """Строка не-WB лота: label: <a>title</a> | цена."""
        return (f"{esc(r['platform_label'])}: "
                f"<a href=\"{esc(r['url'])}\">"
                f"{esc(_short(r['name'], 64))}</a> | "
                f"{money(r['price_u'])}")

    # Топ-3 по рейтингу — только WB (рейтинг/отзывы есть у WB-строк).
    good = [r for r in clean
            if r["platform"] == "wb" and r["feedbacks"] >= 50
            and (r["rating"] or 0) > 0]
    # «Лучшее качество» — брендовые лоты (без no-name реплик), затем рейтинг
    branded = [r for r in good if (r.get("brand") or "").strip()]
    by_rating = sorted(branded or good,
                       key=lambda r: (-r["rating"], -r["feedbacks"]))[:3]
    # 22.12.2026 (wave F6): не дублируем в топе по рейтингу лоты,
    # уже показанные как лучший вариант или в топе по цене.
    shown = {_row_key(best)} | {_row_key(r) for r in rest}
    by_rating = [r for r in by_rating if _row_key(r) not in shown]

    def _render(verdict_html: str | None) -> str:
        head = "🔎 Поиск по всем площадкам"
        if price_cap:
            head += f"\n💰 Бюджет: до {money(price_cap * 100)}"
        lines = [head]
        # 🏆 Лучший вариант — детерминированный первый по цене.
        if best["platform"] == "wb":
            label = esc(_short(best["name"], 64))
            brand = (best.get("brand") or "").strip()
            if brand:
                label = f"{esc(_short(brand, 24))} — {label}"
            mark = " ⚠️ нет отзывов" if _no_reviews(best) else ""
            extras = (f" | −{best['disc']}% | ⭐{best['rating']} | "
                      f"{best['feedbacks']} отв.{mark}")
            lines.append("\n<b>🏆 Лучший вариант</b>")
            lines.append(
                f"<a href=\"{catalog_url(best['nm'])}\">{label}</a>"
                f"{extras} | <b>{money(best['price_u'])}</b>")
        else:
            lines.append("\n<b>🏆 Лучший вариант</b>")
            lines.append(
                f"{esc(best['platform_label'])} — "
                f"<a href=\"{esc(best['url'])}\">"
                f"{esc(_short(best['name'], 64))}</a> | "
                f"<b>{money(best['price_u'])}</b>")
        if rest:
            # 23.12.2026 (wave F7): в бюджете — честная подпись «в бюджете»
            price_title = "💸 Топ-5 по цене" + (" в бюджете" if price_cap else "")
            lines.append(f"\n<b>{price_title}</b>")
            for r in rest:
                if r["platform"] == "wb":
                    lines.append(_row_line(r))
                else:
                    lines.append(_plat_line(r))
        if by_rating:
            lines.append("\n<b>⭐ Топ-3 по рейтингу (≥50 отзывов)</b>")
            for r in by_rating:
                lines.append(_row_line(r))
        lines.append("\n<b>🌐 По площадкам</b>")
        plat_all = {"wb": wb_rows, **plat_rows}
        # «от …» — минимальная цена релевантных строк площадки В БЮДЖЕТЕ
        # (то, что реально показано); N — вся выдача площадки. Пусто в
        # бюджете, но не деград → «ничего не нашлось».
        inb = {p: [r for r in in_budget if r["platform"] == p]
               for p in _PLATFORM_ORDER}
        for p in _PLATFORM_ORDER:
            label = _platform_label(p)
            rows_p = plat_all[p]
            if p == "wb" and wb_degraded and not rows_p:
                lines.append(f"• {label}: не ответил")
            elif inb[p]:
                mn = min(r["price_u"] for r in inb[p])
                lines.append(f"• {label}: от {money(mn)} "
                             f"(найдено {len(inb[p])})")
            elif degraded.get(p):
                lines.append(f"• {label}: не ответил")
            else:
                lines.append(f"• {label}: ничего не нашлось")
        note = cache_note(src_ts)
        if note:
            lines.append(note)
        lines.append("\n🧭 <b>Что выбрать</b>\n"
                     + (verdict_html or "⏳ Вердикт считаем…"))
        return "\n".join(lines)

    # 22.12.2026 (wave F6): одно сообщение — топы с плейсхолдером вердикта,
    # затем правка готовым вердиктом. Кнопки поисков — только в финальной
    # правке (26.12.2026).
    await _edit(_render(None), parse_mode=ParseMode.HTML,
                disable_web_page_preview=True)

    # 25.12.2026: до вердикта доходят только строки, прошедшие фильтр
    # явных конфликтов атрибутов (_search_relevant + search_spec), поэтому
    # mismatch=False: старый drift-флаг заставлял LLM отказывать («ни один
    # не соответствует») на уже отфильтрованной релевантной выдаче.
    vrows: list[dict] = []
    vkeys: set[str] = set()
    for r in [best] + rest + by_rating:
        k = _row_key(r)
        if k in vkeys:
            continue
        vkeys.add(k)
        vrows.append(r)
    vrows = vrows[:8]
    vtext = await verdict.search_verdict(search_q, vrows, mismatch=False,
                                         price_cap=price_cap)
    await _edit(_render(md_safe(vtext)),
                parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                reply_markup=kb)


# ---------------- команды ----------------

# Стартовый экран и меню (17.12.2026): только кнопки, без команд и без
# дублирования. На каждом экране есть «Назад» (к предыдущему; на верхнем
# уровне — в главное меню) и «Главное меню» (на вложенных экранах).
_DEFAULT_PCT_TXT = "%g" % float(config.WATCH_DROP_PCT)

START_TEXT = (
    "🛍 <b>Купи дешевле</b>\n"
    "Сравниваю цены на WB, Ozon, Авито и Яндекс Маркете — "
    "нахожу тот же товар дешевле.\n\n"
    "🔗 Пришли <b>ссылку на товар</b> или <b>артикул</b> — число из ссылки "
    "на WB. Сравню этот товар на 4 площадках и скажу, где выгоднее купить.\n"
    "💬 Или напиши, <b>что ищешь</b>, например «наушники до 3000» — "
    "подберу лучшее.\n\n"
    "📣 Больше находок и снижений цен — в нашем канале (кнопка ниже).\n\n"
    "👇 Всё остальное — кнопками ниже."
)

START_HOW_TEXT = (
    "🔎 <b>Как это работает</b>\n\n"
    "1️⃣ Пришли <b>ссылку на товар</b> с WB, Ozon, Авито или "
    "Яндекс Маркета. Вместо ссылки с WB можно прислать <b>артикул</b> — "
    "это число в адресе страницы товара.\n"
    "2️⃣ Посмотрю карточку и <b>сам найду тот же товар</b> на всех четырёх "
    "площадках. Покажу, где дешевле.\n"
    "3️⃣ Проверю отзывы — не накручены ли они, — и скажу, брать сейчас или "
    "подождать. У объявлений на Авито посмотрю продавца и признаки обмана.\n\n"
    "💬 Можно и без ссылки: напиши, что ищешь, например «наушники до 3000». "
    "Соберу топ-5 по цене и топ-3 по рейтингу.\n\n"
    f"🔔 Под карточкой есть кнопка «Следить за ценой». Нажми её — и я напишу, "
    f"когда цена упадёт на выбранный порог. Порог — это скидка в процентах, "
    f"по умолчанию {_DEFAULT_PCT_TXT}%. Например, при цене 1 000 ₽ и пороге "
    "10% сообщу, когда товар подешевеет до 900 ₽ или ниже. Порог общий и "
    "порог для одной подписки меняются в «🔔 Подписки и пороги».\n"
    "⚙️ Всё считаю по живым ценам, отзывам и нашей истории наблюдений."
)

START_EXAMPLES_TEXT = (
    "💡 <b>Примеры: что можно прислать</b>\n\n"
    "🔗 <b>Ссылку на товар</b>\n"
    "С WB, Ozon, Авито или Яндекс Маркета. Разберу карточку и сравню "
    "цены на всех площадках.\n\n"
    "🔢 <b>Артикул с WB</b>\n"
    "<code>734458915</code> — число из ссылки на товар. Оно заменяет "
    "ссылку.\n\n"
    "💬 <b>Название словами</b>\n"
    "«наушники до 3000» · «пылесос дайсон» · «куртка зимняя мужская»\n\n"
    "🔔 <b>Следить за ценой</b>\n"
    "Нажми кнопку под карточкой товара, и я напишу, когда цена упадёт на "
    f"твой порог (по умолчанию {_DEFAULT_PCT_TXT}%). Свой порог для одного "
    "товара можно задать в «🔔 Подписки и пороги»."
)


def start_kb() -> InlineKeyboardMarkup:
    """Кнопки главного меню (стартовое сообщение и /help)."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔎 Как это работает", callback_data="s:how"),
         InlineKeyboardButton(text="💡 Примеры", callback_data="s:ex")],
        [InlineKeyboardButton(text="🔔 Подписки и пороги", callback_data="s:subs"),
         InlineKeyboardButton(text="📍 Город", callback_data="s:city")],
        [InlineKeyboardButton(text="💳 Тариф и оплата", callback_data="s:tariff")],
        [InlineKeyboardButton(text="📣 Канал с находками", url=_channel_url())],
    ])


async def cmd_start(message: Message,
                    command: CommandObject | None = None) -> None:
    uid = message.from_user.id
    _pending_inputs_clear(uid)
    arg = ((getattr(command, "args", None) if command else "") or "").strip()
    # 23.12.2026 (рост): first-touch источник/кампания из payload /start.
    try:
        growth.attribute_start(uid, arg)
    except Exception as e:  # noqa: BLE001 — атрибуция не должна ломать /start
        log.debug("growth attribute_start: %s", e)
    ref_ok = False
    share = None
    if arg.startswith("ref_"):
        try:
            ref_id = int(arg[4:].split("_", 1)[0])
        except (TypeError, ValueError):
            ref_id = 0
        if ref_id:
            try:
                ref_ok = store.referral_register(uid, ref_id)
            except Exception:  # noqa: BLE001 — реферал не должен ломать /start
                ref_ok = False
    elif arg.startswith("share_"):
        try:
            share = store.share_get(int(arg[6:].split("_", 1)[0]))
        except Exception:  # noqa: BLE001
            share = None
    await message.answer(START_TEXT, parse_mode=ParseMode.HTML,
                         reply_markup=start_kb(),
                         disable_web_page_preview=True)
    store.event_log(uid, "start", city=store.user_city_get(uid),
                    payload=(arg[:200] if arg else None))
    if share:
        try:
            store.event_log(uid, "share_visit", payload=str(share["id"]))
        except Exception:  # noqa: BLE001
            pass
        kb_share = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔎 Сравнить этот товар",
                                 callback_data=f"shc:{share['id']}")]])
        await message.answer(
            f"👋 Друг нашёл дешевле на <b>{int(share.get('pct') or 0)}%</b>: "
            f"<b>{money(share.get('best_price_u'))}</b> вместо "
            f"{money(share.get('source_price_u'))} — "
            f"«{esc((share.get('name') or '')[:70])}».\n"
            "Проверь свою покупку: пришли ссылку на товар или нажми кнопку.",
            parse_mode=ParseMode.HTML, reply_markup=kb_share,
            disable_web_page_preview=True)
    if ref_ok:
        plus = int(getattr(config, "REF_BONUS_SLOTS", 1))
        await message.answer(
            "🎁 Тебя пригласил друг. Сравни первый товар — и вы оба получите "
            f"+{plus} слот отслеживания.", reply_markup=_nav_kb("s:home"))
    # Знакомство: спрашиваем город один раз (решение владельца 12.12.2026) —
    # он понадобится для сравнения доставки и сроков. Не пристаём повторно.
    if not store.user_city_get(uid) and not store.user_city_asked(uid):
        store.user_city_ask_set(uid)
        city_def = config.DEFAULT_CITY
        kb_city = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"🏙 {city_def}",
                                  callback_data="s:citydef"),
             InlineKeyboardButton(text="✏️ Другой город",
                                  callback_data="s:cityedit")],
            [InlineKeyboardButton(text="⏭ Пропустить",
                                  callback_data="s:cityskip")],
        ])
        await message.answer(
            "📍 В каком ты городе? Так я точнее посчитаю доставку и сроки.\n"
            f"Напиши название города одним сообщением (например, Казань) "
            f"или нажми «🏙 {city_def}». Пока город не указан, считаю "
            f"«{city_def}».",
            reply_markup=kb_city)


async def cmd_city(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip()
    uid = message.from_user.id
    if not arg:
        text, kb = _screen_city(uid)
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    if not _looks_like_city(arg):
        await message.answer(
            "Похоже, это не название города — нужно короткое имя без ссылок "
            "и цифр, например: Казань", reply_markup=_nav_kb("s:city"))
        return
    city = _city_display(arg)
    store.user_city_set(uid, city)
    store.user_city_ask_clear(uid)
    await message.answer(f"📍 Запомнил город: {esc(city)}.",
                         reply_markup=_nav_kb("s:city"))


async def cmd_help(message: Message) -> None:
    await message.answer(START_TEXT, parse_mode=ParseMode.HTML,
                         reply_markup=start_kb(),
                         disable_web_page_preview=True)


# Кнопочный UI подписок и порогов (17.12.2026): пользователь ничего не
# вводит командами — общий порог, порог подписки, отписка, город и тариф
# доступны кнопками. На вложенных экранах есть «Назад» и «Главное меню».
_CB_PLAT = {"wb": "wb", "ozon": "oz", "avito": "av", "yandex": "ym"}
_CB_PLAT_REV = {"wb": "wb", "oz": "ozon", "av": "avito", "ym": "yandex"}
_PCT_PLATFORM_SHORT = {"wb": "WB", "ozon": "Ozon", "avito": "Авито",
                       "yandex": "Яндекс Маркет"}
# Ожидания текстового ввода (свой порог и название города) хранятся в БД
# (store.pending_inputs, 17.12.2026): переживают рестарт и деплой бота.
_PCT_INPUT_TTL = 600


def _pct_input_set(uid: int, platform: str | None = None,
                   ident: str | None = None) -> None:
    store.pending_input_set(uid, "pct", platform=platform, item_id=ident)


def _pct_input_take(uid: int) -> dict | None:
    """Забирает ожидание порога из БД (удаляя его); просроченное — None."""
    rec = store.pending_input_get(uid, "pct")
    store.pending_input_clear(uid, "pct")
    if not rec or time.time() - rec["ts"] > _PCT_INPUT_TTL:
        return None
    return rec


def _target_input_set(uid: int, platform: str, ident) -> None:
    store.pending_input_set(uid, "target", platform=platform, item_id=ident)


def _target_input_take(uid: int) -> dict | None:
    """Забирает ожидание целевой цены из БД; просроченное — None."""
    rec = store.pending_input_get(uid, "target")
    store.pending_input_clear(uid, "target")
    if not rec or time.time() - rec["ts"] > _PCT_INPUT_TTL:
        return None
    return rec


def _parse_target_price(raw) -> int | None:
    """Цена из текста пользователя в рублях → *_u (копейки).
    Понимает «15000», «15 000 ₽», «15к», «15,5к»; вне диапазона — None."""
    s = str(raw or "").lower().replace("\u00a0", " ")
    s = re.sub(r"(руб(?:\.|лей|ля)?|р\.?|₽|rub|rur)", "", s)
    s = s.replace(" ", "").strip()
    if not s:
        return None
    mult = 1.0
    if s.endswith(("к", "k")):
        mult = 1000.0
        s = s[:-1]
    if not re.match(r"^\d+(?:[.,]\d+)?$", s):
        return None
    try:
        rub = float(s.replace(",", ".")) * mult
    except ValueError:
        return None
    u = int(round(rub * 100.0))
    lo = int(getattr(config, "TARGET_PRICE_MIN_U", 10000))
    hi = int(getattr(config, "TARGET_PRICE_MAX_U", 10000000000))
    if u < lo or u > hi:
        return None
    return u


def _target_prompt(label: str) -> str:
    lo = int(getattr(config, "TARGET_PRICE_MIN_U", 10000))
    hi = int(getattr(config, "TARGET_PRICE_MAX_U", 10000000000))
    return (
        "🎯 <b>Целевая цена</b>\n\n"
        f"{label}\n"
        "Пришли сумму в рублях, при которой сообщить о покупке — "
        f"от {money(lo)} до {money(hi)}.\n"
        "Можно «15000», «15 000 ₽» или «15к». Напишу, когда цена станет "
        "не выше цели.")


def _city_input_set(uid: int) -> None:
    store.pending_input_set(uid, "city")


def _city_input_take(uid: int) -> float | None:
    """Забирает ожидание города из БД (удаляя его); просроченное — None."""
    rec = store.pending_input_get(uid, "city")
    store.pending_input_clear(uid, "city")
    if not rec or time.time() - rec["ts"] > _PCT_INPUT_TTL:
        return None
    return rec["ts"]


def _city_input_clear(uid: int) -> None:
    store.pending_input_clear(uid, "city")


def _pending_inputs_clear(uid: int) -> None:
    store.pending_input_clear(uid, "pct")
    store.pending_input_clear(uid, "city")
    store.pending_input_clear(uid, "target")


def _sub_cb(platform: str, ident) -> str:
    return f"s:sub:{_CB_PLAT[platform]}:{ident}"


def _watch_confirm_text(title: str, on_site: str, price_u: int,
                        pct: float, own: bool) -> str:
    """Подтверждение подписки простыми словами: цена сейчас и порог в рублях."""
    try:
        drop_u = int(round(int(price_u) * (100.0 - float(pct)) / 100.0))
        drop_txt = (f" — это {money(drop_u)} или ниже")
    except (TypeError, ValueError):
        drop_txt = ""
    return (
        f"🔔 Слежу за «{esc(str(title)[:60])}»{on_site}. Сейчас цена "
        f"{money(price_u)}.\nНапишу, когда она упадёт на "
        f"{esc(_fmt_pct(pct))}%{' (свой порог)' if own else ''}{drop_txt}.")


def _after_watch_kb(platform: str, ident) -> InlineKeyboardMarkup:
    """Кнопки подтверждения подписки: порог подписки и главное меню."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎚 Порог подписки",
                              callback_data=_sub_cb(platform, ident))],
        [InlineKeyboardButton(text="🏠 Главное меню",
                              callback_data="s:home")],
    ])


def _nav_row(back_cb: str) -> list[InlineKeyboardButton]:
    """Ряд навигации: на верхнем уровне одна кнопка в главное меню, на
    вложенных — «Назад» к предыдущему экрану и «Главное меню»."""
    if back_cb == "s:home":
        return [InlineKeyboardButton(text="⬅️ В меню",
                                    callback_data="s:home")]
    return [InlineKeyboardButton(text="⬅️ Назад", callback_data=back_cb),
            InlineKeyboardButton(text="🏠 Главное меню",
                                 callback_data="s:home")]


def _nav_kb(back_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[_nav_row(back_cb)])


def _kb_with(rows: list[list[InlineKeyboardButton]],
             back_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=list(rows) + [_nav_row(back_cb)])


def _pct_presets() -> list[int]:
    lo = float(config.WATCH_DROP_PCT_MIN)
    hi = float(config.WATCH_DROP_PCT_MAX)
    out: list[int] = []
    for p in config.WATCH_DROP_PCT_PRESETS:
        if lo <= p <= hi and p not in out:
            out.append(int(p))
    return out


def _pct_preset_rows(prefix: str,
                     current: float) -> list[list[InlineKeyboardButton]]:
    btns = []
    for p in _pct_presets():
        mark = "✓ " if abs(float(p) - float(current)) < 1e-9 else ""
        btns.append(InlineKeyboardButton(
            text=f"{mark}{_fmt_pct(p)}%", callback_data=f"{prefix}:{p}"))
    return [btns[i:i + 2] for i in range(0, len(btns), 2)]


def _user_watch_refs(uid: int) -> list[dict]:
    """Подписки пользователя в едином виде (все 4 площадки)."""
    out: list[dict] = []

    def add(platform: str, ident, w: dict) -> None:
        out.append({"platform": platform, "id": str(ident),
                    "drop_pct": w.get("drop_pct"),
                    "base_price_u": w.get("base_price_u"),
                    "last_price_u": w.get("last_price_u"),
                    "target_price_u": w.get("target_price_u")})

    for w in store.watch_list():
        if w["user_id"] == uid:
            add("wb", w["nm"], w)
    for w in store.ozon_watch_list():
        if w["user_id"] == uid:
            add("ozon", w["sku"], w)
    for w in store.avito_watch_list():
        if w["user_id"] == uid:
            add("avito", w["item_id"], w)
    for w in store.yandex_watch_list():
        if w["user_id"] == uid:
            add("yandex", w["item_id"], w)
    return out


def _find_watch_ref(uid: int, platform: str, ident) -> dict | None:
    key = str(ident)
    for s in _user_watch_refs(uid):
        if s["platform"] == platform and s["id"] == key:
            return s
    return None


def _remove_watch_one(uid: int, platform: str, ident) -> int:
    if platform == "wb":
        return store.watch_remove(uid, int(ident))
    if platform == "ozon":
        return store.ozon_watch_remove(uid, int(ident))
    if platform == "avito":
        return store.avito_watch_remove(uid, int(ident))
    if platform == "yandex":
        return store.yandex_watch_remove(uid, str(ident))
    return 0


def _remove_all_watches(uid: int) -> int:
    return (store.watch_remove(uid) + store.ozon_watch_remove(uid)
            + store.avito_watch_remove(uid) + store.yandex_watch_remove(uid))


def _screen_subs(uid: int, notice: str = "") -> tuple[str, InlineKeyboardMarkup]:
    """Экран «Подписки и пороги»: общий порог + список подписок кнопками."""
    refs = _user_watch_refs(uid)
    cur = _drop_threshold_pct(uid)
    lines: list[str] = []
    if notice:
        lines += [notice, ""]
    lines += [
        "🔔 <b>Подписки и пороги</b>",
        "",
        f"Общий порог: <b>{esc(_fmt_pct(cur))}%</b> "
        f"(стандарт {esc(_fmt_pct(config.WATCH_DROP_PCT))}%).",
        "Это скидка, при которой я напишу: цена должна упасть минимум на "
        "столько процентов от базовой.",
        "",
    ]
    rows: list[list[InlineKeyboardButton]] = [[InlineKeyboardButton(
        text=f"🎚 Общий порог: {_fmt_pct(cur)}%",
        callback_data="s:pctg")]]
    if refs:
        lines.append("Нажми на подписку, чтобы поменять порог или отписаться:")
        for s in refs:
            eff = _sub_threshold_pct(uid, s["drop_pct"])
            mark = " (свой)" if s["drop_pct"] is not None else ""
            label = (f"{_PCT_PLATFORM_SHORT[s['platform']]} {s['id']} · "
                     f"{_fmt_pct(eff)}%{mark}")
            rows.append([InlineKeyboardButton(
                text="🔔 " + label,
                callback_data=_sub_cb(s["platform"], s["id"]))])
        rows.append([InlineKeyboardButton(
            text="🗑 Отписаться от всех", callback_data="s:unsuball")])
    else:
        lines.append("Подписок пока нет. Пришли ссылку на товар или артикул "
                     "WB — добавлю.")
    return "\n".join(lines), _kb_with(rows, "s:home")


def _screen_pctg(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    """Экран настройки общего порога пользователя."""
    cur = float(_drop_threshold_pct(uid))
    default = float(config.WATCH_DROP_PCT)
    lo = float(config.WATCH_DROP_PCT_MIN)
    hi = float(config.WATCH_DROP_PCT_MAX)
    text = (
        "🎚 <b>Общий порог</b>\n\n"
        f"Сейчас: <b>{esc(_fmt_pct(cur))}%</b> (стандарт "
        f"{esc(_fmt_pct(default))}%).\n"
        "Порог — это скидка, при которой я напишу. Например, при пороге 10% "
        "и цене 1 000 ₽ сообщу, когда товар подешевеет до 900 ₽ или ниже.\n"
        "Общий порог действует для всех подписок, у которых нет своего. "
        f"Можно поставить от {esc(_fmt_pct(lo))} до {esc(_fmt_pct(hi))}%.\n\n"
        "Выбери значение кнопкой или нажми «✏️ Своё значение».")
    rows = _pct_preset_rows("s:pctset:g", cur)
    rows.append([InlineKeyboardButton(
        text="✏️ Своё значение", callback_data="s:pctown:g")])
    if abs(cur - default) > 1e-9:
        rows.append([InlineKeyboardButton(
            text="♻️ Сбросить к стандарту",
            callback_data="s:pctrst:g")])
    return text, _kb_with(rows, "s:subs")


def _screen_sub(uid: int, platform: str,
                ident) -> tuple[str, InlineKeyboardMarkup] | None:
    """Экран одной подписки: порог и отписка."""
    s = _find_watch_ref(uid, platform, ident)
    if not s:
        return None
    eff = _sub_threshold_pct(uid, s["drop_pct"])
    own = s["drop_pct"] is not None
    base = money(s.get("base_price_u")) if s.get("base_price_u") else "—"
    last = money(s["last_price_u"]) if s.get("last_price_u") else "—"
    target = s.get("target_price_u")
    tgt_txt = (f"🎯 Цель: <b>{money(target)}</b>" if target
               else "🎯 Цель: не задана")
    note = "(свой)" if own else "(общий)"
    if s.get("base_price_u"):
        base_u = int(s["base_price_u"])
        base_txt = f"{base} (цена, когда ты подписался)"
        try:
            drop_u = int(round(base_u * (100.0 - eff) / 100.0))
            tail = (f"Напишу, когда цена станет <b>{money(drop_u)}</b> или "
                    f"ниже — это скидка {esc(_fmt_pct(eff))}%.")
            if target:
                tail += (f" Или когда дойдёт до цели "
                         f"<b>{money(target)}</b>.")
        except (TypeError, ValueError):
            tail = ("Напишу, когда цена упадёт на этот порог или достигнет "
                    "цели.")
    else:
        base_txt = base
        tail = "Напишу, когда цена упадёт на этот порог или достигнет цели."
    text = (
        f"🔔 <b>{_PCT_PLATFORM_SHORT[platform]} {esc(str(ident))}</b>\n\n"
        f"База: {base_txt}\n"
        f"Последняя цена: {last}\n"
        f"Порог: <b>{esc(_fmt_pct(eff))}%</b> {note}\n"
        f"{tgt_txt}\n\n"
        f"{tail}")
    cbp = _CB_PLAT[platform]
    key = f"{cbp}:{ident}"
    rows = _pct_preset_rows(f"s:pctset:{key}", eff)
    rows.append([InlineKeyboardButton(
        text="✏️ Своё значение", callback_data=f"s:pctown:{key}")])
    if own:
        rows.append([InlineKeyboardButton(
            text="♻️ Снять свой порог",
            callback_data=f"s:pctrst:{key}")])
    rows.append([InlineKeyboardButton(
        text="🎯 Целевая цена", callback_data=f"s:target:{key}")])
    if target:
        rows.append([InlineKeyboardButton(
            text="♻️ Сбросить цель", callback_data=f"s:targetrst:{key}")])
    rows.append([InlineKeyboardButton(
        text="🗑 Отписаться", callback_data=f"s:unsub:{key}")])
    return text, _kb_with(rows, "s:subs")


def _screen_city(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    cur = store.user_city_get(uid) or config.DEFAULT_CITY
    text = (f"📍 <b>Город</b>\n\nСейчас: <b>{esc(cur)}</b>\n"
            "Учту его при сравнении доставки и сроков.")
    rows = [[InlineKeyboardButton(text="✏️ Изменить город",
                                  callback_data="s:cityedit")]]
    return text, _kb_with(rows, "s:home")


def _screen_unsuball(uid: int) -> tuple[str, InlineKeyboardMarkup]:
    refs = _user_watch_refs(uid)
    if not refs:
        return _screen_subs(uid)
    text = ("🗑 <b>Отписаться от всех</b>\n\n"
            f"Убрать все подписки ({len(refs)})?")
    rows = [[InlineKeyboardButton(text="🗑 Да, отписаться от всех",
                                  callback_data="s:unsuball_yes")]]
    return text, _kb_with(rows, "s:subs")


def _pct_prompt(target_label: str) -> str:
    lo = float(config.WATCH_DROP_PCT_MIN)
    hi = float(config.WATCH_DROP_PCT_MAX)
    return (
        "✏️ <b>Своё значение порога</b>\n\n"
        f"{target_label}\n"
        f"Пришли число от {esc(_fmt_pct(lo))} до {esc(_fmt_pct(hi))} — "
        "это скидка в процентах: на сколько должна подешеветь вещь, чтобы "
        "я написал. Можно дробное: 5.5 или 5,5.\nНапример: 12")


async def _render_cb(query: CallbackQuery, text: str,
                     kb: InlineKeyboardMarkup | None,
                     toast: str = "") -> None:
    """Ответить на callback и показать экран (редактируем сообщение меню)."""
    try:
        if toast:
            await query.answer(toast)
        else:
            await query.answer()
    except Exception:  # noqa: BLE001 — двойной ответ не должен ломать экран
        pass
    msg = query.message
    if msg is None:
        return
    try:
        if hasattr(msg, "edit_text"):
            await msg.edit_text(text, parse_mode=ParseMode.HTML,
                                reply_markup=kb,
                                disable_web_page_preview=True)
            return
    except Exception as e:  # noqa: BLE001
        if "message is not modified" in str(e):
            return
        log.warning("render cb edit: %s", e)
    try:
        await msg.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                         disable_web_page_preview=True)
    except Exception as e:  # noqa: BLE001
        log.warning("render cb answer: %s", e)


async def cmd_threshold(message: Message, command: CommandObject) -> None:
    """Старая команда: открывает кнопочный экран «Подписки и пороги»."""
    text, kb = _screen_subs(message.from_user.id)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)


def _fmt_pct(pct: float) -> str:
    """Процент без лишних нулей: 10.0 → «10», 7.5 → «7.5»."""
    return f"{float(pct):g}"


def _plural_ru(n: int, one: str, few: str, many: str) -> str:
    """Русская форма числительного: 1 подписка / 2 подписки / 5 подписок."""
    try:
        n = abs(int(n))
    except (TypeError, ValueError):
        return many
    if 11 <= n % 100 <= 14:
        return many
    d = n % 10
    if d == 1:
        return one
    if 2 <= d <= 4:
        return few
    return many


def _drop_threshold_pct(user_id: int) -> float:
    """Порог снижения цены пользователя, % (при сбое — стандарт из config)."""
    try:
        return store.user_drop_pct_get(user_id)
    except Exception:  # noqa: BLE001 — уведомления важнее настройки
        return float(config.WATCH_DROP_PCT)


def _sub_threshold_pct(user_id: int, sub_pct) -> float:
    """Порог подписки: индивидуальный → общий пользователя → стандарт."""
    if sub_pct is not None:
        try:
            return float(sub_pct)
        except (TypeError, ValueError):
            pass
    return _drop_threshold_pct(user_id)


def _watch_pct_info(uid: int, platform: str, ident) -> tuple[float, bool]:
    """(действующий порог подписки, задан ли свой) для подтверждений."""
    s = _find_watch_ref(uid, platform, ident)
    if s:
        own = s["drop_pct"]
        return _sub_threshold_pct(uid, own), own is not None
    return _drop_threshold_pct(uid), False


def _watch_should_notify(price_u: int, base_price_u: int, pct: float) -> bool:
    """Сработал ли порог: цена упала минимум на pct% от базовой."""
    if not price_u or not base_price_u:
        return False
    return price_u <= base_price_u * (1 - pct / 100)


_PCT_ARG_RE = re.compile(r"^\d{1,2}(?:[.,]\d{1,2})?$")


def _parse_pct_arg(raw) -> float | None:
    """Порог из текста или кнопки: число 1..90, можно дробное (5.5 или 5,5)."""
    s = str(raw if raw is not None else "").strip()
    if not _PCT_ARG_RE.match(s):
        return None
    try:
        val = round(float(s.replace(",", ".")), 2)
    except ValueError:
        return None
    lo = float(config.WATCH_DROP_PCT_MIN)
    hi = float(config.WATCH_DROP_PCT_MAX)
    return val if lo <= val <= hi else None


def _looks_like_product_input(text: str) -> bool:
    """Текст похож на ссылку/артикул товара, а не на число порога."""
    s = (text or "").strip()
    return bool(NM_RE.search(s) or ART_RE.match(s) or OZON_RE.search(s)
                or OZON_SHORT_RE.search(s) or AVITO_RE.search(s)
                or YANDEX_RE.search(s) or URL_RE.search(s))


# Ответ на кнопку, которой уже нет (старое сообщение/битый callback).
_CB_STALE_TEXT = "Кнопка устарела. Открой меню заново: пришли /start"


async def on_start_cb(query: CallbackQuery) -> None:
    """Кнопки главного меню и всех вложенных экранов (префикс s:)."""
    data = query.data or ""
    uid = query.from_user.id
    _pending_inputs_clear(uid)
    parts = data.split(":")
    try:
        if data == "s:home":
            await _render_cb(query, START_TEXT, start_kb())
        elif data == "s:cmd":
            # кнопка «Команды» из старых сообщений: показываем главное меню
            await _render_cb(query, START_TEXT, start_kb())
        elif data == "s:how":
            await _render_cb(query, START_HOW_TEXT, _nav_kb("s:home"))
        elif data == "s:ex":
            await _render_cb(query, START_EXAMPLES_TEXT, _nav_kb("s:home"))
        elif data in ("s:subs", "s:pct"):
            text, kb = _screen_subs(uid)
            await _render_cb(query, text, kb)
        elif data == "s:pctg":
            text, kb = _screen_pctg(uid)
            await _render_cb(query, text, kb)
        elif data == "s:city":
            text, kb = _screen_city(uid)
            await _render_cb(query, text, kb)
        elif data == "s:citydef":
            store.user_city_ask_clear(uid)
            store.user_city_set(uid, config.DEFAULT_CITY)
            await _render_cb(
                query,
                f"📍 Город: <b>{esc(config.DEFAULT_CITY)}</b>.\n"
                "Учту его при сравнении доставки и сроков. Поменять можно "
                "кнопкой «📍 Город» в меню.",
                _nav_kb("s:home"),
                toast=f"Город: {config.DEFAULT_CITY}")
        elif data == "s:cityskip":
            store.user_city_ask_clear(uid)
            await _render_cb(
                query,
                "Хорошо, пока считаю город "
                f"«{esc(config.DEFAULT_CITY)}».\n"
                "Если понадобится, поменяй его кнопкой «📍 Город» в меню.",
                _nav_kb("s:home"))
        elif data == "s:cityedit":
            store.user_city_ask_clear(uid)
            _city_input_set(uid)
            await _render_cb(
                query,
                "📍 Пришли название города одним сообщением, например: "
                "Казань.",
                _nav_kb("s:city"))
        elif data == "s:tariff":
            await _render_cb(query, _tariff_text(uid),
                             await _tariff_screen_kb(query.bot))
        elif data == "s:unsuball":
            text, kb = _screen_unsuball(uid)
            await _render_cb(query, text, kb)
        elif data == "s:unsuball_yes":
            n = _remove_all_watches(uid)
            notice = (f"🗑 Убрал подписок: {n}." if n
                      else "Подписок нет — отписываться не от чего.")
            text, kb = _screen_subs(uid, notice=notice)
            await _render_cb(query, text, kb,
                             toast="Готово" if n else "Подписок нет")
        elif len(parts) >= 4 and parts[1] == "pctset":
            val = _parse_pct_arg(parts[-1])
            target = parts[2]
            lo = float(config.WATCH_DROP_PCT_MIN)
            hi = float(config.WATCH_DROP_PCT_MAX)
            if val is None:
                await query.answer(
                    f"Нужно число от {_fmt_pct(lo)} до {_fmt_pct(hi)}%",
                    show_alert=True)
                return
            if target == "g" and len(parts) == 4:
                store.user_drop_pct_set(uid, float(val))
                text, kb = _screen_pctg(uid)
                await _render_cb(query, text, kb,
                                 toast=f"Готово: {_fmt_pct(val)}%")
            elif target in _CB_PLAT_REV and len(parts) == 5:
                plat, ident = _CB_PLAT_REV[target], parts[3]
                changed = store.watch_drop_pct_set(uid, plat, ident,
                                                   float(val))
                if not changed:
                    text, kb = _screen_subs(uid,
                                            notice="Подписка не найдена.")
                    await _render_cb(query, text, kb,
                                     toast="Подписка не найдена")
                else:
                    res = _screen_sub(uid, plat, ident) or _screen_subs(uid)
                    await _render_cb(query, res[0], res[1],
                                     toast=f"Готово: {_fmt_pct(val)}%")
            else:
                await query.answer(_CB_STALE_TEXT, show_alert=True)
        elif len(parts) >= 3 and parts[1] == "pctrst":
            target = parts[2]
            if target == "g" and len(parts) == 3:
                store.user_drop_pct_set(uid, None)
                text, kb = _screen_pctg(uid)
                await _render_cb(
                    query, text, kb,
                    toast=f"Стандарт: {_fmt_pct(config.WATCH_DROP_PCT)}%")
            elif target in _CB_PLAT_REV and len(parts) == 4:
                plat, ident = _CB_PLAT_REV[target], parts[3]
                store.watch_drop_pct_set(uid, plat, ident, None)
                res = _screen_sub(uid, plat, ident) or _screen_subs(uid)
                await _render_cb(query, res[0], res[1],
                                 toast="Действует общий порог")
            else:
                await query.answer(_CB_STALE_TEXT, show_alert=True)
        elif len(parts) >= 3 and parts[1] == "pctown":
            target = parts[2]
            if target == "g" and len(parts) == 3:
                _pct_input_set(uid)
                await _render_cb(query, _pct_prompt("Общий порог"),
                                 _nav_kb("s:pctg"))
            elif target in _CB_PLAT_REV and len(parts) == 4:
                plat, ident = _CB_PLAT_REV[target], parts[3]
                _pct_input_set(uid, plat, ident)
                label = (f"Подписка {_PCT_PLATFORM_SHORT[plat]} "
                         f"{esc(ident)}")
                await _render_cb(query, _pct_prompt(label),
                                 _nav_kb(_sub_cb(plat, ident)))
            else:
                await query.answer(_CB_STALE_TEXT, show_alert=True)
        elif len(parts) == 4 and parts[1] == "target":
            target = parts[2]
            if target in _CB_PLAT_REV:
                plat, ident = _CB_PLAT_REV[target], parts[3]
                if not _find_watch_ref(uid, plat, ident):
                    text, kb = _screen_subs(uid,
                                            notice="Подписка не найдена.")
                    await _render_cb(query, text, kb, toast="Не найдено")
                else:
                    _target_input_set(uid, plat, ident)
                    label = (f"Подписка {_PCT_PLATFORM_SHORT[plat]} "
                             f"{esc(ident)}")
                    await _render_cb(query, _target_prompt(label),
                                     _nav_kb(_sub_cb(plat, ident)))
            else:
                await query.answer(_CB_STALE_TEXT, show_alert=True)
        elif len(parts) == 4 and parts[1] == "targetrst":
            target = parts[2]
            if target in _CB_PLAT_REV:
                plat, ident = _CB_PLAT_REV[target], parts[3]
                if not _find_watch_ref(uid, plat, ident):
                    text, kb = _screen_subs(uid,
                                            notice="Подписка не найдена.")
                    await _render_cb(query, text, kb, toast="Не найдено")
                else:
                    store.watch_target_set(uid, plat, ident, None)
                    res = _screen_sub(uid, plat, ident) or _screen_subs(uid)
                    await _render_cb(query, res[0], res[1],
                                     toast="Цель сброшена")
            else:
                await query.answer(_CB_STALE_TEXT, show_alert=True)
        elif len(parts) == 4 and parts[1] == "unsub":
            target = parts[2]
            if target in _CB_PLAT_REV:
                plat, ident = _CB_PLAT_REV[target], parts[3]
                try:
                    changed = _remove_watch_one(uid, plat, ident)
                except (TypeError, ValueError):
                    changed = 0
                note = ("🗑 Подписка убрана." if changed
                        else "Подписка не найдена.")
                text, kb = _screen_subs(uid, notice=note)
                await _render_cb(query, text, kb,
                                 toast="Убрал подписку" if changed
                                 else "Не найдено")
            else:
                await query.answer(_CB_STALE_TEXT, show_alert=True)
        elif len(parts) == 4 and parts[1] == "sub":
            target = parts[2]
            if target in _CB_PLAT_REV:
                plat, ident = _CB_PLAT_REV[target], parts[3]
                res = _screen_sub(uid, plat, ident)
                if res:
                    await _render_cb(query, res[0], res[1])
                else:
                    text, kb = _screen_subs(uid,
                                            notice="Подписка не найдена.")
                    await _render_cb(query, text, kb, toast="Не найдено")
            else:
                await query.answer(_CB_STALE_TEXT, show_alert=True)
        elif data == "s:invite":
            st = store.user_stats_get(uid)
            plus = int(getattr(config, "REF_BONUS_SLOTS", 1))
            link = _deep_link(getattr(query, "bot", None), f"ref_{uid}")
            lines = [
                "👥 <b>Пригласить друга</b>",
                "",
                "За каждого друга, который впервые сравнит товар, вы оба "
                f"получите +{plus} "
                f"{_plural_ru(plus, 'подписку', 'подписки', 'подписок')} "
                "в подарок — это слежение за ценой ещё одного товара.",
            ]
            if link:
                lines += ["", "Твоя ссылка:", f"<code>{esc(link)}</code>"]
            lines += [
                "",
                f"💰 Сэкономлено с ботом: <b>{money(st['saved_u'])}</b> "
                f"({st['save_count']} сравн.)",
                f"👥 Приглашено: {st['invites']} · начислено бонусов: "
                f"{st['invites_ok']} · бонусных подписок: "
                f"{st['bonus_slots']}",
            ]
            await _render_cb(query, "\n".join(lines), _nav_kb("s:home"))
        else:
            await query.answer(_CB_STALE_TEXT, show_alert=True)
    except Exception as e:  # noqa: BLE001 — кнопка не должна вешать бота
        log.warning("on_start_cb %s: %s", data, e)
        try:
            await query.answer("Не получилось — попробуй ещё раз",
                               show_alert=True)
        except Exception:  # noqa: BLE001
            pass


async def on_share_cb(query: CallbackQuery) -> None:
    """Кнопка «📤 Поделиться выгодой» (sh:<id>, 22.12.2026).

    Присылает автору готовый текст с ссылкой share_<id> — его можно
    переслать другу; получатель откроет бота с тем же сравнением."""
    data = query.data or ""
    uid = query.from_user.id
    try:
        sid = int(data.split(":", 1)[1].split("_", 1)[0])
    except (IndexError, ValueError):
        await query.answer("Ссылка устарела — пришли товар заново",
                           show_alert=True)
        return
    sh = store.share_get(sid)
    if not sh:
        await query.answer("Ссылка устарела", show_alert=True)
        return
    try:
        await query.answer("Готово — перешли другу")
    except Exception:  # noqa: BLE001
        pass
    qbot = getattr(query, "bot", None)
    link = _deep_link(qbot, f"share_{sid}")
    ref_link = _deep_link(qbot, f"ref_{uid}")
    pct = int(sh.get("pct") or 0)
    src_name = (sh.get("name") or "")[:70]
    lines = [
        "📤 <b>Поделиться выгодой</b>",
        "",
        f"Нашёл дешевле на <b>{pct}%</b>: "
        f"<b>{money(sh.get('best_price_u'))}</b> вместо "
        f"{money(sh.get('source_price_u'))} — «{esc(src_name)}».",
    ]
    if link:
        lines += ["", f"Проверь сам: <code>{esc(link)}</code>"]
    if ref_link:
        lines += [
            "",
            "А если хочешь получать такие находки — бот «Купи дешевле»:",
            f"<code>{esc(ref_link)}</code>",
        ]
    kb = None
    if link:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🔎 Открыть сравнение", url=link)]])
    msg = query.message
    if msg is not None and hasattr(msg, "answer"):
        await msg.answer("\n".join(lines), parse_mode=ParseMode.HTML,
                         reply_markup=kb, disable_web_page_preview=True)
    store.event_log(uid, "share", payload=str(sid))


async def on_share_compare_cb(query: CallbackQuery) -> None:
    """Кнопка «Сравнить этот товар» из приветствия по ссылке share_<id>."""
    data = query.data or ""
    uid = query.from_user.id
    try:
        sid = int(data.split(":", 1)[1].split("_", 1)[0])
    except (IndexError, ValueError):
        await query.answer("Ссылка устарела — пришли товар заново",
                           show_alert=True)
        return
    sh = store.share_get(sid)
    if not sh:
        await query.answer("Ссылка устарела", show_alert=True)
        return
    try:
        await query.answer("Сравниваю…")
    except Exception:  # noqa: BLE001
        pass
    msg = query.message
    if msg is None:
        return
    store.event_log(uid, "share_compare",
                    platform=sh.get("source_platform") or "",
                    payload=str(sid))
    await _send_compare(
        msg, sh.get("name") or "",
        source_platform=sh.get("source_platform") or None,
        source_price_u=sh.get("source_price_u"),
        source_url=sh.get("source_url") or "",
        echo_name=True, uid_override=uid)


# ---------------- P1/P2: фидбек, пересчёт, inline, vision ----------------

_FB_INPUT_KINDS = ("fb_help", "fb_nps", "feedback")
_FB_INPUT_TTL = 1800


def _feedback_input_take(uid: int) -> dict | None:
    """Забрать ожидание текста отзыва (с TTL); лишние виды не трогаем."""
    for kind in _FB_INPUT_KINDS:
        rec = store.pending_input_get(uid, kind)
        store.pending_input_clear(uid, kind)
        if rec and time.time() - float(rec.get("ts") or 0) <= _FB_INPUT_TTL:
            return {"kind": kind, **rec}
    return None


async def cmd_feedback(message: Message,
                       command: CommandObject | None = None) -> None:
    """23.12.2026: /feedback — свободный отзыв одним сообщением."""
    uid = message.from_user.id
    _pending_inputs_clear(uid)
    store.pending_input_set(uid, "feedback", "", "")
    # Волна C1 (P2-10): кнопка выхода, иначе единственный escape — /start.
    await message.answer(
        "💬 Напиши одним сообщением, что улучшить или что не так — "
        "передам в разбор. Например: «цены Ozon не совпали» или "
        "«хочу сравнивать по размеру».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ В меню", callback_data="s:home")]]))


async def _after_compare_survey(message: Message, uid: int | None) -> None:
    """Микро-опросы после ценности: 1-е сравнение (помогло?) и 3-е (NPS)."""
    if not uid or not growth.survey_enabled():
        return
    n = store.user_event_count(uid, "compare_ok")
    answer = getattr(message, "answer", None)
    if not callable(answer):
        return
    if n == 1 and store.user_event_count(uid, "survey_help") == 0:
        store.event_log(uid, "survey_help", payload="shown")
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="👍 Да, помогло", callback_data="sv:help:1"),
            InlineKeyboardButton(text="👎 Нет", callback_data="sv:help:0"),
        ]])
        await answer("Помогло найти дешевле? Один тап — и я учту.",
                     reply_markup=kb)
    elif n == 3 and store.user_event_count(uid, "survey_nps") == 0:
        store.event_log(uid, "survey_nps", payload="shown")
        nums = [InlineKeyboardButton(text=str(i),
                                     callback_data=f"sv:nps:{i}")
                for i in range(11)]
        rows = [nums[0:4], nums[4:8], nums[8:11]]
        await answer("Оцени от 0 до 10: насколько бот помогает экономить?",
                     reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def on_survey_cb(query: CallbackQuery) -> None:
    """Кнопки микро-опросов (sv:help:<0|1>, sv:nps:<0-10>, sv:fb:<kind>)."""
    data = query.data or ""
    parts = data.split(":")
    uid = query.from_user.id
    try:
        if len(parts) == 3 and parts[1] == "help" and parts[2] in ("0", "1"):
            if store.user_event_count(uid, "survey_help_ans") > 0:
                await query.answer("Уже отмечено — спасибо!")
                return
            val = int(parts[2])
            store.event_log(uid, "survey_help_ans", payload=str(val))
            fid = store.feedback_add_ext(
                uid, kind="help", score=val, source="after_compare",
                context_json={"step": "compare_ok_1"})
            store.event_log(uid, "feedback", payload=f"help:{val}:{fid}")
            await query.answer("Спасибо!" if val else "Спасибо, разберёмся")
            msg = query.message
            if val == 0 and msg is not None and hasattr(msg, "answer"):
                await msg.answer(
                    "Что пошло не так? Нажми кнопку и напиши одним "
                    "сообщением — поправим.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="✍️ Что не так",
                                             callback_data="sv:fb:help")]]))
            await _clear_survey_markup(msg)
            return
        if len(parts) == 3 and parts[1] == "nps" and parts[2].isdigit():
            sc = int(parts[2])
            if sc < 0 or sc > 10:
                await query.answer()
                return
            if store.user_event_count(uid, "survey_nps_ans") > 0:
                await query.answer("Уже отмечено — спасибо!")
                return
            store.event_log(uid, "survey_nps_ans", payload=str(sc))
            fid = store.feedback_add_ext(
                uid, kind="nps", score=sc, source="after_compare",
                context_json={"step": "compare_ok_3"})
            store.event_log(uid, "feedback", payload=f"nps:{sc}:{fid}")
            await query.answer("Спасибо! Оценка учтена.")
            await _clear_survey_markup(query.message)
            return
        if len(parts) == 3 and parts[1] == "fb":
            kind = "fb_help" if parts[2] == "help" else "feedback"
            store.pending_input_set(uid, kind, "", "")
            await query.answer("Жду сообщение")
            msg = query.message
            if msg is not None and hasattr(msg, "answer"):
                await msg.answer(
                    "Напиши одним сообщением, что не так или что улучшить — "
                    "передам в разбор.")
            return
        await query.answer("Кнопка устарела", show_alert=True)
    except Exception as e:  # noqa: BLE001
        log.warning("on_survey_cb %s: %s", data, e)
        try:
            await query.answer("Не получилось — попробуй ещё раз",
                               show_alert=True)
        except Exception:  # noqa: BLE001
            pass


async def _clear_survey_markup(msg) -> None:
    """Убрать кнопки sv:* из сообщения опроса (необязательно)."""
    try:
        kb = getattr(msg, "reply_markup", None)
        if kb is not None and getattr(kb, "inline_keyboard", None):
            rows = []
            for row in kb.inline_keyboard:
                nr = [b for b in row
                      if not (getattr(b, "callback_data", "") or "")
                      .startswith("sv:")]
                if nr:
                    rows.append(nr)
            await msg.edit_reply_markup(
                reply_markup=(InlineKeyboardMarkup(inline_keyboard=rows)
                              if rows else None))
    except Exception:  # noqa: BLE001
        pass


async def on_admin_fb_cb(query: CallbackQuery) -> None:
    """Кнопки дайджеста админа (afb:<task_id>:work|reject|backlog)."""
    uid = query.from_user.id
    if uid not in config.get_admin_ids():
        await query.answer("Только владельцу", show_alert=True)
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3:
        await query.answer()
        return
    try:
        tid = int(parts[1])
    except ValueError:
        await query.answer()
        return
    action = parts[2]
    smap = {"work": ("in_progress", "Взял в работу"),
            "reject": ("rejected", "Отклонено"),
            "backlog": ("backlog", "В бэклог")}
    if action not in smap:
        await query.answer()
        return
    status, toast = smap[action]
    task = store.feedback_task_get(tid)
    if not task:
        await query.answer("Задача устарела", show_alert=True)
        return
    store.feedback_task_update(tid, status=status)
    store.event_log(uid, "feedback_task_" + action, payload=str(tid))
    await query.answer(toast)
    try:
        await query.message.edit_text(
            (query.message.html_text or query.message.text or "")
            + f"\n\n✅ Решение владельца: {toast}",
            parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except Exception:  # noqa: BLE001
        try:
            await _clear_survey_markup(query.message)
        except Exception:  # noqa: BLE001
            pass


async def on_feedback_cb(query: CallbackQuery) -> None:
    """Кнопки 👍/👎/🤔 под сравнением (fb:<id>:same|other|unsure)."""
    data = query.data or ""
    parts = data.split(":")
    if len(parts) != 3:
        await query.answer("Оценка устарела — пришли товар заново",
                           show_alert=True)
        return
    try:
        fid = int(parts[1])
        verdict_v = parts[2]
    except (ValueError, IndexError):
        await query.answer("Оценка устарела — пришли товар заново",
                           show_alert=True)
        return
    rec = store.feedback_get(fid)
    if not rec:
        await query.answer("Оценка устарела", show_alert=True)
        return
    if rec.get("verdict"):
        await query.answer("Уже отмечено — спасибо!")
        return
    try:
        changed = store.feedback_set_verdict(fid, verdict_v,
                                             query.from_user.id)
    except Exception:  # noqa: BLE001
        changed = 0
    if not changed:
        await query.answer("Оценка устарела", show_alert=True)
        return
    try:
        if verdict_v in ("same", "other") and rec.get("name") \
                and rec.get("cand"):
            semantic.apply_feedback(rec["name"], rec["cand"], verdict_v)
    except Exception as e:  # noqa: BLE001
        log.info("feedback apply: %s", e)
    try:
        store.event_log(query.from_user.id, "feedback",
                        platform=rec.get("platform") or None,
                        payload=f"{verdict_v}:{fid}")
    except Exception:  # noqa: BLE001
        pass
    toast = {"same": "Спасибо! Запомнил: тот же товар.",
             "other": "Спасибо! Другой товар — больше не предложу.",
             "unsure": "Спасибо! Учту как спорный."}.get(
                 verdict_v, "Спасибо!")
    try:
        await query.answer(toast)
    except Exception:  # noqa: BLE001
        pass
    # Убираем кнопки оценки из клавиатуры этого сообщения.
    try:
        msg = query.message
        kb = getattr(msg, "reply_markup", None)
        if kb is not None and getattr(kb, "inline_keyboard", None):
            rows = []
            for row in kb.inline_keyboard:
                nr = [b for b in row
                      if not (getattr(b, "callback_data", "") or "")
                      .startswith("fb:")]
                if nr:
                    rows.append(nr)
            await msg.edit_reply_markup(
                reply_markup=(InlineKeyboardMarkup(inline_keyboard=rows)
                              if rows else None))
    except Exception:  # noqa: BLE001
        pass


async def on_compare_cb(query: CallbackQuery) -> None:
    """Кнопка «🔄 Пересчитать» (cmp:<tok>): повторный поиск без кэша."""
    tok = (query.data or "").split(":", 1)[-1]
    rec = _recompute_get(tok)
    if not rec:
        await query.answer("Расчёт устарел — пришли товар заново",
                           show_alert=True)
        return
    try:
        await query.answer("Пересчитываю без кэша…")
    except Exception:  # noqa: BLE001
        pass
    msg = query.message
    if msg is None:
        return
    uid = rec.get("uid_override")
    if uid is None:
        uid = query.from_user.id
    await _send_compare(
        msg, rec.get("name") or "",
        source_platform=rec.get("source_platform"),
        source_price_u=rec.get("source_price_u"),
        source_url=rec.get("source_url") or "",
        specs_text=rec.get("specs_text") or "",
        watch_cb=rec.get("watch_cb"),
        own_dup=rec.get("own_dup"),
        src_flags=rec.get("src_flags"),
        uid_override=uid,
        force_refresh=True)


async def on_search_retry_cb(query: CallbackQuery) -> None:
    """26.12.2026 (wave 37): кнопка «🔁 Повторить поиск» / «💰 Снять фильтр
    бюджета» (sb:<tok>) — повтор scenario_search по сохранённому запросу."""
    tok = (query.data or "").split(":", 1)[-1]
    rec = _search_retry_get(tok)
    if not rec:
        try:
            await query.answer("Запрос устарел — напиши товар заново",
                               show_alert=True)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        await query.answer("Ищу ещё раз…")
    except Exception:  # noqa: BLE001
        pass
    msg = query.message
    if msg is None:
        return
    await scenario_search(msg, rec.get("query") or "")


async def on_inline_query(query) -> None:
    """P1 inline-режим: @бот <название> — карточка-приглашение в любом чате."""
    from aiogram.types import (InlineQueryResultArticle,  # noqa: PLC0415
                               InputTextMessageContent)
    q = (query.query or "").strip()
    bot_u = _bot_username(getattr(query, "bot", None))
    link = f"https://t.me/{bot_u}" if bot_u else ""
    try:
        store.event_log(query.from_user.id, "inline_query",
                        payload=(q[:100] or "-"))
    except Exception:  # noqa: BLE001
        pass
    results = []
    if q:
        text = (f"🔎 «{q[:100]}» — проверь цены на WB, Ozon, Авито и "
                "Яндекс Маркете в боте «Купи дешевле»")
        if link:
            text += f": {link}"
        kb = None
        if link:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Открыть бота", url=link)]])
        results.append(InlineQueryResultArticle(
            id=secrets.token_hex(6),
            title=f"Сравнить «{q[:60]}»",
            description="Цены на WB, Ozon, Авито, Яндекс Маркете",
            input_message_content=InputTextMessageContent(
                message_text=text, disable_web_page_preview=True),
            reply_markup=kb))
    else:
        results.append(InlineQueryResultArticle(
            id="hint",
            title="Купи дешевле — сравнить цены",
            description="Напиши название товара, например: наушники AirPods",
            input_message_content=InputTextMessageContent(
                message_text="Проверь, не переплачиваешь ли: @%s"
                             % (bot_u or "kupl_deshevo_bot")),
        ))
    try:
        await query.answer(results, cache_time=30, is_personal=True)
    except Exception as e:  # noqa: BLE001
        log.info("inline answer: %s", e)


async def vision_extract_title(image_bytes: bytes) -> str | None:
    """P2 vision: название товара со скриншота через OpenAI-совместимый
    endpoint из конфига. Пусто/ошибка — None (graceful fallback)."""
    if not getattr(config, "VISION_ENABLED", False):
        return None
    url = getattr(config, "VISION_API_URL", "") or ""
    key = getattr(config, "VISION_API_KEY", "") or ""
    model = getattr(config, "VISION_MODEL", "") or ""
    if not url or not key or not model:
        return None
    if not image_bytes or len(image_bytes) > int(
            getattr(config, "VISION_MAX_BYTES", 5242880)):
        return None
    ext = _image_ext(image_bytes)
    mime = ("image/png" if ext == ".png"
            else ("image/webp" if ext == ".webp" else "image/jpeg"))
    data_url = ("data:" + mime + ";base64,"
                + base64.b64encode(image_bytes).decode("ascii"))
    body = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content":
             "Ты распознаёшь товар на скриншоте карточки. Верни ТОЛЬКО "
             "название товара (бренд, модель, ключевые характеристики) "
             "одной строкой, без цены и лишних слов."},
            {"role": "user", "content": [
                {"type": "text", "text":
                 "Какой товар на скриншоте? Верни название одной строкой."},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]},
        ],
    }
    try:
        async with CurlSession(
                impersonate="chrome",
                timeout=float(getattr(config, "VISION_TIMEOUT", 40))) as s:
            resp = await s.post(
                url, json=body,
                headers={"Authorization": f"Bearer {key}",
                         "Content-Type": "application/json"})
        if resp.status_code != 200:
            log.info("vision: HTTP %s", resp.status_code)
            return None
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        content = ((choice.get("message") or {}).get("content")
                   or choice.get("text") or "")
        if isinstance(content, list):
            content = " ".join(str(p.get("text") or "")
                               for p in content if isinstance(p, dict))
        title = re.sub(r"\s+", " ", str(content)).strip().strip('"«»')
        return title[:160] or None
    except Exception as e:  # noqa: BLE001
        log.info("vision: %s", type(e).__name__)
        return None


async def on_photo(message: Message) -> None:
    """P2: фото/скриншот → распознать товар и запустить сравнение."""
    _trace_reset()
    uid = message.from_user.id if message.from_user else None
    enabled = (getattr(config, "VISION_ENABLED", False)
               and bool(getattr(config, "VISION_API_URL", ""))
               and bool(getattr(config, "VISION_API_KEY", ""))
               and bool(getattr(config, "VISION_MODEL", "")))
    if not enabled:
        await message.answer(
            "📷 Поиск по скриншоту пока не включён. Пришли ссылку на товар, "
            "артикул WB или название текстом — сравню цены.",
            reply_markup=_nav_kb("s:home"))
        return
    data = b""
    try:
        photo = (message.photo or [])[-1]
        bio = await message.bot.download(photo.file_id,
                                         destination=io.BytesIO())
        data = bio.getvalue() if hasattr(bio, "getvalue") else bytes(bio or b"")
    except Exception as e:  # noqa: BLE001
        log.info("photo download: %s", type(e).__name__)
    title = await vision_extract_title(data) if data else None
    if not title:
        await message.answer(
            "😕 Не смог распознать товар на фото. Пришли ссылку на товар "
            "или название текстом — сравню цены.",
            reply_markup=_nav_kb("s:home"))
        return
    try:
        store.event_log(uid, "vision", payload=title[:100])
    except Exception:  # noqa: BLE001
        pass
    await message.answer(f"📷 На фото похоже на: «{esc(title[:80])}». "
                         "Сравниваю цены…", reply_markup=_nav_kb("s:home"))
    try:
        await _send_compare(message, title)
    except Exception as e:  # noqa: BLE001
        log.warning("vision compare: %s", e)
        await message.answer("Не получилось сравнить — попробуй прислать "
                             "название текстом.",
                             reply_markup=_nav_kb("s:home"))


async def cmd_price(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await message.answer(
            "Пришли артикул WB числом, например 734458915 — или ссылку на "
            "товар.", reply_markup=_nav_kb("s:home"))
        return
    nm = int(arg)
    card_data, _ = None, None
    try:
        card_data, _ = await wb_api.card(nm)
    except wb_api.WbError:
        pass
    price_u = _pick_price(nm, card_data)
    if not price_u:
        try:
            price_u = await find_live_price(nm, (card_data or {}).get("name"))
        except wb_api.WbError:
            pass
    if not price_u:
        cd = card_data or {}
        if cd.get("matchId") and cd.get("supplierId"):
            try:
                dup, _ = await wb_api.duplicates(cd["matchId"], nm, cd["supplierId"])
                price_u = (dup or {}).get("minimal_price")
            except wb_api.WbError:
                pass
    if not price_u:
        store.signal_refresh()
        await message.answer(
            f"Не вижу сейчас цену артикула {nm} — не могу взять её за базу. "
            "Попробуй через пару минут или сначала пришли ссылку на товар.",
            reply_markup=_nav_kb("s:home"))
        return
    ok_add, used, limit = _tariff_gate(message.from_user.id)
    if not ok_add:
        await _tariff_blocked_message(message, used, limit)
        return
    store.watch_add(message.from_user.id, nm, price_u)
    store.event_log(message.from_user.id, "watch_add", platform="wb")
    name = (card_data or {}).get("name") or f"Товар {nm}"
    pct, own = _watch_pct_info(message.from_user.id, "wb", nm)
    try:
        drop_u = int(round(int(price_u) * (100.0 - float(pct)) / 100.0))
        drop_txt = f" — это {money(drop_u)} или ниже"
    except (TypeError, ValueError):
        drop_txt = ""
    await message.answer(
        f"🔔 Подписал тебя на цену «{esc(name[:60])}». Сейчас цена: "
        f"<b>{money(price_u)}</b>.\n"
        f"Проверяю каждые {config.WATCH_INTERVAL_SEC // 60} минут. Напишу, "
        f"когда цена упадёт на {esc(_fmt_pct(pct))}%"
        f"{' (свой порог)' if own else ''}{drop_txt}. "
        "Изменить порог можно кнопкой ниже.",
        parse_mode=ParseMode.HTML, reply_markup=_after_watch_kb("wb", nm))


async def on_watch_cb(query: CallbackQuery) -> None:
    """Кнопка «🔔 Следить за ценой» на карточке товара."""
    try:
        nm = int(str(query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer(
            "Кнопка устарела. Пришли товар ещё раз.", show_alert=True)
        return
    card_data = None
    try:
        card_data, _ = await wb_api.card(nm)
    except wb_api.WbError:
        pass
    price_u = _pick_price(nm, card_data)
    if not price_u:
        try:
            price_u = await find_live_price(nm, (card_data or {}).get("name"))
        except wb_api.WbError:
            pass
    if not price_u:
        cd = card_data or {}
        if cd.get("matchId") and cd.get("supplierId"):
            try:
                dup, _ = await wb_api.duplicates(cd["matchId"], nm, cd["supplierId"])
                price_u = (dup or {}).get("minimal_price")
            except wb_api.WbError:
                pass
    if not price_u:
        await query.answer("Сейчас не вижу цену — попробуй через пару минут")
        return
    ok_add, used, limit = _tariff_gate(query.from_user.id)
    if not ok_add:
        await _tariff_blocked_cb(query, used, limit)
        return
    added = store.watch_add(query.from_user.id, nm, price_u)
    store.event_log(query.from_user.id, "watch_add", platform="wb")
    await query.answer("Уже в подписке" if not added else "Готово — сообщу при падении цены")
    title = (card_data or {}).get("name") or f"Товар {nm}"
    pct, own = _watch_pct_info(query.from_user.id, "wb", nm)
    await query.message.answer(  # отдельное подтверждение, чтоб кнопку не трогать
        _watch_confirm_text(title, "", price_u, pct, own),
        parse_mode=ParseMode.HTML, reply_markup=_after_watch_kb("wb", nm))


async def on_ozon_watch_cb(query: CallbackQuery) -> None:
    """Кнопка «🔔 Следить за ценой» на карточке Ozon."""
    try:
        sku = int(str(query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer(
            "Кнопка устарела. Пришли товар ещё раз.", show_alert=True)
        return
    card_data = None
    try:
        card_data = await ozon_api.card(sku)
    except ozon_api.OzonError:
        pass
    price_u = ((card_data or {}).get("price_u")
               or (card_data or {}).get("card_price_u"))
    if not price_u:
        await query.answer("Сейчас не вижу цену — попробуй через пару минут")
        return
    ok_add, used, limit = _tariff_gate(query.from_user.id)
    if not ok_add:
        await _tariff_blocked_cb(query, used, limit)
        return
    added = store.ozon_watch_add(query.from_user.id, sku, price_u)
    store.event_log(query.from_user.id, "watch_add", platform="ozon")
    await query.answer("Уже в подписке" if not added else "Готово — сообщу при падении цены")
    title = (card_data or {}).get("name") or f"Ozon {sku}"
    pct, own = _watch_pct_info(query.from_user.id, "ozon", sku)
    await query.message.answer(
        _watch_confirm_text(title, " на Ozon", price_u, pct, own),
        parse_mode=ParseMode.HTML, reply_markup=_after_watch_kb("ozon", sku))


async def on_avito_watch_cb(query: CallbackQuery) -> None:
    """Кнопка «🔔 Следить за ценой» на карточке Авито."""
    try:
        item_id = int(str(query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.answer(
            "Кнопка устарела. Пришли товар ещё раз.", show_alert=True)
        return
    url = store.avito_link_get(item_id)
    if not url:
        await query.answer("Не нашёл ссылку — пришли объявление ещё раз")
        return
    it = None
    try:
        it = await avito_api.item(url, force=True)
    except avito_api.AvitoError:
        pass
    price_u = (it or {}).get("price_u")
    if not price_u:
        await query.answer("Сейчас не вижу цену — попробуй через пару минут")
        return
    ok_add, used, limit = _tariff_gate(query.from_user.id)
    if not ok_add:
        await _tariff_blocked_cb(query, used, limit)
        return
    added = store.avito_watch_add(query.from_user.id, item_id, url, price_u)
    store.event_log(query.from_user.id, "watch_add", platform="avito")
    await query.answer("Уже в подписке" if not added else "Готово — сообщу при падении цены")
    title = (it or {}).get("title") or f"Авито {item_id}"
    pct, own = _watch_pct_info(query.from_user.id, "avito", item_id)
    await query.message.answer(
        _watch_confirm_text(title, " на Авито", price_u, pct, own),
        parse_mode=ParseMode.HTML,
        reply_markup=_after_watch_kb("avito", item_id))


async def on_yandex_watch_cb(query: CallbackQuery) -> None:
    """Кнопка «🔔 Следить за ценой» на карточке Яндекс Маркета."""
    item_id = query.data.split(":", 1)[1]
    url = store.yandex_link_get(item_id)
    if not url:
        await query.answer("Не нашёл ссылку — пришли карточку ещё раз")
        return
    it = None
    try:
        it = await yandex_api.item(url, force=True)
    except yandex_api.YandexError:
        pass
    price_u = (it or {}).get("price_u")
    if not price_u:
        await query.answer("Сейчас не вижу цену — попробуй через пару минут")
        return
    ok_add, used, limit = _tariff_gate(query.from_user.id)
    if not ok_add:
        await _tariff_blocked_cb(query, used, limit)
        return
    added = store.yandex_watch_add(query.from_user.id, item_id, url, price_u)
    store.event_log(query.from_user.id, "watch_add", platform="yandex")
    await query.answer("Уже в подписке" if not added else "Готово — сообщу при падении цены")
    title = (it or {}).get("title") or f"Яндекс {item_id}"
    pct, own = _watch_pct_info(query.from_user.id, "yandex", item_id)
    await query.message.answer(
        _watch_confirm_text(title, " на Яндекс Маркете", price_u, pct, own),
        parse_mode=ParseMode.HTML,
        reply_markup=_after_watch_kb("yandex", item_id))


# ---------------- кросс-платформенное сравнение ----------------

# Нормализация кодов площадок → ключи cross.offers: исходная карточка
# приходит в сравнение под ключом wb/ozon/yandex/avito (исторические коды
# «oz»/«ym»/«av» из старых кнопок «Где ещё дешевле»).
CMP_PLATFORMS = {"wb": "wb", "oz": "ozon", "ym": "yandex", "av": "avito"}


def _unit_price_note(title: str, price_u: int | None) -> str:
    """Подсказка цены за шт/л/кг рядом с ценой оффера (22.12.2026)."""
    up = cross.unit_price(title or "", price_u)
    if not up:
        return ""
    unit, val = up
    if not val or val <= 0:
        return ""
    return f" · {money(int(round(val)))}/{esc(unit)}"


def _compare_kb(offers: list[dict], best: dict | None,
                watch_cb: str | None, source_url: str = "",
                source_label: str = "", src_key: str = "",
                share_cb: str | None = None,
                fb_id: int | None = None,
                recompute_cb: str | None = None,
                url_map: dict[str, str] | None = None) -> InlineKeyboardMarkup | None:
    """Кнопки ПОД ПОСЛЕДНИМ ПОСТОМ сценария (сообщение сравнения): следить
    за ценой исходной карточки + поделиться выгодой + купить на площадке
    лучшего предложения и на следующей дешёвой площадке (решение владельца
    13.12.2026: «купить на авито + купить на одной из платформ где дешевле»).

    17.12.2026: для исходной площадки кнопка ведёт на карточку пользователя
    (source_url), а не на первый попавшийся SKU того же цвета/варианта."""
    rows: list[list[InlineKeyboardButton]] = []
    if watch_cb:
        rows.append([InlineKeyboardButton(text="🔔 Следить за ценой",
                                          callback_data=watch_cb)])
    if share_cb:
        rows.append([InlineKeyboardButton(text="📤 Поделиться выгодой",
                                          callback_data=share_cb)])
    if fb_id:
        rows.append([
            InlineKeyboardButton(text="👍 Тот же",
                                 callback_data=f"fb:{fb_id}:same"),
            InlineKeyboardButton(text="👎 Другой",
                                 callback_data=f"fb:{fb_id}:other"),
            InlineKeyboardButton(text="🤔 Не уверен",
                                 callback_data=f"fb:{fb_id}:unsure"),
        ])
    buys: list[dict] = []
    if best is not None:
        buys.append(best)
    elif offers:
        buys.append(offers[0])
    for o in offers:
        if len(buys) >= 2:
            break
        if all(o is not b for b in buys) and o.get("url"):
            buys.append(o)
    for o in buys:
        u = o.get("url") or ""
        if src_key and o.get("platform") == src_key and source_url:
            u = source_url
        if url_map and u in url_map:
            u = url_map[u]
        if u:
            rows.append([InlineKeyboardButton(
                text=f"🛒 Купить на {o['label']}", url=u)])
    if not buys and source_url:
        u = (url_map or {}).get(source_url) or source_url
        rows.append([InlineKeyboardButton(
            text=f"🛒 Купить на {source_label}", url=u)])
    if recompute_cb:
        rows.append([InlineKeyboardButton(text="🔄 Пересчитать",
                                          callback_data=recompute_cb)])
    ch_url = _channel_url()
    if ch_url:
        rows.append([InlineKeyboardButton(text="📣 Канал с находками",
                                          url=ch_url)])
    rows.append(_nav_row("s:home"))
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _ym_link(url: str, title: str = "",
                   log_event: bool = False) -> tuple[str, str]:
    """23.12.2026: (href, маркировка рекламы) Яндекс Маркета или исходный URL.

    Реферальная ссылка API Дистрибуции (ym_partner): ведёт на ТУ ЖЕ карточку
    Маркета с атрибуцией clid/erid. Выключено флагом YM_PARTNER_ENABLED; при
    ошибке/429/таймауте — исходный URL (бот не падает).
    23.12.2026 (решение владельца): строку рекламной маркировки в сообщениях
    не выводим (второй элемент кортежа — всегда пустая строка).
    """
    url = (url or "").strip()
    if not url or not ym_partner.enabled() or not ym_partner.is_market_url(url):
        return url, ""
    try:
        rec = await ym_partner.partner_for(url, title)
    except Exception:
        rec = None
    if not rec or not rec.get("url"):
        return url, ""
    if log_event:
        try:
            store.event_log(None, "partner_link_replaced", platform="yandex")
        except Exception:
            pass
    # 23.12.2026 (решение владельца): строку рекламной маркировки в сообщениях
    # не выводим; ERID остаётся в самой реферальной ссылке (параметр erid).
    return rec["url"], ""


async def _partner_link(o: dict, title: str, log_event: bool = False,
                        platform: str = "") -> tuple[str, str]:
    """(href, маркировка рекламы): партнёрская ссылка ТакПродама или исходная.

    Волна 5В (денежная зона, решение владельца 16.12.2026): подменяем ссылку
    ТОЛЬКО когда партнёрский каталог подтвердил тот же товар (ядро названия
    из волн 5D–5F + допуск цены). Исходную карточку пользователя, офферы с
    флагом «другой товар/не подтверждён/подозрительно дешево» не трогаем.
    Цену сравнения не меняем. Награду покупателю не показываем; legal_text
    маркировки «Реклама» — требование закона, а не раскрытие дохода.
    platform — площадка родительского оффера: у элементов top её нет в словаре.

    23.12.2026: Яндекс Маркет — отдельный канал (ym_partner): API оборачивает
    ровно переданный URL карточки (подмены товара нет), поэтому флаги оффера
    не блокируют атрибуцию; маркировка в текст не выводится (решение владельца).
    """
    url = (o or {}).get("url") or ""
    if not url:
        return url, ""
    unit = o if o.get("platform") else dict(o, platform=platform)
    if (unit.get("platform") or "").lower() == "yandex":
        return await _ym_link(url, title, log_event=log_event)
    if o.get("is_source") or o.get("mismatch") \
            or o.get("unverified") or o.get("suspicious"):
        return url, ""
    if not takprodam.enabled():
        return url, ""
    try:
        p = await takprodam.partner_for(unit, title)
    except Exception:
        p = None
    if not p or not p.get("tracking_link"):
        return url, ""
    if log_event:
        try:
            store.event_log(None, "partner_link_replaced",
                            platform=(unit.get("platform") or None))
        except Exception:
            pass
    return p["tracking_link"], (p.get("legal_text") or "")


async def _send_compare(message, name: str,
                        source_platform: str | None = None,
                        source_price_u: int | None = None,
                        source_url: str = "",
                        specs_text: str = "",
                        echo_name: bool = False,
                        watch_cb: str | None = None,
                        own_dup: dict | None = None,
                        src_flags: list[str] | None = None,
                        uid_override: int | None = None,
                        force_refresh: bool = False) -> None:
    t_all = time.monotonic()
    verdict.clear_review_flags()
    src_key = CMP_PLATFORMS.get(source_platform or "", source_platform)
    src_label = {"wb": "Wildberries", "ozon": "Ozon", "avito": "Авито",
                 "yandex": "Яндекс Маркет"}.get(src_key or "", "")
    uid = (uid_override if uid_override is not None
           else getattr(message.from_user, "id", None))
    ab_var = semantic.ab_variant(uid) if uid is not None else "A"
    # 22.12.2026 (P0 скорость): быстрый rule-чек до LLM и поиска — отказ по
    # правилам мгновенный. Исключение (P0 точность): если LLM ранее уверенно
    # (>= SEMANTIC_CONFLICT_MIN) сказала «product», одно правило не отказывает
    # — спорный случай идёт в сравнение/LLM-проверку кандидатов.
    rule_acc = cross.is_source_accessory(name)
    rule_rep = cross.is_replica(name)
    # Волна D win2: порог из feedback-калибровки (semantic.get_threshold),
    # getattr-default как fallback — раньше get_threshold не имел ни одного
    # вызова: цикл calibrate_thresholds писал, но никто не читал.
    conflict_min = semantic.get_threshold(
        "conflict_min", float(getattr(config, "SEMANTIC_CONFLICT_MIN", 0.85)))
    peek = None
    if getattr(config, "SEMANTIC_ENABLED", True):
        try:
            peek = semantic.peek_source_kind(name)
        except Exception:  # noqa: BLE001
            peek = None
    conflict = bool(rule_acc and peek and peek.get("kind") == "product"
                    and float(peek.get("conf") or 0.0) >= conflict_min)
    eff_rule_acc = bool(rule_acc and not conflict)
    if eff_rule_acc:
        _trace_reject(
            "accessory", source="rule", rule_acc=True, sem_acc=False,
            sem_kind=(peek or {}).get("kind"),
            sem_conf=float((peek or {}).get("conf") or 0.0),
            sem_min=float(semantic.get_threshold(
                "acc_add_min", float(getattr(config, "SEMANTIC_ACC_ADD_MIN", 0.85))))
        )
        _trace_stage("rule", time.monotonic() - t_all)
        _trace_stage("total", time.monotonic() - t_all)
        _timing_save(uid)
        # Статистика сравнения пишется и для отказов (чтобы /stats не терял
        # попытки), поэтому событие логируется ДО раннего возврата.
        store.event_log(uid, "compare", platform=src_key)
        await message.answer(
            f"😕 «{esc(name[:70])}» — это не сам товар (аксессуар, запчасть, "
            "картина или значок). Сравниваю только целые товары.",
            reply_markup=_nav_kb("s:home"))
        return
    if rule_rep:
        _trace_reject("replica", source="rule", rule_rep=True, sem_rep=False,
                      sem_kind=(peek or {}).get("kind"),
                      sem_conf=float((peek or {}).get("conf") or 0.0))
        _trace_stage("rule", time.monotonic() - t_all)
        _trace_stage("total", time.monotonic() - t_all)
        _timing_save(uid)
        store.event_log(uid, "compare", platform=src_key)
        await message.answer(
            f"😕 «{esc(name[:70])}» — реплика или «по мотивам»: это не оригинал. "
            "Сравниваю только оригинальные товары — у копий другая цена, "
            "комплектация и качество, подбирать к ним аналоги оригинала "
            "некорректно.", reply_markup=_nav_kb("s:home"))
        return
    if conflict:
        get_trace()["conflict"] = {
            "rule_acc": True, "sem_kind": peek.get("kind"),
            "sem_conf": float(peek.get("conf") or 0.0),
            "min": conflict_min, "action": "llm_check"}
    # 26.12.2026 (wave 37): «пустого экрана не бывает» — статус-якорь
    # сравнения правится по стадиям (счётчики площадок, деградация, LLM-стадии);
    # результат — отдельное сообщение со своей клавиатурой.
    progress_on = bool(getattr(config, "PROGRESS_ENABLED", True))
    if echo_name:
        status_text = (f"🔀 Ищу «{esc(name[:70])}» на WB, Ozon, Авито и "
                       f"Яндекс Маркете. Обычно это до минуты…")
    else:
        # После карточки название уже показано под фото — не дублируем его.
        status_text = ("🔎 Ищу на WB, Ozon, Авито и Яндекс Маркете. "
                       "Обычно это до минуты…")
    status_msg = await message.answer(status_text,
                                      reply_markup=_nav_kb("s:home"))
    st = _StatusEdit(message, status_msg, status_text)
    prog = _ProgressState(status_text) if progress_on else None
    # Heartbeat молчит, пока нет новых данных; slow_line=None — стартовый
    # текст уже обещает «до минуты».
    hb = (_heartbeat(st, prog.text, slow_line=None)
          if progress_on else None)
    source = None
    if src_key and source_price_u:
        source = {"platform": src_key, "price_u": source_price_u,
                  "url": source_url or "", "title": name,
                  "params": specs_text or ""}
    # 22.12.2026 (P0 скорость): семантика и поиск по площадкам идут
    # параллельно (раньше LLM-классификация блокировала старт поиска).
    sem_res = None
    sem_elapsed = 0.0
    offers_elapsed = 0.0
    offers_meta: dict = {}
    city = store.user_city_get(uid) if uid else None

    async def _sem_job() -> None:
        nonlocal sem_res, sem_elapsed
        st = time.monotonic()
        try:
            if getattr(config, "SEMANTIC_ENABLED", True):
                if ab_var == "A":
                    sem_res = await semantic.source_kind(name)
                else:
                    sem_res = await semantic.source_kind(name,
                                                         variant=ab_var)
        except Exception:  # noqa: BLE001
            sem_res = None
        finally:
            sem_elapsed = time.monotonic() - st

    async def _offers_job():
        nonlocal offers_elapsed
        st = time.monotonic()
        try:
            return await cross.offers(
                name, source, city=city, use_cache=True,
                force=bool(force_refresh), meta=offers_meta)
        finally:
            offers_elapsed = time.monotonic() - st

    if getattr(config, "SEMANTIC_ENABLED", True):
        _res = await asyncio.gather(_sem_job(), _offers_job(),
                                    return_exceptions=True)
        offers_res = _res[1]
    else:
        try:
            offers_res = await _offers_job()
        except BaseException as e:  # noqa: BLE001
            offers_res = e
    _trace_stage("semantic", sem_elapsed)
    _trace_stage("offers", offers_elapsed)
    if isinstance(offers_res, cross.Refusal):
        _cancel_task(hb)
        _trace_stage("total", time.monotonic() - t_all)
        _timing_save(uid)
        store.event_log(uid, "compare", platform=src_key)
        await message.answer(f"😕 «{esc(name[:70])}» — {offers_res}",
                             reply_markup=_nav_kb("s:home"))
        return
    if isinstance(offers_res, BaseException):
        _cancel_task(hb)
        raise offers_res
    offers = offers_res
    _degraded = list(offers_meta.get("degraded") or [])
    # 26.12.2026 (wave 37): счётчики площадок в статус-якоре — только из
    # реальных возвратов cross.offers (count) и meta["degraded"]; сигнатуры
    # cross.py не меняем.
    if progress_on and prog is not None:
        _cnt: dict = {}
        for o in offers or []:
            _cnt[(o.get("platform") or "").lower()] = int(o.get("count") or 0)
        for _p in _PLATFORM_ORDER:
            if _p in _degraded:
                prog.platform(_p, 0, True)
            elif _cnt.get(_p):
                prog.platform(_p, _cnt[_p], False)
        await st.set(prog.text())
    if _degraded:
        get_trace()["degraded"] = _degraded
        try:
            store.event_log(uid, "compare_degraded", platform=src_key,
                            payload=",".join(_degraded)[:100])
        except Exception:  # noqa: BLE001
            pass
    # 17.12.2026: семантика уточняет, что это — самостоятельный товар,
    # аксессуар/деталь или реплика; при недоступности LLM работают правила.
    # 22.12.2026: конфликт rule_acc vs cached product >= порога уже снят выше
    # (conflict=True → продолжаем сравнение и LLM-проверку кандидатов).
    sem = sem_res or (peek if conflict else None)
    sem_k = (sem or {}).get("kind")
    sem_c = float((sem or {}).get("conf") or 0.0)
    # Волна D win2: ACC_ADD_MIN через калибровку (get_threshold), fallback — getattr.
    sem_acc = (sem_k == "accessory" and sem_c >= semantic.get_threshold(
        "acc_add_min", float(getattr(config, "SEMANTIC_ACC_ADD_MIN", 0.85))))
    is_acc = eff_rule_acc or sem_acc
    sem_rep = (sem_k == "replica" and sem_c >= 0.7)
    is_rep = rule_rep or sem_rep
    if is_acc:
        _cancel_task(hb)
        _trace_reject(
            "accessory",
            source=("both" if (eff_rule_acc and sem_acc)
                    else ("rule" if eff_rule_acc else "semantic")),
            rule_acc=bool(eff_rule_acc), sem_acc=bool(sem_acc),
            sem_kind=sem_k, sem_conf=sem_c,
            sem_min=float(semantic.get_threshold(
                "acc_add_min", float(getattr(config, "SEMANTIC_ACC_ADD_MIN", 0.85))))
        )
        _trace_stage("total", time.monotonic() - t_all)
        _timing_save(uid)
        store.event_log(uid, "compare", platform=src_key)
        await message.answer(
            f"😕 «{esc(name[:70])}» — это не сам товар (аксессуар, запчасть, "
            "картина или значок). Сравниваю только целые товары.",
            reply_markup=_nav_kb("s:home"))
        return
    if is_rep:
        _cancel_task(hb)
        _trace_reject(
            "replica",
            source=("both" if (rule_rep and sem_rep)
                    else ("rule" if rule_rep else "semantic")),
            rule_rep=bool(rule_rep), sem_rep=bool(sem_rep),
            sem_kind=sem_k, sem_conf=sem_c)
        _trace_stage("total", time.monotonic() - t_all)
        _timing_save(uid)
        store.event_log(uid, "compare", platform=src_key)
        await message.answer(
            f"😕 «{esc(name[:70])}» — реплика или «по мотивам»: это не оригинал. "
            "Сравниваю только оригинальные товары — у копий другая цена, "
            "комплектация и качество, подбирать к ним аналоги оригинала "
            "некорректно.", reply_markup=_nav_kb("s:home"))
        return
    head: list[str] = ["🔍 " + cross.spec_line(name, specs_text or "",
                                                 cross.matching_warnings())]
    if _degraded:
        _pnames = {"wb": "Wildberries", "ozon": "Ozon", "avito": "Авито",
                   "yandex": "Яндекс Маркет"}
        # S3-UI (22.12.2026): meta["stale"] из S1 cross.py — сравнение
        # собрано из кэша, площадка не отвечает.
        _stale_note = (" (некоторые площадки не ответили)"
                       if offers_meta.get("stale") else "")
        head.append("⚠️ Не ответили: " + ", ".join(
            _pnames.get(x, x) for x in _degraded)
            + " — сравнение по остальным площадкам." + _stale_note)
    best: dict | None = None
    eff_best: dict | None = None  # для кнопок: дубликат из карточки тоже кандидат
    ym_map: dict[str, str] = {}  # исходный URL Яндекс Маркета → реферальный
    t_verdict = time.monotonic()
    if offers:
        # 17.12.2026: аномалии по своей накопленной истории цен (считаем до
        # записи текущих наблюдений, чтобы не влиять на сами себя).
        _hist: dict = {}
        try:
            _ck = semantic.concept_key(name)
            for _pl in {o.get("platform") or "" for o in offers}:
                _hist[_pl] = store.price_obs_stats(
                    _ck, _pl, days=int(getattr(config, "PRICE_HIST_DAYS", 90)))
        except Exception:  # noqa: BLE001
            _hist = {}
        for o in offers:
            _h = _hist.get(o.get("platform") or "") or {}
            _p = o.get("price_u")
            if (not o.get("is_source") and _p and _h.get("n", 0) >= int(
                    getattr(config, "PRICE_HIST_MIN_N", 5))
                    and _h.get("median") and _p * 2 < _h["median"]):
                o["suspicious"] = True
        # 17.12.2026: аномально дешёвые лоты (дешевле source_price * порог)
        # помечаем «подозрительно дешево» — защита от фейк-лотов и аксессуаров
        # (OnePlus 15 за 80 622 ₽ vs «тот же товар» за 7 261 ₽ на WB).
        if source_price_u and source_price_u > 0:
            ratio = float(getattr(config, "SUSPICIOUS_VS_SOURCE_RATIO", 0.5))
            for o in offers:
                p = o.get("price_u")
                if p and p < source_price_u * ratio:
                    o["suspicious"] = True
                for t in o.get("top") or []:
                    tp = t.get("price_u")
                    if tp and tp < source_price_u * ratio and not t.get("is_source"):
                        t["suspicious"] = True
        # Площадка без единой цены (все офферы с price_u=None) — в конец.
        offers = sorted(
            offers, key=lambda o: (o["price_u"] is None, o["price_u"] or 0))
        # LLM-проверка ВСЕХ выводимых предложений (топ по площадкам, кроме
        # исходной карточки): действительно ли это тот же товар (не
        # аксессуар/другая модель/реплика). По-прежнему один батч-запрос.
        to_check: list[tuple[int, int]] = []
        cands: list[dict] = []
        for i, o in enumerate(offers):
            top = o.get("top") or []
            if top:
                for j, t in enumerate(top):
                    if not t.get("is_source") and t.get("title"):
                        to_check.append((i, j))
                        cands.append({**t, "label": o["label"]})
            elif not o.get("is_source") and o.get("title"):
                to_check.append((i, -1))
                cands.append(o)
        has_model = bool(cross.model_tokens(name))
        if cands:
            # 17.12.2026: семантический слой — память решений + оценка по
            # извлечённым полям карточек; спорные пары уходят в прежний
            # match_check, а его вердикты тоже запоминаются.
            # P2 (22.12.2026): LLM-ревью — только для рискованных ответов;
            # флаги риска выставляем заранее (кросс-площадка, скидка, no-name,
            # конфликт rule/semantic), артефакты проверяются всегда.
            try:
                verdict.clear_review_flags()
                if len(offers) > 1:
                    verdict.set_review_flags("cross")
                if conflict:
                    verdict.set_review_flags("conflict")
                if source_price_u:
                    for _o in offers:
                        _pp = _o.get("price_u")
                        if _pp and int(_pp) < int(source_price_u):
                            _dp = (int(source_price_u) - int(_pp)) * 100.0 / int(source_price_u)
                            if _dp > float(getattr(
                                    config, "REVIEW_RISK_DISCOUNT_PCT", 30)):
                                verdict.set_review_flags("discount")
                                break
                best_pre = next((o for o in offers
                                 if not o.get("suspicious")
                                 and not o.get("mismatch")
                                 and not o.get("unverified")), None)
                if best_pre and best_pre.get("title") and (
                        semantic.identity_unconfirmed(
                            name, best_pre.get("title") or "")):
                    verdict.set_review_flags("no-name")
            except Exception:  # noqa: BLE001
                pass
            if progress_on and prog is not None:
                prog.stage("🧐 Проверяю, тот ли это товар…")
                await st.set(prog.text())
            if ab_var == "A":
                checked = await semantic.check_candidates(
                    name, cands, specs_text or "",
                    fallback=verdict.match_check)
            else:
                checked = await semantic.check_candidates(
                    name, cands, specs_text or "",
                    fallback=verdict.match_check, variant=ab_var)
            for k, (i, j) in enumerate(to_check):
                if checked[k] is True:
                    tgt = offers[i]["top"][j] if j >= 0 else offers[i]
                    tgt["match_ok"] = True
                elif checked[k] is False:
                    if j >= 0:
                        offers[i]["top"][j]["mismatch"] = True
                    else:
                        offers[i]["mismatch"] = True
                elif checked[k] is None and not has_model:
                    # Без модели детерминированных зацепок мало: «не знаю» от
                    # LLM не должно попадать в пул 🏆 (кейс 12.12.2026:
                    # «вообще другие товары находит»).
                    if j >= 0:
                        offers[i]["top"][j]["unverified"] = True
                    else:
                        offers[i]["unverified"] = True
        # Флаг площадки — по её лучшему предложению: влияет на 🏆 и экономию.
        for o in offers:
            top = o.get("top") or []
            if top and top[0].get("mismatch"):
                o["mismatch"] = True
            elif top and top[0].get("unverified"):
                o["unverified"] = True
            if top and top[0].get("match_ok"):
                o["match_ok"] = True
        # 17.12.2026 (прогон 300): дубликат из карточки («дешевле у другого
        # продавца» той же площадки) — подтверждённый факт из карточки;
        # соответствующий оффер поиска не должен одновременно висеть в
        # «подозрительно дешево / не подтверждён / другой товар».
        if own_dup and own_dup.get("price_u"):
            _op = int(own_dup["price_u"])
            _opl = own_dup.get("platform") or ""
            for o in offers:
                if o.get("platform") != _opl:
                    continue
                if o.get("price_u") == _op:
                    for f in ("suspicious", "mismatch", "unverified"):
                        o[f] = False
                    o["own_dup"] = True
                for t in o.get("top") or []:
                    if t.get("price_u") == _op:
                        for f in ("suspicious", "mismatch", "unverified"):
                            t[f] = False
                        t["match_ok"] = True
        best = next((o for o in offers
                     if not o.get("suspicious") and not o.get("mismatch")
                     and not o.get("unverified")), None)
        eff_best = best
        own_p = (own_dup or {}).get("price_u")
        if own_p and source_price_u and int(own_p) < source_price_u \
                and (eff_best is None or int(own_p) < eff_best["price_u"]):
            eff_best = {"label": (own_dup or {}).get("label") or src_label,
                        "platform": src_key or "", "price_u": int(own_p),
                        "url": source_url or "", "own_dup": True}
        # 23.12.2026: реферальные ссылки Яндекс Маркета (ym_partner) — заранее
        # и параллельно (в пределах лимита API кэш уже тёплый), чтобы цикл
        # рендера и кнопки «Купить» получили короткие ссылки с атрибуцией;
        # при ошибке/выключенном флаге остаётся исходный URL.
        if ym_partner.enabled():
            _ym_urls: list[str] = []
            for _o in offers:
                if (_o.get("platform") or "").lower() != "yandex":
                    continue
                _u = _o.get("url") or ""
                if src_key == "yandex" and _o.get("is_source") and source_url:
                    _u = source_url
                if _u and _u not in _ym_urls:
                    _ym_urls.append(_u)
                for _t in (_o.get("top") or []):
                    _tu = (_t or {}).get("url") or ""
                    if _tu and _tu not in _ym_urls:
                        _ym_urls.append(_tu)
            if src_key == "yandex" and source_url \
                    and source_url not in _ym_urls:
                _ym_urls.append(source_url)
            if _ym_urls:
                _ym_res = await asyncio.gather(
                    *[_ym_link(u, name) for u in _ym_urls],
                    return_exceptions=True)
                for _u, _r in zip(_ym_urls, _ym_res):
                    if isinstance(_r, tuple) and len(_r) == 2 and _r[0]:
                        ym_map[_u] = _r[0]
        head.append("Где дешевле (🏆 — лучшая цена без подозрений):")
        av_small = verdict.avito_small_saving(best, source_price_u)
        for o in offers:
            mark = (" 🏆" if (o is best and not av_small
                              and not (eff_best or {}).get("own_dup")) else "")
            src = ""
            if o.get("is_source"):
                src = " · исходная карточка"
            extra = ""
            if o.get("suspicious"):
                extra = _suspicious_note(o)
            elif o.get("median_u") and o["median_u"] != o["price_u"]:
                extra = f" (медиана {money(o['median_u'])})"
            if o.get("mismatch"):
                extra += " ⚠️ возможно, другой товар"
            elif o.get("unverified"):
                extra += " ⚠️ не подтверждён как тот же товар"
            # волна 5В: партнёрская ссылка вместо обычной (только если тот же
            # товар подтверждён) + отдельная строка маркировки рекламы
            href, ad = await _partner_link(o, name, log_event=True)
            link = (f"<a href=\"{href}\">открыть</a> " if href else "")
            price_txt = (money(o["price_u"]) if o["price_u"] is not None
                         else "цена не указана")
            unit_txt = _unit_price_note(o.get("title") or "", o.get("price_u"))
            head.append(f"• {o['label']}: <b>{price_txt}</b>{unit_txt}{mark} — "
                        f"{link}(найдено {o.get('count', 0)}){extra}{src}")
            if ad:
                head.append(f"   <i>{esc(ad)}</i>")
            # 2-е и 3-е предложения площадки — со своими флагами
            for t in (o.get("top") or [])[1:]:
                t_extra = ""
                if t.get("suspicious"):
                    t_extra += " ⚠️ подозрительно дешево"
                if t.get("mismatch"):
                    t_extra += " ⚠️ возможно, другой товар"
                elif t.get("unverified"):
                    t_extra += " ⚠️ не подтверждён как тот же товар"
                if t.get("is_source"):
                    t_extra += " · исходная карточка"
                t_href, t_ad = await _partner_link(t, name, platform=o["platform"])
                t_link = (f" — <a href=\"{t_href}\">открыть</a>"
                          if t_href else "")
                t_price = (money(t["price_u"]) if t["price_u"] is not None
                           else "цена не указана")
                t_unit = _unit_price_note(t.get("title") or "", t.get("price_u"))
                head.append(f"   └ {t_price}{t_unit}{t_link}{t_extra}")
                if t_ad:
                    head.append(f"      <i>{esc(t_ad)}</i>")
        if progress_on and prog is not None:
            prog.stage("📋 Считаю итог и экономию…")
            await st.set(prog.text())
        head.append("\n📋 <b>Итог</b>")
        _wait_hist = None
        try:
            _wait_hist = semantic.wait_or_buy_stats(
                name, (best or {}).get("price_u") or source_price_u)
        except Exception:  # noqa: BLE001
            _wait_hist = None
        head.extend(verdict.compare_summary(name, offers, source_price_u,
                                            own_dup=own_dup,
                                            src_flags=src_flags,
                                            city=city,
                                            history=_wait_hist))
    else:
        if progress_on and prog is not None:
            prog.stage("📋 Считаю итог…")
            await st.set(prog.text())
        if progress_on:
            head.append("Похожих предложений на других площадках не нашлось — "
                        "возможно, товар там называется иначе. Пришли ссылку "
                        "на карточку этой площадки — сравню точечно.")
        else:
            head.append("Похожих предложений на других площадках не нашлось — "
                        "возможно, товар там называется иначе.")
        head.append("\n📋 <b>Итог</b>")
        head.extend(verdict.compare_summary(name, [], source_price_u,
                                            own_dup=own_dup,
                                            src_flags=src_flags,
                                            city=city))
    try:
        semantic.record_offers_history(name, offers or [], source_price_u,
                                       src_key or "")
    except Exception:  # noqa: BLE001
        pass
    _trace_stage("verdict", time.monotonic() - t_verdict)
    # 22.12.2026 (P0 виральность): экономия и кнопка «Поделиться выгодой» —
    # только из финальных чисел вердикта (не из текста LLM), и только если
    # рекомендация реально дешевле источника на SHARE_MIN_PCT и больше.
    rec_offer = eff_best or best
    save_u, save_pct = 0, 0
    if rec_offer and not rec_offer.get("is_source") and source_price_u:
        save_u, save_pct = verdict.saving_pair(
            source_price_u, rec_offer.get("price_u"))
    share_cb = None
    if uid and save_u > 0 and save_pct >= int(
            getattr(config, "SHARE_MIN_PCT", 5)):
        try:
            _sid = store.share_add(
                uid, name, src_key or "", source_url or "", source_price_u,
                rec_offer.get("platform") or "",
                rec_offer.get("label") or "",
                int(rec_offer["price_u"]), rec_offer.get("url") or "",
                save_u, save_pct)
            share_cb = f"sh:{_sid}"
        except Exception as e:  # noqa: BLE001 — шеринг не должен ломать ответ
            log.warning("share_add: %s", e)
    # P1: заготовка фидбека 👍/👎/🤔 под сравнением (вердикт ставится кнопкой).
    fb_id = None
    if getattr(config, "FEEDBACK_ENABLED", True) and uid:
        try:
            _cand_title = ((rec_offer or {}).get("title")
                           or (best or {}).get("title") or "")
            if _cand_title:
                fb_id = store.feedback_add(
                    uid, "", name, str(_cand_title)[:300],
                    (rec_offer or {}).get("platform") or "",
                    (rec_offer or {}).get("price_u"),
                    ab_var, float(save_pct) if save_pct else None)
        except Exception:  # noqa: BLE001
            fb_id = None
    rec_tok = _recompute_put(name, source_platform, source_price_u,
                             source_url or "", specs_text or "", watch_cb,
                             own_dup, src_flags, uid_override)
    # Без превью ссылок: Telegram иначе рисует под сообщением огромную
    # карточку-превью первой ссылки («открыть»), и текст «съезжает»
    # (жалоба владельца 12.12.2026).
    kb = _compare_kb(offers, rec_offer, watch_cb, source_url or "",
                     src_label, src_key, share_cb=share_cb, fb_id=fb_id,
                     recompute_cb=f"cmp:{rec_tok}", url_map=ym_map)
    if progress_on:
        await st.done("✅ Сравнение готово — детали ниже")
    _cancel_task(hb)
    await message.answer("\n".join(head), parse_mode=ParseMode.HTML,
                         disable_web_page_preview=True, reply_markup=kb)
    store.event_log(uid, "compare", platform=src_key)
    store.event_log(uid, "compare_ok", platform=src_key)
    # 23.12.2026 (рост): учёт показа ссылки на покупку + микро-опросы.
    try:
        if rec_offer and uid:
            growth.log_link_shown(
                uid, rec_offer.get("platform") or "",
                str(rec_offer.get("nm") or rec_offer.get("sku") or ""),
                rec_offer.get("url") or "", "compare")
    except Exception as e:  # noqa: BLE001
        log.debug("log_link_shown: %s", e)
    try:
        await _after_compare_survey(message, uid)
    except Exception as e:  # noqa: BLE001
        log.debug("after_compare_survey: %s", e)
    # Личная экономия и реферальная награда — после успешного сравнения
    # (отказы/ошибки сюда не доходят, накрутка отсекается в store).
    if save_u > 0:
        try:
            store.user_saving_add(uid, save_u)
            store.event_log(uid, "saving", platform=src_key,
                            payload=f"{save_u}:{save_pct}")
        except Exception:  # noqa: BLE001
            pass
    try:
        ref_uid = store.referral_reward(uid)
    except Exception:  # noqa: BLE001
        ref_uid = None
    if ref_uid:
        plus = int(getattr(config, "REF_BONUS_SLOTS", 1))
        b = getattr(message, "bot", None)
        if b is not None and hasattr(b, "send_message"):
            try:
                await b.send_message(
                    ref_uid, "🎁 Друг завершил первое сравнение — тебе "
                    f"начислено +{plus} слот отслеживания.")
            except Exception:  # noqa: BLE001
                pass
        try:
            await message.answer(
                "🎁 Первое сравнение засчитано: тебе начислено "
                f"+{plus} слот отслеживания.",
                reply_markup=_nav_kb("s:home"))
        except Exception:  # noqa: BLE001
            pass
    _trace_stage("total", time.monotonic() - t_all)
    _timing_save(uid)


async def _auto_compare(message: Message, name: str, platform: str,
                        price_u: int | None, url: str,
                        specs_text: str = "",
                        watch_cb: str | None = None,
                        own_dup: dict | None = None,
                        src_flags: list[str] | None = None) -> None:
    """Автосравнение после карточки (решение владельца 12.12.2026): то же, что
    кнопка «🔀 Где ещё дешевле», но без нажатия. Ошибка сравнения не должна
    ронять сценарий карточки — карточка и вердикт уже отданы."""
    if not config.AUTO_COMPARE or not name:
        return
    try:
        await _send_compare(message, name, platform, price_u, url,
                            specs_text, watch_cb=watch_cb,
                            own_dup=own_dup, src_flags=src_flags)
    except Exception as e:  # noqa: BLE001
        log.warning("auto-compare %s %s: %s", platform, url[:60], e)


async def cmd_compare(message: Message, command: CommandObject) -> None:
    arg = (command.args or "").strip()
    if not arg:
        await message.answer(
            "Пришли название товара, например: наушники AirPods Pro 3 — или "
            "ссылку на товар.", reply_markup=_nav_kb("s:home"))
        return
    await _send_compare(message, arg[:120], echo_name=True)


# ---------------- тарифы отслеживания ----------------

TARIFF_LABELS = {"pro5": "5 подписок", "unlim": "Безлимит"}


def _tariff_gate(uid: int) -> tuple[bool, int, int]:
    """(можно_добавить, занято, лимит). Админам — безлимит. Лимит 0 = безлимит."""
    used = store.tariff_watch_count(uid)
    if uid in config.get_admin_ids():
        return True, used, 0
    if store.tariff_limit(uid) == 0:
        return True, used, 0
    ok_limit, limit = store.tariff_can_watch(uid)
    if limit is None:
        return True, used, store.tariff_limit(uid)
    return False, used, limit


async def _tariff_invoice_links(bot: Bot) -> dict[str, str]:
    """Ссылки на счета Telegram Stars для тарифов (кешировать не нужно)."""
    out: dict[str, str] = {}
    plans = (
        ("pro5", "Тариф Pro5 — 5 отслеживаний",
         "5 отслеживаний цены на 30 дней: WB, Ozon, Авито и Яндекс Маркет "
         "с уведомлениями о падении цены.",
         "tariff:pro5", config.TARIFF_PRO5_STARS, "5 отслеживаний"),
        ("unlim", "Тариф Безлимит",
         "Безлимит отслеживаний цены на 30 дней: WB, Ozon, Авито и Яндекс "
         "Маркет с уведомлениями о падении цены.",
         "tariff:unlim", config.TARIFF_UNLIM_STARS, "Безлимит"),
    )
    for plan, title, desc, payload, stars, label in plans:
        url = await bot.create_invoice_link(
            title=title, description=desc, payload=payload,
            currency="XTR", prices=[LabeledPrice(label=label, amount=stars)])
        out[plan] = url
    return out


def tariff_kb(urls: dict[str, str]) -> InlineKeyboardMarkup:
    rows = []
    # СБП-оплата (карта/СБП через Т-Банк) — выгоднее владельцу (решение
    # 12.12.2026), поэтому рублёвые кнопки идут первыми, звёзды — ниже.
    if tbank_api.enabled():
        rows.append([InlineKeyboardButton(
            text=(f"💳 {TARIFF_LABELS['pro5']} — "
                  f"{config.TARIFF_PRO5_PRICE_K // 100} ₽ · СБП"),
            callback_data="tariff:sbp:pro5")])
        rows.append([InlineKeyboardButton(
            text=(f"💳 {TARIFF_LABELS['unlim']} — "
                  f"{config.TARIFF_UNLIM_PRICE_K // 100} ₽ · СБП"),
            callback_data="tariff:sbp:unlim")])
        # Явная карта боевым терминалом Т-Банка (решение владельца 13.12.2026):
        # оплата на защищённой странице банка, без QR.
        rows.append([InlineKeyboardButton(
            text=(f"💳 {TARIFF_LABELS['pro5']} — "
                  f"{config.TARIFF_PRO5_PRICE_K // 100} ₽ · Карта"),
            callback_data="tariff:card:pro5")])
        rows.append([InlineKeyboardButton(
            text=(f"💳 {TARIFF_LABELS['unlim']} — "
                  f"{config.TARIFF_UNLIM_PRICE_K // 100} ₽ · Карта"),
            callback_data="tariff:card:unlim")])
    if urls.get("pro5"):
        rows.append([InlineKeyboardButton(
            text=f"⭐ {TARIFF_LABELS['pro5']} — {config.TARIFF_PRO5_STARS}",
            url=urls["pro5"])])
    if urls.get("unlim"):
        rows.append([InlineKeyboardButton(
            text=f"⭐ {TARIFF_LABELS['unlim']} — {config.TARIFF_UNLIM_STARS}",
            url=urls["unlim"])])
    rows.append(_nav_row("s:home"))
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _tariff_status_line(uid: int) -> str:
    """Строка статуса тарифа для /subs и /tariff."""
    used = store.tariff_watch_count(uid)
    if uid in config.get_admin_ids():
        return f"Тариф: админ (безлимит) · подписок: {used}"
    row = store.tariff_get(uid)
    if row:
        till = datetime.fromtimestamp(
            row["expires_ts"]).strftime("%d.%m.%Y")
        days = max(0, round((row["expires_ts"] - time.time()) / 86400))
        label = TARIFF_LABELS.get(row["plan"], row["plan"])
        return f"Тариф: {label} до {till} ({days} дн.) · подписок: {used}"
    lim = int(config.TARIFF_FREE_LIMIT)
    return (f"Тариф: бесплатный, лимит — {lim} "
            f"{_plural_ru(lim, 'подписка', 'подписки', 'подписок')}. "
            f"Сейчас подписок: {used}")


def _threshold_status_line(uid: int) -> str:
    """Строка порога снижения цены (устаревший /subs; порог — кнопками)."""
    return f"🔔 Порог снижения цены: {_fmt_pct(_drop_threshold_pct(uid))}%"


def _tariff_text(uid: int) -> str:
    free_lim = int(config.TARIFF_FREE_LIMIT)
    head = [
        "<b>Тарифы: сколько товаров можно отслеживать</b>",
        f"• Бесплатно — {free_lim} "
        f"{_plural_ru(free_lim, 'подписка', 'подписки', 'подписок')}",
        f"• {TARIFF_LABELS['pro5']} — {config.TARIFF_PRO5_STARS} ⭐ "
        f"(≈ {config.TARIFF_PRO5_PRICE_K // 100} ₽) на {config.TARIFF_DAYS} дней",
        f"• {TARIFF_LABELS['unlim']} — {config.TARIFF_UNLIM_STARS} ⭐ "
        f"(≈ {config.TARIFF_UNLIM_PRICE_K // 100} ₽) на {config.TARIFF_DAYS} дней",
        "",
        "Подписка — это слежение за ценой одного товара: я напишу, когда "
        "она упадёт.",
        "",
        _tariff_status_line(uid),
        "",
        "⭐ — звёзды Telegram, их можно купить прямо в чате.",
        "Повторная оплата продлевает тариф ещё на "
        f"{config.TARIFF_DAYS} дней.",
        f"🎁 Или пригласи друга: +{int(getattr(config, 'REF_BONUS_SLOTS', 1))} "
        "подписка в подарок, когда он впервые сравнит товар.",
    ]
    if tbank_api.enabled():
        head.append("Оплата: СБП — QR прямо в чате, карта — на странице "
                    "банка, или звёзды Telegram.")
    elif config.YOOKASSA_PROVIDER_TOKEN:
        head.append("Оплата: звёзды Telegram или карта/СБП (счета ниже).")
    else:
        head.append("Оплата: звёзды Telegram, прямо в чате.")
    return "\n".join(head)


async def _tariff_screen_kb(bot: Bot) -> InlineKeyboardMarkup:
    try:
        urls = await _tariff_invoice_links(bot)
    except Exception as e:  # noqa: BLE001 — экран тарифа не должен падать
        log.warning("tariff invoice links: %s", e)
        urls = {}
    kb = tariff_kb(urls)
    rows = list(kb.inline_keyboard)
    invite = [InlineKeyboardButton(
        text="👥 Пригласить друга", callback_data="s:invite")]
    # Навигация «Главное меню» остаётся последней строкой (тест меню).
    if rows and rows[-1] and rows[-1][-1].callback_data == "s:home":
        rows.insert(len(rows) - 1, invite)
    else:
        rows.append(invite)
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def cmd_tariff(message: Message) -> None:
    kb = await _tariff_screen_kb(message.bot)
    await message.answer(_tariff_text(message.from_user.id),
                         parse_mode=ParseMode.HTML, reply_markup=kb)
    if config.YOOKASSA_PROVIDER_TOKEN:
        await _send_rub_invoices(message)


async def _send_rub_invoices(message: Message) -> None:
    """Счета в рублях (ЮKassa: карты и СБП) — только при заданном токене."""
    try:
        await message.bot.send_invoice(
            chat_id=message.chat.id,
            title="Тариф Pro5 — 5 отслеживаний",
            description="5 отслеживаний цены на 30 дней: WB, Ozon, Авито и "
                        "Яндекс Маркет с уведомлениями о падении цены.",
            payload="tariff:rub:pro5",
            provider_token=config.YOOKASSA_PROVIDER_TOKEN,
            currency="RUB",
            prices=[LabeledPrice(label="5 отслеживаний",
                                 amount=config.TARIFF_PRO5_PRICE_K)])
    except Exception as e:  # noqa: BLE001 — не роняем /tariff из-за счёта
        log.warning("RUB invoice pro5: %s", e)
    try:
        await message.bot.send_invoice(
            chat_id=message.chat.id,
            title="Тариф Безлимит",
            description="Безлимит отслеживаний цены на 30 дней: WB, Ozon, "
                        "Авито и Яндекс Маркет с уведомлениями.",
            payload="tariff:rub:unlim",
            provider_token=config.YOOKASSA_PROVIDER_TOKEN,
            currency="RUB",
            prices=[LabeledPrice(label="Безлимит",
                                 amount=config.TARIFF_UNLIM_PRICE_K)])
    except Exception as e:  # noqa: BLE001
        log.warning("RUB invoice unlim: %s", e)


def _with_invite_kb(kb: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup:
    """Добавить к клавиатуре кнопку «Пригласить друга» (бонусный слот)."""
    rows = list(kb.inline_keyboard) if kb is not None else []
    rows.append([InlineKeyboardButton(text="👥 Пригласить друга",
                                      callback_data="s:invite")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _limit_watch_text(used: int, limit: int) -> str:
    """Понятное сообщение про лимит подписок (без «1 отслеживаний»)."""
    forms = _plural_ru(limit, "подписка", "подписки", "подписок")
    goods = _plural_ru(limit, "товаром", "товарами", "товарами")
    return (f"😕 На твоём тарифе можно следить за {limit} {goods} "
            f"({limit} {forms}), а сейчас подписок уже {used}. "
            "Чтобы добавить ещё, подключи тариф побольше или пригласи друга")


async def _tariff_blocked_message(message: Message, used: int,
                                  limit: int) -> None:
    urls = await _tariff_invoice_links(message.bot)
    extra = ("\nОплата рублями (карта/СБП) — в разделе «💳 Тариф и оплата»."
             if config.YOOKASSA_PROVIDER_TOKEN
             else "\nОплата — звёздами Telegram.")
    plus = int(getattr(config, "REF_BONUS_SLOTS", 1))
    await message.answer(
        _limit_watch_text(used, limit) + ": за первого друга, который "
        f"сравнит товар, добавится +{plus} "
        f"{_plural_ru(plus, 'подписка', 'подписки', 'подписок')}."
        f"{extra}",
        parse_mode=ParseMode.HTML,
        reply_markup=_with_invite_kb(tariff_kb(urls)))


async def _tariff_blocked_cb(query: CallbackQuery, used: int,
                             limit: int) -> None:
    await query.answer(
        f"На тарифе максимум {limit} "
        f"{_plural_ru(limit, 'подписка', 'подписки', 'подписок')} — "
        f"сейчас уже {used}",
        show_alert=True)
    urls = await _tariff_invoice_links(query.bot)
    plus = int(getattr(config, "REF_BONUS_SLOTS", 1))
    await query.message.answer(
        _limit_watch_text(used, limit) + ": за первого друга, который "
        f"сравнит товар, добавится +{plus} "
        f"{_plural_ru(plus, 'подписка', 'подписки', 'подписок')}:",
        parse_mode=ParseMode.HTML,
        reply_markup=_with_invite_kb(tariff_kb(urls)))


# ---------------- оплата СБП через Т-Банк (QR прямо в чате) ----------------

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-zA-Zа-яА-Я]{2,}$")
_TBANK_APPLIED: set[int] = set()


def _looks_like_email(text: str) -> bool:
    return bool(_EMAIL_RE.match((text or "").strip()))


def _qr_png(data: str) -> io.BytesIO:
    import qrcode
    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def _plan_amount(plan: str) -> int:
    return (config.TARIFF_PRO5_PRICE_K if plan == "pro5"
            else config.TARIFF_UNLIM_PRICE_K)


async def _tbank_activate(bot: Bot, payment_id: int, status: str,
                          method: str = "sbp") -> None:
    """CONFIRMED → активировать тариф ровно один раз (защита от двойного)."""
    row = store.tbank_pay_get(payment_id)
    if not row or payment_id in _TBANK_APPLIED:
        return
    if (row["status"] or "") == status:
        # персистентная защита: уже активирован до рестарта процесса —
        # повторное «Я оплатил» не должно продлевать тариф второй раз
        _TBANK_APPLIED.add(payment_id)
        return
    _TBANK_APPLIED.add(payment_id)
    store.tbank_pay_set_status(payment_id, status)
    store.tariff_apply(row["user_id"], row["plan"], 0)
    store.event_log(row["user_id"], "pay_ok", method=method)
    try:
        await bot.send_message(
            row["user_id"],
            f"✅ Оплата {row['amount_k'] // 100} ₽ получена — тариф "
            f"«{TARIFF_LABELS.get(row['plan'], row['plan'])}» активирован. "
            "Чек пришлёт Т-Банк на указанный e-mail.",
            reply_markup=_nav_kb("s:tariff"))
    except Exception as e:  # noqa: BLE001
        log.warning("tbank notify %s: %s", row["user_id"], e)


async def _poll_tbank(bot: Bot, payment_id: int,
                      method: str = "sbp") -> None:
    """Фоновый GetState до CONFIRMED/отказа (TBANK_POLL_MIN минут)."""
    deadline = time.time() + config.TBANK_POLL_MIN * 60
    while time.time() < deadline:
        await asyncio.sleep(5)
        try:
            st = await tbank_api.get_state(payment_id)
        except tbank_api.TbankError:
            continue
        if st == tbank_api.ST_CONFIRMED:
            await _tbank_activate(bot, payment_id, st, method)
            return
        if st in tbank_api.ST_FAILED:
            store.tbank_pay_set_status(payment_id, st)
            return


async def _start_sbp_payment(bot: Bot, chat_id: int, uid: int, plan: str,
                             email: str) -> None:
    amount = _plan_amount(plan)
    label = TARIFF_LABELS.get(plan, plan)
    order_id = f"tg{uid}-{plan}-{int(time.time())}"[:64]
    try:
        r = await tbank_api.init(order_id, amount, f"Тариф «{label}»",
                                 email=email)
    except tbank_api.TbankError as e:
        log.warning("tbank invoice %s: %s", plan, e)
        await bot.send_message(
            chat_id, "😕 Не смог выставить счёт. Попробуй через пару минут.",
            reply_markup=_nav_kb("s:tariff"))
        return
    pid = int(r["PaymentId"])
    url = str(r.get("PaymentURL") or "")
    store.tbank_pay_add(pid, uid, plan, amount)
    store.event_log(uid, "pay_start", method="sbp")
    try:
        payload = await tbank_api.get_qr(pid)
    except tbank_api.TbankError as e:
        # СБП не включён на терминале (ErrorCode 3001 «Способ оплаты для
        # SBP не найден» — настройка в ЛК Т-Бизнеса). Не теряем платёж:
        # отдаём карточную ссылку, poll и активация работают как обычно.
        log.warning("GetQr %s: %s", pid, e)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Я оплатил",
                                  callback_data=f"tariff:sbpcheck:{pid}")],
            [InlineKeyboardButton(text="💳 Перейти к оплате", url=url)],
            _nav_row("s:tariff"),
        ])
        await bot.send_message(
            chat_id,
            f"💳 Тариф «{label}» — {amount // 100} ₽\n"
            "Оплати картой или через СБП на странице банка. Чек "
            f"Т-Банк пришлёт на {email}.\nПосле оплаты нажми «✅ Я оплатил».",
            reply_markup=kb)
        asyncio.create_task(_poll_tbank(bot, pid))
        return
    kb_rows = [[InlineKeyboardButton(
        text="✅ Я оплатил", callback_data=f"tariff:sbpcheck:{pid}")]]
    # Помимо QR — кнопка-ссылка на оплату через СБП (NSPK-ссылка из payload):
    # удобно с компьютера, когда QR не отсканировать (запрос владельца
    # 17.12.2026).
    sbp_link = payload.strip() if isinstance(payload, str) else ""
    has_sbp_btn = sbp_link.lower().startswith(("http://", "https://"))
    if has_sbp_btn:
        kb_rows.insert(0, [InlineKeyboardButton(
            text="📲 Оплатить через СБП", url=sbp_link)])
    if url:
        kb_rows.append([InlineKeyboardButton(text="💳 Оплатить картой",
                                             url=url)])
    kb_rows.append(_nav_row("s:tariff"))
    try:
        photo = BufferedInputFile(_qr_png(payload).read(),
                                  filename=f"sbp_{pid}.png")
        caption = (f"💳 Тариф «{label}» — {amount // 100} ₽\n"
                   "Открой приложение банка → «Оплата по QR» (СБП) и "
                   "отсканируй код"
                   + (" или нажми «📲 Оплатить через СБП» под сообщением"
                      if has_sbp_btn else "")
                   + f". Чек Т-Банк пришлёт на {email}.\nПосле оплаты нажми "
                   "«✅ Я оплатил».")
        await bot.send_photo(
            chat_id, photo, caption=caption,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    except Exception as e:  # noqa: BLE001
        log.warning("sbp photo %s: %s", pid, e)
        await bot.send_message(
            chat_id, "QR не отправился — оплати по ссылке: " + url,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
        return
    asyncio.create_task(_poll_tbank(bot, pid))


async def on_tariff_sbp_cb(query: CallbackQuery) -> None:
    parts = (query.data or "").split(":")
    plan = parts[2] if len(parts) > 2 else ""
    if plan not in TARIFF_LABELS:
        await query.answer("Неизвестный тариф")
        return
    uid = query.from_user.id
    prefs = store.pay_prefs_get(uid)
    if not prefs["email"]:
        store.pay_pending_set(uid, plan)
        await query.answer()
        await query.message.answer(
            "📍 Для чека нужен e-mail — пришли его одним сообщением, "
            "и я сразу покажу QR для оплаты через СБП.",
            reply_markup=_nav_kb("s:tariff"))
        return
    await query.answer("Готовлю QR СБП…")
    await _start_sbp_payment(query.bot, query.message.chat.id, uid, plan,
                             prefs["email"])


async def _start_card_payment(bot: Bot, chat_id: int, uid: int, plan: str,
                              email: str) -> None:
    """Карта через боевой терминал Т-Банка: Init → ссылка на страницу банка."""
    amount = _plan_amount(plan)
    label = TARIFF_LABELS.get(plan, plan)
    order_id = f"tg{uid}-{plan}-c{int(time.time())}"[:64]
    try:
        r = await tbank_api.init(order_id, amount, f"Тариф «{label}»",
                                 email=email)
    except tbank_api.TbankError as e:
        log.warning("tbank invoice %s: %s", plan, e)
        await bot.send_message(
            chat_id, "😕 Не смог выставить счёт. Попробуй через пару минут.",
            reply_markup=_nav_kb("s:tariff"))
        return
    pid = int(r["PaymentId"])
    url = str(r.get("PaymentURL") or "")
    store.tbank_pay_add(pid, uid, plan, amount)
    store.event_log(uid, "pay_start", method="card")
    kb_rows = []
    if url:
        kb_rows.append([InlineKeyboardButton(text="💳 Перейти к оплате",
                                             url=url)])
    kb_rows.append([InlineKeyboardButton(
        text="✅ Я оплатил", callback_data=f"tariff:sbpcheck:{pid}:card")])
    kb_rows.append(_nav_row("s:tariff"))
    await bot.send_message(
        chat_id,
        f"💳 Тариф «{label}» — {amount // 100} ₽\n"
        "Оплати картой на защищённой странице Т-Банка. Чек придёт на "
        f"{email}.\nПосле оплаты нажми «✅ Я оплатил».",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))
    asyncio.create_task(_poll_tbank(bot, pid, "card"))


async def on_tariff_card_cb(query: CallbackQuery) -> None:
    parts = (query.data or "").split(":")
    plan = parts[2] if len(parts) > 2 else ""
    if plan not in TARIFF_LABELS:
        await query.answer("Неизвестный тариф")
        return
    uid = query.from_user.id
    prefs = store.pay_prefs_get(uid)
    if not prefs["email"]:
        store.pay_pending_set(uid, plan, "card")
        await query.answer()
        await query.message.answer(
            "📍 Для чека нужен e-mail — пришли его одним сообщением, "
            "и я сразу дам ссылку на оплату картой.",
            reply_markup=_nav_kb("s:tariff"))
        return
    await query.answer("Готовлю ссылку на оплату картой…")
    await _start_card_payment(query.bot, query.message.chat.id, uid, plan,
                              prefs["email"])


async def on_tariff_sbp_check_cb(query: CallbackQuery) -> None:
    parts = (query.data or "").split(":")
    try:
        pid = int(parts[2])
    except (IndexError, ValueError):
        await query.answer("Не понял платёж")
        return
    method = parts[3] if len(parts) > 3 else "sbp"
    try:
        st = await tbank_api.get_state(pid)
    except tbank_api.TbankError:
        await query.answer("Банк не ответил, попробуй через минуту",
                           show_alert=True)
        return
    if st == tbank_api.ST_CONFIRMED:
        await _tbank_activate(query.bot, pid, st, method)
        await query.answer("Оплата подтверждена, тариф активирован ✅")
    elif st in tbank_api.ST_FAILED:
        store.tbank_pay_set_status(pid, st)
        log.warning("tbank payment failed: %s", st)
        await query.answer("Платёж не прошёл — попробуй ещё раз или "
                           "напиши владельцу.", show_alert=True)
    else:
        await query.answer("Пока не вижу оплату — проверь через минуту",
                           show_alert=True)


async def on_pre_checkout(pq: "PreCheckoutQuery") -> None:
    if (pq.invoice_payload or "").startswith("tariff:"):
        await pq.answer(ok=True)
    else:
        await pq.answer(ok=False, error_message="Неизвестный товар")


async def on_successful_payment(message: Message) -> None:
    pay = message.successful_payment  # type: ignore[attr-defined]
    plan = None
    if (pay.invoice_payload == "tariff:pro5"
            and pay.total_amount == config.TARIFF_PRO5_STARS):
        plan = "pro5"
    elif (pay.invoice_payload == "tariff:unlim"
            and pay.total_amount == config.TARIFF_UNLIM_STARS):
        plan = "unlim"
    elif (pay.currency == "RUB" and pay.invoice_payload == "tariff:rub:pro5"
            and pay.total_amount == config.TARIFF_PRO5_PRICE_K):
        plan = "pro5"
    elif (pay.currency == "RUB" and pay.invoice_payload == "tariff:rub:unlim"
            and pay.total_amount == config.TARIFF_UNLIM_PRICE_K):
        plan = "unlim"
    if not plan:
        await message.answer("Платёж получил, но тариф не распознал — "
                             "напиши владельцу, разберёмся.",
                             reply_markup=_nav_kb("s:home"))
        return
    row = store.tariff_apply(message.from_user.id, plan, pay.total_amount)
    store.event_log(message.from_user.id, "pay_ok", method="stars")
    days = max(1, round((row["expires_ts"] - time.time()) / 86400))
    till = datetime.fromtimestamp(row["expires_ts"]).strftime("%d.%m.%Y")
    await message.answer(
        f"✅ Тариф «{TARIFF_LABELS[plan]}» активирован до {till} "
        f"({days} дн.) — теперь можно добавить ещё отслеживания.",
        reply_markup=_nav_kb("s:tariff"))


async def cmd_mysubs(message: Message) -> None:
    """Устаревшая команда: открывает кнопочный экран «Подписки и пороги»."""
    text, kb = _screen_subs(message.from_user.id)
    await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_unsub(message: Message, command: CommandObject) -> None:
    """Устаревшая команда; основной путь — кнопки на экране подписок."""
    arg = (command.args or "").strip()
    if not arg:
        text, kb = _screen_subs(message.from_user.id)
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    if arg.lower() in ("все", "all"):
        n = _remove_all_watches(message.from_user.id)
    elif arg.isdigit():
        nm = int(arg)
        n = (store.watch_remove(message.from_user.id, nm)
             + store.ozon_watch_remove(message.from_user.id, nm)
             + store.avito_watch_remove(message.from_user.id, nm)
             + store.yandex_watch_remove(message.from_user.id, str(nm)))
    else:
        text, kb = _screen_subs(message.from_user.id)
        await message.answer(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return
    await message.answer("Убрал подписок: " + str(n),
                         reply_markup=_nav_kb("s:subs"))


_PLATFORM_LABELS = {"wb": "WB", "ozon": "Ozon", "avito": "Авито",
                    "yandex": "Яндекс Маркет"}


async def cmd_stats(message: Message) -> None:
    """/stats и /статистика — статистика пользования, строго для админов."""
    uid = message.from_user.id
    if uid not in config.get_admin_ids():
        await message.answer("Статистика доступна только владельцу бота.")
        return
    p7 = store.stats_period(7)
    p30 = store.stats_period(30)
    funnel = store.stats_funnel(30)
    plats = store.stats_platforms(30)
    cities = store.stats_cities(10, 30)
    lines = [
        "<b>📊 Статистика бота «Купи дешевле»</b>",
        "",
        f"<b>За 7 дней:</b> пользователей {p7['users']}, событий "
        f"{p7['events']}",
        f"<b>За 30 дней:</b> пользователей {p30['users']}, событий "
        f"{p30['events']}",
        f"DAU (среднее за 7 дн.): {store.stats_dau(7)} · "
        f"WAU (уникальные за 7 дн.): {store.stats_wau(7)}",
        "",
        "<b>Воронка (30 дней):</b>",
    ]
    for e in store.FUNNEL_EVENTS:
        lines.append(f"• {e}: {funnel[e]}")
    lines.append("")
    lines.append("<b>Площадки (30 дней):</b>")
    if plats:
        for k in ("wb", "ozon", "avito", "yandex"):
            if k in plats:
                lines.append(f"• {_PLATFORM_LABELS[k]}: событий "
                             f"{plats[k]['events']}, пользователей "
                             f"{plats[k]['users']}")
    else:
        lines.append("• нет данных")
    lines.append("")
    lines.append("<b>Топ-10 городов (30 дней):</b>")
    if cities:
        for i, (city, u) in enumerate(cities, 1):
            lines.append(f"{i}. {esc(city)} — {u} польз.")
    else:
        lines.append("• нет данных")
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


# Города (и частые разговорные варианты), по которым отличаем ответ
# «Казань» на вопрос о городе от первого запроса товара («наушники»).
# Город можно задать и явно кнопкой «Изменить город» — там принимаем любое
# короткое название без цифр и знаков.
_KNOWN_CITIES = frozenset("""
москва санкт-петербург спб питер мск новосибирск екатеринбург екб казань
нижний новгород нн нижний новгород н.новгород челябинск красноярск самара
уфа ростов-на-дону омск краснодар воронеж пермь волгоград саратов тюмень
тольятти барнаул ижевск ульяновск иркутск хабаровск ярославль владивосток
махачкала томск оренбург кемерово новокузнецк рязань астрахань пенза липецк
киров чебоксары тула калининград курск брянск сочи ставрополь улан-удэ
тверь магнитогорск иваново якутск симферополь севастополь белгород
набережные-челны архангельск владимир курган смоленск калуга чита орёл
орел саранск волжский череповец владикавказ мурманск сургут вологда тамбов
стерлитамак грозный кострома петрозаводск нижний-тагил йошкар-ола
новороссийск химки подольск балашиха комсомольск-на-амуре мытищи псков
бийск люберцы королёв королев южно-сахалинск армавир рыбинск абакан
дзержинск братск ангарск энгельс сыктывкар великий-новгород благовещенск
старый-оскол нальчик пятигорск кисловодск димитровград нефтекамск кызыл
норильск орск новочеркасск златоуст альметьевск шахты октябрьский ковров
миасс клин невинномысск майкоп ногинск одинцово красногорск щёлково щелково
долгопрудный реутов жуковский обнинск серпухов коломна электросталь
домодедово видное дубна истра муром новомосковск узловая ессентуки
минеральные-воды геленджик анапа анадырь ялта керчь феодосия евпатория
минск гомель брест витебск гродно могилёв могилев алматы астана киев
ташкент бишкек ереван баку тбилиси душанбе вильнюс рига таллин кишинёв
кишинев
""".split())

_CITY_WORD_RE = re.compile(r"^[а-яёa-z]+(?:[-\s][а-яёa-z]+){0,2}$")
_CITY_ALIASES = {
    "спб": "Санкт-Петербург", "питер": "Санкт-Петербург",
    "мск": "Москва", "екб": "Екатеринбург", "нн": "Нижний Новгород",
    "н.новгород": "Нижний Новгород", "нижний": "Нижний Новгород",
}


def _city_norm(text: str) -> str:
    """Ключ для сравнения города: нижний регистр, без «г./город»."""
    t = " ".join((text or "").strip().split()).lower().replace("ё", "е")
    t = re.sub(r"^(?:г\.?\s*|город\s+)+", "", t)
    return t


def _city_display(text: str) -> str:
    """Город для показа: убираем «г./город», выравниваем регистр слов."""
    t = " ".join((str(text or "")).strip().split())
    t = re.sub(r"^(?:г\.?\s*|город\s+)+", "", t, flags=re.I)
    key = t.lower()
    if key in _CITY_ALIASES:
        return _CITY_ALIASES[key]
    out = []
    for word in t.split(" "):
        parts = word.split("-")
        out.append("-".join(
            p if (p.lower() in ("на", "в", "по", "у", "под", "над")
                  and i > 0 and p.islower())
            else ((p[:1].upper() + p[1:].lower()) if p else p)
            for i, p in enumerate(parts)))
    return " ".join(out)


def _looks_like_city(text: str) -> bool:
    """Похоже ли сообщение на название города: только буквы, пробелы и
    дефис, 2–30 символов, не ссылка, не e-mail, не цифры."""
    t = _city_norm(text)
    if t in _CITY_ALIASES:
        return True
    if not (2 <= len(t) <= 30
            and "http" not in t
            and "@" not in t
            and "/" not in t
            and "\n" not in t
            and len(t.split()) <= 2
            and _CITY_WORD_RE.match(t)):
        return False
    # «привет», «спасибо», «помощь» — не город
    return _smalltalk_intent(text) is None


def _city_answer(text: str) -> str | None:
    """Ответ на вопрос о городе при /start: принимаем только известный
    город (или его частый вариант), чтобы первый же запрос товара не
    превратился в «город»."""
    if not _looks_like_city(text):
        return None
    key = _city_norm(text)
    if key not in _KNOWN_CITIES and key not in _CITY_ALIASES:
        return None
    return _city_display(text)


async def on_text(message: Message) -> None:
    _trace_reset()
    text = (message.text or "").strip()
    if not text:
        return
    uid = message.from_user.id
    # 23.12.2026 (фидбек): ожидание текста отзыва (после /feedback или 👎).
    fb_pending = _feedback_input_take(uid)
    if fb_pending is not None:
        txt = text[:1500]
        try:
            fid = store.feedback_add_ext(
                uid, kind="free", text=txt, source="bot",
                context_json={"via": fb_pending.get("kind")})
            store.event_log(uid, "feedback", payload=f"free:{fid}")
        except Exception as e:  # noqa: BLE001
            log.warning("feedback free: %s", e)
        await message.answer(
            "Спасибо! Записал отзыв — передам в разбор. Если это сбой, "
            "поправим и напишем.", reply_markup=_nav_kb("s:home"))
        return
    tgt_st = _target_input_take(uid)
    if tgt_st:
        val_u = _parse_target_price(text)
        if val_u is not None:
            plat, ident = tgt_st.get("platform"), tgt_st.get("id")
            changed = (store.watch_target_set(uid, plat, ident, val_u)
                       if plat else 0)
            if changed:
                screen, kb = (_screen_sub(uid, plat, ident)
                              or _screen_subs(uid))
                notice = f"✅ Готово: цель {money(val_u)}."
            else:
                screen, kb = _screen_subs(uid,
                                          notice="Подписка не найдена.")
                notice = ""
            out = (notice + "\n\n" + screen) if notice else screen
            await message.answer(out, parse_mode=ParseMode.HTML,
                                 reply_markup=kb)
            return
        if not _looks_like_product_input(text):
            plat, ident = tgt_st.get("platform"), tgt_st.get("id")
            if plat:
                _target_input_set(uid, plat, ident)
            lo = int(getattr(config, "TARGET_PRICE_MIN_U", 10000))
            hi = int(getattr(config, "TARGET_PRICE_MAX_U", 10000000000))
            back = (_sub_cb(plat, ident) if plat else "s:subs")
            await message.answer(
                f"Нужна цена в рублях от {money(lo)} до {money(hi)} — "
                "цель не изменена. Например: 15000 или 15к. Пришли ещё раз "
                "или нажми готовое значение кнопкой.",
                parse_mode=ParseMode.HTML, reply_markup=_nav_kb(back))
            return
    st = _pct_input_take(uid)
    if st:
        val = _parse_pct_arg(text)
        if val is not None:
            if st.get("platform") is None:
                store.user_drop_pct_set(uid, float(val))
                screen, kb = _screen_pctg(uid)
                notice = f"✅ Готово: общий порог {_fmt_pct(val)}%."
            else:
                plat, ident = st["platform"], st["id"]
                changed = store.watch_drop_pct_set(uid, plat, ident,
                                                   float(val))
                if changed:
                    screen, kb = (_screen_sub(uid, plat, ident)
                                  or _screen_subs(uid))
                    notice = f"✅ Готово: порог подписки {_fmt_pct(val)}%."
                else:
                    screen, kb = _screen_subs(uid,
                                              notice="Подписка не найдена.")
                    notice = ""
            out = (notice + "\n\n" + screen) if notice else screen
            await message.answer(out, parse_mode=ParseMode.HTML,
                                 reply_markup=kb)
            return
        if not _looks_like_product_input(text):
            lo = float(config.WATCH_DROP_PCT_MIN)
            hi = float(config.WATCH_DROP_PCT_MAX)
            back = ("s:pctg" if st.get("platform") is None
                    else _sub_cb(st["platform"], st["id"]))
            # Ждём число дальше: можно сразу повторить (5.5 → 5,5),
            # не нажимая «✏️ Своё значение» заново.
            _pct_input_set(uid, st.get("platform"), st.get("id"))
            await message.answer(
                f"Нужно число от {esc(_fmt_pct(lo))} до "
                f"{esc(_fmt_pct(hi))}% (можно дробное, например 5,5) — "
                "порог не изменён. Пришли ещё раз или нажми готовое "
                "значение кнопкой.",
                parse_mode=ParseMode.HTML, reply_markup=_nav_kb(back))
            return
    pp = store.pay_prefs_get(uid)
    if pp["pending_plan"] and not pp["email"] and _looks_like_email(text):
        # E-mail для чека — явное ожидание после кнопки тарифа: оно
        # важнее вопроса о городе, иначе адрес уходил бы в «Принял, город»
        # (баг из боя 17.12.2026).
        _city_input_clear(uid)
        plan = pp["pending_plan"]
        store.pay_email_set(uid, text)
        store.pay_pending_clear(uid)
        if pp["pending_method"] == "card":
            await message.answer("📧 Записал — готовлю ссылку на оплату "
                                 "картой…", reply_markup=_nav_kb("s:tariff"))
            await _start_card_payment(message.bot, message.chat.id, uid,
                                      plan, text)
        else:
            await message.answer("📧 Записал — готовлю QR для оплаты через "
                                 "СБП…", reply_markup=_nav_kb("s:tariff"))
            await _start_sbp_payment(message.bot, message.chat.id, uid,
                                     plan, text)
        return
    city_ts = _city_input_take(uid)
    if city_ts is not None:
        if _looks_like_city(text):
            city = _city_display(text)
            store.user_city_set(uid, city)
            store.user_city_ask_clear(uid)
            await message.answer(
                f"📍 Запомнил город: {esc(city)}. Учту его при сравнении "
                "доставки и сроков.", reply_markup=_nav_kb("s:home"))
        else:
            # Ждём город дальше: можно сразу прислать «Казань», не нажимая
            # кнопку заново.
            _city_input_set(uid)
            await message.answer(
                "Похоже, это не название города — нужно короткое имя без "
                "ссылок и цифр, например: Казань. Пришли ещё раз или нажми "
                "«⬅️ Назад».",
                reply_markup=_nav_kb("s:city"))
        return
    if store.user_city_asked(uid):
        # Вопрос о городе задан при первом /start. Городом считаем только
        # известное название (Казань, Москва, СПб…): иначе первый же запрос
        # товара («наушники до 3000») не съедаем, а обрабатываем как обычно.
        # Город останется по умолчанию, поменять можно кнопкой «📍 Город».
        store.user_city_ask_clear(uid)
        city = _city_answer(text)
        if city:
            store.user_city_set(uid, city)
            await message.answer(
                f"📍 Запомнил город: {esc(city)}. Учту его при сравнении "
                "доставки и сроков.", reply_markup=_nav_kb("s:home"))
            return
    intent = _smalltalk_intent(text)
    if intent:
        if intent == "help":
            await message.answer(START_HOW_TEXT, parse_mode=ParseMode.HTML,
                                 reply_markup=_nav_kb("s:home"),
                                 disable_web_page_preview=True)
        elif intent == "greet":
            await message.answer(
                "Привет! 👋 Пришли ссылку на товар или напиши, что ищешь "
                "(например, «наушники до 3000») — найду тот же товар "
                "дешевле на WB, Ozon, Авито и Яндекс Маркете.",
                reply_markup=start_kb())
        elif intent == "thanks":
            await message.answer(
                "Пожалуйста! Если захочешь проверить ещё одну цену — "
                "пришли ссылку или название товара.",
                reply_markup=_nav_kb("s:home"))
        else:
            await message.answer(
                "До связи! Буду здесь, когда захочешь проверить цены.",
                reply_markup=_nav_kb("s:home"))
        return
    m = NM_RE.search(text)
    if m:
        await scenario_item(message, int(m.group(1)))
        return
    if ART_RE.match(text):
        await scenario_item(message, int(text))
        return
    om = OZON_RE.search(text)
    if om:
        await scenario_ozon_item(message, int(om.group(1)))
        return
    osm = OZON_SHORT_RE.search(text)
    if osm:
        u = osm.group(0)
        if not u.lower().startswith("http"):
            u = "https://" + u
        await message.answer("🔎 Открываю короткую ссылку Ozon…",
                             reply_markup=_nav_kb("s:home"))
        sku = None
        try:
            sku = await ozon_api.resolve_short(u)
        except ozon_api.OzonError:
            await asyncio.sleep(3)
            try:
                sku = await ozon_api.resolve_short(u)
            except ozon_api.OzonError as e:
                log.warning("ozon resolve_short %s: %s", u, e)
                await message.answer(
                    "😕 Ozon не открылся. "
                    "Попробуй прислать полную ссылку на товар.",
                    reply_markup=_nav_kb("s:home"))
                return
        if not sku:
            await message.answer(
                "По этой короткой ссылке не нашёл товар Ozon. Пришли "
                "полную ссылку вида ozon.ru/product/… — разберу карточку.",
                reply_markup=_nav_kb("s:home"))
            return
        await scenario_ozon_item(message, sku)
        return
    ym = YANDEX_RE.search(text)
    if ym:
        u = ym.group(0)
        if not u.lower().startswith("http"):
            u = "https://" + u
        if not yandex_api.url_id(u):
            await message.answer(
                "Это ссылка Яндекс Маркета, но не на товар. Пришли ссылку "
                "вида market.yandex.ru/card/…/<id> — разберу цену и продавца.",
                reply_markup=_nav_kb("s:home"))
            return
        await scenario_yandex_item(message, u)
        return
    am = AVITO_RE.search(text)
    if am:
        u = am.group(0)
        if not u.lower().startswith("http"):
            u = "https://" + u
        if not re.search(r"_\d{6,}", u):
            await message.answer(
                "Это ссылка Авито, но не на объявление. Пришли ссылку "
                "вида avito.ru/moskva/..._1234567890 — разберу цену и продавца.",
                reply_markup=_nav_kb("s:home"))
            return
        await scenario_avito_item(message, u)
        return
    if URL_RE.search(text):
        await message.answer(
            "Ссылки я понимаю с WB, Ozon, Авито и Яндекс Маркета — "
            "пришли ссылку на товар или объявление (или артикул WB).",
            reply_markup=_nav_kb("s:home"))
        return
    if not _search_query_ok(text):
        await message.answer(
            "😕 Не понял, что искать. Пришли ссылку на товар или артикул WB "
            "либо напиши название товара — например, «наушники до 3000».",
            reply_markup=_nav_kb("s:home"))
        return
    await scenario_search(message, text[:120])


# ---------------- watch loop ----------------

def _target_hit(w: dict, price_u) -> bool:
    """P1: сработала целевая цена? last_price_u > target >= price_u (антиспам)."""
    try:
        tgt = w.get("target_price_u")
        if not tgt or not price_u:
            return False
        tgt = int(tgt)
        p = int(price_u)
        if p > tgt:
            return False
        last = w.get("last_price_u")
        if last is None:
            return True
        return int(last) > tgt
    except (TypeError, ValueError):
        return False


_WATCH_NEAR_FLAGS: dict[int, bool] = {}


def _watch_near_check(tgt, last, mult: float) -> bool:
    """Флаг «подписка около цели»: last <= target * WATCH_NEAR_MULT."""
    try:
        return bool(tgt and last and int(last) <= int(tgt) * mult)
    except (TypeError, ValueError):
        return False


def _watch_near_rebuild() -> None:
    """Пересобрать in-memory флаг nm->bool из таблиц подписок (при старте)."""
    _WATCH_NEAR_FLAGS.clear()
    mult = float(getattr(config, "WATCH_NEAR_MULT", 2.0))
    for fn in ("watch_list", "ozon_watch_list", "avito_watch_list",
               "yandex_watch_list"):
        try:
            rows = getattr(store, fn)() or []
        except Exception:  # noqa: BLE001
            continue
        for w in rows:
            key = (w.get("nm") or w.get("sku") or w.get("item_id"))
            if key is None:
                continue
            # один nm может подписан у нескольких юзеров — флаг «около цели»
            # держим как ИЛИ по всем подпискам с этим ключом.
            _WATCH_NEAR_FLAGS[int(key)] = (
                _WATCH_NEAR_FLAGS.get(int(key), False)
                or _watch_near_check(
                    w.get("target_price_u"),
                    w.get("last_price_u") or w.get("base_price_u"),
                    mult))


def _watch_near_interval() -> int:
    """P1: чаще опрашивать подписки около цели (WATCH_NEAR_*).
    Читает in-memory флаг _WATCH_NEAR_FLAGS (пересобирается при старте
    и обновляется там, где записывается цена подписки)."""
    base = int(getattr(config, "WATCH_INTERVAL_SEC", 1800))
    near_s = int(getattr(config, "WATCH_NEAR_INTERVAL_S", 600))
    mult = float(getattr(config, "WATCH_NEAR_MULT", 2.0))
    if near_s <= 0 or near_s >= base or mult <= 0:
        return base
    try:
        if any(_WATCH_NEAR_FLAGS.values()):
            return near_s
    except Exception:  # noqa: BLE001
        pass
    return base


def _watch_batch_put(pending: dict, uid, text: str, kb=None) -> None:
    pending.setdefault(uid, []).append((text, kb))


async def _watch_batch_flush(bot: Bot, pending: dict) -> None:
    """P1: батч watch-очереди — несколько алертов одному пользователю
    уходят одним сообщением (кнопки объединяются), а не спамом."""
    cap = max(1, int(getattr(config, "WATCH_BATCH_SIZE", 4)))
    for uid, items in pending.items():
        if not items:
            continue
        for i in range(0, len(items), cap * 2):
            chunk = items[i:i + cap * 2]
            try:
                if len(chunk) == 1:
                    text, kb = chunk[0]
                    await bot.send_message(uid, text, parse_mode=ParseMode.HTML,
                                           reply_markup=kb,
                                           disable_web_page_preview=True)
                    continue
                parts = [f"📬 <b>Обновления по подпискам</b> ({len(chunk)})", ""]
                rows: list[list[InlineKeyboardButton]] = []
                seen: set[str] = set()
                for text, kb in chunk:
                    parts.append(text)
                    parts.append("")
                    if kb is not None and getattr(kb, "inline_keyboard", None):
                        for row in kb.inline_keyboard:
                            r2 = []
                            for b in row:
                                key = (getattr(b, "url", None)
                                       or getattr(b, "callback_data", None)
                                       or getattr(b, "text", ""))
                                if key and key not in seen:
                                    seen.add(key)
                                    r2.append(b)
                            if r2:
                                rows.append(r2)
                body = "\n".join(parts).strip()
                if len(body) > 3900:
                    body = body[:3850].rstrip() + "\n…"
                mk = (InlineKeyboardMarkup(inline_keyboard=rows)
                      if rows else None)
                await bot.send_message(uid, body, parse_mode=ParseMode.HTML,
                                       reply_markup=mk,
                                       disable_web_page_preview=True)
            except Exception as e:  # noqa: BLE001
                log.warning("watch batch %s: %s", uid, e)


def _digest_title(table: str, key_col: str, key_val, fallback: str) -> str:
    """Название товара из кеша карточки (без сети); fallback — сырой артикул."""
    try:
        got = store.cache_get_any(table, key_col, key_val)
        if got and isinstance(got[1], dict):
            name = got[1].get("name")
            if name:
                return str(name)
    except Exception:  # noqa: BLE001
        pass
    return fallback


async def digest_loop(bot: Bot) -> None:
    """P1: периодический дайджест «ваши подписки подешевели» (DIGEST_*)."""
    if not getattr(config, "DIGEST_ENABLED", False):
        return
    interval = max(3600, int(getattr(config, "DIGEST_INTERVAL_S", 86400)))
    min_pct = float(getattr(config, "DIGEST_MIN_PCT", 5))
    await asyncio.sleep(120)
    while True:
        try:
            lines: dict[int, list[str]] = {}
            for w in store.watch_list():
                base, last = w.get("base_price_u"), w.get("last_price_u")
                if not base or not last or last >= base:
                    continue
                drop = round((1 - last / base) * 100, 1)
                if drop >= min_pct:
                    title = _digest_title("card_cache", "nm", w["nm"],
                                          f"Товар WB {w['nm']}")
                    lines.setdefault(w["user_id"], []).append(
                        f"• {esc(title)}: {money(last)} (−{drop}%)")
            for w in store.ozon_watch_list():
                base, last = w.get("base_price_u"), w.get("last_price_u")
                if base and last and last < base:
                    drop = round((1 - last / base) * 100, 1)
                    if drop >= min_pct:
                        title = _digest_title("ozon_card_cache", "sku",
                                              w["sku"],
                                              f"Товар Ozon {w['sku']}")
                        lines.setdefault(w["user_id"], []).append(
                            f"• {esc(title)}: {money(last)} (−{drop}%)")
            for uid, items in lines.items():
                text = ("📊 <b>Дайджест подписок</b>\n" + "\n".join(items[:20])
                        + "\n\nОткрыть подписки — кнопка «🔔 Подписки и пороги».")
                digest_kb = InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text="🔔 Подписки и пороги",
                                         callback_data="s:subs")]])
                try:
                    await bot.send_message(uid, text,
                                           parse_mode=ParseMode.HTML,
                                           reply_markup=digest_kb)
                except Exception as e:  # noqa: BLE001
                    log.warning("digest %s: %s", uid, e)
            try:
                store.setting_set("digest.last_ts", {"ts": time.time()})
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            log.error("digest_loop: %s", e)
        await asyncio.sleep(interval)


async def feedback_review_loop(bot: Bot) -> None:
    """P1: недельный разбор фидбека (сводка + датасет + блокировки пар)."""
    if not getattr(config, "FEEDBACK_ENABLED", True):
        return
    interval = max(86400, int(getattr(config, "FEEDBACK_REVIEW_INTERVAL_S",
                                      604800)))
    await asyncio.sleep(300)
    while True:
        try:
            rep = semantic.feedback_weekly_report(7)
            try:
                store.setting_set("feedback.weekly_report", {
                    "ts": time.time(),
                    "stats": rep.get("stats"),
                    "rejected": rep.get("rejected_pairs") or [],
                })
            except Exception:  # noqa: BLE001
                pass
            try:
                import json  # noqa: PLC0415
                ds = rep.get("dataset") or []
                if ds:
                    path = config.PROJECT_DIR / "feedback_dataset.json"
                    path.write_text(json.dumps(ds, ensure_ascii=False,
                                               indent=1), encoding="utf-8")
            except Exception as e:  # noqa: BLE001
                log.warning("feedback dataset: %s", e)
            try:
                cal = semantic.calibrate_thresholds(90)
                store.setting_set("semantic.calibration", cal)
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            log.error("feedback_review_loop: %s", e)
        await asyncio.sleep(interval)


async def maintenance_loop() -> None:
    """S6 (22.12.2026): ежечасное техобслуживание — чистка кэшей, сводка
    вчерашних событий, wal_checkpoint(TRUNCATE). Одна строка лога за прогон;
    сбой не роняет задачу."""
    interval = max(600, int(getattr(config, "MAINTENANCE_INTERVAL_S", 3600)))
    while True:
        try:
            removed = store.prune_caches(config.CACHE_KEEP_DAYS)
            store.flush_events()  # Волна A (H2): пачкой буфер событий
            store.day_stats_rollup(1)  # вчера + сегодня
            store.db().execute("PRAGMA wal_checkpoint(TRUNCATE)")
            log.info("maintenance: caches pruned=%d, rollup+checkpoint done",
                     removed)
        except Exception as e:  # noqa: BLE001
            log.warning("maintenance: %s", e)
        await asyncio.sleep(interval)


# S4 (22.12.2026): конкурентный опрос подписок — семафор(5) на площадку
# ограничивает параллелизм, pacing-lock гарантирует зазор >=1.0 с между
# стартами соседних запросов к одному хосту.
_watch_sems: dict[str, asyncio.Semaphore] = {}
_watch_pacing: dict[str, asyncio.Lock] = {}
_watch_last_ts: dict[str, float] = {}


def _watch_sem(platform: str) -> asyncio.Semaphore:
    return _watch_sems.setdefault(platform, asyncio.Semaphore(5))


def _watch_pace(platform: str) -> asyncio.Lock:
    return _watch_pacing.setdefault(platform, asyncio.Lock())


async def _watch_paced(platform: str, fn, min_gap: float = 1.0):
    """Один запрос к хосту площадки: внутри семафора, со зазором min_gap
    между последовательными старта́ми запросов к тому же хосту."""
    async with _watch_sem(platform):
        async with _watch_pace(platform):
            now = time.monotonic()
            last = _watch_last_ts.get(platform)
            if last is not None:
                wait = min_gap - (now - last)
                if wait > 0:
                    await asyncio.sleep(wait)
            _watch_last_ts[platform] = time.monotonic()
        return await fn()


async def watch_loop(bot: Bot) -> None:
    await asyncio.sleep(60)  # прогреться
    while True:
        pending: dict = {}
        mult = float(getattr(config, "WATCH_NEAR_MULT", 2.0))

        # S4: каждая площадка опрашивается своим gather — ошибки одного
        # товара не роняют остальные (return_exceptions), запросы к хосту
        # идут через _watch_paced (семафор 5 + зазор >=1.0 с).
        async def _wb_item(w: dict) -> None:
            nm = w["nm"]
            try:
                card_data, _ = await _watch_paced(
                    "wb", lambda: wb_api.card(nm))
            except wb_api.WbError:
                return
            price_u = _pick_price(nm, card_data)
            if not price_u:
                try:
                    price_u = await find_live_price(
                        nm, (card_data or {}).get("name"))
                except wb_api.WbError:
                    pass
            if not price_u:
                return
            store.record_price(nm, price_u, None)
            _WATCH_NEAR_FLAGS[nm] = (
                _WATCH_NEAR_FLAGS.get(nm, False)
                or _watch_near_check(w.get("target_price_u"), price_u,
                                     mult))
            base = w["base_price_u"] or price_u
            pct = _sub_threshold_pct(w["user_id"], w.get("drop_pct"))
            if _watch_should_notify(price_u, base, pct):
                diff = round((1 - price_u / base) * 100)
                name = (card_data or {}).get("name") or f"Товар {nm}"
                _watch_batch_put(pending, w["user_id"],
                    f"📉 Дешевле на {diff}% (порог {_fmt_pct(pct)}%)!\n"
                    f"{esc(name[:60])}\n"
                    f"Было (твоя база): {money(base)} → стало: "
                    f"<b>{money(price_u)}</b>", buy_kb(nm))
            if _target_hit(w, price_u):
                name = (card_data or {}).get("name") or f"Товар {nm}"
                _watch_batch_put(pending, w["user_id"],
                    f"🎯 Цель достигнута: {money(price_u)} "
                    f"(цель {money(w.get('target_price_u'))})!\n"
                    f"{esc(name[:60])}", buy_kb(nm))
            store.watch_update(w["user_id"], nm, price_u)

        async def _ozon_item(w: dict) -> None:
            sku = w["sku"]
            try:
                card_data = await _watch_paced(
                    "ozon", lambda: ozon_api.card(sku, force=True))
            except ozon_api.OzonError:
                return
            price_u = (card_data.get("price_u")
                       or card_data.get("card_price_u"))
            if not price_u:
                return
            _WATCH_NEAR_FLAGS[sku] = (
                _WATCH_NEAR_FLAGS.get(sku, False)
                or _watch_near_check(w.get("target_price_u"), price_u,
                                     mult))
            base = w["base_price_u"] or price_u
            pct = _sub_threshold_pct(w["user_id"], w.get("drop_pct"))
            if _watch_should_notify(price_u, base, pct):
                diff = round((1 - price_u / base) * 100)
                _watch_batch_put(pending, w["user_id"],
                    f"📉 Дешевле на {diff}% на Ozon (порог {_fmt_pct(pct)}%)!\n"
                    f"{esc((card_data.get('name') or f'Ozon {sku}')[:60])}\n"
                    f"Было (твоя база): {money(base)} → стало: "
                    f"<b>{money(price_u)}</b>",
                    InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="🛒 Купить на Ozon",
                                             url=ozon_url(sku))]]))
            if _target_hit(w, price_u):
                _watch_batch_put(pending, w["user_id"],
                    f"🎯 Цель достигнута на Ozon: {money(price_u)} "
                    f"(цель {money(w.get('target_price_u'))})!\n"
                    f"{esc((card_data.get('name') or f'Ozon {sku}')[:60])}",
                    InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="🛒 Купить на Ozon",
                                             url=ozon_url(sku))]]))
            store.ozon_watch_update(w["user_id"], sku, price_u)

        async def _avito_item(w: dict) -> None:
            try:
                it = await _watch_paced(
                    "avito", lambda: avito_api.item(w["url"], force=True))
            except avito_api.AvitoError:
                return
            price_u = it.get("price_u")
            if not price_u:
                return
            _WATCH_NEAR_FLAGS[w["item_id"]] = (
                _WATCH_NEAR_FLAGS.get(w["item_id"], False)
                or _watch_near_check(w.get("target_price_u"), price_u,
                                     mult))
            base = w["base_price_u"] or price_u
            pct = _sub_threshold_pct(w["user_id"], w.get("drop_pct"))
            if _watch_should_notify(price_u, base, pct):
                diff = round((1 - price_u / base) * 100)
                _watch_batch_put(pending, w["user_id"],
                    f"📉 Дешевле на {diff}% на Авито (порог {_fmt_pct(pct)}%)!\n"
                    f"{esc((it.get('title') or 'Объявление')[:60])}\n"
                    f"Было (твоя база): {money(base)} → стало: "
                    f"<b>{money(price_u)}</b>",
                    InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(
                            text="🛒 Открыть на Авито", url=w["url"])]]))
            if _target_hit(w, price_u):
                _watch_batch_put(pending, w["user_id"],
                    f"🎯 Цель достигнута на Авито: {money(price_u)} "
                    f"(цель {money(w.get('target_price_u'))})!\n"
                    f"{esc((it.get('title') or 'Объявление')[:60])}",
                    InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(
                            text="🛒 Открыть на Авито", url=w["url"])]]))
            store.avito_watch_update(w["user_id"], w["item_id"], price_u)

        async def _yandex_item(w: dict) -> None:
            try:
                it = await _watch_paced(
                    "yandex", lambda: yandex_api.item(w["url"], force=True))
            except yandex_api.YandexError:
                return
            price_u = it.get("price_u")
            if not price_u:
                return
            _WATCH_NEAR_FLAGS[w["item_id"]] = (
                _WATCH_NEAR_FLAGS.get(w["item_id"], False)
                or _watch_near_check(w.get("target_price_u"), price_u,
                                     mult))
            base = w["base_price_u"] or price_u
            pct = _sub_threshold_pct(w["user_id"], w.get("drop_pct"))
            # 23.12.2026: ссылка уведомления — реферальная (ym_partner);
            # при ошибке API — исходный URL; маркировку не выводим.
            ym_href, ym_ad = await _ym_link(w["url"],
                                            it.get("title") or "Товар",
                                            log_event=True)
            _ym_mark = f"\n<i>{esc(ym_ad)}</i>" if ym_ad else ""
            _ym_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="🛒 Открыть",
                    url=ym_href or w["url"])]])
            if _watch_should_notify(price_u, base, pct):
                diff = round((1 - price_u / base) * 100)
                _watch_batch_put(pending, w["user_id"],
                    f"📉 Дешевле на {diff}% на Яндекс Маркете "
                    f"(порог {_fmt_pct(pct)}%)!\n"
                    f"{esc((it.get('title') or 'Товар')[:60])}\n"
                    f"Было (твоя база): {money(base)} → стало: "
                    f"<b>{money(price_u)}</b>{_ym_mark}",
                    _ym_kb)
            if _target_hit(w, price_u):
                _watch_batch_put(pending, w["user_id"],
                    f"🎯 Цель достигнута на Яндекс Маркете: "
                    f"{money(price_u)} (цель "
                    f"{money(w.get('target_price_u'))})!\n"
                    f"{esc((it.get('title') or 'Товар')[:60])}{_ym_mark}",
                    _ym_kb)
            store.yandex_watch_update(w["user_id"], w["item_id"], price_u)

        async def _run_platform(platform: str, items: list, fetch) -> None:
            results = await asyncio.gather(
                *[fetch(w) for w in items], return_exceptions=True)
            for w, res in zip(items, results):
                if isinstance(res, BaseException):
                    log.warning("watch %s %s: %s", platform,
                                w.get("nm") or w.get("sku")
                                or w.get("item_id"), res)

        try:
            await _run_platform("wb", store.watch_list(), _wb_item)
            # Ozon-подписки проверяем через браузерный релей
            await _run_platform("ozon", store.ozon_watch_list(), _ozon_item)
            # Авито-подписки: следим за ценой объявления
            await _run_platform("avito", store.avito_watch_list(), _avito_item)
            # Яндекс-подписки: карточки Маркета
            await _run_platform("yandex", store.yandex_watch_list(),
                                _yandex_item)
        except Exception as e:
            log.error("watch_loop: %s", e)
        try:
            await _watch_batch_flush(bot, pending)
        except Exception as e:  # noqa: BLE001
            log.error("watch_loop flush: %s", e)
        await asyncio.sleep(_watch_near_interval())


# ---------------- запуск ----------------

def setup_logging() -> None:
    for h in list(logging.root.handlers):
        logging.root.removeHandler(h)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(config.PROJECT_DIR / "bot.log",
                                      encoding="utf-8"),
                  logging.StreamHandler()],
    )


class RetryingSession(AiohttpSession):
    """SOCKS5-прокси нестабилен: повторяем сетевые сбои Telegram API."""

    async def make_request(self, bot, method, timeout=None):
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                return await super().make_request(bot, method, timeout)
            except TelegramNetworkError as exc:
                last_err = exc
                await asyncio.sleep(1.0 + attempt)
        raise last_err  # type: ignore[misc]


async def cmd_income(message: Message) -> None:
    """/income — доход владельца по ТакПродаму.

    Решение владельца 16.12.2026: награда/доход покупателю НЕ показывается —
    команда работает только для владельца (TELEGRAM_ADMIN_IDS). Маркировка
    «Реклама» в карточках при этом остаётся обязательной (legal_text).
    """
    uid = message.from_user.id
    if uid not in config.get_admin_ids():
        await message.answer("Доход доступен только владельцу бота.")
        return
    if not takprodam.enabled():
        await message.answer(
            "ТакПродам выключен (TAKPRODAM_ENABLED=0) — доход не считается.")
        return
    try:
        s = await takprodam.income_summary()
    except Exception as e:  # noqa: BLE001 — владельцу нужен ответ, а не трейс
        log.warning("income_summary: сбой %s", type(e).__name__)
        await message.answer("ТакПродам не ответил — попробуйте позже.")
        return
    left_u = max(0, int(s.get("payout_min_u") or 0)
                 - int(s.get("approved_u") or 0))
    lines = [
        "<b>\u0414\u043e\u0445\u043e\u0434 \u2014 \u0422\u0430\u043a\u041f\u0440\u043e\u0434\u0430\u043c</b>",
        "",
        f"\u041d\u0430\u0447\u0438\u0441\u043b\u0435\u043d\u043e: {money(s.get('total_u'))}",
        f"\u041f\u043e\u0434\u0442\u0432\u0435\u0440\u0436\u0434\u0435\u043d\u043e: {money(s.get('approved_u'))}",
        f"\u0412 \u043e\u0436\u0438\u0434\u0430\u043d\u0438\u0438: {money(s.get('pending_u'))}",
        f"\u0414\u043e \u0432\u044b\u043f\u043b\u0430\u0442\u044b: {money(left_u)} "
        f"(\u043f\u043e\u0440\u043e\u0433 {money(s.get('payout_min_u'))})",
        "",
        f"\u041d\u0430\u0447\u0438\u0441\u043b\u0435\u043d\u0438\u0439 \u0432 \u0432\u044b\u0431\u043e\u0440\u043a\u0435: {int(s.get('rows') or 0)}",
    ]
    await message.answer("\n".join(lines), parse_mode=ParseMode.HTML)


async def apply_bot_profile(target_bot: Bot) -> None:
    """Имя и описания бота с эмодзи (решение владельца 17.12.2026).

    Тексты — в config.BOT_PROFILE_* (env-переопределяемые). Ошибка одного
    поля не мешает остальным и не роняет запуск polling.
    """
    calls = (
        ("name", target_bot.set_my_name,
         {"name": config.BOT_PROFILE_NAME}),
        ("short_description", target_bot.set_my_short_description,
         {"short_description": config.BOT_PROFILE_SHORT_DESCRIPTION}),
        ("description", target_bot.set_my_description,
         {"description": config.BOT_PROFILE_DESCRIPTION}),
    )
    for field, fn, kwargs in calls:
        try:
            await fn(**kwargs)
        except Exception as e:  # noqa: BLE001
            log.warning("bot profile %s: %s", field, e)


def make_bot() -> Bot:
    # proxy — строкой: кортеж из одного элемента aiogram трактует как
    # ЦЕПОЧКУ прокси (ChainProxyConnector), у которого нет rdns/family.
    session = RetryingSession(proxy=config.SOCKS5_PROXY)
    # Туннель до нерусского VPS (srv, деплой 12.12.2026): назначения ходят
    # ТОЛЬКО через локальный DNS и IPv4 — rdns/IPv6 на этом туннеле виснут
    # (замерено: curl --socks5-hostname=000, curl -4 --socks5=404).
    try:
        session._connector_init.update(rdns=False, family=socket.AF_INET)
    except AttributeError:  # другая версия aiogram — оставим дефолт
        log.warning("aiogram connector_init недоступен, proxy по умолчанию")
    return Bot(token=config.get_bot_token(), session=session,
               default=DefaultBotProperties(parse_mode=ParseMode.HTML))


async def main() -> None:
    setup_logging()
    store.init_db()
    rtsettings.apply_overrides()  # настройки из веб-панели (БД) → config
    store.prune_events(config.EVENTS_KEEP_DAYS)
    _watch_near_rebuild()  # S7: in-memory флаг nm->bool из таблиц подписок
    try:
        store.day_stats_rollup()
        store.prune_caches(config.CACHE_KEEP_DAYS)
    except Exception as e:  # noqa: BLE001
        log.warning("maintenance: %s", e)
    store.bootstrap_token_from_secrets()
    store.signal_refresh()  # пусть демон сразу снимет свежие куки
    bot = make_bot()
    me = await bot.get_me()
    print("BOT:", me.username)
    global BOT_USERNAME
    BOT_USERNAME = str(getattr(me, "username", "") or "").strip().lstrip("@")
    if TEST:
        try:
            store.flush_events()  # Волна A (H2): буфер на выходе
        except Exception:  # noqa: BLE001
            pass
        await bot.session.close()
        return
    PID = config.PROJECT_DIR / "bot.pid"
    PID.write_text(str(os.getpid()), encoding="ascii")
    dp = Dispatcher()
    dp.message.register(cmd_start, Command("start"))
    dp.message.register(cmd_help, Command("help", "помощь"))
    dp.message.register(cmd_price, Command("цена", "price"))
    dp.message.register(cmd_mysubs, Command("мои_подписки", "subs"))
    dp.message.register(cmd_unsub, Command("отписаться", "unsub"))
    dp.message.register(cmd_compare, Command("сравнить", "compare"))
    dp.message.register(cmd_tariff, Command("tariff", "тариф"))
    dp.message.register(cmd_city, Command("city", "город"))
    dp.message.register(cmd_threshold, Command("порог", "threshold"))
    dp.message.register(cmd_stats, Command("stats", "статистика"))
    dp.message.register(cmd_feedback, Command("feedback", "отзыв",
                                              "обратная_связь"))
    # Доход владельца по партнёрке: в публичное меню BotCommand НЕ добавляем —
    # команда только для владельца, покупатель о доходе не узнаёт (16.12.2026).
    dp.message.register(cmd_income, Command("income"))
    dp.message.register(on_successful_payment, F.successful_payment)
    dp.pre_checkout_query.register(on_pre_checkout)
    dp.message.register(on_photo, F.photo)
    dp.message.register(on_text, F.text)
    dp.message.register(
        lambda m: m.answer("Пришли текст или ссылку 🙂",
                           reply_markup=_nav_kb("s:home")), ~F.text)
    dp.callback_query.register(on_watch_cb, F.data.startswith("w:"))
    dp.callback_query.register(
        # Волна C1 (P2-9): новые кнопки «✅ В подписке» шлют s:unsub;
        # w_done остаётся для старых сообщений (безопасный ack).
        lambda q: q.answer(), F.data == "w_done")
    dp.callback_query.register(on_ozon_watch_cb, F.data.startswith("oz:"))
    dp.callback_query.register(on_avito_watch_cb, F.data.startswith("av:"))
    dp.callback_query.register(on_yandex_watch_cb, F.data.startswith("ym:"))
    dp.callback_query.register(on_start_cb, F.data.startswith("s:"))
    dp.callback_query.register(on_share_cb, F.data.startswith("sh:"))
    dp.callback_query.register(on_share_compare_cb,
                               F.data.startswith("shc:"))
    dp.callback_query.register(on_feedback_cb, F.data.startswith("fb:"))
    dp.callback_query.register(on_survey_cb, F.data.startswith("sv:"))
    dp.callback_query.register(on_admin_fb_cb, F.data.startswith("afb:"))
    dp.callback_query.register(on_compare_cb, F.data.startswith("cmp:"))
    # 26.12.2026 (wave 37): повтор поиска / снятие фильтра бюджета.
    dp.callback_query.register(on_search_retry_cb,
                               F.data.startswith("sb:"))
    dp.inline_query.register(on_inline_query)
    dp.callback_query.register(on_tariff_sbp_check_cb,
                               F.data.startswith("tariff:sbpcheck:"))
    dp.callback_query.register(on_tariff_sbp_cb,
                               F.data.startswith("tariff:sbp:"))
    dp.callback_query.register(on_tariff_card_cb,
                               F.data.startswith("tariff:card:"))
    # 17.12.2026: всё меню — кнопками; в списке команд Telegram оставляем
    # только «/start» (кнопка меню чата). Остальные команды не рекламируем.
    await bot.set_my_commands([
        BotCommand(command="start", description="Открыть меню"),
    ])
    # Имя, краткое описание и описание профиля с эмодзи (17.12.2026).
    await apply_bot_profile(bot)
    task = asyncio.create_task(watch_loop(bot))
    extra_tasks = [asyncio.create_task(digest_loop(bot)),
                   asyncio.create_task(feedback_review_loop(bot)),
                   asyncio.create_task(maintenance_loop()),  # S6
                   asyncio.create_task(growth.growth_report_loop(bot)),
                   asyncio.create_task(growth.feedback_triage_loop(bot)),
                   asyncio.create_task(content_gen.content_loop(bot))]
    # Веб-панель администратора (аналитика, настройки, провайдеры LLM):
    # отдельная фоновая задача; сбой запуска не должен ронять бота.
    web_runner = None
    if getattr(config, "WEBADMIN_ENABLED", False):
        try:
            import webadmin  # noqa: PLC0415 — ленивый импорт (aiohttp.web)
            web_runner = await webadmin.start(bot=bot)
        except Exception as e:  # noqa: BLE001
            log.warning("webadmin: запуск не удался (%s) — работаем без панели",
                        type(e).__name__)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        task.cancel()
        for _t in extra_tasks:
            _t.cancel()
        try:
            store.flush_events()  # Волна A (H2): буфер на выходе
        except Exception:  # noqa: BLE001
            pass
        if web_runner is not None:
            try:
                await web_runner.cleanup()
            except Exception:  # noqa: BLE001
                pass
        # M3 (25.12.2026): закрыть общую LLM-сессию aiohttp на выходе.
        try:
            await verdict.close_llm_sessions()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    asyncio.run(main())
