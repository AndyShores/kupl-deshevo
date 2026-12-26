# -*- coding: utf-8 -*-
"""Wave 37 (26.12.2026): «пустого экрана не бывает» — live-прогресс бота.

Без сети: заглушки wb_api/ozon_api/avito_api/yandex_api/verdict/cross.
Проверяет:
  P1  _StatusEdit: троттлинг правок (~2 с), дедуп одинакового текста,
      done() без троттлинга, фолбэк на answer() при пропаже сообщения,
      поведение при выключенном PROGRESS_ENABLED;
  P2  heartbeat: правит только при новых данных, slow_line один раз после
      ~15 с, не откатывается;
  P3  поиск: счётчики площадок в статус-якоре, всё ещё ОДНО сообщение
      (контракт wave18 F6);
  P4  тупики: пустой результат / пусто в бюджете — альтернатива + кнопка
      (sb:), строка s:home последней; при выключенном флаге — старый текст;
  P5  _search_deadend_kb: s:home последняя строка, кнопка повтора,
      callback_data <= 64 байт, без дублей;
  P6  _search_retry_put/get: токен запроса;
  P7  scenario_item: снятый товар — статус-якорь редактируется в отказ.
"""
import asyncio
import io
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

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
    def __init__(self, fail_edit=False):
        self.edits = []
        self.fail_edit = fail_edit

    async def edit_text(self, text, **kw):
        if self.fail_edit:
            raise RuntimeError("message gone")
        self.edits.append((text, kw))


class _Msg:
    def __init__(self, uid=777):
        self.sent = []
        self.from_user = SimpleNamespace(id=uid)

    async def answer(self, text, **kw):
        sm = _SentMsg()
        self.sent.append((text, kw, sm))
        return sm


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


