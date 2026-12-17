# -*- coding: utf-8 -*-
"""Волна 13 (17.12.2026): семантический слой, память решений, история цен,
золотой корпус и метрики (eval_gate). Без сети: LLM замокан."""
import asyncio
import io
import os
import sys
import tempfile
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
REPO = r"C:\Users\Andy\AppData\Local\Temp\opencode\kupl-dev"
sys.path.insert(0, REPO)
import config  # noqa: E402
import store  # noqa: E402

_tmpdb = Path(tempfile.gettempdir()) / ("kupl_w13_%d.db" % os.getpid())
config.DB_FILE = _tmpdb
store.init_db()

import semantic  # noqa: E402
import verdict  # noqa: E402
import eval_gate  # noqa: E402

fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    if not ok:
        fails += 1
    print("%-4s %s (got=%r want=%r)" % ("OK" if ok else "FAIL", name, got, want))


# --- 1. парсинг/валидация карточек ---
arr = semantic._parse_cards_json('```json\n[{"k":"p","t":"клавиатура"}]\n```')
check("parse: fenced JSON-массив", isinstance(arr, list) and len(arr) == 1, True)
arr = semantic._parse_cards_json('Вот ответ: [{"k":"a"},{"k":"r"}] конец')
check("parse: массив с текстом вокруг", len(arr) if arr else 0, 2)
arr = semantic._parse_cards_json('{"cards":[{"k":"p"}]}')
check("parse: объект с cards", len(arr) if arr else 0, 1)
check("parse: мусор → None", semantic._parse_cards_json("не json"), None)

c = semantic._norm_card({"k": "a", "t": "чехол", "b": "Apple", "m": "",
                         "d": "iPhone 16", "s": {"озу": "8 ГБ", "цвет": "синий"},
                         "c": 1.7})
check("card: kind a→accessory, attr канонизация, conf clamp",
      (c["k"], c["d"], c["s"], c["c"]),
      ("accessory", "iPhone 16", {"ram": "8 ГБ"}, 1.0))
c = semantic._norm_card({"k": "product", "t": "дрель", "d": "не должно"})
check("card: d только для аксессуара", (c["k"], c["d"]), ("product", ""))
c = semantic._norm_card({"k": "r", "t": "сумка"})
check("card: r→replica", c["k"], "replica")
check("card: неизвестный kind → None", semantic._norm_card({"k": "zzz"}), None)

check("attr: 16 ГБ ≡ 16gb", semantic._norm_attr_val("16 ГБ"),
      semantic._norm_attr_val("16gb"))
check("attr: 256 ГБ ≠ 512 ГБ",
      semantic._norm_attr_val("256 ГБ") == semantic._norm_attr_val("512 ГБ"),
      False)
check("attr: 55 дюйм ≡ 55 inch", semantic._norm_attr_val("55 дюйм"),
      semantic._norm_attr_val("55 inch"))


# --- 2. взвешенная оценка пары ---
def card(k, t, b="", m="", s=None):
    return {"k": k, "t": t, "b": b, "m": m, "d": "", "s": s or {}, "c": 0.9}


v, why = semantic.score_pair(
    "Чехол для ноутбука HP 15S", "Клавиатура беспроводная Logitech K380",
    card("product", "клавиатура", "Logitech", "K380"),
    card("accessory", "чехол", "HP", "", {"size": "15.6"}))
check("score: аксессуар-кандидат при товаре — другой", v, False)

v, why = semantic.score_pair(
    "Смартфон vivo X300 FE 12/256 ГБ", "Смартфон Vivo X300 FE 256 ГБ",
    card("product", "смартфон", "vivo", "X300 FE", {"storage": "256 ГБ"}),
    card("product", "смартфон", "Vivo", "X300 FE", {"storage": "256 ГБ"}))
check("score: та же модель и тип — тот же товар", v, True)

v, why = semantic.score_pair(
    "Монитор Abr W View 21 MS215HQ-v1", "Монитор Abr W View 21 MS215HR",
    card("product", "монитор", "Abr", "MS215HQ-v1"),
    card("product", "монитор", "Abr", "MS215HR"))
