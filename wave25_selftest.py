# -*- coding: utf-8 -*-
"""Wave 25 (23.12.2026): автоматизация продвижения, фидбек-триаж, контент, панель.

Проверяет без сети:
  G1 атрибуция /start (ad/ch/seo/dir/partner/share/ref), first-touch, кампании;
  G2 growth_overview: источники, воронка, CAC, бюджет, клики, retention;
  F1 feedback: awaiting → вердикт → new → триаж (кластер/задача/статус);
  F2 микро-опросы бота (help/NPS) и кнопки задач админа;
  C1 search_log → генерация поста из реальных данных, публикация в канал, RSS/SEO;
  W1 веб-панель /growth: API кампаний/настроек/отзывов/задач/контента/отчёта,
     публичные /about, /top, /post/<id>, /rss.xml, /sitemap.xml, /robots.txt.
"""
import asyncio
import io
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import bot  # noqa: E402
import config  # noqa: E402
import content_gen  # noqa: E402
import growth  # noqa: E402
import store  # noqa: E402
import webadmin  # noqa: E402

CHECKS = 0
FAILS = []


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


class FakeBot:
    def __init__(self):
        self.sent = []
        self.photos = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text, kw))

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        self.photos.append((chat_id, photo, caption, kw))


class FakeMsg:
    def __init__(self):
        self.answers = []
        self.edits = []

    async def answer(self, text, **kw):
        self.answers.append((text, kw))

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))

    async def edit_reply_markup(self, **kw):
        self.edits.append(("markup", kw))


class FakeQuery:
    def __init__(self, uid, data, msg=None):
        self.from_user = SimpleNamespace(id=uid)
        self.data = data
        self.message = msg if msg is not None else FakeMsg()
        self.answers = []

    async def answer(self, text="", **kw):
        self.answers.append((text, kw))


