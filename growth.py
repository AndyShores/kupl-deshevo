# -*- coding: utf-8 -*-
"""23.12.2026: автоматизация продвижения и обратной связи (стратегия роста).

Модуль не хранит секретов; всё состояние — в SQLite (store.py) и
app_settings. Фоновые циклы запускаются из bot.py main и не должны ронять бота.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from pathlib import Path

import config
import store

log = logging.getLogger("growth")

SOURCE_KINDS = ("ad", "ch", "seo", "dir", "partner", "share", "ref", "vk")
CAMPAIGN_KINDS = ("ad", "ch", "seo", "dir", "partner")

# Каталоги ботов для бесплатного размещения (id → площадка).
# Ссылка на бота для каждого: ?start=dir_<id> (атрибуция в /growth).
PROMO_CATALOGS = (
    ("dir_botopedia", "Botopedia", "https://botopedia.io/dobavit.html"),
    ("dir_tgbotlist", "TgBotList", "https://telegram-bot-list.com/ru"),
    ("dir_tgstat", "TGStat", "https://tgstat.ru/"),
    ("dir_telemetr", "Telemetr", "https://telemetr.io/"),
)


# ---------------- настройки времени выполнения ----------------

def _get_bool(key: str, default: bool) -> bool:
    raw = store.setting_get(key, None)
    if raw is None:
        return bool(default)
    return bool(raw)


def _get_int(key: str, default: int) -> int:
    raw = store.setting_get(key, None)
    try:
        return int(raw) if raw is not None else int(default)
    except (TypeError, ValueError):
        return int(default)


def report_enabled() -> bool:
    return _get_bool("growth.report_enabled",
                     getattr(config, "GROWTH_REPORT_ENABLED", True))


def report_hour() -> int:
    return max(0, min(23, _get_int("growth.report_hour",
                                   getattr(config, "GROWTH_REPORT_HOUR", 9))))


def triage_enabled() -> bool:
    return _get_bool("feedback.triage_enabled",
                     getattr(config, "FEEDBACK_TRIAGE_ENABLED", True))


def triage_use_llm() -> bool:
    return _get_bool("feedback.triage_llm",
                     getattr(config, "FEEDBACK_TRIAGE_LLM", False))


def survey_enabled() -> bool:
    return _get_bool("feedback.survey_enabled",
                     getattr(config, "FEEDBACK_SURVEY_ENABLED", True))


def digest_hour() -> int:
    return max(0, min(23, _get_int("admin.digest_hour",
                                   getattr(config, "ADMIN_DIGEST_HOUR", 9))))


def content_enabled() -> bool:
    return _get_bool("content.enabled",
                     getattr(config, "CONTENT_ENABLED", True))


def content_channel() -> str:
    raw = store.setting_get("content.channel_id", "") or ""
    return str(raw or getattr(config, "TG_CHANNEL_ID", "") or "").strip()


def content_hours() -> list[int]:
    raw = store.setting_get("content.hours", None)
    if raw is None:
        raw = getattr(config, "CONTENT_HOURS", "10,18")
    out: list[int] = []
    if isinstance(raw, (list, tuple)):
        items = raw
    else:
        items = str(raw or "").replace(";", ",").split(",")
    for it in items:
        try:
            h = int(str(it).strip())
        except (TypeError, ValueError):
            continue
        if 0 <= h <= 23 and h not in out:
            out.append(h)
    return sorted(out) or [10, 18]


def content_seed_queries() -> list[str]:
    """Темы для автоконтента, когда нет новых поисков пользователей.

    Настройка content.seed_queries (список или строка через запятую/перенос);
    пусто — сид-поиск выключен. Дубликаты и пустые строки отбрасываются.
    """
    raw = store.setting_get("content.seed_queries", None)
    if raw is None:
        raw = getattr(config, "CONTENT_SEED_QUERIES", "") or ""
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = str(raw or "").replace(";", ",").replace("\r", "\n").split("\n")
        parts: list[str] = []
        for chunk in items:
            parts.extend(chunk.split(","))
        items = parts
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        q = " ".join(str(it or "").split())[:120]
        key = q.lower()
        if q and key not in seen:
            seen.add(key)
            out.append(q)
        if len(out) >= 100:
            break
    return out


# ---------------- Instagram (24.12.2026) ----------------

def instagram_enabled() -> bool:
    return _get_bool("content.instagram_enabled",
                     getattr(config, "CONTENT_INSTAGRAM_ENABLED", True))


def instagram_user_id() -> str:
    raw = store.setting_get("content.instagram_user_id", "") or ""
    return str(raw or getattr(config, "INSTAGRAM_USER_ID", "") or "").strip()


def instagram_handle() -> str:
    raw = store.setting_get("content.instagram_handle", "") or ""
    return str(raw or getattr(config, "INSTAGRAM_HANDLE", "") or "").strip()


def instagram_token() -> str:
    raw = store.setting_get("content.instagram_token", "") or ""
    return str(raw or getattr(config, "INSTAGRAM_ACCESS_TOKEN", "") or "").strip()


def instagram_configured() -> bool:
    return bool(instagram_user_id() and instagram_token())


# ---------------- VK (24.12.2026) ----------------

def vk_enabled() -> bool:
    return _get_bool("content.vk_enabled",
                     getattr(config, "CONTENT_VK_ENABLED", True))


def vk_group_id() -> str:
    raw = store.setting_get("content.vk_group_id", "") or ""
    return str(raw or getattr(config, "VK_GROUP_ID", "") or "").strip()


def vk_token() -> str:
    raw = store.setting_get("content.vk_token", "") or ""
    return str(raw or getattr(config, "VK_TOKEN", "") or "").strip()


def vk_configured() -> bool:
    return bool(vk_group_id() and vk_token())


def promo_links() -> list[dict]:
    """Готовые ссылки с метками для каталогов, партнёров, канала и сайта."""
    base = str(getattr(config, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    u = str(getattr(config, "BOT_USERNAME", "") or "").strip().lstrip("@")
    out: list[dict] = []
    if u:
        for code, label, where in PROMO_CATALOGS:
            out.append({"code": code, "label": "Каталог: " + label,
                        "url": f"https://t.me/{u}?start={code}",
                        "where": where})
        out.append({"code": "partner_<id>",
                    "label": "Партнёр (канал/чат)",
                    "url": f"https://t.me/{u}?start=partner_<id>",
                    "where": "замените <id> на ник/номер партнёра"})
    ch = str(getattr(config, "TG_CHANNEL_ID", "") or "").strip()
    if ch.startswith("@"):
        out.append({"code": "channel", "label": "Telegram-канал",
                    "url": "https://t.me/" + ch[1:], "where": ""})
    elif ch.startswith("http"):
        out.append({"code": "channel", "label": "Telegram-канал",
                    "url": ch, "where": ""})
    if base:
        out.append({"code": "rss", "label": "RSS для Дзена и импорта",
                    "url": base + "/rss.xml", "where": "Дзен → добавить RSS-фид"})
        out.append({"code": "site", "label": "Сайт-лендинг",
                    "url": base + "/about", "where": ""})
    return out


def monthly_cap_u() -> int:
    return max(0, _get_int("growth.monthly_cap_u",
                           getattr(config, "ADS_MONTHLY_CAP_U", 0)))


def cac_max_u() -> int:
    try:
        rub = float(store.setting_get(
            "growth.cac_max_rub", getattr(config, "ADS_CAC_MAX_RUB", 50)))
    except (TypeError, ValueError):
        rub = 50.0
    return int(rub * 100)


def ads_enabled() -> bool:
    return _get_bool("ads.enabled", getattr(config, "ADS_ENABLED", False))


def budget_status() -> dict:
    """Сводка бюджета платных кампаний: расход/лимит/перерасход/стоп."""
    now = time.time()
    month_start = now - 30 * 86400
    spent = 0
    over = []
    camps = store.campaign_list()
    for c in camps:
        if c.get("kind") not in ("ad", "ads"):
            continue
        if float(c.get("started_ts") or 0) < month_start and not c.get("cost_u"):
            continue
        cost = int(c.get("cost_u") or 0)
        spent += cost
        if c.get("budget_u") and cost > int(c["budget_u"]):
            over.append(c["code"])
    cap = monthly_cap_u()
    return {
        "ads_enabled": ads_enabled(),
        "monthly_cap_u": cap,
        "spent_u": spent,
        "left_u": max(0, cap - spent) if cap else 0,
        "cap_exceeded": bool(cap and spent > cap),
        "over_budget_campaigns": over,
        "cac_max_u": cac_max_u(),
    }


def settings_snapshot() -> dict:
    return {
        "growth.report_enabled": report_enabled(),
        "growth.report_hour": report_hour(),
        "growth.monthly_cap_u": monthly_cap_u(),
        "growth.cac_max_rub": round(cac_max_u() / 100.0, 2),
        "ads.enabled": ads_enabled(),
        "feedback.triage_enabled": triage_enabled(),
        "feedback.triage_llm": triage_use_llm(),
        "feedback.survey_enabled": survey_enabled(),
        "admin.digest_hour": digest_hour(),
        "content.enabled": content_enabled(),
        "content.channel_id": content_channel(),
        "content.hours": content_hours(),
        "content.seed_queries": content_seed_queries(),
        "content.instagram_enabled": instagram_enabled(),
        "content.instagram_user_id": instagram_user_id(),
        "content.instagram_handle": instagram_handle(),
        "content.instagram_has_token": bool(instagram_token()),
        "content.instagram_configured": instagram_configured(),
        "content.vk_enabled": vk_enabled(),
        "content.vk_group_id": vk_group_id(),
        "content.vk_has_token": bool(vk_token()),
        "content.vk_configured": vk_configured(),
        "promo_links": promo_links(),
        "public_base_url": getattr(config, "PUBLIC_BASE_URL", ""),
        "bot_username": getattr(config, "BOT_USERNAME", ""),
        "budget": budget_status(),
    }


# ---------------- атрибуция / клики ----------------

def parse_payload(arg: str | None) -> dict:
    """Разобрать payload /start: ad_/ch_/seo_/dir_/partner_/share_/ref_."""
    raw = str(arg or "").strip()
    if not raw:
        return {"source": "organic", "code": "", "campaign": "",
                "ref_id": None, "share_id": None}
    head = raw.split("_", 1)[0].lower()
    out = {"source": head if head in SOURCE_KINDS else "other",
           "code": raw[:64], "campaign": "", "ref_id": None,
           "share_id": None}
    if head == "ref":
        try:
            out["ref_id"] = int(raw[4:].split("_", 1)[0] or 0) or None
        except (TypeError, ValueError):
            out["ref_id"] = None
    elif head == "share":
        try:
            out["share_id"] = int(raw[6:].split("_", 1)[0] or 0) or None
        except (TypeError, ValueError):
            out["share_id"] = None
    elif head in CAMPAIGN_KINDS:
        out["campaign"] = raw[:64]
    return out


def attribute_start(uid: int | None, arg: str | None) -> dict:
    """Записать first-touch источник и авто-создать кампанию. Не бросает."""
    info = parse_payload(arg)
    try:
        store.source_register(uid, info["source"],
                              info["campaign"] or info["code"] or None)
        if info["campaign"]:
            store.campaign_ensure(info["campaign"], info["source"],
                                  info["campaign"])
    except Exception as e:  # noqa: BLE001
        log.info("attribute_start: %s", e)
    return info


def log_link_shown(uid: int | None, platform: str, sku: str = "",
                   url: str = "", context: str = "compare") -> None:
    """Учёт показа партнёрской/покупательской ссылки (клик напрямую не виден)."""
    try:
        src = store.user_source_get(uid)
        store.click_log(uid, platform, sku, url, src.get("campaign") or "",
                        context)
        store.event_log(uid, "buy_link", platform=(platform or None),
                        payload=(str(sku or "")[:60] or None))
    except Exception as e:  # noqa: BLE001
        log.debug("log_link_shown: %s", e)


# ---------------- отчёты админу ----------------

def _fmt_rub(u: int | None) -> str:
    try:
        v = int(u or 0) / 100.0
    except (TypeError, ValueError):
        v = 0.0
    if abs(v - round(v)) < 0.005:
        return f"{int(round(v))} ₽"
    return f"{v:.2f} ₽".replace(".", ",")


def daily_report_text(days: int = 1) -> str:
    """Короткий отчёт по воронке/источникам/бюджету (HTML для Telegram)."""
    try:
        g = store.growth_overview(days)
    except Exception as e:  # noqa: BLE001
        return "📊 Отчёт роста: ошибка данных (%s)" % type(e).__name__
    f = g.get("funnel") or {}
    rt = g.get("retention") or {}
    fb = g.get("feedback") or {}
    sources = g.get("sources") or []
    lines = [
        "<b>📊 Отчёт роста за %d дн.</b>" % days,
        f"Старты: {f.get('start', 0)} · активные: {g.get('active_users', 0)} · "
        f"сравнения: {f.get('compare_ok', 0)}",
        f"Шеринг: {f.get('share', 0)} · реф-старты: {f.get('ref_start', 0)} · "
        f"переходы к покупке: {f.get('buy_link', 0)}",
        f"Оплаты: старт {f.get('pay_start', 0)} / успешно {f.get('pay_ok', 0)}",
        "D1: %s · D7: %s" % (
            ("%.0f%%" % (rt["d1"] * 100)) if rt.get("d1") is not None else "—",
            ("%.0f%%" % (rt["d7"] * 100)) if rt.get("d7") is not None else "—"),
    ]
    if sources:
        parts = []
        for s in sources[:6]:
            parts.append("%s: старт %d / акт. %d" % (
                s.get("source"), s.get("starts", 0), s.get("active", 0)))
        lines.append("Источники: " + " · ".join(parts))
    act = [c for c in (g.get("campaigns") or []) if c.get("status") != "archived"]
    if act:
        lines.append("Кампании: " + " · ".join(
            "%s: %d старт/%d акт/%s" % (
                c["code"], c.get("starts", 0), c.get("active", 0),
                (_fmt_rub(c.get("cac_u") * 100 if c.get("cac_u") else 0)
                 if c.get("cac_u") else "CAC —"))
            for c in act[:5]))
    b = budget_status()
    if b.get("monthly_cap_u") or b.get("spent_u"):
        lines.append("Бюджет рекламы: %s из %s%s" % (
            _fmt_rub(b.get("spent_u")), _fmt_rub(b.get("monthly_cap_u"))
            if b.get("monthly_cap_u") else "лимит не задан",
            " · ПЕРЕРАСХОД" if b.get("cap_exceeded") else ""))
    lines.append("Фидбек: всего %d (нег. %d, NPS %s) · новых: %d · задач: %d" % (
        fb.get("total", 0), fb.get("negatives", 0),
        fb.get("nps_avg") if fb.get("nps_avg") is not None else "—",
        (fb.get("by_status") or {}).get("new", 0),
        sum(int(v) for k, v in (fb.get("tasks") or {}).items()
            if k in ("new", "in_progress", "deploy_ready", "backlog"))))
    try:
        pend = store.feedback_pending(1)
        if pend:
            lines.append("Есть неразобранные отзывы — разбор в панели /growth.")
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(lines)


async def send_admin_text(bot, text: str, kb=None) -> int:
    """Отправить текст всем админам (TELEGRAM_ADMIN_IDS). Возвращает число."""
    if bot is None:
        return 0
    sent = 0
    for uid in config.get_admin_ids():
        try:
            kwargs = {"parse_mode": "HTML", "disable_web_page_preview": True}
            if kb is not None:
                kwargs["reply_markup"] = kb
            await bot.send_message(int(uid), text, **kwargs)
            sent += 1
        except Exception as e:  # noqa: BLE001
            log.warning("send_admin_text %s: %s", uid, type(e).__name__)
    return sent


def _admin_panel_url() -> str:
    base = str(getattr(config, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    return base + "/growth" if base else ""


def _digest_kb() -> object | None:
    try:
        from aiogram.types import (InlineKeyboardButton,  # noqa: PLC0415
                                   InlineKeyboardMarkup)
    except Exception:  # noqa: BLE001
        return None
    rows = []
    for t in store.feedback_task_list(20):
        if t.get("status") not in ("new", "deploy_ready"):
            continue
        tid = int(t["id"])
        rows.append([
            InlineKeyboardButton(text=f"▶️ #{tid} В работу",
                                 callback_data=f"afb:{tid}:work"),
            InlineKeyboardButton(text="🚫 Отклонить",
                                 callback_data=f"afb:{tid}:reject"),
        ])
        if len(rows) >= 5:
            break
    url = _admin_panel_url()
    if url:
        rows.append([InlineKeyboardButton(text="📈 Панель продвижения",
                                         url=url)])
    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def growth_report_loop(bot) -> None:
    """Ежедневный отчёт админу (только если за сутки была активность)."""
    await asyncio.sleep(90)
    while True:
        try:
            if report_enabled():
                now = time.localtime()
                day = time.strftime("%Y-%m-%d", now)
                if now.tm_hour >= report_hour() and \
                        store.setting_get("growth.last_report_day") != day:
                    stats = store.stats_period(1)
                    pending = store.feedback_pending(1)
                    if stats.get("events") or pending:
                        text = daily_report_text(1)
                        sent = await send_admin_text(bot, text)
                        if sent:
                            store.setting_set("growth.last_report_day", day)
                            store.event_log(None, "growth_report_sent",
                                            payload=day)
        except Exception as e:  # noqa: BLE001
            log.warning("growth_report_loop: %s", type(e).__name__)
        await asyncio.sleep(300)


# ---------------- авто-триаж обратной связи ----------------

_P0_RE = re.compile(r"(?i)(деньг|оплат|списал|украл|безопасн|взлом|"
                     r"мошенн|карт[аыу]|паспорт)")
_BUG_RE = re.compile(r"(?i)(не работает|не работают|ошибк|сбой|баг|"
                     r"не приходит|не отвечает|виснет|таймаут|пусто|"
                     r"не нашёл|не нашел|не находит|не могу)")
_MATCH_RE = re.compile(r"(?i)(не тот|другой товар|перепутал|аксессуар|"
                       r"не совпад|цена не|дороже|дешевле на самом|"
                       r"неверн|неправильн)")
_SPEED_RE = re.compile(r"(?i)(медленн|долго|тормоз)")
_FEATURE_RE = re.compile(r"(?i)(добавьте|добавить|хочу|было бы|"
                         r"предлож|фич|сделайте)")
_PRAISE_RE = re.compile(r"(?i)(спасибо|класс|супер|удобно|отлично|"
                        r"помогло|круто)")


def classify_feedback(rec: dict) -> dict:
    """Правила классификации отзыва → category/priority/title/positive."""
    kind = str(rec.get("kind") or "match")
    verdict = str(rec.get("verdict") or "")
    text = str(rec.get("text") or "").strip()
    score = rec.get("score")
    out = {"category": "other", "priority": 3, "title": "Отзыв",
           "positive": False}
    if kind == "match":
        if verdict == "other":
            out.update(category="match", priority=1,
                       title="Сравнение: предложен другой товар")
        elif verdict == "unsure":
            out.update(category="match", priority=2,
                       title="Сравнение: спорное совпадение товара")
        elif verdict == "same":
            out.update(category="match", priority=3, title="Сравнение: верно",
                       positive=True)
        else:
            out.update(category="match", priority=3, title="Оценка сравнения")
        return out
    if kind == "help":
        if score == 0:
            out.update(category="quality", priority=1,
                       title="Поиск не помог пользователю")
        else:
            out.update(category="quality", priority=3,
                       title="Поиск помог", positive=True)
        return out
    if kind in ("nps", "nps_comment"):
        try:
            sc = int(score) if score is not None else 8
        except (TypeError, ValueError):
            sc = 8
        if sc <= 6:
            out.update(category="satisfaction", priority=2,
                       title="Низкий NPS (0–6)")
        elif sc <= 8:
            out.update(category="satisfaction", priority=3,
                       title="Средний NPS (7–8)")
        else:
            out.update(category="satisfaction", priority=3,
                       title="Высокий NPS (9–10)", positive=True)
        if text:
            out["title"] += ": " + text[:60]
        return out
    low = text.lower()
    if _PRAISE_RE.search(low) and not _BUG_RE.search(low) and \
            not _MATCH_RE.search(low):
        return {"category": "praise", "priority": 3,
                "title": "Благодарность", "positive": True}
    if _P0_RE.search(low):
        return {"category": "money_safety", "priority": 0,
                "title": "Деньги/безопасность: " + (text[:50] or kind),
                "positive": False}
    if _BUG_RE.search(low):
        return {"category": "bug", "priority": 1,
                "title": "Сбой: " + (text[:50] or kind), "positive": False}
    if _MATCH_RE.search(low):
        return {"category": "match", "priority": 1,
                "title": "Качество сравнения: " + (text[:50] or kind),
                "positive": False}
    if _SPEED_RE.search(low):
        return {"category": "speed", "priority": 2,
                "title": "Скорость: " + (text[:50] or kind), "positive": False}
    if _FEATURE_RE.search(low):
        return {"category": "feature", "priority": 3,
                "title": "Идея: " + (text[:50] or kind), "positive": False}
    if kind in ("bug",):
        return {"category": "bug", "priority": 1,
                "title": "Сбой: " + (text[:50] or kind), "positive": False}
    return {"category": "other", "priority": 3,
            "title": (text[:60] or "Отзыв: " + kind), "positive": False}


async def classify_with_llm(rec: dict) -> dict | None:
    """LLM-уточнение категории/важности для свободного текста (фолбэк — None)."""
    text = str(rec.get("text") or "").strip()
    if len(text) < 8:
        return None
    try:
        import verdict  # noqa: PLC0415
        if not verdict.llm_enabled():
            return None
    except Exception:  # noqa: BLE001
        return None
    prompt = (
        "Классифицируй отзыв пользователя Telegram-бота сравнения цен. "
        "Верни СТРОГО JSON без пояснений: "
        '{"category":"bug|match|money_safety|speed|ux|feature|praise|other",'
        '"priority":0-3,"title":"кратко по-русски до 60 символов"}. '
        "0 — деньги/безопасность, 1 — сбой/неверное сравнение, "
        "2 — скорость/UX, 3 — идея/прочее.\n\nОтзыв: " + text[:800]
    )
    try:
        import verdict  # noqa: PLC0415
        raw = await verdict.llm_chat(prompt, temperature=0.1, max_tokens=120,
                                     review=False, total_timeout=20)
    except Exception as e:  # noqa: BLE001
        log.info("triage llm: %s", type(e).__name__)
        return None
    if not raw:
        return None
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    cats = ("bug", "match", "money_safety", "speed", "ux", "feature",
            "praise", "other")
    cat = str(data.get("category") or "other").strip().lower()
    if cat not in cats:
        cat = "other"
    try:
        prio = max(0, min(3, int(data.get("priority", 3))))
    except (TypeError, ValueError):
        prio = 3
    title = str(data.get("title") or "").strip()[:80] or "Отзыв"
    return {"category": cat, "priority": prio, "title": title,
            "positive": cat == "praise"}


def _task_spec(cluster: dict, sample_rec: dict | None = None) -> str:
    sample = ""
    if sample_rec:
        sample = (sample_rec.get("text") or "")[:400]
        if not sample and sample_rec.get("verdict"):
            sample = f"verdict={sample_rec.get('verdict')}"
    return (
        "GOAL: fix user-reported issue cluster #%s: %s\n"
        "CATEGORY: %s; PRIORITY: P%s; REPORTS: %s\n"
        "CTX: bot 'Купи дешевле' (kupl-dev), store.py feedback cluster %s, "
        "context_json=%s, sample=%s\n"
        "ACCEPT: reproduce -> fix -> add regression test in wave*_selftest -> "
        "run selftest+eval/golden_check, report STATUS/FILES/TESTS/RISKS.\n"
        "DENY: touch secrets/.env, money/billing, prod configs, deploy.\n"
        "OUT: EN compressed report; commit/deploy only after owner approval."
        % (cluster.get("id"), cluster.get("title"), cluster.get("category"),
           cluster.get("priority"), cluster.get("count"),
           cluster.get("id"), (sample_rec or {}).get("context_json", "")[:200],
           sample[:400]))


async def triage_pending(bot=None, limit: int = 50) -> dict:
    """Разобрать новые отзывы: классификация, кластер, задача, статус."""
    processed = tasks_created = 0
    llm_calls = 0
    for rec in store.feedback_pending(limit):
        try:
            info = classify_feedback(rec)
            if triage_use_llm() and not info.get("positive") and \
                    len(str(rec.get("text") or "")) >= 8 and llm_calls < 5:
                llm_calls += 1
                alt = await classify_with_llm(rec)
                if alt:
                    info.update(alt)
            fid = int(rec["id"])
            cid = None
            if not info.get("positive"):
                cid = store.feedback_cluster_add_or_inc(
                    info["title"], info["category"], info["priority"],
                    sample=str(rec.get("text") or rec.get("verdict") or ""))
                # M2 (25.12.2026): точечное чтение кластера вместо
                # перечитывания списка (100 записей) на каждую запись.
                cl = store.feedback_cluster_get(cid)
                if cl and int(cl.get("priority", 3)) <= 2 and (
                        int(cl.get("count", 0)) >= 2
                        or int(cl.get("priority", 3)) == 1):
                    tid = store.feedback_task_ensure(
                        cid, "Исправить: " + cl.get("title", "")[:160],
                        _task_spec(cl, rec))
                    if tid:
                        try:
                            inbox = config.PROJECT_DIR / "feedback_inbox"
                            inbox.mkdir(exist_ok=True)
                            spec_path = inbox / f"task_{tid}.md"
                            if not spec_path.exists():
                                spec_path.write_text(
                                    _task_spec(cl, rec), encoding="utf-8")
                        except Exception:  # noqa: BLE001
                            pass
                        tasks_created += 1
            store.feedback_update(
                fid, status="triaged", priority=int(info["priority"]),
                cluster_id=cid)
            processed += 1
        except Exception as e:  # noqa: BLE001
            log.warning("triage %s: %s", rec.get("id"), type(e).__name__)
    if processed:
        log.info("triage: processed=%d tasks_touched=%d", processed,
                 tasks_created)
    return {"processed": processed, "tasks": tasks_created}


def digest_text() -> str:
    """Дайджест фидбека для админа (новые, кластеры, задачи, NPS)."""
    g = store.growth_overview(1)
    fb = g.get("feedback") or {}
    lines = ["<b>💬 Обратная связь за сутки</b>",
             "Новых: %d · всего: %d · негатив: %d · NPS: %s" % (
                 (fb.get("by_status") or {}).get("new", 0), fb.get("total", 0),
                 fb.get("negatives", 0),
                 fb.get("nps_avg") if fb.get("nps_avg") is not None else "—")]
    recent = store.feedback_list_ext(1, limit=5)
    if recent:
        lines.append("")
        lines.append("<b>Последние:</b>")
        for r in recent[:5]:
            score = f" [{r.get('score')}]" if r.get("score") is not None else ""
            txt = (r.get("text") or r.get("verdict") or r.get("kind") or "")[:80]
            lines.append("• #%s %s%s: %s" % (
                r.get("id"), r.get("kind") or "match", score, txt))
    clusters = [c for c in store.feedback_cluster_list(5)
                if c.get("status") == "open"]
    if clusters:
        lines.append("")
        lines.append("<b>Кластеры:</b>")
        for c in clusters:
            lines.append("• P%s ×%s %s" % (
                c.get("priority"), c.get("count"), c.get("title")))
    tasks = [t for t in store.feedback_task_list(10)
             if t.get("status") == "new"]
    if tasks:
        lines.append("")
        lines.append("<b>Задачи (ждут решения):</b>")
        for t in tasks[:5]:
            lines.append("• #%s %s" % (t.get("id"), t.get("title")))
    return "\n".join(lines)


async def feedback_triage_loop(bot) -> None:
    """Авто-триаж отзывов каждые 15–30 мин + ежедневный дайджест админу."""
    interval = max(300, int(getattr(config, "FEEDBACK_TRIAGE_INTERVAL_S",
                                    1800)))
    await asyncio.sleep(60)
    while True:
        try:
            if triage_enabled():
                await triage_pending(bot)
            now = time.localtime()
            day = time.strftime("%Y-%m-%d", now)
            if now.tm_hour >= digest_hour() and \
                    store.setting_get("admin.last_digest_day") != day:
                last_ts = float(store.setting_get("admin.last_digest_ts", 0)
                                or 0)
                fresh = [r for r in store.feedback_list_ext(3, limit=50)
                         if float(r.get("ts") or 0) > last_ts]
                if fresh:
                    kb = _digest_kb()
                    sent = await send_admin_text(bot, digest_text(), kb=kb)
                    if sent:
                        store.setting_set("admin.last_digest_day", day)
                        store.setting_set("admin.last_digest_ts", time.time())
        except Exception as e:  # noqa: BLE001
            log.warning("feedback_triage_loop: %s", type(e).__name__)
        await asyncio.sleep(interval)


# ---------------- недельный дайджест, шеринг, экономия (волна 34, 26.12.2026) ----------------
#
# Дайджест «что подешевело» строится детерминированно из подписок
# (base_price_u против last_price_u на всех 4 площадках). LLM-полировка
# опциональна и выключена по умолчанию (DIGEST_LLM / digest.llm).
# Флаги читаются через getattr: config.py может не содержать их.

_WATCH_LIST_FUNCS = (
    ("wb", "watch_list", "nm"),
    ("ozon", "ozon_watch_list", "sku"),
    ("avito", "avito_watch_list", "item_id"),
    ("yandex", "yandex_watch_list", "item_id"),
)

_WATCH_FALLBACK_TITLE = {
    "wb": "Товар WB {id}",
    "ozon": "Товар Ozon {id}",
    "avito": "Объявление Авито {id}",
    "yandex": "Товар Маркета {id}",
}


def digest_enabled() -> bool:
    """DIGEST_ENABLED из config; False, если флага нет (дефолт — выключено)."""
    return bool(getattr(config, "DIGEST_ENABLED", False))


def digest_min_pct() -> float:
    try:
        return float(getattr(config, "DIGEST_MIN_PCT", 5))
    except (TypeError, ValueError):
        return 5.0


def digest_use_llm() -> bool:
    """LLM-полировка дайджеста; выключена по умолчанию."""
    return _get_bool("digest.llm", getattr(config, "DIGEST_LLM", False))


def _money_u(u) -> str:
    """Копейки → '1 240 ₽' (пробел-разделитель, как в остальном боте)."""
    try:
        v = round(int(u or 0) / 100.0)
    except (TypeError, ValueError):
        return "—"
    return "{:,.0f}".format(v).replace(",", " ") + " ₽"


def _fmt_pct(p) -> str:
    try:
        v = float(p)
    except (TypeError, ValueError):
        return "0 %"
    if abs(v - round(v)) < 0.05:
        return "%d %%" % int(round(v))
    return ("%.1f" % v).replace(".", ",") + " %"


def _plural_ru(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    if 11 <= n % 100 <= 14:
        return many
    d = n % 10
    if d == 1:
        return one
    if 2 <= d <= 4:
        return few
    return many


def _watch_title(platform: str, uid: int | None, w: dict) -> str:
    """Название подписки: name строки → watch_name_get → кеш карточки →
    честный фолбэк с id. Ничего не выдумывает."""
    name = str(w.get("name") or "").strip()
    if name:
        return name[:120]
    item_id = w.get("nm") or w.get("sku") or w.get("item_id")
    if uid and callable(getattr(store, "watch_name_get", None)):
        try:
            name = str(store.watch_name_get(uid, platform, item_id) or "")
            if name.strip():
                return name.strip()[:120]
        except Exception:  # noqa: BLE001
            pass
    if platform == "wb" and callable(getattr(store, "cache_get_any", None)):
        try:
            got = store.cache_get_any("card_cache", "nm", item_id)
            if got and isinstance(got[1], dict) and got[1].get("name"):
                return str(got[1]["name"])[:120]
        except Exception:  # noqa: BLE001
            pass
    if platform == "ozon" and callable(getattr(store, "cache_get_any", None)):
        try:
            got = store.cache_get_any("ozon_card_cache", "sku", item_id)
            if got and isinstance(got[1], dict) and got[1].get("name"):
                return str(got[1]["name"])[:120]
        except Exception:  # noqa: BLE001
            pass
    return _WATCH_FALLBACK_TITLE[platform].format(id=item_id)


def collect_watch_drops(uid: int | None = None) -> list[dict]:
    """Снижения по подпискам: base_price_u против last_price_u (все площадки).

    Read-only. uid=None — все пользователи. Сортировка: по экономии убыв.
    """
    out: list[dict] = []
    for platform, list_fn_name, id_col in _WATCH_LIST_FUNCS:
        list_fn = getattr(store, list_fn_name, None)
        if not callable(list_fn):
            continue
        try:
            rows = list_fn() or []
        except Exception as e:  # noqa: BLE001
            log.debug("collect_watch_drops %s: %s", platform, e)
            continue
        for w in rows:
            try:
                w_uid = int(w.get("user_id") or 0)
            except (TypeError, ValueError):
                w_uid = 0
            if uid is not None and w_uid != int(uid):
                continue
            try:
                base = int(w.get("base_price_u") or 0)
                last = int(w.get("last_price_u") or 0)
            except (TypeError, ValueError):
                base = last = 0
            if base <= 0 or last <= 0 or last >= base:
                continue
            saved_u = base - last
            drop_pct = round((1 - last / base) * 100, 1)
            out.append({
                "platform": platform,
                "item_id": w.get(id_col),
                "name": _watch_title(platform, w_uid, w),
                "base_u": base,
                "last_u": last,
                "saved_u": saved_u,
                "drop_pct": drop_pct,
                "url": str(w.get("url") or ""),
            })
    out.sort(key=lambda d: (-int(d["saved_u"]), -float(d["drop_pct"])))
    return out


def _watch_count(uid: int) -> int:
    total = 0
    for platform, list_fn_name, _id_col in _WATCH_LIST_FUNCS:
        list_fn = getattr(store, list_fn_name, None)
        if not callable(list_fn):
            continue
        try:
            rows = list_fn() or []
        except Exception:  # noqa: BLE001
            continue
        total += sum(1 for w in rows
                     if int(w.get("user_id") or 0) == int(uid))
    return total


def build_digest_text(drops: list[dict], watch_total: int,
                      compare_saved_u: int = 0,
                      compare_count: int = 0,
                      max_items: int = 10) -> str:
    """Чистый билдер текста дайджеста (без store/сети) — тестируем вживую.

    drops: [{'name','base_u','last_u','saved_u','drop_pct'}, ...] (любые).
    Стиль: «ты», конкретные цифры, честно, когда данных нет.
    """
    lines = ["📊 <b>Твоя неделя по ценам</b>", ""]
    if watch_total <= 0:
        lines.append("Подписок пока нет — сообщать не о чем.")
        lines.append("Скинь ссылку на товар и нажми «🔔 Следить за ценой» — "
                     "сообщу, когда цена упадёт.")
        return "\n".join(lines)
    if not drops:
        words = _plural_ru(watch_total, "товар", "товара", "товаров")
        lines.append("За неделю ничего не подешевело. Слежу за %d %s."
                     % (watch_total, words))
        lines.append("Сообщу, как только цена упадёт.")
        return "\n".join(lines)
    total_saved = sum(int(d.get("saved_u") or 0) for d in drops)
    lines.append("Против твоих баз цен подписки просели на <b>%s</b>."
                 % _money_u(total_saved))
    lines.append("")
    lines.append("<b>Что подешевело:</b>")
    for d in drops[:max_items]:
        name = html.escape(str(d.get("name") or "Товар"))
        lines.append("• %s — %s вместо %s (−%s, экономия %s)" % (
            name, _money_u(d.get("last_u")), _money_u(d.get("base_u")),
            _fmt_pct(d.get("drop_pct")), _money_u(d.get("saved_u"))))
    if len(drops) > max_items:
        more = len(drops) - max_items
        words = _plural_ru(more, "товар", "товара", "товаров")
        lines.append("…и ещё %d %s — смотри в подписках." % (more, words))
    best = drops[0]
    lines.append("")
    lines.append("Самая выгодная находка: %s — %s." % (
        html.escape(str(best.get("name") or "Товар")),
        _money_u(best.get("last_u"))))
    if compare_saved_u > 0:
        words = _plural_ru(compare_count, "сравнение", "сравнения",
                           "сравнений")
        lines.append("На сравнениях ты уже сэкономил %s (%d %s)."
                     % (_money_u(compare_saved_u), compare_count, words))
    lines.append("")
    lines.append("Дальше: открой подписки — если цена ещё держится, "
                 "самое время купить.")
    return "\n".join(lines)


def weekly_digest_payload(uid: int, min_pct: float | None = None) -> dict:
    """Персональный payload недельного дайджеста (детерминированный).

    saved_u — сумма снижений по подпискам (base − last); drops — все
    снижения, shown — с порогом min_pct (DIGEST_MIN_PCT); best — крупнейшее.
    """
    if min_pct is None:
        min_pct = digest_min_pct()
    drops = collect_watch_drops(uid)
    watch_total = _watch_count(uid)
    shown = [d for d in drops if float(d["drop_pct"]) >= min_pct]
    try:
        st = store.user_stats_get(uid) if callable(
            getattr(store, "user_stats_get", None)) else {}
    except Exception:  # noqa: BLE001
        st = {}
    compare_saved_u = int(st.get("saved_u") or 0)
    compare_count = int(st.get("save_count") or 0)
    text = build_digest_text(drops, watch_total, compare_saved_u,
                             compare_count)
    if drops:
        next_action = ("Открой подписки и проверь цены — самое время купить.")
    elif watch_total > 0:
        next_action = "Ничего делать не нужно — сообщу при первом снижении."
    else:
        next_action = ("Добавь товар в подписки: кнопка «🔔 Следить за ценой» "
                       "под карточкой.")
    return {
        "uid": int(uid),
        "saved_u": sum(int(d["saved_u"]) for d in drops),
        "drops": drops,
        "shown": shown,
        "best": drops[0] if drops else None,
        "watch_total": watch_total,
        "compare_saved_u": compare_saved_u,
        "compare_count": compare_count,
        "text": text,
        "next_action": next_action,
    }


async def polish_digest_text(text: str) -> str:
    """Опциональная LLM-полировка (DIGEST_LLM/digest.llm). Выключена по
    умолчанию; при любой ошибке — исходный текст. Факты не добавляет."""
    if not digest_use_llm() or not text:
        return text
    try:
        import verdict  # noqa: PLC0415
        if not verdict.llm_enabled():
            return text
        raw = await verdict.llm_chat(
            "Перепиши дайджест в тоне бота «Купи дешевле»: обращение на «ты», "
            "конкретные цифры, без пафоса и клише. Не добавляй фактов, "
            "цен и цифр, которых нет в тексте. Верни только текст дайджеста, "
            "без пояснений.\n\n" + text[:1500],
            temperature=0.2, max_tokens=400, review=False, total_timeout=20)
    except Exception as e:  # noqa: BLE001
        log.info("digest llm polish: %s", type(e).__name__)
        return text
    return str(raw or "").strip() or text


# ---------------- шеринг после N сравнений (волна 34) ----------------

def share_prompt_n() -> int:
    """После скольких завершённых сравнений показывать приглашение шеринга."""
    try:
        return max(1, int(getattr(config, "SHARE_PROMPT_AFTER_N", 3)))
    except (TypeError, ValueError):
        return 3


def _latest_share(uid: int) -> dict | None:
    """Read-only: последняя запись shares пользователя (для ссылки /p/<token>)."""
    con = None
    try:
        con = store.db()
        row = con.execute(
            "SELECT id, name, save_u, pct, token FROM shares "
            "WHERE user_id=? ORDER BY id DESC LIMIT 1", (int(uid),)
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:  # noqa: BLE001
                pass
    if not row:
        return None
    sid = int(row[0])
    token = str(row[4] or "")
    if not token and callable(getattr(store, "share_token_ensure", None)):
        try:
            token = str(store.share_token_ensure(sid) or "")
        except Exception:  # noqa: BLE001
            token = ""
    return {"id": sid, "name": str(row[1] or ""), "save_u": int(row[2] or 0),
            "pct": int(row[3] or 0), "token": token}


def share_prompt_payload(uid: int | None) -> dict:
    """Payload приглашения шеринга после N сравнений. Только билдер —
    ничего не отправляет и не пишет в store. Дедуп: событие share_prompt."""
    out = {"should_prompt": False, "compares_done": 0, "n": share_prompt_n(),
           "text": "", "link": "", "ref_link": ""}
    if not uid:
        return out
    uid = int(uid)
    count_fn = getattr(store, "user_event_count", None)
    if callable(count_fn):
        try:
            out["compares_done"] = int(count_fn(uid, "compare_ok") or 0)
            shown = int(count_fn(uid, "share_prompt") or 0)
        except Exception:  # noqa: BLE001
            return out
    else:
        return out
    if out["compares_done"] < out["n"] or shown > 0:
        return out
    bot_u = str(getattr(config, "BOT_USERNAME", "") or "").strip().lstrip("@")
    if bot_u:
        out["ref_link"] = f"https://t.me/{bot_u}?start=ref_{uid}"
    sh = _latest_share(uid)
    base = str(getattr(config, "PUBLIC_BASE_URL", "") or "").rstrip("/")
    if sh and sh.get("token") and base:
        out["link"] = base + "/p/" + sh["token"]
    n = out["compares_done"]
    words = _plural_ru(n, "сравнение", "сравнения", "сравнений")
    if out["link"]:
        out["text"] = (
            "📤 %d %s — ты уже знаешь, где дешевле. Показывай друзьям: "
            "отправь им эту ссылку.\n%s" % (n, words, out["link"]))
    elif out["ref_link"]:
        out["text"] = (
            "📤 %d %s — ты уже знаешь, где дешевле. Поделись ботом с другом: "
            "пусть тоже найдёт, где дешевле.\n%s" % (n, words, out["ref_link"]))
    else:
        out["text"] = (
            "📤 %d %s — ты уже знаешь, где дешевле. Расскажи о боте друзьям — "
            "им это пригодится." % (n, words))
    out["should_prompt"] = True
    return out


# ---------------- счётчик экономии (read-only, волна 34) ----------------

def savings_summary(uid: int) -> dict:
    """Агрегат экономии пользователя: сравнения (user_stats) + подписки
    (base − last). Read-only; при отсутствии данных — нули."""
    try:
        st = store.user_stats_get(uid) if callable(
            getattr(store, "user_stats_get", None)) else {}
    except Exception:  # noqa: BLE001
        st = {}
    compare_saved_u = int(st.get("saved_u") or 0)
    compare_count = int(st.get("save_count") or 0)
    drops = collect_watch_drops(uid)
    watch_saved_u = sum(int(d["saved_u"]) for d in drops)
    return {
        "uid": int(uid),
        "compare_saved_u": compare_saved_u,
        "compare_count": compare_count,
        "watch_saved_u": watch_saved_u,
        "watch_drops": len(drops),
        "total_u": compare_saved_u + watch_saved_u,
    }
