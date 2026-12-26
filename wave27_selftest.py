# -*- coding: utf-8 -*-
"""Wave 27 (26.12.2026): текстовый поиск по всем 4 площадкам + навигация.

Без сети: заглушки wb_api/ozon_api/avito_api/yandex_api и verdict.
Проверяет:
  S1  выдача всех 4 площадок, фильтр релевантности, блок «Лучший вариант»,
      сводка «По площадкам», вердикт получает строки с platform_label;
  S2  бюджет: дорогие лоты отсечены на всех площадках, подпись «в бюджете»;
  S3  graceful degradation: ошибка Ozon не ломает выдачу остальных;
  S4  все площадки упали → человеческий текст + навигация s:home;
  S5  ни одного релевантного лота (сырые были) → «неподходящие», без вердикта;
  S6  клавиатура результата: URL-кнопки 4 площадок + строка s:home;
  S7  запрос только из бюджета → отказ с навигацией, API не вызываются.
"""
import asyncio
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                               errors="replace")
REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)

import avito_api  # noqa: E402
import bot  # noqa: E402
import config  # noqa: E402
import ozon_api  # noqa: E402
import store  # noqa: E402
import verdict  # noqa: E402
import wb_api  # noqa: E402
import yandex_api  # noqa: E402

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


class _SentMsg:
    def __init__(self):
        self.edits = []

    async def edit_text(self, text, **kw):
        self.edits.append((text, kw))


class _Msg:
    def __init__(self, uid=777):
        self.sent = []
        self.from_user = SimpleNamespace(id=uid)

    async def answer(self, text, **kw):
        sm = _SentMsg()
        self.sent.append((text, kw, sm))
        return sm


def _last_text(msg):
    return msg.sent[0][0] + "\n" + "\n".join(
        t for t, _ in msg.sent[0][2].edits)


def _all_buttons(msg):
    out = []
    for _t, kw, sm in msg.sent:
        rm = kw.get("reply_markup")
        if rm is not None:
            out.extend(b for row in rm.inline_keyboard for b in row)
        for _et, ekw in sm.edits:
            rm = ekw.get("reply_markup")
            if rm is not None:
                out.extend(b for row in rm.inline_keyboard for b in row)
    return out


def _wb(nm, name, brand, rub, rating=4.8, feedbacks=120):
    return {"id": nm, "name": name, "brand": brand,
            "salePriceU": rub * 100, "priceU": rub * 100,
            "reviewRating": rating, "feedbacks": feedbacks}


def _oz(sku, name, rub):
    return {"sku": str(sku), "title": name, "price_u": rub * 100,
            "url": f"https://www.ozon.ru/product/{sku}/"}


def _av(name, rub, aid=1):
    return {"title": name, "price_u": rub * 100,
            "url": f"https://www.avito.ru/moskva/tovary/{aid}"}


def _ym(name, rub, aid=1):
    return {"title": name, "price_u": rub * 100,
            "url": f"https://market.yandex.ru/card/{aid}",
            "reviews": "10"}


class _Env:
    def __init__(self, wb=None, oz=None, av=None, ym=None,
                 verdict_text="ВЕРДИКТ-КРОСС"):
        self.handlers = {"wb": wb, "oz": oz, "av": av, "ym": ym}
        self.verdict_text = verdict_text
        self.calls = {"wb": [], "oz": [], "av": [], "ym": []}
        self.verdict_calls = []

    def __enter__(self):
        self._orig = (wb_api.search, ozon_api.search, avito_api.search,
                      yandex_api.search, verdict.search_verdict)

        def make(name):
            async def fn(*a, **kw):
                self.calls[name].append((a, kw))
                h = self.handlers[name]
                if h is None:
                    return []
                res = h(*a, **kw)
                if asyncio.iscoroutine(res):
                    res = await res
                return res
            return fn

        async def fake_verdict(query, rows, mismatch=False, **kw):
            self.verdict_calls.append((query, rows, mismatch, kw))
            return self.verdict_text

        wb_api.search = make("wb")
        ozon_api.search = make("oz")
        avito_api.search = make("av")
        yandex_api.search = make("ym")
        verdict.search_verdict = fake_verdict
        return self

    def __exit__(self, *a):
        (wb_api.search, ozon_api.search, avito_api.search,
         yandex_api.search, verdict.search_verdict) = self._orig


