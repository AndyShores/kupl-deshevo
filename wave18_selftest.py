# -*- coding: utf-8 -*-
"""Wave 18 (22.12.2026): точность поиска и UX (F1-F8).

Без сети: заглушки wb_api.search и verdict.search_verdict, мок-сообщение
Telegram с edit_text. Покрывает:
  F1  бюджет «до N»: извлечение (15 000 / 15000руб),cap-токены убираются из
      запроса поиска и корней, фильтр price_u <= cap, эхо «Бюджет: до N ₽»,
      честный отказ при пустом бюджете;
  F2  релевантность: digit-корни не засчитываются, нужен буквенный корень >=4;
  F3  гейт до рендера: rel пуст → отказ без топов;
  F4  вердикт-guard: mismatch-флаг запрещает рекомендовать «чужое»
      (промпт + fallback), при пустом rel search_verdict не вызывается;
  F5  строка лота: бренд+модель текстом в ссылке, арт скрыт, имя <=64 по слову;
  F6  одно сообщение: топы+вердикт в одном, дедуп by_rating по nm,
      статус переиспользуется правками (<=2 сообщений), плейсхолдер→правка;
  F7  пометка «⚠️ нет отзывов» и сортировка после оценённых (не отсекаются);
  F8  честный статус: WB-поиск + «кросс-сравнение по 4 площадкам — пришли
      ссылку или карточку».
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

import avito_api  # noqa: E402
import bot  # noqa: E402
import config  # noqa: E402
import ozon_api  # noqa: E402
import store  # noqa: E402
import verdict  # noqa: E402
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
    def __init__(self):
        self.sent = []

    async def answer(self, text, **kw):
        sm = _SentMsg()
        self.sent.append((text, kw, sm))
        return sm


def _prod(nm, name, brand, price_rub, rating=0, feedbacks=0, full=None):
    return {"id": nm, "name": name, "brand": brand,
            "salePriceU": price_rub * 100,
            "priceU": (full if full is not None else price_rub) * 100,
            "reviewRating": rating, "feedbacks": feedbacks}


class _Mocks:
    """Подменяет wb_api.search и verdict.search_verdict, пишет вызовы."""

    def __init__(self, products, verdict_text="ВЕРДИКТ-МОК"):
        self.products = products
        self.verdict_text = verdict_text
        self.search_calls = []
        self.verdict_calls = []
        self._orig_wb = bot.wb_api.search
        self._orig_oz = ozon_api.search
        self._orig_av = avito_api.search
        self._orig_ym = yandex_api.search
        self._orig_v = verdict.search_verdict

    def __enter__(self):
        async def fake_search(query, force=False, **kw):
            self.search_calls.append((query, force))
            return self.products, None

        async def fake_empty(*a, **kw):
            return []

        async def fake_verdict(query, rows, mismatch=False, **kw):
            self.verdict_calls.append((query, rows, mismatch))
            return self.verdict_text

        bot.wb_api.search = fake_search
        ozon_api.search = fake_empty
        avito_api.search = fake_empty
        yandex_api.search = fake_empty
        verdict.search_verdict = fake_verdict
        return self

    def __exit__(self, *a):
        bot.wb_api.search = self._orig_wb
        ozon_api.search = self._orig_oz
        avito_api.search = self._orig_av
        yandex_api.search = self._orig_ym
        verdict.search_verdict = self._orig_v


orig_db = config.DB_FILE
tmpdir = tempfile.mkdtemp(prefix="wave18_")
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()

    # ---------------- F1: бюджет ----------------
    check("F1 _split_price_cap: «до 15 000» / «до 15000руб» / без бюджета",
          bot._split_price_cap("наушники до 15 000") == ("наушники", 15000)
          and bot._split_price_cap("куртка до 15000руб") == ("куртка", 15000)
          and bot._split_price_cap("наушники") == ("наушники", None)
          and bot._split_price_cap("до 3000 рублей") == ("", 3000),
          [bot._split_price_cap("наушники до 15 000"),
           bot._split_price_cap("до 3000 рублей")])
    check("F1 _split_price_cap: абсурдный cap → None",
          bot._split_price_cap("товар до 999999999999")
          == ("товар до 999999999999", None))
    # review round 2: единицы НЕ-цены после цифр — не бюджет
    check("F1 review2: mah/Вт/л/дюймов → cap не берётся, токен в запросе",
          bot._split_price_cap("повербанк до 20000 mah")
          == ("повербанк до 20000 mah", None)
          and bot._split_price_cap("до 800 Вт") == ("до 800 Вт", None)
          and bot._split_price_cap("до 50 л") == ("до 50 л", None)
          and bot._split_price_cap("до 55 дюймов") == ("до 55 дюймов", None),
          [bot._split_price_cap("повербанк до 20000 mah"),
           bot._split_price_cap("до 800 Вт")])
    check("F1 review2: «до 15000» и «до 15 000 руб» — cap берётся",
          bot._split_price_cap("наушники до 15000") == ("наушники", 15000)
          and bot._split_price_cap("наушники до 15 000 руб")
          == ("наушники", 15000))

    m = _Mocks([_prod(1, "Наушники Дешёвые", "A", 2000),
                _prod(2, "Наушники Средние", "B", 5000),
                _prod(3, "Наушники Дорогие", "C", 20000)])
    msg = _Msg()
    with m:
        run(bot.scenario_search(msg, "наушники до 5000"))
    all_text = msg.sent[0][0] + "\n".join(t for t, _ in msg.sent[0][2].edits)
    check("F1: cap-токены убраны из запроса WB",
          m.search_calls and m.search_calls[0][0] == "наушники",
          m.search_calls)
    check("F1: эхо «Бюджет: до 5 000 ₽» в статусе",
          "Бюджет: до 5 000 ₽" in msg.sent[0][0], msg.sent[0][0])
    check("F1: фильтр — дорогие лоты (>cap) не показаны",
          "Наушники Дорогие" not in all_text
          and "Наушники Дешёвые" in all_text
          and "Наушники Средние" in all_text, all_text[:300])

    m2 = _Mocks([_prod(1, "Носки Тёплые", "D", 5000)])
    msg2 = _Msg()
    with m2:
        run(bot.scenario_search(msg2, "носки до 100"))
    txt2 = msg2.sent[0][0] + "\n".join(t for t, _ in msg2.sent[0][2].edits)
    check("F1: пусто под бюджетом → честный отказ без топов",
          "бюджет" in txt2.lower() and "Топ-5" not in txt2
          and not m2.verdict_calls, txt2[:300])

    # review round 2: запрос только из бюджета → отказ без поиска WB
    m9 = _Mocks([_prod(60, "Наушники", "K", 1000)])
    msg9 = _Msg()
    with m9:
        run(bot.scenario_search(msg9, "до 15000"))
    check("F1 review2: budget-only «до 15000» → отказ, WB не опрашивается",
          msg9.sent and "какой товар искать" in msg9.sent[0][0].lower()
          and not m9.search_calls, msg9.sent)

    # ---------------- F2: digit-корни ----------------
    check("F2: digit-only запрос не релевантен",
          bot._search_relevant("15000", "Куртка 15000") is False)
    check("F2: digit-пересечение не засчитывается",
          bot._search_relevant("модель 12345", "Сумка 12345") is False
          and bot._search_relevant("iphone 15", "Чехол 15") is False)
    check("F2: буквенный корень >=4 засчитывается",
          bot._search_relevant("кроссовки мужские для бега",
                               "Кроссовки спортивные в сетку") is True)
    check("F2: чужая категория — не релевантно (регресс G)",
          bot._search_relevant("куртка зимняя мужская",
                               "Высокие кроссовки для девочки") is False)

    # ---------------- F3+F4: гейт и вердикт-guard ----------------
    m3 = _Mocks([_prod(1, "Кроссовки высокие для девочки", "E", 3000)])
    msg3 = _Msg()
    with m3:
        run(bot.scenario_search(msg3, "куртка зимняя"))
    txt3 = msg3.sent[0][0] + "\n".join(t for t, _ in msg3.sent[0][2].edits)
    check("F3: rel пуст → отказ без топов, search_verdict не вызван",
          "неподходящие" in txt3 and "Топ-5" not in txt3
          and not m3.verdict_calls, txt3[:300])

    rows_r = [{"name": "Наушники X", "brand": "", "price_u": 100000,
               "rating": 4.5, "feedbacks": 10, "nm": 9}]
    p_guard = verdict.build_search_prompt("наушники", rows_r, mismatch=True)
    p_plain = verdict.build_search_prompt("наушники", rows_r)
    check("F4: mismatch-промпт запрещает «чужое» и просит уточнить",
          "вне категории" in p_guard and "уточнить" in p_guard
          and "вне категории" not in p_plain
          and "не выдумывай бренд" in p_plain.lower(), p_guard[-200:])
    fb_mis = verdict.fallback_search_verdict("наушники", rows_r, mismatch=True)
    fb_ok = verdict.fallback_search_verdict("наушники", rows_r)
    check("F4: mismatch-fallback — уточнение, не рекомендация",
          "уточни формулировку" in fb_mis and "Дешевле всех" not in fb_mis
          and "Дешевле всех" in fb_ok)

    m4 = _Mocks([_prod(1, "Куртка зимняя женская", "F", 4000),
                 _prod(2, "Кроссовки летние мужские", "G", 3000)])
    msg4 = _Msg()
    with m4:
        run(bot.scenario_search(msg4, "куртка зимняя"))
    # 25.12.2026: до вердикта доходят только строки после conflict-фильтра
    # (_search_relevant + search_spec), поэтому mismatch больше не выставляется
    # по дрейфу — старый флаг заставлял LLM отказывать на релевантной выдаче.
    check("F4: релевантная выдача после conflict-фильтра → mismatch=False",
          m4.verdict_calls and m4.verdict_calls[0][2] is False
          and m4.verdict_calls[0][0] == "куртка зимняя", m4.verdict_calls)

    # ---------------- F5: строка лота ----------------
    long_name = ("Кроссовки бега лёгкие для бега и зала зимние "
                 "ортопедические с амортизацией")
    m5 = _Mocks([_prod(777, long_name, "Nike", 3000, 4.6, 120)])
    msg5 = _Msg()
    with m5:
        run(bot.scenario_search(msg5, "кроссовки"))
    txt5 = msg5.sent[0][2].edits[-1][0]
    check("F5: бренд+модель текстом в ссылке, <code> арт скрыт",
          "Nike — " in txt5 and "<code>" not in txt5
          and f"catalog/777" in txt5, txt5[:300])
    check("F5: имя обрезано по границе слова <=64, многоточие",
          "…" in txt5 and long_name not in txt5)

    # ---------------- F6: одно сообщение + дедуп ----------------
    m6 = _Mocks([_prod(10, "Наушники Топ", "A", 1000, 5.0, 100),
                 _prod(20, "Наушники Вторые", "B", 2000, 4.9, 80)])
    msg6 = _Msg()
    with m6:
        run(bot.scenario_search(msg6, "наушники"))
    txt6 = msg6.sent[0][2].edits[-1][0]
    check("F6: одно отправленное сообщение, статус переиспользован правками",
          len(msg6.sent) == 1 and len(msg6.sent[0][2].edits) >= 2,
          (len(msg6.sent), len(msg6.sent[0][2].edits)))
    check("F6: плейсхолдер вердикта, затем правка готовым",
          "Вердикт считаем" in msg6.sent[0][2].edits[0][0]
          and "ВЕРДИКТ-МОК" in txt6)
    check("F6: дедуп — лот из топа по цене не дублируется в топе по рейтингу",
          txt6.count("Наушники Топ") == 1 and txt6.count("Наушники Вторые") == 1,
          txt6[:400])

    # ---------------- F7: пометка «нет отзывов» ----------------
    m7 = _Mocks([_prod(30, "Товар БезОтзывов", "H", 500, 0, 3),
                 _prod(40, "Товар Оцененный", "I", 600, 4.5, 50)])
    msg7 = _Msg()
    with m7:
        run(bot.scenario_search(msg7, "товар"))
    txt7 = msg7.sent[0][2].edits[-1][0]
    check("F7: помеченные лоты идут после оценённых и помечены",
          txt7.index("Товар Оцененный") < txt7.index("Товар БезОтзывов")
          and "⚠️ нет отзывов" in txt7
          and "Товар БезОтзывов" in txt7, txt7[:400])

    # ---------------- F8: честный статус ----------------
    m8 = _Mocks([_prod(50, "Чехол Телефон", "J", 700, 4.2, 30)])
    msg8 = _Msg()
    with m8:
        run(bot.scenario_search(msg8, "чехол"))
    st8 = msg8.sent[0][0]
    check("F8: статус — поиск по всем 4 площадкам",
          "Ищу на WB, Ozon, Авито и Яндекс Маркете" in st8
          and "кросс-сравнение по 4 площадкам" not in st8.lower(), st8)

finally:
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", FAILS)
sys.exit(1 if FAILS else 0)