check("score: конфликт модели — другой", v, False)

v, why = semantic.score_pair(
    "Смартфон P4 8/128 ГБ", "Смартфон P4 12/256 ГБ",
    card("product", "смартфон", "P4", "P4", {"ram": "8 ГБ", "storage": "128 ГБ"}),
    card("product", "смартфон", "P4", "P4", {"ram": "12 ГБ", "storage": "256 ГБ"}))
check("score: конфликт памяти — другой", v, False)

v, why = semantic.score_pair(
    "Платье Zara вечернее", "Платье Zara летнее",
    card("product", "платье", "Zara"),
    card("product", "платье", "Zara"))
check("score: без модели/характеристик — спорно (None)", v, None)

v, why = semantic.score_pair(
    "Кружка Keramin 350 мл", "Тарелка Luminarc 25 см",
    card("product", "кружка", "Keramin", "", {"volume": "350 мл"}),
    card("product", "тарелка", "Luminarc", "", {"size": "25 см"}))
check("score: разные тип и бренд — другой", v, False)

v, why = semantic.score_pair(
    "Колонка JBL Flip 6", "Сумка реплика Coach",
    card("product", "колонка", "JBL", "Flip 6"),
    card("replica", "сумка", "Coach"))
check("score: реплика-кандидат — другой", v, False)

v, why = semantic.score_pair(
    "Пылесос Dyson V15", "Фильтр для пылесоса Dyson V15",
    card("product", "пылесос", "Dyson", "V15"),
    card("accessory", "фильтр", "Dyson", "V15", {"qty": "2"}))
check("score: фильтр для пылесоса — не тот же товар", v, False)

# --- 3. извлечение карточек с кэшем и фолбэком ---
calls = {"n": 0}
orig_chat = verdict.llm_chat
orig_enabled = getattr(config, "llm_enabled", None)


async def fake_chat(prompt, **kw):
    calls["n"] += 1
    if "Кастрюля" in prompt:
        return ('[{"k":"p","t":"кастрюля","b":"Pragma","m":"","s":{}},'
                '{"k":"p","t":"кастрюля","b":"Pragma","m":"","s":{}}]')
    return ('[{"k":"p","t":"клавиатура","b":"Logitech","m":"K380",'
            '"d":"","s":{},"c":0.95},'
            '{"k":"a","t":"чехол","b":"","m":"","d":"ноутбук HP 15S",'
            '"s":{"size":"15.6 дюйм"},"c":0.9}]')


config.SEMANTIC_ENABLED = True
verdict.llm_chat = fake_chat
config.llm_enabled = lambda: True
cards = asyncio.run(semantic.extract_cards(
    ["Клавиатура беспроводная Logitech K380", "Чехол для ноутбука HP 15S"]))
check("extract: один LLM-вызов на пачку", calls["n"], 1)
check("extract: карточки разобраны",
      (cards[0]["k"], cards[1]["k"], cards[1]["d"]),
      ("product", "accessory", "ноутбук HP 15S"))
cards2 = asyncio.run(semantic.extract_cards(
    ["Клавиатура беспроводная Logitech K380", "Чехол для ноутбука HP 15S"]))
check("extract: повтор из кэша без LLM", (cards2[0]["m"], calls["n"]), ("K380", 1))

res = asyncio.run(semantic.source_kind("Чехол для ноутбука HP 15S"))
check("source_kind: accessory из карточки", (res or {}).get("kind"), "accessory")
lab = store.sem_label_get(semantic.kind_key("Чехол для ноутбука HP 15S"))
check("source_kind: метка записана", bool(lab and lab[1].startswith("accessory")), True)

# фолбэк: LLM недоступна → None (вызывающий код использует правила)
config.llm_enabled = lambda: False
semantic.verdict.llm_chat = fake_chat
res_none = asyncio.run(semantic.source_kind("Неизвестный товар без кэша"))
check("source_kind: LLM недоступна → None (фолбэк на правила)", res_none, None)
config.llm_enabled = lambda: True