class _Env:
    """Заглушки 4 площадок + verdict.search_verdict (как wave27)."""

    def __init__(self, wb=None, oz=None, av=None, ym=None,
                 verdict_text="ВЕРДИКТ-МОК"):
        self.handlers = {"wb": wb, "oz": oz, "av": av, "ym": ym}
        self.verdict_text = verdict_text
        self.verdict_calls = []

    def __enter__(self):
        self._orig = (wb_api.search, ozon_api.search, avito_api.search,
                      yandex_api.search, verdict.search_verdict)

        def make(name):
            async def fn(*a, **kw):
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
tmpdir = tempfile.mkdtemp(prefix="wave37_")
try:
    config.DB_FILE = Path(tmpdir) / "test.db"
    store.init_db()

    # ---------------- P1: _StatusEdit ----------------
    # троттлинг: первая правка не раньше min_s от отправки, дальше не чаще
    t = {"now": 0.0}
    clock = lambda: t["now"]  # noqa: E731
    msg = _Msg()
    sm = _SentMsg()
    st = bot._StatusEdit(msg, sm, "base", clock=clock, min_s=2.0)
    run(st.set("a"))                      # t=0 < 2 → пропуск
    t["now"] = 1.0
    run(st.set("a"))                      # 1 < 2 → пропуск
    check("P1: троттлинг — правка до min_s пропускается", not sm.edits, sm.edits)
    t["now"] = 2.5
    run(st.set("a"))                      # 2.5 >= 2 → применяется
    check("P1: троттлинг — после min_s правка применяется",
          len(sm.edits) == 1 and sm.edits[0][0] == "a", sm.edits)
    t["now"] = 3.0
    run(st.set("a"))                      # дедуп одинакового текста
    check("P1: дедуп — одинаковый текст не редактируется повторно",
          len(sm.edits) == 1, sm.edits)
    t["now"] = 3.5
    run(st.set("b"))                      # 1 < 2 от последней правки → пропуск
    check("P1: троттлинг — вторая правка < min_s пропускается",
          len(sm.edits) == 1, sm.edits)
    t["now"] = 5.0
    run(st.set("b"))                      # применяется
    check("P1: троттлинг — вторая правка после min_s применяется",
          len(sm.edits) == 2 and sm.edits[1][0] == "b", sm.edits)
    run(st.done("c"))                     # done без троттлинга
    check("P1: done() обходит троттлинг",
          len(sm.edits) == 3 and sm.edits[2][0] == "c", sm.edits)
    run(st.done("c"))                     # дедуп
    check("P1: done() дедуплицирует одинаковый текст",
          len(sm.edits) == 3, sm.edits)

    # фолбэк на answer() при пропаже сообщения
    msg2 = _Msg()
    sm2 = _SentMsg(fail_edit=True)
    st2 = bot._StatusEdit(msg2, sm2, "base", clock=clock, min_s=0)
    run(st2.done("x"))
    check("P1: фолбэк — edit упал → ответ новой отправкой",
          len(msg2.sent) == 1 and msg2.sent[0][0] == "x"
          and not sm2.edits, msg2.sent)

    # выключенный флаг: set() — no-op, done() применяется
    orig_flag = getattr(config, "PROGRESS_ENABLED", True)
    config.PROGRESS_ENABLED = False
    try:
        msg3 = _Msg()
        sm3 = _SentMsg()
        st3 = bot._StatusEdit(msg3, sm3, "base", clock=clock, min_s=0)
        run(st3.set("a"))
        check("P1: флаг выключен — set() не редактирует", not sm3.edits, sm3.edits)
        run(st3.done("b"))
        check("P1: флаг выключен — done() (существующие правки) применяется",
              len(sm3.edits) == 1 and sm3.edits[0][0] == "b", sm3.edits)
    finally:
        config.PROGRESS_ENABLED = orig_flag

    # ---------------- P2: heartbeat ----------------
    th = {"now": 0.0}
    hclock = lambda: th["now"]  # noqa: E731

    async def hsleep(s):
        th["now"] += s

    msg4 = _Msg()
    sm4 = _SentMsg()
    st4 = bot._StatusEdit(msg4, sm4, "base", clock=hclock, min_s=0)
    state = {"text": "base"}

    async def drive_slow():
        hb = bot._heartbeat(st4, lambda: state["text"],
                            slow_line="Обычно это занимает до минуты.",
                            sleep=hsleep, clock=hclock, interval=5, max_s=40)
        await hb

    run(drive_slow())
    slow_txt = sm4.edits[0][0] if sm4.edits else ""
    check("P2: heartbeat — без данных правок нет до 15 с, slow_line добавлен один раз",
          len(sm4.edits) == 1 and slow_txt.endswith("Обычно это занимает до минуты."),
          sm4.edits)
    check("P2: heartbeat — slow_line не откатывается последующими тиками",
          sm4.edits and sm4.edits[0][0] == slow_txt, sm4.edits)

    # новые данные → правка статусом
    msg5 = _Msg()
    sm5 = _SentMsg()
    st5 = bot._StatusEdit(msg5, sm5, "base", clock=hclock, min_s=0)
    state2 = {"text": "base"}

    async def drive_data():
        hb = bot._heartbeat(st5, lambda: state2["text"],
                            slow_line=None, sleep=hsleep, clock=hclock,
                            interval=5, max_s=40)
        await hb

    th["now"] = 0.0
    state2["text"] = "base\nWB: 5 товаров"
    run(drive_data())
    check("P2: heartbeat — новые данные правят статус",
          sm5.edits and sm5.edits[0][0] == "base\nWB: 5 товаров", sm5.edits)

    # ---------------- P3: поиск — счётчики + одно сообщение ----------------
    config.PROGRESS_EDIT_MIN_S = 0
    env = _Env(lambda *a, **k: [_wb(1, "Наушники WB Дешёвые", "Sony", 2000)],
               lambda *a, **k: [_oz(11, "Наушники Ozon Первый", 2500),
                                _oz(12, "Наушники Ozon Второй", 2600)],
               lambda *a, **k: [],
               lambda *a, **k: [_oz(13, "Наушники ЯМ", 3000)])
    msg6 = _Msg()
    with env:
        run(bot.scenario_search(msg6, "наушники"))
    edits6 = [t for t, _ in msg6.sent[0][2].edits]
    joined6 = "\n".join(edits6)
    check("P3: поиск — одно отправленное сообщение (wave18 F6)",
          len(msg6.sent) == 1, len(msg6.sent))
    check("P3: счётчики площадок в статус-якоре",
          "WB: 1 товар" in joined6 and "Ozon: 2 товара" in joined6, joined6[:400])
    check("P3: плейсхолдер вердикта затем финал (F6)",
          any("Вердикт считаем" in e for e in edits6)
          and any("ВЕРДИКТ-МОК" in e for e in edits6), edits6[:2])

    # ---------------- P4: тупики ----------------
    # пусто (нет сырых) → новая альтернатива + кнопка повтора
    env_empty = _Env(lambda *a, **k: [], lambda *a, **k: [],
                     lambda *a, **k: [], lambda *a, **k: [])
    msg7 = _Msg()
    with env_empty:
        run(bot.scenario_search(msg7, "куртка зимняя"))
    txt7 = msg7.sent[0][0] + "\n".join(t for t, _ in msg7.sent[0][2].edits)
    btns7 = _all_buttons(msg7)
    sb7 = [b for b in btns7 if (b.callback_data or "").startswith("sb:")]
    check("P4: пусто — альтернатива (добавить модель/бренд) + ссылка на карточку",
          "Ничего не нашлось" in txt7 and "модель или бренд" in txt7
          and "ссылку на карточку" in txt7, txt7[:300])
    check("P4: пусто — кнопка «🔁 Повторить поиск» (sb:)",
          len(sb7) == 1 and "Повторить поиск" in sb7[0].text, btns7)
    check("P4: пусто — s:home последняя кнопка клавиатуры",
          btns7 and btns7[-1].callback_data == "s:home", btns7[-3:])

    # пусто в бюджете → ближайшие выше + кнопка «снять фильтр»
    env_budget = _Env(lambda *a, **k: [_wb(2, "Наушники WB Дорогие", "Sony", 9000)],
                      lambda *a, **k: [], lambda *a, **k: [], lambda *a, **k: [])
    msg8 = _Msg()
    with env_budget:
        run(bot.scenario_search(msg8, "наушники до 100"))
    txt8 = msg8.sent[0][0] + "\n".join(t for t, _ in msg8.sent[0][2].edits)
    btns8 = _all_buttons(msg8)
    sb8 = [b for b in btns8 if (b.callback_data or "").startswith("sb:")]
    check("P4: пусто в бюджете — ближайшие предложения выше капа",
          "В бюджете до 100 ₽" in txt8 and "Ближе всего" in txt8
          and "9 000 ₽" in txt8, txt8[:400])
    check("P4: пусто в бюджете — кнопка «💰 Снять фильтр бюджета» (sb:)",
          len(sb8) == 1 and "Снять фильтр бюджета" in sb8[0].text, btns8)

    # флаг выключен → старый текст, без sb:-кнопок
    config.PROGRESS_ENABLED = False
    try:
        env_off = _Env(lambda *a, **k: [], lambda *a, **k: [],
                       lambda *a, **k: [], lambda *a, **k: [])
        msg9 = _Msg()
        with env_off:
            run(bot.scenario_search(msg9, "куртка зимняя"))
        txt9 = msg9.sent[0][0] + "\n".join(t for t, _ in msg9.sent[0][2].edits)
        btns9 = _all_buttons(msg9)
        sb9 = [b for b in btns9 if (b.callback_data or "").startswith("sb:")]
        check("P4: флаг выключен — старый текст тупика, без новых кнопок",
              "Ничего не нашлось по этому запросу" in txt9 and not sb9,
              (txt9[:200], btns9))
    finally:
        config.PROGRESS_ENABLED = orig_flag

    # ---------------- P5: _search_deadend_kb ----------------
    kb = bot._search_deadend_kb("наушники", None, "sb:abcd1234",
                                label="🔁 Повторить поиск")
    rows = kb.inline_keyboard
    last = [b.callback_data for b in rows[-1]]
    cbs = [b.callback_data for row in rows for b in row if b.callback_data]
    check("P5: _search_deadend_kb — s:home последняя строка",
          last == ["s:home"], last)
    check("P5: _search_deadend_kb — кнопка повтора есть",
          any(b.callback_data == "sb:abcd1234" for row in rows for b in row), rows)
    check("P5: _search_deadend_kb — callback_data <= 64 байт, без дублей",
          all(len(c.encode("utf-8")) <= 64 for c in cbs)
          and len(cbs) == len(set(cbs)), cbs)

    # ---------------- P6: _search_retry_put/get ----------------
    tok = bot._search_retry_put("наушники до 3000")
    rec = bot._search_retry_get(tok)
    check("P6: _search_retry_put/get — запрос сохранён под токеном",
          rec and rec.get("query") == "наушники до 3000", rec)
    check("P6: _search_retry_get — неизвестный токен → None",
          bot._search_retry_get("nope") is None, None)

    # ---------------- P7: scenario_item — снятый товар ----------------
    orig_card = wb_api.card

    async def nf_card(nm, force=False):
        raise wb_api.WbNotFound("товар не найден")

    wb_api.card = nf_card
    try:
        msg10 = _Msg()
        run(bot.scenario_item(msg10, 301392582))
        edits10 = [t for t, _ in msg10.sent[0][2].edits]
        check("P7: scenario_item — статус-якорь редактируется в отказ",
              len(msg10.sent) == 1 and edits10
              and "не найден на Wildberries" in edits10[0], edits10)
    finally:
        wb_api.card = orig_card

finally:
    config.PROGRESS_EDIT_MIN_S = 2
    config.DB_FILE = orig_db
    shutil.rmtree(tmpdir, ignore_errors=True)

print("CHECKS=%d FAILS=%d" % (CHECKS, len(FAILS)))
if FAILS:
    print("FAILED:", FAILS)
sys.exit(1 if FAILS else 0)