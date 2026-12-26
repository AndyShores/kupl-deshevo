# -*- coding: utf-8 -*-
"""Wave 23 (23.12.2026): реферальные ссылки Яндекс Маркета (ym_partner).

Без сети: подменяется ym_partner._get и внешние вызовы Telegram/API.
Покрывает:
  Y1  выключенный флаг: без сети, ссылка исходная, маркировки нет;
  Y2  is_market_url: только карточки Маркета, не /cc/ и не с clid/refid;
  Y3  включён: короткая ссылка с erid (без строки «Реклама…» — решение
      владельца 23.12.2026), в API уходят url/clid/erid, повтор из кэша;
  Y4  ошибка API → исходный URL (бот не падает);
  Y5  _partner_link: yandex подменяется и при флаге suspicious, лог события,
      маркировки в возврате нет;
  Y6  _compare_kb: кнопка «Купить» получает короткую ссылку из url_map;
  Y7  карточка Яндекс Маркета (AUTO_COMPARE=0): маркировки в тексте нет,
      кнопка — короткая реферальная ссылка;
  Y8  LLM-эндпоинты: scout → .77 (2 слота 8097/8098, busy_when=all),
      tesla → .74.
"""
import asyncio
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import bot  # noqa: E402
import config  # noqa: E402
import store  # noqa: E402
import verdict  # noqa: E402
import ym_partner  # noqa: E402

CHECKS = 0
FAILS = []

MARKET_URL = "https://market.yandex.ru/card/naushniki-marshall/123456789"
SHORT_URL = "https://market.yandex.ru/cc/AbCdEf?erid=TESTERID"
OLD_MARK = "Реклама. ООО «Яндекс Маркет», ИНН 9704254424"


def check(name, ok, detail=""):
    global CHECKS
    CHECKS += 1
    if ok:
        print("OK   " + name)
    else:
        FAILS.append(name)
        print("FAIL " + name + (" :: " + str(detail) if detail else ""))


def run(coro):
    return asyncio.run(coro)


class _SentMsg:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))


class _User:
    id = 4242


class _Msg:
    def __init__(self):
        self.sent = []
        self.from_user = _User()

    async def answer(self, text, **kw):
        sm = _SentMsg()
        self.sent.append((text, kw, sm))
        return sm