# --- 4. память решений и check_candidates ---
name = "Кастрюля Pragma Loten 3 л"
cands = [{"title": "Кастрюля Pragma Loten 3 л, эмалированная", "label": "Ozon"},
         {"title": "Кастрюля Pragma Loten 5 л", "label": "WB"}]
semantic.remember_pair(name, cands[0]["title"], True, src="human")
fb_calls = {"n": 0}


async def fake_fallback(nm, cs, params):
    fb_calls["n"] += 1
    return [False] * len(cs)


out = asyncio.run(semantic.check_candidates(name, cands, "", fallback=fake_fallback))
check("check: ручная метка применена, спорная ушла в фолбэк",
      (out[0], out[1], fb_calls["n"]), (True, False, 1))
out2 = asyncio.run(semantic.check_candidates(name, cands, "", fallback=fake_fallback))
check("check: вердикт фолбэка запомнен (повтор без вызова)",
      (out2, fb_calls["n"]), ([True, False], 1))

# --- 5. история цен ---
ck = semantic.concept_key("Тестовый товар для истории 123")
semantic.record_offers_history(
    "Тестовый товар для истории 123",
    [{"platform": "wb", "price_u": 100000,
      "top": [{"price_u": 110000}, {"price_u": 120000}]}])
store.record_price_obs(ck, "wb", [100000, 100000])  # дубль за сутки не пишется
st = store.price_obs_stats(ck, "wb")
check("price_obs: дубли за сутки не раздувают историю", (st["n"], st["min"]), (3, 100000))
store.record_price_obs(ck, "wb", [130000])
store.record_price_obs(ck, "wb", [140000])
st = store.price_obs_stats(ck, "wb")
check("price_obs: медиана истории", st["n"], 5)
flag, st2 = semantic.price_history_flag("Тестовый товар для истории 123", "wb", 40000)
check("price_obs: аномально дешевле половины медианы → флаг", flag, True)
flag2, _ = semantic.price_history_flag("Тестовый товар для истории 123", "wb", 99000)
check("price_obs: нормальная цена без флага", flag2, False)

# --- 6. метрики eval_gate ---
rows = [{
    "key": "item|wb|keyboard|1", "platform": "wb", "cat": "keyboard",
    "ok": True, "input": "https://www.wildberries.ru/catalog/1/detail.aspx",
    "replies": [
        {"text": "🛍 Клавиатура Logitech K380"},
        {"text": "📋 <b>О товаре</b>\nОтличный товар recognized бренд"},
        {"text": "🔍 Сравнение по: модель k380\nГде дешевле (топ по похожим):\n"
                 "• Ozon: <b>1 000 ₽</b> — открыть (найдено 1) ⚠️ подозрительно дешево (медиана 1 000 ₽) · исходная карточка"},
    ]}]
met = eval_gate.compute_metrics(rows, {})
check("metrics: артефакт и обрыв учтены", (met.get("artifact"), met.get("trunc")), (1, 1))
check("metrics: противоречивая медиана и source_flag",
      (met.get("bad_median_label"), met.get("source_flag")), (1, 1))
rows2 = [{
    "key": "item|wb|keyboard|1", "platform": "wb", "cat": "keyboard",
    "ok": True, "input": "Клавиатура",
    "replies": [{"text": "🚫 «Клавиатура» — это не сам товар (аксессуар)"}]}]
met2 = eval_gate.compute_metrics(rows2, {})
check("metrics: ложный отказ по аксессуару (не из корпуса) учтён",
      met2.get("false_accessory_reject"), 1)
check("metrics: отказ по аксессуару из корпуса — не ложный",
      eval_gate.compute_metrics(rows2, {"item|wb|keyboard|1": {"kind_expected": "accessory"}}).get("false_accessory_reject", 0), 0)

# cleanup
verdict.llm_chat = orig_chat
if orig_enabled is not None:
    config.llm_enabled = orig_enabled
try:
    _tmpdb.unlink()
except OSError:
    pass
print("FAILS=%d" % fails)
sys.exit(0 if fails == 0 else 1)