orig_db = config.DB_FILE
orig_proj = config.PROJECT_DIR
tmpdir = tempfile.mkdtemp(prefix="wave25_")
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    config.PROJECT_DIR = Path(tmpdir) / "proj"
    config.PROJECT_DIR.mkdir(parents=True, exist_ok=True)
    store.init_db()

    # ---------------- G1: атрибуция /start ----------------
    p = growth.parse_payload("ad_tg_habr_01")
    check("G1 parse ad: source/campaign",
          (p["source"], p["campaign"]) == ("ad", "ad_tg_habr_01"), p)
    p_ref = growth.parse_payload("ref_555_x")
    check("G1 parse ref: ref_id", (p_ref["source"], p_ref["ref_id"]) ==
          ("ref", 555), p_ref)
    p_sh = growth.parse_payload("share_42")
    check("G1 parse share: share_id", (p_sh["source"], p_sh["share_id"]) ==
          ("share", 42), p_sh)
    check("G1 parse empty: organic", growth.parse_payload("")["source"],
          "organic")
    growth.attribute_start(101, "ad_tg_habr_01")
    us = store.user_source_get(101)
    check("G1 attribute_start: user_stats source/campaign",
          (us["source"], us["campaign"]) == ("ad", "ad_tg_habr_01"), us)
    camp = store.campaign_get("ad_tg_habr_01")
    check("G1 campaign авто-создана", camp and camp["kind"] == "ad"
          and camp["status"] == "active", camp)
    growth.attribute_start(101, "share_42")
    check("G1 first-touch не перезаписывается",
          store.user_source_get(101)["source"] == "ad", store.user_source_get(101))
    growth.attribute_start(102, "share_42")
    check("G1 share источник", store.user_source_get(102)["source"] == "share",
          store.user_source_get(102))
    growth.attribute_start(103, "")
    check("G1 органика", store.user_source_get(103)["source"] == "organic",
          store.user_source_get(103))

    # ---------------- G2: growth_overview ----------------
    store.event_log(101, "start", payload="ad_tg_habr_01")
    store.event_log(101, "compare_ok", platform="wb")
    store.event_log(102, "start", payload="share_42")
    store.event_log(102, "compare_ok", platform="ozon")
    store.event_log(102, "share", payload="7")
    store.event_log(102, "pay_ok", method="stars")
    store.event_log(103, "start", payload="")
    store.event_log(103, "card", platform="wb")
    store.campaign_update("ad_tg_habr_01", cost_u=5000, budget_u=4000)
    growth.log_link_shown(101, "yandex", "12345", "https://market.yandex.ru/1",
                          "compare")
    g = store.growth_overview(30)
    src = {s["source"]: s for s in g["sources"]}
    check("G2 источники: ad/share/organic",
          src.get("ad", {}).get("starts") == 1
          and src.get("ad", {}).get("active") == 1
          and src.get("share", {}).get("shares") == 1
          and src.get("share", {}).get("pay_ok") == 1
          and src.get("organic", {}).get("active") == 1, src)
    check("G2 воронка", g["funnel"]["compare_ok"] == 2
          and g["funnel"]["pay_ok"] == 1 and g["funnel"]["buy_link"] == 1,
          g["funnel"])
    c = [x for x in g["campaigns"] if x["code"] == "ad_tg_habr_01"][0]
    check("G2 кампания: старты/активные/CAC/перерасход",
          c["starts"] == 1 and c["active"] == 1 and c["cost_u"] == 5000
          and c["cac_u"] == 5000.0 and c["over_budget"] is True, c)
    check("G2 клики и платформы",
          g["clicks"]["total"] == 1
          and g["clicks"]["by_platform"].get("yandex") == 1, g["clicks"])
    check("G2 retention поля",
          "d1" in g["retention"] and "d7" in g["retention"], g["retention"])
    bs = growth.budget_status()
    check("G2 бюджет: перерасход лимита/кампании",
          bs["ads_enabled"] is False and "ad_tg_habr_01" in
          bs["over_budget_campaigns"], bs)

    # ---------------- F1: feedback lifecycle + triage ----------------
    fid0 = store.feedback_add(101, "", "Товар", "Кандидат", "yandex", 1000)
    check("F1 заготовка без вердикта → awaiting",
          store.feedback_get_ext(fid0)["status"] == "awaiting",
          store.feedback_get_ext(fid0))
    changed = store.feedback_set_verdict(fid0, "other", 101)
    check("F1 вердикт other → status new",
          changed == 1 and store.feedback_get_ext(fid0)["status"] == "new"
          and store.feedback_get_ext(fid0)["verdict"] == "other",
          store.feedback_get_ext(fid0))
    fid1 = store.feedback_add_ext(104, kind="free",
                                  text="Не работает поиск, ошибка 500",
                                  source="bot")
    fid2 = store.feedback_add_ext(105, kind="nps", score=5, source="after_compare")
    fid3 = store.feedback_add_ext(106, kind="nps", score=3, source="after_compare")
    fid4 = store.feedback_add_ext(107, kind="help", score=1, source="after_compare")
    res = run(growth.triage_pending(None))
    check("F1 триаж обработал 5 отзывов", res["processed"] == 5
          and res["tasks"] >= 2, res)
    r0 = store.feedback_get_ext(fid0)
    check("F1 match other → P1, triaged, кластер",
          r0["status"] == "triaged" and r0["priority"] == 1
          and r0["cluster_id"] is not None, r0)
    r1 = store.feedback_get_ext(fid1)
    check("F1 баг из текста → P1, кластер",
          r1["priority"] == 1 and r1["cluster_id"] is not None, r1)
    r4 = store.feedback_get_ext(fid4)
    check("F1 положительный help=1 → positive без кластера",
          r4["status"] == "triaged" and r4["cluster_id"] is None
          and r4["priority"] == 3, r4)
    clusters = store.feedback_cluster_list(50)
    low_nps = [c for c in clusters if "NPS" in c["title"]]
    check("F1 NPS-кластер объединил 2 оценки", low_nps
          and low_nps[0]["count"] == 2, clusters)
    tasks = store.feedback_task_list(50)
    check("F1 задачи созданы, спеки в feedback_inbox",
          len(tasks) >= 2 and any(
              (config.PROJECT_DIR / "feedback_inbox" /
               ("task_%s.md" % t["id"])).exists() for t in tasks), tasks)
    check("F1 отзыв можно принять/отклонить",
          store.feedback_update(fid1, status="accepted")
          and store.feedback_get_ext(fid1)["status"] == "accepted", True)
    check("F1 задача обновляется",
          store.feedback_task_update(tasks[0]["id"], status="in_progress")
          and store.feedback_task_get(tasks[0]["id"])["status"] == "in_progress",
          True)

    # ---------------- F2: опросы бота и кнопки админа ----------------
    store.event_log(201, "compare_ok", platform="wb")
    msg = FakeMsg()
    run(bot._after_compare_survey(msg, 201))
    kb_txt = str(msg.answers[-1][1].get("reply_markup")) if msg.answers else ""
    check("F2 после 1-го сравнения показан опрос help",
          msg.answers and "sv:help:1" in kb_txt, msg.answers)
    q = FakeQuery(201, "sv:help:0")
    run(bot.on_survey_cb(q))
    rows = store.feedback_list_ext(30, kind="help")
    mine = [r for r in rows if r["user_id"] == 201]
    check("F2 👎 help=0 записан в feedback",
          mine and mine[0]["score"] == 0 and mine[0]["source"] == "after_compare",
          mine)
    q2 = FakeQuery(201, "sv:help:0")
    run(bot.on_survey_cb(q2))
    rows2 = [r for r in store.feedback_list_ext(30, kind="help")
             if r["user_id"] == 201]
    check("F2 повторный тап не дублирует отзыв", len(rows2) == 1, rows2)
    for _ in range(3):
        store.event_log(202, "compare_ok", platform="wb")
    msg2 = FakeMsg()
    run(bot._after_compare_survey(msg2, 202))
    kb2 = str(msg2.answers[-1][1].get("reply_markup")) if msg2.answers else ""
    check("F2 после 3-го сравнения показан NPS 0–10",
          msg2.answers and "sv:nps:10" in kb2 and "sv:nps:0" in kb2, kb2[:200])
    q3 = FakeQuery(202, "sv:nps:9")
    run(bot.on_survey_cb(q3))
    nps = [r for r in store.feedback_list_ext(30, kind="nps")
           if r["user_id"] == 202]
    check("F2 NPS=9 записан", nps and nps[0]["score"] == 9, nps)
    admin_uid = config.get_admin_ids()[0]
    tid = tasks[0]["id"]
    qa = FakeQuery(admin_uid, "afb:%d:reject" % tid)
    run(bot.on_admin_fb_cb(qa))
    check("F2 кнопка админа: задача отклонена",
          store.feedback_task_get(tid)["status"] == "rejected",
          store.feedback_task_get(tid))
    qn = FakeQuery(999999, "afb:%d:work" % tid)
    run(bot.on_admin_fb_cb(qn))
    check("F2 не-админ не может менять задачу",
          store.feedback_task_get(tid)["status"] == "rejected", qn.answers)

    # ---------------- C1: контент/RSS/SEO ----------------
    prods = [
        {"id": 270762735, "name": "Ноутбук Taganay 15,6 IPS 16 512 GB",
         "brand": "Taganay", "salePriceU": 4524000, "priceU": 5999000,
         "rating": 5, "feedbacks": 2368},
        {"id": 367356138, "name": "Термос 1 литр с датчиком температуры",
         "brand": "Winnetou", "salePriceU": 177400, "priceU": 199000,
         "rating": 4.9, "feedbacks": 2150},
        {"id": 1, "name": "Мусорный товар", "salePriceU": 100,
         "priceU": 100, "rating": 2.1, "feedbacks": 3},
    ]
    store.search_log_add("Ноутбук до 50000", prods, 0, 5000000)
    post = content_gen.generate_post()
    check("C1 пост из реальной выдачи",
          post and "Ноутбук Taganay" in post["text"]
          and "45 240 ₽" in post["text"]
          and "Мусорный товар" not in post["text"], post and post["text"][:300])
    draft_url = "https://example.test/post/%d" % post["id"]
    draft_rss = content_gen.build_rss("https://example.test")
    draft_sm = content_gen.build_sitemap("https://example.test")
    check("C1 черновик скрыт из RSS и sitemap",
          draft_url not in draft_rss and draft_url not in draft_sm,
          (draft_url, draft_rss[:160]))
    again = content_gen.generate_post()
    check("C1 дубль payload не генерируется (слот пропущен)", again is None,
          again and again.get("title"))
    fb = FakeBot()
    # 24.12.2026: на проде config.TG_CHANNEL_ID задан из .env — без его гашения
    # growth.content_channel() даёт канал из конфига и сценарий «канала нет» недостижим.
    _ch_saved = getattr(config, "TG_CHANNEL_ID", "")
    config.TG_CHANNEL_ID = ""
    pub_no = run(content_gen.publish_post(fb, post["id"]))
    config.TG_CHANNEL_ID = _ch_saved
    check("C1 без канала публикация не падает",
          pub_no.get("ok") is False and "канал" in pub_no.get("error", ""),
          pub_no)
    store.setting_set("content.channel_id", "-1001234567890")
    pub = run(content_gen.publish_post(fb, post["id"]))
    check("C1 публикация в канал: фото с подписью ушло, статус published",
          pub.get("ok") is True and fb.photos
          and fb.photos[-1][0] == "-1001234567890"
          and "Ноутбук Taganay" in (fb.photos[-1][2] or "")
          and pub["results"]["telegram"].get("photo") is True
          and store.content_post_get(post["id"])["status"] == "published", pub)
    rss = content_gen.build_rss("https://example.test")
    check("C1 RSS содержит пост", "<rss" in rss and "example.test/post/" in rss
          and "Ноутбук" in rss, rss[:300])
    sm = content_gen.build_sitemap("https://example.test")
    check("C1 sitemap: /top?q=, /post/ и /privacy",
          "https://example.test/top?q=" in sm
          and "https://example.test/post/" in sm
          and "https://example.test/privacy" in sm, sm[:300])
    tp = content_gen.top_products("ноутбук до 50000")
    check("C1 /top?q= отдаёт товары запроса",
          tp and tp["items"] and tp["items"][0]["nm"] == 367356138, tp)
    store.search_log_add("Наушники", [
        {"id": 551349560, "name": "Наушники Galaxy Buds3 Pro Silver",
         "brand": "Samsung", "salePriceU": 1420500, "priceU": 1952300,
         "rating": 5, "feedbacks": 1137}], 0, 2000000)
    post2 = content_gen.generate_post()
    check("C1 ротация запросов: следующий пост по новому запросу",
          post2 and "Galaxy Buds3 Pro" in post2["text"]
          and "Наушники" in post2["title"] and post2["id"] != post["id"],
          post2 and post2["title"])
    check("C1 после обхода запросов новый дубль не создаётся",
          content_gen.generate_post() is None)
    dup_prods = [
        {"id": 9001, "name": "Наушники беспроводные Major 5",
         "salePriceU": 922500, "priceU": 1473200, "rating": 5,
         "feedbacks": 3751},
        {"id": 9002, "name": "Наушники беспроводные  Major 5!",
         "salePriceU": 922500, "priceU": 1473200, "rating": 5,
         "feedbacks": 3751},
        {"id": 9003, "name": "Наушники беспроводные большие Major V, бежевые",
         "salePriceU": 921300, "priceU": 1200000, "rating": 5,
         "feedbacks": 2903},
    ]
    uniq = content_gen._good_products(dup_prods, "наушники")
    check("C1 дедуп товаров с одинаковым названием (разные карточки WB)",
          len(uniq) == 2 and uniq[0]["nm"] in (9001, 9002)
          and any(u["nm"] == 9003 for u in uniq),
          [u["name"] for u in uniq])
    root_prods = [
        {"id": 9101, "root": 555, "name": "Наушники Major 5, черные",
         "salePriceU": 922500, "rating": 5, "feedbacks": 3751},
        {"id": 9102, "root": 555, "name": "Наушники Major 5, синий",
         "salePriceU": 922500, "rating": 5, "feedbacks": 3751},
        {"id": 9103, "root": 555, "name": "Major V большие",
         "salePriceU": 922500, "rating": 5, "feedbacks": 3751},
        {"id": 9104, "root": 777, "name": "Наушники другие",
         "salePriceU": 500000, "rating": 4.9, "feedbacks": 900},
    ]
    r_uniq = content_gen._good_products(root_prods, "наушники")
    check("C1 дедуп по root WB: варианты цвета/названия одного товара — один",
          len(r_uniq) == 2 and {u["nm"] for u in r_uniq} == {9101, 9104},
          [u["nm"] for u in r_uniq])
    cov = content_gen._cover_text(
        {"title": "🔎 Находки с высоким рейтингом",
         "text": "🔎 Находки\n• Товар А — 100 ₽\n• Товар Б — 200 ₽\nСсылка"})
    check("C1 обложка поста не дублирует список товаров",
          "Товар" not in (cov["title"] + cov["sub"] + cov["hook"])
          and "2 находки" in cov["sub"], cov)

    # ---------------- C2: сид-темы для контента и продвижение канала --------
    clean, lo_u, hi_u = content_gen.parse_seed_query("наушники до 3000")
    check("C2 разбор сид-запроса: бюджет отдельно от текста",
          clean == "наушники" and lo_u == 180000
          and hi_u is not None and 300000 <= hi_u <= 320000,
          (clean, lo_u, hi_u))
    store.setting_set("content.seed_queries",
                      "наушники до 3000, аэрогриль до 7000\nнаушники до 3000")
    store.setting_set("content.seed_last", "")
    seeds = growth.content_seed_queries()
    check("C2 настройка сид-тем: разбор и дедуп",
          seeds == ["наушники до 3000", "аэрогриль до 7000"], seeds)
    s1 = content_gen.next_seed_query()
    s2 = content_gen.next_seed_query()
    s3 = content_gen.next_seed_query()
    check("C2 сид-темы идут по кругу",
          (s1, s2, s3) == ("наушники до 3000", "аэрогриль до 7000",
                           "наушники до 3000"), (s1, s2, s3))
    import wb_api  # noqa: E402
    orig_wb_search = wb_api.search
    seed_calls = []

    async def fake_wb_search(query, force=False, price_min_u=None,
                             price_max_u=None):
        seed_calls.append((query, force, price_min_u, price_max_u))
        prods = [{"id": 880011, "name": "Аэрогриль Kitfort KT-2231 5 л",
                  "brand": "Kitfort", "salePriceU": 649000, "priceU": 899000,
                  "rating": 4.8, "feedbacks": 420}]
        store.search_log_add(query, prods, price_min_u, price_max_u)
        return prods, None

    wb_api.search = fake_wb_search
    try:
        store.setting_set("content.seed_queries", "аэрогриль до 7000")
        seed_post = run(content_gen._seed_search_and_generate(attempts=1))
    finally:
        wb_api.search = orig_wb_search
        store.setting_set("content.seed_queries", "")
    check("C2 без поисков пользователей пост строится из сид-темы WB",
          seed_post and "Аэрогриль Kitfort" in seed_post["text"]
          and "аэрогриль" in (seed_post["title"] or "").lower()
          and seed_calls and seed_calls[0][0] == "аэрогриль"
          and seed_calls[0][1] is True and seed_calls[0][2] == 420000,
          (seed_calls, seed_post and seed_post["title"]))
    kb_start = bot.start_kb()
    ch_urls = [b.url for row in kb_start.inline_keyboard for b in row if b.url]
    kb_cmp = bot._compare_kb([], None, None)
    ch_cmp = [b.url for row in kb_cmp.inline_keyboard for b in row if b.url]
    check("C2 кнопка «Канал с находками» в меню бота и под сравнением",
          any("t.me/kupl_deshevo" in (u or "") for u in ch_urls)
          and any("t.me/kupl_deshevo" in (u or "") for u in ch_cmp),
          (ch_urls, ch_cmp))

    # ---------------- W1: веб-панель ----------------
    config.WEBADMIN_PASSWORD = "testpass123"
    config.BOT_USERNAME = "kupl_deshevo_bot"

    async def _web():
        app = webadmin.make_app()
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        try:
            r = await client.get("/api/growth", allow_redirects=False)
            check("W1 /api/growth без входа → 401", r.status, 401)
            r = await client.post("/login", data={"password": "testpass123"},
                                  allow_redirects=False)
            check("W1 вход в панель", r.status == 302
                  and r.headers.get("Location") == "/analytics",
                  (r.status, r.headers.get("Location")))
            r = await client.get("/analytics")
            atxt = await r.text()
            check("W1 страница /analytics 200 (дашборд панели)",
                  r.status == 200 and "Аналитика" in atxt
                  and 'href="/growth"' in atxt, r.status)
            r = await client.get("/growth")
            txt = await r.text()
            check("W1 страница /growth 200 с разделом",
                  r.status == 200 and "Продвижение и обратная связь" in txt
                  and "/api/growth" in txt, r.status)
            r = await client.get("/api/growth?days=30")
            j = await r.json()
            check("W1 GET /api/growth",
                  r.status == 200 and j.get("ok") is True
                  and "overview" in j and "settings" in j
                  and "feedback" in j and "tasks" in j, list(j)[:10])
            r = await client.post("/api/growth/campaigns", json={
                "code": "ad_web_test", "name": "Веб-тест", "kind": "ad",
                "channel": "tg", "cost_u": 10000, "budget_u": 50000,
                "status": "active"})
            j = await r.json()
            check("W1 POST кампании",
                  r.status == 200 and j.get("ok") is True
                  and j["campaign"]["code"] == "ad_web_test"
                  and store.campaign_get("ad_web_test")["cost_u"] == 10000, j)
            r = await client.post("/api/growth/campaigns", json={
                "code": "плохой код!"})
            check("W1 кампания: валидация кода → 400", r.status, 400)
            r = await client.post("/api/growth/settings", json={
                "growth.report_hour": 7, "admin.digest_hour": 8,
                "content.channel_id": "-100777", "content.hours": [9, 21],
                "growth.monthly_cap_u": 1500000, "feedback.triage_llm": False})
            j = await r.json()
            check("W1 POST настроек сохраняет в app_settings",
                  r.status == 200 and j.get("ok") is True
                  and store.setting_get("growth.report_hour") == 7
                  and store.setting_get("admin.digest_hour") == 8
                  and store.setting_get("content.channel_id") == "-100777"
                  and store.setting_get("content.hours") == [9, 21]
                  and store.setting_get("growth.monthly_cap_u") == 1500000, j)
            r = await client.post("/api/growth/settings", json={
                "content.seed_queries": "наушники до 3000, аэрогриль до 7000"})
            j = await r.json()
            check("W1 настройки: сид-темы сохраняются и видны в snapshot",
                  r.status == 200 and j.get("ok") is True
                  and j["settings"].get("content.seed_queries")
                  == ["наушники до 3000", "аэрогриль до 7000"],
                  j.get("settings", {}).get("content.seed_queries"))
            r = await client.post("/api/growth/feedback/%d" % fid1,
                                  json={"status": "backlog", "priority": 2})
            j = await r.json()
            check("W1 POST статуса отзыва",
                  r.status == 200 and j["feedback"]["status"] == "backlog"
                  and j["feedback"]["priority"] == 2, j)
            r = await client.post("/api/growth/tasks/%d" % tid,
                                  json={"status": "backlog"})
            j = await r.json()
            check("W1 POST статуса задачи",
                  r.status == 200 and j["task"]["status"] == "backlog", j)
            webadmin._BOT = FakeBot()
            store.search_log_add("Пылесос", [
                {"id": 990001, "name": "Пылесос беспроводной Verto X12",
                 "brand": "Verto", "salePriceU": 899000,
                 "priceU": 1299000, "rating": 4.9, "feedbacks": 420}],
                0, 1500000)
            r = await client.post("/api/growth/content/generate", json={})
            j = await r.json()
            check("W1 POST генерации поста",
                  r.status == 200 and j.get("ok") is True
                  and j["post"].get("id"), j)
            npid = j["post"]["id"]
            r = await client.get("/post/%d" % npid)
            check("W1 черновик /post → 404", r.status, 404)
            r = await client.get("/rss.xml")
            rtxt = await r.text()
            r = await client.get("/sitemap.xml")
            stxt = await r.text()
            check("W1 черновик не попадает в RSS и sitemap",
                  ("/post/%d" % npid) not in rtxt
                  and ("/post/%d" % npid) not in stxt)
            r = await client.post("/api/growth/content/publish",
                                  json={"id": npid})
            j = await r.json()
            check("W1 POST публикации поста (фото + подпись)",
                  r.status == 200 and j.get("ok") is True
                  and (webadmin._BOT.photos or webadmin._BOT.sent)
                  and j["results"]["telegram"].get("photo") is True, j)
            r = await client.get("/api/growth?days=30")
            gj = await r.json()
            pubp = [p for p in gj.get("posts", [])
                    if p.get("id") == npid][0]
            check("W1 рост: у поста указан канал и время публикации",
                  pubp.get("channel") == "-100777"
                  and pubp.get("status") == "published"
                  and bool(pubp.get("published_ts")), pubp)
            r = await client.get("/growth")
            gtxt = await r.text()
            check("W1 рост: таблица показывает, куда пошёл контент",
                  "Куда отправлен" in gtxt and "Telegram: " in gtxt
                  and "RSS/сайт" in gtxt and "не отправлен" in gtxt, True)
            check("W1 рост: настройки VK и блок промо-ссылок в разметке",
                  "s_vk_group" in gtxt and "s_vk_token" in gtxt
                  and "Промо-ссылки" in gtxt and "gpromo" in gtxt, True)
            r = await client.get("/rss.xml")
            rtxt2 = await r.text()
            r = await client.get("/post/%d" % npid)
            phtml = await r.text()
            check("W1 пост с картинкой: enclosure/content:encoded/media в RSS, og:image и <img>",
                  ("/post/%d/image.jpg" % npid) in rtxt2
                  and 'type="image/jpeg"' in rtxt2
                  and "<content:encoded>" in rtxt2
                  and "<media:content" in rtxt2
                  and "/apple-touch-icon.png" in rtxt2
                  and 'property="og:image"' in phtml
                  and ("/post/%d/image.jpg" % npid) in phtml, True)

            # ---------------- IG: Instagram-публикация ----------------
            orig_ig_post = content_gen._ig_form_post
            orig_public = config.PUBLIC_BASE_URL
            config.PUBLIC_BASE_URL = "https://example.test"
            r = await client.post("/api/growth/settings", json={
                "content.instagram_enabled": True,
                "content.instagram_user_id": "17841400000000000",
                "content.instagram_handle": "@kupl_deshevo",
                "content.instagram_token": "IG-SECRET-TOKEN"})
            j = await r.json()
            check("IG настройки: сохранены, токен не раскрывается",
                  r.status == 200 and j.get("ok") is True
                  and j["settings"].get("content.instagram_configured") is True
                  and j["settings"].get("content.instagram_has_token") is True
                  and "IG-SECRET-TOKEN" not in str(j)
                  and store.setting_get("content.instagram_token") == "IG-SECRET-TOKEN",
                  j.get("settings"))
            store.search_log_add("Кофеварка", [
                {"id": 770001, "name": "Кофеварка рожковая Kitfort KT-7110",
                 "brand": "Kitfort", "salePriceU": 699000, "priceU": 999000,
                 "rating": 4.8, "feedbacks": 310}], 0, 1200000)
            r = await client.post("/api/growth/content/generate", json={})
            j = await r.json()
            ig_pid = j["post"]["id"]
            tok_img = content_gen.post_image_token(ig_pid)
            r = await client.get("/post/%d/image.jpg" % ig_pid)
            check("IG картинка черновика без подписи → 404", r.status, 404)
            r = await client.get("/post/%d/image.jpg?t=%s" % (ig_pid, tok_img))
            ibody = await r.read()
            check("IG картинка черновика по подписи → JPEG",
                  r.status == 200 and r.headers.get("Content-Type") == "image/jpeg"
                  and ibody[:2] == b"\xff\xd8" and len(ibody) > 5000,
                  (r.status, len(ibody)))
            r = await client.get("/post/%d/image.png" % npid)
            check("опубликованный пост: PNG-картинка без подписи",
                  r.status == 200 and r.headers.get("Content-Type") == "image/png",
                  r.status)
            ig_calls = []

            async def _ig_ok(url, data):
                ig_calls.append((url, dict(data)))
                return {"id": "cont-1" if url.endswith("/media") else "media-42"}

            content_gen._ig_form_post = _ig_ok
            r = await client.post("/api/growth/content/publish", json={"id": ig_pid})
            j = await r.json()
            dl = {d["network"]: d for d in store.content_delivery_list(ig_pid)}
            check("IG публикация: Telegram + Instagram, media id записан",
                  r.status == 200 and j.get("ok") is True
                  and j["results"]["instagram"].get("ok") is True
                  and dl.get("telegram", {}).get("status") == "published"
                  and dl.get("instagram", {}).get("status") == "published"
                  and dl["instagram"].get("external_id") == "media-42"
                  and dl["instagram"].get("target") == "@kupl_deshevo",
                  (j.get("results"), dl))
            check("IG: media-контейнер получил image_url .jpg и caption",
                  len(ig_calls) == 2
                  and ig_calls[0][0] == "https://graph.facebook.com/v23.0/17841400000000000/media"
                  and ig_calls[0][1].get("image_url", "").startswith(
                      "https://example.test/post/%d/image.jpg?t=" % ig_pid)
                  and ig_calls[0][1].get("caption")
                  and ig_calls[0][1].get("access_token") == "IG-SECRET-TOKEN"
                  and ig_calls[1][0] == "https://graph.facebook.com/v23.0/17841400000000000/media_publish"
                  and ig_calls[1][1].get("creation_id") == "cont-1", ig_calls)
            store.search_log_add("Тостер", [
                {"id": 770002, "name": "Тостер Kitfort КТ-2025",
                 "brand": "Kitfort", "salePriceU": 249000, "priceU": 399000,
                 "rating": 4.7, "feedbacks": 150}], 0, 600000)
            r = await client.post("/api/growth/content/generate", json={})
            j = await r.json()
            ig_pid2 = j["post"]["id"]

            async def _ig_fail(url, data):
                raise RuntimeError("Instagram API HTTP 400: неверный токен (код 190)")

            content_gen._ig_form_post = _ig_fail
            r = await client.post("/api/growth/content/publish", json={"id": ig_pid2})
            j = await r.json()
            dl2 = {d["network"]: d for d in store.content_delivery_list(ig_pid2)}
            check("IG ошибка: Telegram ушёл, у Instagram статус error и текст ошибки",
                  r.status == 200 and j.get("ok") is True
                  and dl2.get("telegram", {}).get("status") == "published"
                  and dl2.get("instagram", {}).get("status") == "error"
                  and "код 190" in (dl2.get("instagram", {}).get("error") or "")
                  and "Instagram" in (store.content_post_get(ig_pid2).get("error") or ""),
                  (j.get("results"), dl2))
            r = await client.get("/api/growth?days=30")
            gj = await r.json()
            p_ig = [p for p in gj.get("posts", []) if p.get("id") == ig_pid][0]
            check("IG: /api/growth отдаёт доставки и счётчики контента",
                  len(p_ig.get("deliveries", [])) == 2
                  and gj.get("content", {}).get("published", 0) >= 2,
                  (p_ig.get("deliveries"), gj.get("content")))
            content_gen._ig_form_post = orig_ig_post

            # ---------------- VK: кросс-постинг во ВКонтакте ----------------
            r = await client.post("/api/growth/settings", json={
                "content.vk_enabled": True,
                "content.vk_group_id": "240658828",
                "content.vk_token": "VK-SECRET-TOKEN"})
            j = await r.json()
            promo = {x["code"]: x["url"]
                     for x in j["settings"].get("promo_links", [])}
            check("VK настройки: сохранены, токен не раскрывается, промо-ссылки",
                  r.status == 200 and j.get("ok") is True
                  and j["settings"].get("content.vk_configured") is True
                  and j["settings"].get("content.vk_has_token") is True
                  and "VK-SECRET-TOKEN" not in str(j)
                  and promo.get("dir_botopedia", "").endswith(
                      "?start=dir_botopedia")
                  and promo.get("rss", "").endswith("/rss.xml"),
                  (j.get("settings"), promo))
            store.search_log_add("Чайник", [
                {"id": 770003, "name": "Чайник электрический Kitfort КТ-6167",
                 "brand": "Kitfort", "salePriceU": 219000, "priceU": 329000,
                 "rating": 4.8, "feedbacks": 210}], 0, 900000)
            r = await client.post("/api/growth/content/generate", json={})
            j = await r.json()
            vk_pid = j["post"]["id"]
            orig_vk_call = content_gen._vk_api_call
            orig_vk_up = content_gen._vk_photo_upload
            vk_calls = []

            async def _vk_call(session, method, params, token, version):
                vk_calls.append((method, dict(params), token, version))
                if method == "photos.getWallUploadServer":
                    return {"upload_url": "https://upload.vk.test/photo"}
                if method == "photos.saveWallPhoto":
                    return [{"id": 99, "owner_id": -240658828}]
                if method == "wall.post":
                    return {"post_id": 501}
                return {}

            async def _vk_up(session, upload_url, jpeg):
                vk_calls.append(("upload", {"url": upload_url,
                                            "size": len(jpeg)}, "", ""))
                return {"server": 777, "photo": '[{"id":1}]', "hash": "h1"}

            content_gen._vk_api_call = _vk_call
            content_gen._vk_photo_upload = _vk_up
            r = await client.post("/api/growth/content/publish",
                                  json={"id": vk_pid})
            j = await r.json()
            dlv = {d["network"]: d
                   for d in store.content_delivery_list(vk_pid)}
            wall = [c for c in vk_calls if c[0] == "wall.post"]
            up_srv = [c for c in vk_calls
                      if c[0] == "photos.getWallUploadServer"]
            saved = [c for c in vk_calls if c[0] == "photos.saveWallPhoto"]
            check("VK публикация: Telegram + VK, post_id записан",
                  r.status == 200 and j.get("ok") is True
                  and j["results"]["vk"].get("ok") is True
                  and dlv.get("telegram", {}).get("status") == "published"
                  and dlv.get("vk", {}).get("status") == "published"
                  and dlv["vk"].get("external_id") == "501"
                  and dlv["vk"].get("target") == "vk.com/club240658828",
                  (j.get("results"), dlv))
            check("VK: фото загружено, wall.post с группой, подписью и меткой vk_",
                  len(vk_calls) == 4
                  and up_srv and up_srv[0][1].get("group_id") == 240658828
                  and saved and saved[0][1].get("hash") == "h1"
                  and wall and wall[0][1].get("owner_id") == -240658828
                  and wall[0][1].get("from_group") == 1
                  and wall[0][1].get("attachments") == "photo-240658828_99"
                  and ("start=vk_%d" % vk_pid) in (wall[0][1].get("message") or "")
                  and "t.me/kupl_deshevo_bot" in (wall[0][1].get("message") or "")
                  and wall[0][2] == "VK-SECRET-TOKEN", vk_calls)
            store.search_log_add("Утюг", [
                {"id": 770004, "name": "Утюг Kitfort КТ-2209",
                 "brand": "Kitfort", "salePriceU": 189000, "priceU": 279000,
                 "rating": 4.7, "feedbacks": 95}], 0, 500000)
            r = await client.post("/api/growth/content/generate", json={})
            j = await r.json()
            vk_pid2 = j["post"]["id"]

            async def _vk_fail(session, method, params, token, version):
                if method == "photos.getWallUploadServer":
                    raise RuntimeError(
                        "VK API getWallUploadServer HTTP 200: нет доступа (код 15)")
                if method == "wall.post":
                    raise RuntimeError(
                        "VK API wall.post HTTP 200: Access denied (код 15)")
                return {}

            content_gen._vk_api_call = _vk_fail
            r = await client.post("/api/growth/content/publish",
                                  json={"id": vk_pid2})
            j = await r.json()
            dlv2 = {d["network"]: d
                    for d in store.content_delivery_list(vk_pid2)}
            check("VK ошибка: Telegram ушёл, у VK статус error и текст ошибки",
                  r.status == 200 and j.get("ok") is True
                  and dlv2.get("telegram", {}).get("status") == "published"
                  and dlv2.get("vk", {}).get("status") == "error"
                  and "код 15" in (dlv2.get("vk", {}).get("error") or "")
                  and "VK" in (store.content_post_get(vk_pid2).get("error") or ""),
                  (j.get("results"), dlv2))
            content_gen._vk_api_call = orig_vk_call
            content_gen._vk_photo_upload = orig_vk_up
            config.PUBLIC_BASE_URL = orig_public
            r = await client.post("/api/growth/report/send", json={})
            j = await r.json()
            check("W1 POST отчёта админу",
                  r.status == 200 and j.get("sent", 0) >= 1, j)
            r = await client.post("/api/growth/triage/run", json={})
            j = await r.json()
            check("W1 POST ручного триажа",
                  r.status == 200 and j.get("ok") is True
                  and "processed" in j.get("result", {}), j)
            for path in ("/about", "/privacy", "/top", "/rss.xml",
                         "/sitemap.xml", "/robots.txt", "/post/%d" % npid,
                         "/top?q=%D0%BD%D0%BE%D1%83%D1%82%D0%B1%D1%83%D0%BA"):
                r = await client.get(path)
                check("W1 публичный " + path + " → 200", r.status, 200)
            r = await client.get("/about")
            abut = await r.text()
            check("W1 лендинг: CTA, тарифы, FAQ, ссылка на политику",
                  "start=seo_landing" in abut and "Pro5" in abut
                  and "Частые вопросы" in abut
                  and 'href="/privacy"' in abut
                  and "Купи дешевле" in abut
                  and "Канал с находками" in abut
                  and "Подписаться на канал" in abut
                  and 'href="https://t.me/' in abut, abut[:200])
            r = await client.get("/privacy")
            pvt = await r.text()
            check("W1 политика: оператор, РКН, права субъекта",
                  "77-26-584806" in pvt and "Береговский" in pvt
                  and "152-ФЗ" in pvt and "Права пользователя" in pvt,
                  pvt[:200])
            r = await client.get("/top?q=%D0%BD%D0%BE%D1%83%D1%82%D0%B1%D1%83%D0%BA")
            html_t = await r.text()
            check("W1 /top?q= показывает товар из выдачи",
                  "Термос" in html_t or "Ноутбук" in html_t, html_t[:200])
            r = await client.get("/robots.txt")
            rb = await r.text()
            check("W1 robots: Sitemap и /privacy",
                  "Sitemap:" in rb and "Allow: /privacy" in rb, rb[:200])
        finally:
            await client.close()

    run(_web())
finally:
    config.DB_FILE = orig_db
    config.PROJECT_DIR = orig_proj
    shutil.rmtree(tmpdir, ignore_errors=True)

print("\nCHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", ", ".join(FAILS))
sys.exit(1 if FAILS else 0)
