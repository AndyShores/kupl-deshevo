# -*- coding: utf-8 -*-
"""Конфигурация проекта «Купить дешевле» (WB).

Все секреты и пути — из .env рядом с этим файлом; ничего не хардкодится.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent

# .env проекта (в git не попадает)
load_dotenv(PROJECT_DIR / ".env", override=False)

# --- пути ---
TOKEN_FILE = PROJECT_DIR / "token.json"
DB_FILE = PROJECT_DIR / "cache.db"
NEED_REFRESH_FLAG = PROJECT_DIR / "need_refresh"
EDGE_PROFILE_DIR = PROJECT_DIR / "edge-profile"

# --- Telegram ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
# Фолбэк: прочитать из секретного файла (строка «kupl_deshevo_bot (...): <token>»)
BOT_TOKENS_FILE = os.getenv(
    "BOT_TOKENS_FILE",
    r"C:\Users\Andy\Documents\Проект по умолчанию\secrets\bots-tokens-2026-12.txt",
)

# --- оформление профиля бота (17.12.2026, решение владельца): имя, краткое
# описание (в профиле) и описание (в пустом чате) с эмодзи. Лимиты Telegram:
# имя <= 64, краткое описание <= 120, описание <= 512 символов.
# Верификационный код TakProdam в конце описания сохраняется.
BOT_PROFILE_NAME = os.getenv(
    "BOT_PROFILE_NAME", "💸 Купи дешевле — WB, Ozon, Яндекс Маркет, Авито 🔎")
BOT_PROFILE_SHORT_DESCRIPTION = os.getenv(
    "BOT_PROFILE_SHORT_DESCRIPTION",
    "🔎 Найду тот же товар дешевле на WB, Ozon, Яндекс Маркете и Авито, "
    "проверю отзывы и подскажу: брать или подождать 💰")
BOT_PROFILE_DESCRIPTION = os.getenv(
    "BOT_PROFILE_DESCRIPTION",
    "🛒 Пришли ссылку на товар Wildberries, Ozon, Яндекс Маркета или "
    "объявление Авито — сравню "
    "с другими продавцами и похожими объявлениями, проверю отзывы и признаки "
    "скама, дам честный вердикт: брать, торговаться или подождать.\n\n"
    "✨ Умею: поиск лучшей цены по всем продавцам, риск-флаги отзывов, подбор "
    "товара по запросу и слежение за ценой — сообщу, когда подешевеет 🔔\n\n"
    "🎁 Бесплатно и без регистрации.\n\n"
    "8fa4088b-4443-4d06-99dd-99b34b51f0d9")


def get_bot_token() -> str:
    """Токен бота: сначала BOT_TOKEN из .env, иначе из секретного файла."""
    if BOT_TOKEN:
        return BOT_TOKEN
    try:
        text = Path(BOT_TOKENS_FILE).read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    for line in text.splitlines():
        if "kupl_deshevo_bot" in line and ":" in line:
            tail = line.split(":", 1)[1].strip()
            if tail:
                return tail.split()[0]
    return ""


def get_admin_ids() -> list[int]:
    raw = os.getenv("TELEGRAM_ADMIN_IDS", "251025863")
    out = []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.append(int(part))
    return out


SOCKS5_PROXY = os.getenv("SOCKS5_PROXY", "socks5://127.0.0.1:10808")

# --- Edge / CDP ---
EDGE_EXE = os.getenv(
    "EDGE_EXE",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)
CDP_PORT = int(os.getenv("CDP_PORT", "9222"))
CDP_VERSION_URL = f"http://127.0.0.1:{CDP_PORT}/json/version"

# --- WB ---
WB_UA = os.getenv("WB_UA", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/148.0.0.0 Safari/537.36")
DEVICEID = os.getenv("DEVICEID", "")
WB_COOKIES_FILE = os.getenv(
    "WB_COOKIES_FILE",
    r"C:\Users\Andy\Documents\Проект по умолчанию\secrets\wb-cookies-2026-12.txt",
)
WB_DEST = os.getenv("WB_DEST", "1259570991")
# Общий Query для всех __internal-эндпоинтов (проверено, см. research/wb-api-factsheet)
WB_QUERY = (
    f"appType=1&curr=rub&dest={WB_DEST}&spp=30"
    "&lat=55.753462&lon=37.62215&lang=ru&hide_vflags=4294967296&ab_testing=false"
)
WB_BASE = "https://www.wildberries.ru"
# Скидка оплаты с WB Кошельком у анонимного покупателя (сайт WB показывает её
# на карточке: 4 114 ₽ → 3 990 ₽ при 3%). Значение настраиваемое: WB меняет его.
WB_WALLET_DISCOUNT_PCT = float(os.getenv("WB_WALLET_DISCOUNT_PCT", "3"))

# --- Ozon/Avito browser relay ---
RELAY_PORT = int(os.getenv("RELAY_PORT", "9077"))
RELAY_CDP_PORT = int(os.getenv("RELAY_CDP_PORT", "9335"))
EDGE_RELAY_PROFILE_DIR = PROJECT_DIR / "edge-relay-profile"
RELAY_URL = f"http://127.0.0.1:{RELAY_PORT}"
OZON_BASE = "https://www.ozon.ru"
AVITO_BASE = "https://www.avito.ru"
YANDEX_BASE = "https://market.yandex.ru"
AVITO_COOKIES_FILE = PROJECT_DIR / "avito-cookies.json"
# Волна 5A: куки Яндекс Маркета из файла — необязательные. Пустая строка =
# куки не используются (прежнее поведение). Формат файла: HTTP-заголовок
# «n=v; n2=v2» одной строкой либо Netscape/Chrome cookies.txt — определяется
# по содержимому (yandex_api._cookies).
YANDEX_COOKIES_FILE = os.getenv("YANDEX_COOKIES_FILE", "")
# Троттлинг лога «ЯМ: нет выдачи (проверь куки/релей)», сек (волна 5A):
# предупреждение о недоступном ЯМ не чаще одного раза в этот интервал
# (образец — WB_TOKEN_ALERT_GAP_S ниже).
YANDEX_STALE_ALERT_S = int(os.getenv("YANDEX_STALE_ALERT_S", "1800"))
OZON_FETCH_TIMEOUT = float(os.getenv("OZON_FETCH_TIMEOUT", "60"))

# --- кеш Ozon (секунды) ---
OZON_CARD_TTL = int(os.getenv("OZON_CARD_TTL", "10800"))
OZON_SELLERS_TTL = int(os.getenv("OZON_SELLERS_TTL", "3600"))
OZON_REVIEWS_TTL = int(os.getenv("OZON_REVIEWS_TTL", "86400"))
OZON_SEARCH_TTL = int(os.getenv("OZON_SEARCH_TTL", "1800"))

# --- кеш Авито (секунды) ---
AVITO_ITEM_TTL = int(os.getenv("AVITO_ITEM_TTL", "3600"))
AVITO_SEARCH_TTL = int(os.getenv("AVITO_SEARCH_TTL", "1800"))

# --- кеш Яндекс Маркета (секунды) ---
YANDEX_ITEM_TTL = int(os.getenv("YANDEX_ITEM_TTL", "10800"))
YANDEX_SEARCH_TTL = int(os.getenv("YANDEX_SEARCH_TTL", "1800"))

# --- ТакПродам (партнёрская платформа Admitad; волна 5Б, 16.12.2026) ---
# Источник парт-ссылок, цен офферов и комиссий. Выключено по умолчанию:
# включается только после явного «вкл» владельцем (TAKPRODAM_ENABLED=1).
# Токен: кабинет app.takprodam.ru → «Генерация API токена»; хранится в .env.
# ВАЖНО: у API нет текстового поиска — каталог берётся по category_id, поэтому
# клиент кэширует категории и фильтрует тайтлы локально (takprodam.py).
TAKPRODAM_ENABLED = os.getenv("TAKPRODAM_ENABLED", "0") == "1"
TAKPRODAM_TOKEN = os.getenv("TAKPRODAM_TOKEN", "")
# id подтверждённой площадки (@kupl_deshevo_bot); 0 = не задан (клиент молчит)
TAKPRODAM_SOURCE_ID = int(os.getenv("TAKPRODAM_SOURCE_ID", "0") or 0)
TAKPRODAM_BASE = os.getenv("TAKPRODAM_BASE", "https://api.takprodam.ru/v2/publisher")
TAKPRODAM_TIMEOUT = float(os.getenv("TAKPRODAM_TIMEOUT", "30"))
# лимит страницы API (максимум по документации — 1000)
TAKPRODAM_PAGE_LIMIT = int(os.getenv("TAKPRODAM_PAGE_LIMIT", "1000"))
TAKPRODAM_CATEGORY_TTL = int(os.getenv("TAKPRODAM_CATEGORY_TTL", "86400"))
TAKPRODAM_PRODUCT_TTL = int(os.getenv("TAKPRODAM_PRODUCT_TTL", "21600"))
TAKPRODAM_COMMISSION_TTL = int(os.getenv("TAKPRODAM_COMMISSION_TTL", "3600"))
# Троттлинг предупреждения о недоступности/просрочке токена, сек
TAKPRODAM_ALERT_GAP_S = int(os.getenv("TAKPRODAM_ALERT_GAP_S", "1800"))

# --- Волна 5В: подмена ссылок на партнёрские (16.12.2026) ---
# Порог подбора товара — консервативный: минимум общих стемов ядра названия,
# доля Жаккара, допуск расхождения цены (оффер обязан быть той же цены, иначе
# ссылка уводит на другой SKU). Значения меняются через .env, не в коде.
TAKPRODAM_MATCH_MIN_TOKENS = int(os.getenv("TAKPRODAM_MATCH_MIN_TOKENS", "3"))
TAKPRODAM_MATCH_MIN_JACCARD = float(os.getenv("TAKPRODAM_MATCH_MIN_JACCARD", "0.5"))
TAKPRODAM_PRICE_TOL = float(os.getenv("TAKPRODAM_PRICE_TOL", "0.15"))
# Сколько категорий каталога смотреть и сколько товаров держать в памяти
TAKPRODAM_MAX_CATEGORIES = int(os.getenv("TAKPRODAM_MAX_CATEGORIES", "8"))
TAKPRODAM_CATALOG_LIMIT = int(os.getenv("TAKPRODAM_CATALOG_LIMIT", "4000"))
# Прогрев кэша каталога при пустом кэше: сколько категорий и не чаще N сек
TAKPRODAM_WARM_CATEGORIES = int(os.getenv("TAKPRODAM_WARM_CATEGORIES", "3"))
TAKPRODAM_WARM_GAP_S = int(os.getenv("TAKPRODAM_WARM_GAP_S", "900"))
# subid — канал атрибуции клика для владельца (не для покупателя)
TAKPRODAM_SUBID_PREFIX = os.getenv("TAKPRODAM_SUBID_PREFIX", "kupl")
# Маркировка рекламы, если в оффере нет legal_text (закон, не раскрытие дохода)
TAKPRODAM_AD_MARK = os.getenv("TAKPRODAM_AD_MARK", "Реклама")

# --- Яндекс Маркет: реферальная программа (API v3 affiliate; 23.12.2026) ---
# Ссылки Маркета с атрибуцией (clid) + маркировка рекламы (ERID) + заказы.
# Кабинет: distribution.yandex.ru (договор заключён). OAuth-ключ со scope
# market_referral:api выдаётся на oauth.yandex.ru и живёт только в .env.
# Выключено по умолчанию: включается владельцем (YM_PARTNER_ENABLED=1).
YM_PARTNER_ENABLED = os.getenv("YM_PARTNER_ENABLED", "0") == "1"
YM_PARTNER_TOKEN = os.getenv("YM_PARTNER_TOKEN", "")
# CLID типа «Партнёрские ссылки» из кабинета Дистрибуции; 0 = не задан
YM_PARTNER_CLID = int(os.getenv("YM_PARTNER_CLID", "0") or 0)
# Токен ERID креатива (POST /marking, ОРД Яндекса); без него не подменяем
YM_PARTNER_ERID = os.getenv("YM_PARTNER_ERID", "")
YM_PARTNER_BASE = os.getenv("YM_PARTNER_BASE",
                            "https://api.content.market.yandex.ru/v3/affiliate")
YM_PARTNER_TIMEOUT = float(os.getenv("YM_PARTNER_TIMEOUT", "10"))
YM_PARTNER_TTL = int(os.getenv("YM_PARTNER_TTL", "604800"))
# isUseDiscount=1 отдаёт часть вознаграждения покупателю скидкой (по умолчанию 0)
YM_PARTNER_USE_DISCOUNT = os.getenv("YM_PARTNER_USE_DISCOUNT", "0") == "1"
# Необязательный VID для отдельной аналитики ссылок в кабинете
YM_PARTNER_VID = os.getenv("YM_PARTNER_VID", "")
YM_PARTNER_ALERT_GAP_S = int(os.getenv("YM_PARTNER_ALERT_GAP_S", "1800"))
# 23.12.2026 (решение владельца): строку рекламной маркировки в сообщениях не
# выводим. ERID по-прежнему передаётся в API и остаётся в реферальной ссылке.
YM_PARTNER_AD_MARK = os.getenv("YM_PARTNER_AD_MARK", "")

# TTL куки-токена (фактическая жизнь 25–35 мин; берём консервативно)
TOKEN_TTL_SEC = int(os.getenv("TOKEN_TTL_SEC", "1200"))
# Как часто демон переснимает/продлевает куки
DAEMON_CHECK_INTERVAL = int(os.getenv("DAEMON_CHECK_INTERVAL", "30"))
DAEMON_REFRESH_INTERVAL = int(os.getenv("DAEMON_REFRESH_INTERVAL", "720"))
# 18.12.2026 (прогон 999): сколько ждать демон, если токен инвалидирован/протух
# (демон проверяет флаг раз в 30 с + 8 с навигация Edge).
WB_TOKEN_WAIT_SEC = float(os.getenv("WB_TOKEN_WAIT_SEC", "45"))

# --- Бюджет поиска (23.12.2026, решение владельца): «до 15000» = полоса
# ~9000–15500, а не «ищи от нуля». Низ — 60% бюджета, верх — +3,33% (запас
# на товары у верхней границы). Действует только для бюджета от 1000 ₽.
SEARCH_BUDGET_FLOOR_RATIO = float(os.getenv("SEARCH_BUDGET_FLOOR_RATIO", "0.6"))
SEARCH_BUDGET_TOP_RATIO = float(os.getenv("SEARCH_BUDGET_TOP_RATIO", "1.0333"))
SEARCH_BUDGET_FLOOR_MIN_CAP = int(os.getenv("SEARCH_BUDGET_FLOOR_MIN_CAP", "1000"))

# --- LLM (OpenAI-совместимая, прямой HTTP без прокси) ---
# 24.12.2026 (владелец): локальные провайдеры бота = текущая конфигурация:
#   tesla     — .74, пара V100 (слоты 8095/8096), роутер 8081, qwen4-bel-iq3;
#   tesla4070 — .77, 2× RTX 4070 (слоты 8097/8098), роутер 8081, qwen4-bel-iq3
#               (бывшее имя scout; старый алиас qwen4-bel-scout удалён — 404);
#   fevm      — .150:8080, Qwen4-35B-A3B UD-Q4_K_XL (резидентная с 21.12.2026),
#               1 слот; берётся, когда заняты все 4 GPU-слота.
# Порядок по умолчанию: tesla → tesla4070 → fevm. Всё переопределяется .env.
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://192.168.1.74:8081/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen4-bel-iq3")
# .77 (2× RTX 4070): имя провайдера tesla4070; старые env SCOUT_* — fallback.
TESLA4070_BASE_URL = os.getenv(
    "TESLA4070_BASE_URL",
    os.getenv("SCOUT_BASE_URL", "http://192.168.1.77:8081/v1"))
GPT_API_KEY = os.getenv("GPT_API_KEY", "")
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "120"))
# Общий дедлайн цепочки (секунды): после него — шаблонный фолбэк.
LLM_TOTAL_TIMEOUT = float(os.getenv("LLM_TOTAL_TIMEOUT", "150"))
# Ожидание первого чанка от fevm: если слот занят чужим запросом, запрос
# встаёт в очередь — не ждём дольше этого и уходим к scout/tesla.
LLM_QUEUE_WAIT = float(os.getenv("LLM_QUEUE_WAIT", "10"))
# После таймаута fevm не долбим её каждым кругом (запрос встаёт в очередь
# и может остаться «призраком»), пауза до следующей пробы.
LLM_FEVM_COOLDOWN = float(os.getenv("LLM_FEVM_COOLDOWN", "25"))
# Режим размышлений модели: "off" (по умолчанию — быстрые короткие вердикты
# без reasoning-токенов), "low"/"high" и т.п. Пустая строка — не передавать.
LLM_REASONING_EFFORT = os.getenv("LLM_REASONING_EFFORT", "off")

# fevm (192.168.1.150:8080): ключ отдельный от роутера 8081; дефолтная
# резидентная модель с 21.12.2026 — Qwen4-35B-A3B UD-Q4_K_XL (+MTP).
FEVM_BASE_URL = os.getenv("FEVM_BASE_URL", "http://192.168.1.150:8080/v1")
FEVM_MODEL = os.getenv("FEVM_MODEL", "qwen4-35b-a3b-uncensored-ud-q4-k-xl")
FEVM_API_KEY = os.getenv("FEVM_API_KEY", "")
FEVM_REASONING_EFFORT = os.getenv("FEVM_REASONING_EFFORT", "off")
FEVM_MODELS_URL = os.getenv("FEVM_MODELS_URL",
                            FEVM_BASE_URL.rstrip("/") + "/models")

# tesla (.74, роутер 8081): пара V100 (8095/8096).
# tesla4070 (.77, роутер 8081): 2× RTX 4070 (8097/8098), занятость — по обоим слотам.
TESLA_MODEL = os.getenv("TESLA_MODEL", "qwen4-bel-iq3")
TESLA_REASONING_EFFORT = os.getenv("TESLA_REASONING_EFFORT", "off")
TESLA4070_MODEL = os.getenv("TESLA4070_MODEL", LLM_MODEL)
TESLA4070_REASONING_EFFORT = os.getenv(
    "TESLA4070_REASONING_EFFORT",
    os.getenv("LLM_REASONING_EFFORT", "off"))
TESLA4070_SLOTS_URLS = [u.strip() for u in os.getenv(
    "TESLA4070_SLOTS_URLS",
    os.getenv("SCOUT_SLOTS_URLS",
              "http://192.168.1.77:8097/slots,http://192.168.1.77:8098/slots")
).split(",") if u.strip()]
# Устаревшая одиночная переменная (совместимость со старыми .env); если задана
# и список TESLA4070_SLOTS_URLS не переопределён явно — используется как один слот.
TESLA4070_SLOTS_URL = os.getenv("TESLA4070_SLOTS_URL",
                                os.getenv("SCOUT_SLOTS_URL", ""))
TESLA_SLOTS_URLS = [u.strip() for u in os.getenv(
    "TESLA_SLOTS_URLS",
    "http://192.168.1.74:8095/slots,http://192.168.1.74:8096/slots"
).split(",") if u.strip()]
# Ключ bel-server для /slots (--api-key local; не секрет роутера 8081).
SLOTS_API_KEY = os.getenv("SLOTS_API_KEY", "local")

# Проверка/правка ответов qwen4 моделью fevm (когда fevm свободна).
LLM_REVIEW = os.getenv("LLM_REVIEW", "1").strip().lower() not in ("0", "false", "no", "off")
LLM_REVIEW_TIMEOUT = float(os.getenv("LLM_REVIEW_TIMEOUT", "60"))
LLM_REVIEW_QUEUE_WAIT = float(os.getenv("LLM_REVIEW_QUEUE_WAIT", "5"))
LLM_REVIEW_MAX_TOKENS = int(os.getenv("LLM_REVIEW_MAX_TOKENS", "900"))

LLM_ENDPOINTS = {
    "tesla": {
        "name": "tesla",
        "base_url": LLM_BASE_URL,
        "model": TESLA_MODEL,
        "api_key": GPT_API_KEY,
        "effort": TESLA_REASONING_EFFORT,
        "status_url": "",
        "slots_urls": TESLA_SLOTS_URLS,
        "busy_when": "all",
        "queue_wait": 0.0,
    },
    "tesla4070": {
        "name": "tesla4070",
        "base_url": TESLA4070_BASE_URL,
        "model": TESLA4070_MODEL,
        "api_key": GPT_API_KEY,
        "effort": TESLA4070_REASONING_EFFORT,
        "status_url": "",
        "slots_urls": (TESLA4070_SLOTS_URLS
                       if (os.getenv("TESLA4070_SLOTS_URLS")
                           or os.getenv("SCOUT_SLOTS_URLS"))
                       else ([TESLA4070_SLOTS_URL] if TESLA4070_SLOTS_URL
                             else TESLA4070_SLOTS_URLS)),
        "busy_when": "all",
        "queue_wait": 0.0,
    },
    "fevm": {
        "name": "fevm",
        "base_url": FEVM_BASE_URL,
        "model": FEVM_MODEL,
        "api_key": FEVM_API_KEY,
        "effort": FEVM_REASONING_EFFORT,
        "status_url": FEVM_MODELS_URL,
        "slots_urls": [],
        "busy_when": "any",
        "queue_wait": LLM_QUEUE_WAIT,
    },
}
# Старое имя провайдера .77 (scout) в env/сохранённых настройках → tesla4070.
LLM_PROVIDER_ALIASES = {"scout": "tesla4070"}
LLM_CHAIN = [
    LLM_PROVIDER_ALIASES.get(x.strip(), x.strip())
    for x in os.getenv("LLM_CHAIN", "tesla,tesla4070,fevm").split(",")
    if LLM_PROVIDER_ALIASES.get(x.strip(), x.strip()) in LLM_ENDPOINTS
] or ["tesla"]


def llm_enabled() -> bool:
    """Есть ли хоть один настроенный (с ключом) endpoint в цепочке."""
    return any(LLM_ENDPOINTS[n].get("api_key") for n in LLM_CHAIN)
# Порог «подозрительно дёшево относительно своей карточки»: оффер дешевле
# source_price * SUSPICIOUS_VS_SOURCE_RATIO исключается из 🏆 и помечается
# предупреждением (защита от фейк-лотов и аксессуаров).
SUSPICIOUS_VS_SOURCE_RATIO = float(os.getenv("SUSPICIOUS_VS_SOURCE_RATIO", "0.5"))
# Минимальная выгода (доля) для рекомендации б/у Авито вместо нового товара.
AVITO_MIN_SAVING_RATIO = float(os.getenv("AVITO_MIN_SAVING_RATIO", "0.15"))

# --- семантический слой (17.12.2026): структурированная карточка от LLM,
# память решений и история цен. При недоступности/таймауте LLM — откат на
# детерминированные правила (strategies.is_accessory и т.п.).
SEMANTIC_ENABLED = os.getenv("SEMANTIC_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off")
# Дедлайн одного вызова семантики (секунды); не блокируем сравнение надолго.
# 17.12.2026: замер на проде — 4 названия ≈ 9–13 с (медленный слот), поэтому
# батч 4 и запас 25 с; один товар укладывается в 3–6 с.
SEMANTIC_TIMEOUT = float(os.getenv("SEMANTIC_TIMEOUT", "25"))
SEMANTIC_CARD_TTL_DAYS = int(os.getenv("SEMANTIC_CARD_TTL_DAYS", "120"))
SEMANTIC_DECISION_TTL_DAYS = int(os.getenv("SEMANTIC_DECISION_TTL_DAYS", "180"))
# S1 (22.12.2026): кэш вердиктов мэтчинга «тот же товар» (match_cache), дней.
MATCH_CACHE_TTL_DAYS = int(os.getenv("MATCH_CACHE_TTL_DAYS", "7"))
# Максимум названий в одном запросе извлечения карточек.
SEMANTIC_BATCH_MAX = int(os.getenv("SEMANTIC_BATCH_MAX", "4"))
# Порог уверенности, при котором семантика дополнительно ставит отказ
# «не сам товар» (отказ правил семантика не отменяет — политика A2).
SEMANTIC_ACC_ADD_MIN = float(os.getenv("SEMANTIC_ACC_ADD_MIN", "0.85"))
# 22.12.2026 (P0 точность): конфликт rule_acc vs semantic product с
# уверенностью >= порога — не отказывать одним правилом, считать спорным и
# отдавать в LLM-проверку кандидатов.
SEMANTIC_CONFLICT_MIN = float(os.getenv("SEMANTIC_CONFLICT_MIN", "0.85"))
# 22.12.2026 (P0 виральность): минимальная выгода для кнопки «Поделиться» и
# бонусных слотов за приглашённого друга (после его первого сравнения).
SHARE_MIN_PCT = int(os.getenv("SHARE_MIN_PCT", "5"))
REF_BONUS_SLOTS = int(os.getenv("REF_BONUS_SLOTS", "1"))
# Имя бота для deep-link (заполняется из get_me при старте; env — фолбэк).
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
# Ценовая аномалия по своей истории цен: минимум наблюдений и окно (дни).
PRICE_HIST_MIN_N = int(os.getenv("PRICE_HIST_MIN_N", "5"))
PRICE_HIST_DAYS = int(os.getenv("PRICE_HIST_DAYS", "90"))

# --- кеш (секунды) ---
SEARCH_TTL = 15 * 60
CARD_TTL = 3 * 3600
DUP_TTL = 30 * 60
REVIEW_URL_TTL = 24 * 3600
REVIEWS_TTL = 24 * 3600

# --- watch-подписки ---
WATCH_INTERVAL_SEC = int(os.getenv("WATCH_INTERVAL_SEC", "1800"))  # 30 мин
WATCH_DROP_PCT = float(os.getenv("WATCH_DROP_PCT", "10"))
# Допустимый диапазон персонального порога в процентах.
WATCH_DROP_PCT_MIN = float(os.getenv("WATCH_DROP_PCT_MIN", "1"))
WATCH_DROP_PCT_MAX = float(os.getenv("WATCH_DROP_PCT_MAX", "90"))
# Готовые значения порога для кнопок (через запятую; целые проценты).
WATCH_DROP_PCT_PRESETS = [
    int(x.strip()) for x in
    os.getenv("WATCH_DROP_PCT_PRESETS", "5,10,15,20").split(",")
    if x.strip().lstrip("-").isdigit()
]

# --- тарифы отслеживания (решения владельца 11.12.2026) ---
# Бесплатно 1 отслеживание; 99 ₽/мес — 5; 299 ₽/мес — безлимит.
# Оплата 1) Telegram Stars (XTR) — работает сразу, без внешних аккаунтов;
#        2) ЮKassa (карты + СБП) через токен платёжного провайдера от BotFather —
#           кнопки «в рублях» появляются, только когда токен задан в .env.
TARIFF_FREE_LIMIT = int(os.getenv("TARIFF_FREE_LIMIT", "1"))
TARIFF_PRO5_LIMIT = int(os.getenv("TARIFF_PRO5_LIMIT", "5"))
TARIFF_PRO5_STARS = int(os.getenv("TARIFF_PRO5_STARS", "99"))
TARIFF_UNLIM_STARS = int(os.getenv("TARIFF_UNLIM_STARS", "299"))
TARIFF_DAYS = int(os.getenv("TARIFF_DAYS", "30"))
# Рублёвые цены в копейках (для счетов ЮKassa, currency RUB)
TARIFF_PRO5_PRICE_K = int(os.getenv("TARIFF_PRO5_PRICE_K", "9900"))
TARIFF_UNLIM_PRICE_K = int(os.getenv("TARIFF_UNLIM_PRICE_K", "29900"))
# Токен платёжного провайдера ЮKassa (выдаётся в @BotFather → Payments).
# Пустая строка = рублёвые счета скрыты, работают только звёзды.
YOOKASSA_PROVIDER_TOKEN = os.getenv("YOOKASSA_PROVIDER_TOKEN", "")
# Эквайринг Т-Банка (Тинькофф): карты и СБП через платёжную страницу банка
# (tbank_api.py: Init → PaymentURL → poll GetState). Пустые значения =
# рублёвые кнопки скрыты. Тестовый терминал оканчивается на DEMO.
TBANK_TERMINAL_KEY = os.getenv("TBANK_TERMINAL_KEY", "")
TBANK_PASSWORD = os.getenv("TBANK_PASSWORD", "")
# Чек 54-ФЗ в Receipt каждого Init (терминал владельца требует Receipt):
# режим налогообложения и ставка НДС для позиции.
TBANK_TAXATION = os.getenv("TBANK_TAXATION", "usn_income")
TBANK_TAX = os.getenv("TBANK_TAX", "none")
# Сколько минут фоновая задача ждёт подтверждения платежа Т-Банка
TBANK_POLL_MIN = int(os.getenv("TBANK_POLL_MIN", "10"))
# Автосравнение после каждой карточки (решение владельца 12.12.2026): после
# вердикта бот сам прогоняет «где дешевле» по четырём площадкам. 0 — только
# по кнопке «🔀 Где ещё дешевле» / команде /сравнить.
AUTO_COMPARE = os.getenv("AUTO_COMPARE", "1") == "1"
# Город для сравнения доставки и сроков, пока пользователь не ответил на
# вопрос при /start (или не задал /city).
DEFAULT_CITY = os.getenv("DEFAULT_CITY", "Москва")
# Интервал повтора алерта админу о мёртвом токене WB, сек (волна 4E): сам
# лог пишется на каждый запрос, в Telegram — не чаще этого интервала.
WB_TOKEN_ALERT_GAP_S = int(os.getenv("WB_TOKEN_ALERT_GAP_S", "1800"))
# 18.12.2026 (жалоба владельца): системные алерты token_daemon в Telegram
# (мёртвый токен WB, сбои Edge/CDP) по умолчанию НЕ шлются — только лог.
# Включаются явно: WB_ADMIN_ALERTS_TELEGRAM=1 в .env или админке.
WB_ADMIN_ALERTS_TELEGRAM = os.getenv(
    "WB_ADMIN_ALERTS_TELEGRAM", "0").strip().lower() in ("1", "true", "yes", "on")
# Дополнение к списку многословных городов для Авито: "сочи=sochi,..."
# (однословные транслитерируются автоматически, см. avito_api.city_slug).
AVITO_CITY_MAP = os.getenv("AVITO_CITY_MAP", "")
# Сколько дней хранить события статистики (таблица events, /stats).
EVENTS_KEEP_DAYS = int(os.getenv("EVENTS_KEEP_DAYS", "90"))

# --- P1/P2 (22.12.2026, system_research_20261222.md) ---
# Кэш офферов по 4 площадкам (ключ: concept+город+источник). 0 — выключить.
OFFERS_CACHE_TTL_S = int(os.getenv("OFFERS_CACHE_TTL_S", "600"))
OFFERS_NEG_TTL_S = int(os.getenv("OFFERS_NEG_TTL_S", "120"))
# Таймаут одной площадки в параллельном сборе офферов, сек.
# S1 (22.12.2026): снижен 45 → 25 — медленные площадки режутся раньше,
# а недостающие данные добираются устаревшим кэшем (см. cross.offers).
PLATFORM_TIMEOUT_S = float(os.getenv("PLATFORM_TIMEOUT_S", "25"))
# Circuit breaker площадок: N подряд отказов → пауза cooldown сек.
PLATFORM_BREAKER_FAILS = int(os.getenv("PLATFORM_BREAKER_FAILS", "3"))
PLATFORM_BREAKER_COOLDOWN_S = int(os.getenv("PLATFORM_BREAKER_COOLDOWN_S", "600"))
# Watch-очередь: размер батча параллельных fetch и «чаще опрос около цели».
WATCH_BATCH_SIZE = int(os.getenv("WATCH_BATCH_SIZE", "4"))
WATCH_NEAR_MULT = float(os.getenv("WATCH_NEAR_MULT", "2.0"))
WATCH_NEAR_INTERVAL_S = int(os.getenv("WATCH_NEAR_INTERVAL_S", "600"))
# Целевая цена подписки (копейки/рубли? — храним в «копейках» *_u как цены офферов).
TARGET_PRICE_MIN_U = int(os.getenv("TARGET_PRICE_MIN_U", "10000"))
TARGET_PRICE_MAX_U = int(os.getenv("TARGET_PRICE_MAX_U", "10000000000"))
# Фидбек 👍/👎/🤔 и недельный разбор/датасет.
FEEDBACK_ENABLED = os.getenv("FEEDBACK_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off")
FEEDBACK_REVIEW_INTERVAL_S = int(os.getenv("FEEDBACK_REVIEW_INTERVAL_S", "604800"))
# Дайджест подписок (раз в сутки; 0 — выключить). Волна 30 (26.12.2026,
# решение владельца): включён по умолчанию.
DIGEST_ENABLED = os.getenv("DIGEST_ENABLED", "1").strip().lower() in (
    "1", "true", "yes", "on")
DIGEST_INTERVAL_S = int(os.getenv("DIGEST_INTERVAL_S", "86400"))
DIGEST_MIN_PCT = float(os.getenv("DIGEST_MIN_PCT", "5"))
# Vision-поиск по скриншоту (OpenAI-совместимый endpoint; пусто = выключено).
VISION_ENABLED = os.getenv("VISION_ENABLED", "0").strip().lower() in (
    "1", "true", "yes", "on")
VISION_API_URL = os.getenv("VISION_API_URL", "")
VISION_API_KEY = os.getenv("VISION_API_KEY", "")
VISION_MODEL = os.getenv("VISION_MODEL", "")
VISION_TIMEOUT = float(os.getenv("VISION_TIMEOUT", "40"))
VISION_MAX_BYTES = int(os.getenv("VISION_MAX_BYTES", "5242880"))
# Публичная ссылка /p/<token> в веб-панели (OG-превью для мессенджеров).
# Волна A (M5, 24.12.2026): дефолт — env/config, не хардкод дев-хоста как
# «молчаливый» прод-дефолт. Пустая строка обрабатывается gracefully
# (post_image_url/sitemap пропускают ссылки); PUBLIC_BASE_URL_FALLBACK —
# ЯРЛЫКОВЫЙ конфигурируемый фолбэк (по умолчанию дев-хост) при пустом env.
PUBLIC_BASE_URL_FALLBACK = os.getenv("PUBLIC_BASE_URL_FALLBACK",
                                     "http://192.168.1.74:8099")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", PUBLIC_BASE_URL_FALLBACK)
# Волна A (M13, 24.12.2026): стабильный секрет подписи URL картинок постов
# (HMAC); отвязан от пароля панели — ротация пароля не ломает старые ссылки.
POST_IMAGE_SECRET = os.getenv("POST_IMAGE_SECRET", "")
# --- 23.12.2026: продвижение, фидбек-автоматика, контент (стратегия роста) ---
GROWTH_REPORT_ENABLED = os.getenv("GROWTH_REPORT_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off")
GROWTH_REPORT_HOUR = int(os.getenv("GROWTH_REPORT_HOUR", "9"))
FEEDBACK_TRIAGE_ENABLED = os.getenv("FEEDBACK_TRIAGE_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off")
FEEDBACK_TRIAGE_INTERVAL_S = int(os.getenv("FEEDBACK_TRIAGE_INTERVAL_S", "1800"))
FEEDBACK_TRIAGE_LLM = os.getenv("FEEDBACK_TRIAGE_LLM", "0").strip().lower() in (
    "1", "true", "yes", "on")
FEEDBACK_SURVEY_ENABLED = os.getenv("FEEDBACK_SURVEY_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off")
ADMIN_DIGEST_HOUR = int(os.getenv("ADMIN_DIGEST_HOUR", "9"))
CONTENT_ENABLED = os.getenv("CONTENT_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off")
CONTENT_HOURS = os.getenv("CONTENT_HOURS", "10,18")
TG_CHANNEL_ID = os.getenv("TG_CHANNEL_ID", "").strip()
# --- 24.12.2026: Instagram (Meta Graph API, Business/Creator аккаунт) ---
# Публикация подборок: картинка /post/<id>/image.jpg + подпись (текст поста).
# Токен/ID можно задать здесь или в панели (/growth → настройки автоматизации).
CONTENT_VK_ENABLED = os.getenv("CONTENT_VK_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off", "")
VK_GROUP_ID = os.getenv("VK_GROUP_ID", "").strip()
VK_TOKEN = os.getenv("VK_TOKEN", "").strip()
VK_API_BASE = os.getenv("VK_API_BASE", "https://api.vk.com/method")
VK_API_VERSION = os.getenv("VK_API_VERSION", "5.199")
VK_TIMEOUT = float(os.getenv("VK_TIMEOUT", "60"))

CONTENT_INSTAGRAM_ENABLED = os.getenv("CONTENT_INSTAGRAM_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off")
INSTAGRAM_GRAPH_BASE = os.getenv("INSTAGRAM_GRAPH_BASE",
                                 "https://graph.facebook.com").rstrip("/")
INSTAGRAM_GRAPH_VERSION = os.getenv("INSTAGRAM_GRAPH_VERSION", "v23.0")
INSTAGRAM_USER_ID = os.getenv("INSTAGRAM_USER_ID", "").strip()
INSTAGRAM_ACCESS_TOKEN = os.getenv("INSTAGRAM_ACCESS_TOKEN", "").strip()
INSTAGRAM_HANDLE = os.getenv("INSTAGRAM_HANDLE", "").strip()
INSTAGRAM_TIMEOUT = float(os.getenv("INSTAGRAM_TIMEOUT", "60"))
# Шрифты для PNG-карточки поста (пусто — системные DejaVu/Liberation/Arial).
INSTAGRAM_IMAGE_FONT = os.getenv("INSTAGRAM_IMAGE_FONT", "")
INSTAGRAM_IMAGE_FONT_BOLD = os.getenv("INSTAGRAM_IMAGE_FONT_BOLD", "")
# --- каталожные ссылки и подвал (волна D2, L11/L12): URL-шаблоны каталогов
# WB/Ozon и домен подвала обложки вынесены в конфиг (раньше хардкод в bot.py и
# content_gen.py). Фолбэки — текущие прод-значения (ярко помечены); всё
# переопределяется через .env. Шаблон каталога содержит плейсхолдер {nm}/{sku}.
FOOTER_DOMAIN = os.getenv("FOOTER_DOMAIN", "kupdeshevo.ru")
CATALOG_URL_WB = os.getenv(
    "CATALOG_URL_WB", "https://www.wildberries.ru/catalog/{nm}/detail.aspx")
CATALOG_URL_OZON = os.getenv(
    "CATALOG_URL_OZON", "https://www.ozon.ru/product/{sku}/")
# 26.12.2026: URL-шаблоны поисковых страниц площадок — кнопки «🔎 …» под
# выдачей текстового поиска по всем 4 площадкам. Плейсхолдеры: {q} —
# quote(query); у Авито дополнительно {region} — слаг города.
SEARCH_URL_WB = os.getenv(
    "SEARCH_URL_WB",
    "https://www.wildberries.ru/catalog/0/search.aspx?search={q}")
SEARCH_URL_OZON = os.getenv(
    "SEARCH_URL_OZON", "https://www.ozon.ru/search/?text={q}")
SEARCH_URL_AVITO = os.getenv(
    "SEARCH_URL_AVITO", "https://www.avito.ru/{region}?q={q}")
SEARCH_URL_YANDEX = os.getenv(
    "SEARCH_URL_YANDEX", "https://market.yandex.ru/search?text={q}")
ADS_ENABLED = os.getenv("ADS_ENABLED", "0").strip().lower() in (
    "1", "true", "yes", "on")
ADS_MONTHLY_CAP_U = int(os.getenv("ADS_MONTHLY_CAP_U", "0"))
ADS_CAC_MAX_RUB = float(os.getenv("ADS_CAC_MAX_RUB", "50"))
# A/B промптов/правил: бакет по uid; соль меняет разбиение.
AB_ENABLED = os.getenv("AB_ENABLED", "0").strip().lower() in (
    "1", "true", "yes", "on")
AB_SALT = os.getenv("AB_SALT", "kupl-ab-1")
# LLM-ревью только рискованных ответов (кросс-площадка, скидка >%, no-name, конфликт).
LLM_RISK_REVIEW = os.getenv("LLM_RISK_REVIEW", "1").strip().lower() not in (
    "0", "false", "no", "off")
REVIEW_RISK_DISCOUNT_PCT = float(os.getenv("REVIEW_RISK_DISCOUNT_PCT", "30"))
# Доставка: пороги бесплатной доставки и оценка стоимости (0 = неизвестно).
DELIVERY_FREE_U = int(os.getenv("DELIVERY_FREE_U", "0"))
DELIVERY_BASE_U = int(os.getenv("DELIVERY_BASE_U", "0"))
DELIVERY_DAYS_DEFAULT = int(os.getenv("DELIVERY_DAYS_DEFAULT", "0"))
# Здоровье /health и алерт админу о падении доли compare.
HEALTH_ALERT_ENABLED = os.getenv("HEALTH_ALERT_ENABLED", "1").strip().lower() in (
    "1", "true", "yes", "on")
HEALTH_ALERT_GAP_S = int(os.getenv("HEALTH_ALERT_GAP_S", "3600"))
HEALTH_COMPARE_MIN_SHARE = float(os.getenv("HEALTH_COMPARE_MIN_SHARE", "0.6"))
HEALTH_WINDOW_H = int(os.getenv("HEALTH_WINDOW_H", "24"))
# Retention: хранить события N дней (агрегаты — дольше), старые кэши/инпуты чистить.
EVENTS_AGG_KEEP_DAYS = int(os.getenv("EVENTS_AGG_KEEP_DAYS", "365"))
CACHE_KEEP_DAYS = int(os.getenv("CACHE_KEEP_DAYS", "30"))
PENDING_INPUT_TTL_S = int(os.getenv("PENDING_INPUT_TTL_S", "3600"))
# Волна A (H4, 24.12.2026): ретенция бесконечно растущих таблиц (дни).
# Дефолты разумные (аналитика/день — дольше, поисковый хвост — короче);
# переопределение по таблице через env RET_<TABLE>_KEEP_DAYS
# (напр. RET_PRICE_HISTORY_KEEP_DAYS). prune_caches чистит по ts,
# day_stats — по `day`.
RETENTION_DAYS = {
    "price_history": int(os.getenv("RET_PRICE_HISTORY_KEEP_DAYS", "90")),
    "price_obs": int(os.getenv("RET_PRICE_OBS_KEEP_DAYS", "30")),
    "stage_timings": int(os.getenv("RET_STAGE_TIMINGS_KEEP_DAYS", "30")),
    "feedback": int(os.getenv("RET_FEEDBACK_KEEP_DAYS", "365")),
    "shares": int(os.getenv("RET_SHARES_KEEP_DAYS", "365")),
    "day_stats": int(os.getenv("RET_DAY_STATS_KEEP_DAYS", "365")),
    "outbound_clicks": int(os.getenv("RET_OUTBOUND_CLICKS_KEEP_DAYS", "90")),
    "search_log": int(os.getenv("RET_SEARCH_LOG_KEEP_DAYS", "90")),
    "content_posts": int(os.getenv("RET_CONTENT_POSTS_KEEP_DAYS", "365")),
    "sem_cards": int(os.getenv("RET_SEM_CARDS_KEEP_DAYS", "90")),
    "sem_labels": int(os.getenv("RET_SEM_LABELS_KEEP_DAYS", "90")),
    "tbank_payments": int(os.getenv("RET_TBANK_PAYMENTS_KEEP_DAYS", "365")),
    "feedback_clusters": int(os.getenv("RET_FEEDBACK_CLUSTERS_KEEP_DAYS",
                                      "365")),
    "feedback_tasks": int(os.getenv("RET_FEEDBACK_TASKS_KEEP_DAYS", "365")),
}
# Калибровка уверенности семантики: включена, минимальный размер выборки.
SEMANTIC_CALIBRATE = os.getenv("SEMANTIC_CALIBRATE", "1").strip().lower() not in (
    "0", "false", "no", "off")
SEMANTIC_CALIBRATE_MIN_N = int(os.getenv("SEMANTIC_CALIBRATE_MIN_N", "20"))
# Двухступенчатый выбор no-name: порог сходства для «тождество не подтверждено».
NO_NAME_MIN_SIM = float(os.getenv("NO_NAME_MIN_SIM", "0.55"))

# --- Волна 30 (26.12.2026): UX-ручки (решения владельца) ---
# Доставка: "separate" (дефолт) — доставка всегда отдельной строкой и никогда
# не смешивается с ценой лучшего выбора; "merged" — прежнее поведение (если
# когда-либо понадобится).
DELIVERY_DISPLAY = os.getenv("DELIVERY_DISPLAY", "separate").strip().lower()
# Авито б/у: "1" (дефолт) — б/у-офферы показываются отдельным блоком
# «дешевле, но б/у» и никогда не скрываются; "0" — скрыть.
AVITO_USED_BLOCK = os.getenv("AVITO_USED_BLOCK", "1").strip().lower() in (
    "1", "true", "yes", "on")
# Таймауты площадок при параллельном сборе офферов, сек. Ozon дефолт совмещён
# с OZON_FETCH_TIMEOUT (60); остальные 25. PLATFORM_TIMEOUT_S остаётся общим
# фолбэком для площадок без явного таймаута (старое поведение не меняется).
PLATFORM_TIMEOUT_WB = float(os.getenv("PLATFORM_TIMEOUT_WB", "25"))
PLATFORM_TIMEOUT_OZON = float(
    os.getenv("PLATFORM_TIMEOUT_OZON", str(OZON_FETCH_TIMEOUT)))
PLATFORM_TIMEOUT_AVITO = float(os.getenv("PLATFORM_TIMEOUT_AVITO", "25"))
PLATFORM_TIMEOUT_YANDEX = float(os.getenv("PLATFORM_TIMEOUT_YANDEX", "25"))
# TTL кэша вердиктов мэтчинга «тот же товар», сек (20 минут по решению 26.12).
VERDICT_CACHE_TTL_S = int(os.getenv("VERDICT_CACHE_TTL_S", "1200"))

# --- Волна 35 (26.12.2026): env-хуки kill-switch для per-site locks релея ---
# relay.py читает эти клубы через getattr(config, ...) с теми же дефолтами
# (True / 3 / OZON_FETCH_TIMEOUT). Без этих строк env-переопределение было
# инертным (kill-switch не работал — ревью relay/growth MAJOR #1). Дефолты
# НЕ меняют поведение: при непустом env RELAY_PER_SITE_LOCKS=0 релея вернётся
# к глобальному локу; RELAY_MAX_TABS и RELAY_SITE_TIMEOUT_<SITE> — бюджеты.
RELAY_PER_SITE_LOCKS = os.getenv("RELAY_PER_SITE_LOCKS", "1").strip().lower() in (
    "1", "true", "yes", "on")
RELAY_MAX_TABS = int(os.getenv("RELAY_MAX_TABS", "3"))
RELAY_SITE_TIMEOUT_OZON = float(
    os.getenv("RELAY_SITE_TIMEOUT_OZON", str(OZON_FETCH_TIMEOUT)))
RELAY_SITE_TIMEOUT_AVITO = float(
    os.getenv("RELAY_SITE_TIMEOUT_AVITO", str(OZON_FETCH_TIMEOUT)))
RELAY_SITE_TIMEOUT_YANDEX = float(
    os.getenv("RELAY_SITE_TIMEOUT_YANDEX", str(OZON_FETCH_TIMEOUT)))


# --- веб-панель администратора (17.12.2026, запрос владельца) ---
# Встроенный aiohttp-сервер внутри процесса бота (bot.py main): аналитика,
# панель настроек, провайдеры LLM и очередь моделей. Вход — по паролю
# (WEBADMIN_PASSWORD из .env, иначе генерируется при первом старте и
# пишется в .webadmin_password с правами 600). При сбое панель не роняет бота.
WEBADMIN_ENABLED = os.getenv("WEBADMIN_ENABLED", "1").strip().lower() not in (
    "0", "false", "no", "off")
WEBADMIN_HOST = os.getenv("WEBADMIN_HOST", "0.0.0.0")
WEBADMIN_PORT = int(os.getenv("WEBADMIN_PORT", "8099"))
WEBADMIN_PASSWORD = os.getenv("WEBADMIN_PASSWORD", "")
WEBADMIN_SECRET = os.getenv("WEBADMIN_SECRET", "")
WEBADMIN_SESSION_TTL = int(os.getenv("WEBADMIN_SESSION_TTL", "604800"))
WEBADMIN_PASSWORD_FILE = PROJECT_DIR / ".webadmin_password"

# Значения по умолчанию для настроек времени выполнения (rtsettings.py):
# провайдеры и очередь модели задаются здесь, а из веб-панели хранятся как
# переопределения в БД и применяются к config без перезапуска.
LLM_DEFAULT_ENDPOINTS = {k: dict(v) for k, v in LLM_ENDPOINTS.items()}
LLM_DEFAULT_CHAIN = list(LLM_CHAIN)


def ensure_dirs() -> None:
    EDGE_PROFILE_DIR.mkdir(exist_ok=True)
    EDGE_RELAY_PROFILE_DIR.mkdir(exist_ok=True)