orig_db = config.DB_FILE
tmpdir = tempfile.mkdtemp(prefix="wave23_")
saved = {k: getattr(config, k) for k in (
    "YM_PARTNER_ENABLED", "YM_PARTNER_TOKEN", "YM_PARTNER_CLID",
    "YM_PARTNER_ERID", "YM_PARTNER_TTL", "AUTO_COMPARE",
    "YM_PARTNER_AD_MARK")}
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()
    config.YM_PARTNER_ENABLED = False
    config.YM_PARTNER_TOKEN = ""
    config.YM_PARTNER_CLID = 0
    config.YM_PARTNER_ERID = ""
    config.YM_PARTNER_AD_MARK = ""

    # ---------------- Y1: выключен ----------------
    calls = []

    async def fake_get(path, params):
        calls.append((path, dict(params)))
        return {"status": "OK",
                "link": {"shortUrl": SHORT_URL,
                         "url": "https://market.yandex.ru/card?refid=x"}}

    orig_get = ym_partner._get
    ym_partner._get = fake_get
    check("Y1 выключен: enabled()=False, partner_for=None без сети",
          ym_partner.enabled() is False
          and run(ym_partner.partner_for(MARKET_URL)) is None and not calls,
          calls)
    href, ad = run(bot._partner_link(
        {"url": MARKET_URL, "platform": "yandex"}, "Наушники"))
    check("Y1 выключен: _partner_link отдаёт исходный URL без маркировки",
          href == MARKET_URL and ad == "", (href, ad))

    # ---------------- Y2: is_market_url ----------------
    check("Y2 is_market_url: карточка Маркета — да",
          ym_partner.is_market_url(MARKET_URL) is True)
    check("Y2 is_market_url: чужая площадка/не http/уже реферальная — нет",
          ym_partner.is_market_url("https://www.ozon.ru/product/1/") is False
          and ym_partner.is_market_url("ftp://market.yandex.ru/x") is False
          and ym_partner.is_market_url(
              "https://market.yandex.ru/cc/AbCdEf?erid=x") is False
          and ym_partner.is_market_url(
              "https://market.yandex.ru/card/x/1?clid=15673123") is False
          and ym_partner.is_market_url(
              "https://market.yandex.ru/card/x/1?utm_referral_context=1")
          is False
          and ym_partner.is_market_url("") is False)

    # ---------------- Y3: включён, ссылка + кэш ----------------
    config.YM_PARTNER_ENABLED = True
    config.YM_PARTNER_TOKEN = "test-oauth-token"
    config.YM_PARTNER_CLID = 15673123
    config.YM_PARTNER_ERID = "TESTERID"
    calls.clear()
    rec = run(ym_partner.partner_for(MARKET_URL, "Наушники"))
    check("Y3 enabled()=True, shortUrl с erid, строки маркировки нет",
          ym_partner.enabled() is True and rec
          and rec.get("url") == SHORT_URL
          and rec.get("ad_mark") == ""
          and rec.get("erid") == "TESTERID", rec)
    p0 = calls[0] if calls else ("", {})
    check("Y3 в API ушли partner/link/create, url, clid, erid",
          p0[0] == "partner/link/create"
          and p0[1].get("url") == MARKET_URL
          and p0[1].get("clid") == 15673123
          and p0[1].get("erid") == "TESTERID", p0)
    rec2 = run(ym_partner.partner_for(MARKET_URL, "Наушники"))
    check("Y3 повтор берётся из кэша (API вызван один раз)",
          rec2 and rec2.get("url") == SHORT_URL and len(calls) == 1,
          len(calls))
    check("Y3 чужая ссылка не оборачивается (API не вызван)",
          run(ym_partner.partner_for("https://www.ozon.ru/product/1/"))
          is None and len(calls) == 1, calls)

    # ---------------- Y5: _partner_link + лог ----------------
    logged = []
    orig_event_log = store.event_log

    def fake_event_log(uid, event, **kw):
        logged.append((uid, event, kw))

    store.event_log = fake_event_log
    try:
        href, ad = run(bot._partner_link(
            {"url": MARKET_URL, "platform": "yandex", "suspicious": True,
             "mismatch": True, "is_source": True}, "Наушники",
            log_event=True))
    finally:
        store.event_log = orig_event_log
    check("Y5 yandex подменяется при любых флагах, маркировки нет, лог",
          href == SHORT_URL and ad == ""
          and any(e == "partner_link_replaced"
                  and kw.get("platform") == "yandex"
                  for _, e, kw in logged), logged)

    # ---------------- Y6: _compare_kb url_map ----------------
    offers = [{"label": "Яндекс Маркет", "platform": "yandex",
               "price_u": 850000, "url": MARKET_URL}]
    kb = bot._compare_kb(offers, offers[0], None, source_url="",
                         source_label="", src_key="yandex",
                         url_map={MARKET_URL: SHORT_URL})
    urls = [b.url for row in kb.inline_keyboard for b in row
            if b.url and "kupl_deshevo" not in b.url]
    check("Y6 _compare_kb: кнопка «Купить» на короткой реферальной ссылке",
          urls == [SHORT_URL], urls)
    kb2 = bot._compare_kb(offers, offers[0], None, source_url="",
                          source_label="", src_key="yandex")
    urls2 = [b.url for row in kb2.inline_keyboard for b in row
             if b.url and "kupl_deshevo" not in b.url]
    check("Y6 _compare_kb без url_map: исходный URL (совместимость)",
          urls2 == [MARKET_URL], urls2)

    # ---------------- Y4: ошибка API → исходный URL ----------------
    async def bad_get(path, params):
        return None

    ym_partner._get = bad_get
    href_bad, ad_bad = run(bot._partner_link(
        {"url": MARKET_URL + "?v=2", "platform": "yandex"}, "Наушники"))
    check("Y4 ошибка API: исходный URL, без исключения",
          href_bad == MARKET_URL + "?v=2" and ad_bad == "",
          (href_bad, ad_bad))
    ym_partner._get = fake_get

    # ---------------- Y7: карточка Яндекс Маркета (AUTO_COMPARE=0) ----------
    item = {"title": "Наушники Marshall Major 5", "id": "123456789",
            "url": MARKET_URL, "brand": "Marshall", "rating": 4.9,
            "rating_count": 94, "price_u": 850000, "old_price_u": None,
            "specs": "", "photo": None, "buy_now": True}

    async def fake_item(url, force=False):
        return dict(item)

    async def fake_photo(message, photo, name, **kw):
        return False

    async def fake_item_verdict(*a, **kw):
        return "Описание товара."

    orig_item = bot.yandex_api.item
    orig_photo = bot._answer_card_photo
    orig_verdict = verdict.item_verdict
    orig_auto = config.AUTO_COMPARE
    config.AUTO_COMPARE = False
    bot.yandex_api.item = fake_item
    bot._answer_card_photo = fake_photo
    verdict.item_verdict = fake_item_verdict
    msg = _Msg()
    try:
        bot._trace_reset()
        run(bot.scenario_yandex_item(msg, MARKET_URL))
    finally:
        bot.yandex_api.item = orig_item
        bot._answer_card_photo = orig_photo
        verdict.item_verdict = orig_verdict
        config.AUTO_COMPARE = orig_auto
    card_text, card_kw = "", {}
    for t, kw, _sm in msg.sent:
        if "Marshall" in t:
            card_text, card_kw = t, kw
            break
    kb_urls = []
    rm = card_kw.get("reply_markup")
    if rm is not None:
        kb_urls = [b.url for row in rm.inline_keyboard for b in row]
    check("Y7 карточка: короткая ссылка в кнопке, строки «Реклама» нет",
          "Marshall" in card_text and "Реклама" not in card_text
          and OLD_MARK not in card_text and SHORT_URL in kb_urls,
          ([t[:80] for t, _, _ in msg.sent], card_text[-200:], kb_urls))

    # ---------------- Y8: эндпоинты LLM (tesla4070 .77, tesla .74) -------
    ep = config.LLM_ENDPOINTS
    check("Y8 tesla4070 → .77 (2 слота 8097/8098, busy_when=all), tesla → .74",
          ep["tesla4070"]["base_url"].startswith("http://192.168.1.77:8081")
          and ep["tesla4070"]["busy_when"] == "all"
          and len(ep["tesla4070"]["slots_urls"]) == 2
          and all("192.168.1.77:809" in u for u in ep["tesla4070"]["slots_urls"])
          and ep["tesla"]["base_url"].startswith("http://192.168.1.74:8081"),
          (ep["tesla4070"]["base_url"], ep["tesla4070"]["slots_urls"],
           ep["tesla4070"]["busy_when"], ep["tesla"]["base_url"]))

finally:
    ym_partner._get = orig_get
    for k, v in saved.items():
        setattr(config, k, v)
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", FAILS)
sys.exit(1 if FAILS else 0)