orig_db = config.DB_FILE
tmpdir = tempfile.mkdtemp(prefix="wave27_")
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()

    # ---------------- S1: все 4 площадки ----------------
    wb_rows = [_wb(1, "Наушники WB Дешёвые", "Sony", 2000)]
    oz_rows = [_oz(11, "Наушники Ozon Средние", 2500),
               _oz(12, "Чехол для лыж", 500)]
    av_rows = [_av("Наушники Авито Супер", 1800, 21)]
    ym_rows = [_ym("Наушники Яндекс Маркет", 3000, 31)]
    env = _Env(lambda *a, **k: list(wb_rows), lambda *a, **k: list(oz_rows),
               lambda *a, **k: list(av_rows), lambda *a, **k: list(ym_rows))
    msg = _Msg()
    with env:
        run(bot.scenario_search(msg, "наушники"))
    txt = _last_text(msg)
    check("S1: блок лучшего варианта — самый дешёвый релевантный (Авито)",
          "🏆 Лучший вариант" in txt
          and "Наушники Авито Супер" in txt
          and "<b>1 800 ₽</b>" in txt, txt[:500])
    check("S1: нерелевантный лот Ozon отсечён",
          "Чехол для лыж" not in txt, txt[:600])
    check("S1: сводка по всем площадкам с минимумами",
          "🌐 По площадкам" in txt
          and "• WB: от 2 000 ₽ (найдено 1)" in txt
          and "• Ozon: от 2 500 ₽ (найдено 1)" in txt
          and "• Авито: от 1 800 ₽ (найдено 1)" in txt
          and "• Яндекс Маркет: от 3 000 ₽ (найдено 1)" in txt, txt[-700:])
    check("S1: все 4 API опрошены, вердикт вызван один раз",
          all(env.calls[k] for k in ("wb", "oz", "av", "ym"))
          and len(env.verdict_calls) == 1
          and "ВЕРДИКТ-КРОСС" in txt, env.calls)
    vrows = env.verdict_calls[0][1] if env.verdict_calls else []
    check("S1: в вердикт ушли строки с platform_label всех площадок",
          {r.get("platform_label") for r in vrows}
          >= {"WB", "Ozon", "Авито", "Яндекс Маркет"}, vrows)
    check("S1: Avito получил город из профиля или DEFAULT_CITY",
          env.calls["av"] and "region" in env.calls["av"][0][1],
          env.calls["av"])

    # ---------------- S2: бюджет на всех площадках ----------------
    prods_b = [_wb(2, "Наушники WB Бюджет", "Sven", 2000)]
    oz_b = [_oz(13, "Наушники Ozon Дорогой", 9000)]
    av_b = [_av("Наушники Авито Бюджет", 1800, 22)]
    ym_b = [_ym("Наушники Яндекс Дорогой", 9000, 32)]
    env2 = _Env(lambda *a, **k: list(prods_b), lambda *a, **k: list(oz_b),
                lambda *a, **k: list(av_b), lambda *a, **k: list(ym_b))
    msg2 = _Msg()
    with env2:
        run(bot.scenario_search(msg2, "наушники до 3000"))
    txt2 = _last_text(msg2)
    check("S2: дорогие лоты Ozon/ЯМ отсечены, лучший — Авито",
          "Наушники Ozon Дорогой" not in txt2
          and "Наушники Яндекс Дорогой" not in txt2
          and "Наушники Авито Бюджет" in txt2
          and "Топ-5 по цене в бюджете" in txt2, txt2[:700])
    check("S2: сводка: у Ozon/ЯМ в бюджете пусто",
          "• Ozon: ничего не нашлось" in txt2
          and "• Яндекс Маркет: ничего не нашлось" in txt2
          and "• WB: от 2 000 ₽" in txt2, txt2[-600:])
    check("S2: в вердикт передан price_cap",
          env2.verdict_calls
          and env2.verdict_calls[0][3].get("price_cap") == 3000,
          env2.verdict_calls and env2.verdict_calls[0][3])

    # ---------------- S3: Ozon упал, остальные живы ----------------
    def oz_dead(*a, **kw):
        raise RuntimeError("ozon relay error")

    env3 = _Env(lambda *a, **k: list(wb_rows), oz_dead,
                lambda *a, **k: list(av_rows), lambda *a, **k: [])
    msg3 = _Msg()
    with env3:
        run(bot.scenario_search(msg3, "наушники"))
    txt3 = _last_text(msg3)
    check("S3: Ozon не ответил, WB и Авито показаны, вердикт вызван",
          "• Ozon: не ответил" in txt3
          and "Наушники WB Дешёвые" in txt3
          and "Наушники Авито Супер" in txt3
          and "• Яндекс Маркет: ничего не нашлось" in txt3
          and len(env3.verdict_calls) == 1, txt3[:700])

    # ---------------- S4: всё упало ----------------
    def dead(*a, **kw):
        raise RuntimeError("relay down")

    async def wb_token_dead(*a, **kw):
        raise wb_api.TokenDead("нет токена")

    env4 = _Env(wb_token_dead, dead, dead, dead)
    msg4 = _Msg()
    with env4:
        run(bot.scenario_search(msg4, "наушники"))
    txt4 = _last_text(msg4)
    btns4 = _all_buttons(msg4)
    check("S4: все упали → человеческий текст, без вердикта",
          "Не получилось получить цены" in txt4
          and not env4.verdict_calls
          and "демон" not in txt4.lower() and "куки" not in txt4.lower(),
          txt4[:500])
    check("S4: у сообщения об ошибке есть кнопка s:home",
          any(b.callback_data == "s:home" for b in btns4), btns4)

    # ---------------- S5: сырые лоты есть, релевантных нет ----------
    env5 = _Env(lambda *a, **k: [], lambda *a, **k: [_oz(14, "Кроссовки летние", 3000)],
                lambda *a, **k: [], lambda *a, **k: [])
    msg5 = _Msg()
    with env5:
        run(bot.scenario_search(msg5, "куртка зимняя"))
    txt5 = _last_text(msg5)
    check("S5: только нерелевантные → «неподходящие», без вердикта",
          "неподходящие" in txt5.lower() and "Топ-5" not in txt5
          and not env5.verdict_calls, txt5[:500])

    # ---------------- S6: клавиатура результата + _search_result_kb ---
    kb = bot._search_result_kb("наушники до 3000", city="Казань")
    rows = kb.inline_keyboard
    url_btns = [b for row in rows for b in row if b.url]
    nav_last = [b.callback_data for b in rows[-1]]
    q_enc = quote("наушники до 3000", safe="")
    exp_urls = {
        f"{config.SEARCH_URL_WB.format(q=q_enc)}",
        f"{config.SEARCH_URL_OZON.format(q=q_enc)}",
        f"{config.SEARCH_URL_YANDEX.format(q=q_enc)}",
    }
    av_slug = avito_api.city_slug("Казань") or "moskva"
    av_url = config.SEARCH_URL_AVITO.format(region=av_slug, q=q_enc)
    labels = [b.text for b in url_btns]
    check("S6 _search_result_kb: 4 URL-кнопки площадок с закодированным запросом",
          len(url_btns) == 4
          and labels == ["🔎 WB", "🔎 Ozon", "🔎 Авито", "🔎 Яндекс Маркет"]
          and {b.url for b in url_btns} == exp_urls | {av_url},
          (labels, [b.url for b in url_btns]))
    check("S6 _search_result_kb: последняя строка — s:home",
          nav_last == ["s:home"], nav_last)
    final_rm = (msg.sent[0][2].edits[-1][1].get("reply_markup")
                if msg.sent[0][2].edits else None)
    final_rows = final_rm.inline_keyboard if final_rm is not None else []
    final_btns = [b for row in final_rows for b in row]
    final_labels = [b.text for b in final_btns if b.url]
    check("S6 result: в сообщении поиска есть URL-кнопки 4 площадок и s:home",
          len(final_labels) == 4 and final_labels[:2] == ["🔎 WB", "🔎 Ozon"]
          and final_rows and [b.callback_data for b in final_rows[-1]]
          == ["s:home"],
          (final_labels, final_rm))

    # ---------------- S7: budget-only → отказ с навигацией ----------
    env7 = _Env(lambda *a, **k: [], lambda *a, **k: [],
                lambda *a, **k: [], lambda *a, **k: [])
    msg7 = _Msg()
    with env7:
        run(bot.scenario_search(msg7, "до 3000"))
    btns7 = _all_buttons(msg7)
    check("S7 budget-only: просит название товара, API не вызываются",
          msg7.sent and "какой товар искать" in msg7.sent[0][0].lower()
          and not any(env7.calls[k] for k in env7.calls)
          and not env7.verdict_calls, (msg7.sent, env7.calls))
    check("S7 budget-only: у отказа есть кнопка s:home",
          any(b.callback_data == "s:home" for b in btns7), btns7)

    # ---------------- S8: навигация в карточках и сравнении ----------
    card_kbs = {
        "wb": bot.buy_watch_kb(734458915),
        "ozon": bot.ozon_kb(12345),
        "avito": bot.avito_kb("https://www.avito.ru/moskva/tovary/1", 555),
        "yandex": bot.yandex_kb("https://market.yandex.ru/card/777", "777"),
    }
    card_nav = {k: [b.callback_data for b in kb.inline_keyboard[-1]]
                for k, kb in card_kbs.items()}
    check("S8: у клавиатур карточек 4 площадок последняя строка — s:home",
          all(v == ["s:home"] for v in card_nav.values()), card_nav)
    cmp_kb = bot._compare_kb(
        [{"label": "Ozon", "platform": "ozon", "price_u": 150000,
          "url": "https://www.ozon.ru/product/1/"}],
        {"label": "Ozon", "platform": "ozon", "price_u": 150000,
         "url": "https://www.ozon.ru/product/1/"}, "oz:1")
    cmp_last = [b.callback_data for b in cmp_kb.inline_keyboard[-1]]
    cmp_urls = [b.url for row in cmp_kb.inline_keyboard for b in row if b.url]
    check("S8: у клавиатуры сравнения есть s:home и кнопка «Канал»",
          cmp_last == ["s:home"]
          and any("t.me/kupl_deshevo" in (u or "") for u in cmp_urls),
          (cmp_last, cmp_urls))

finally:
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", FAILS)
sys.exit(1 if FAILS else 0)
