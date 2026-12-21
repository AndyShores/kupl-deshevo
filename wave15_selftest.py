# -*- coding: utf-8 -*-
"""Wave 15 (21.12.2026): методика eval_gate + golden-проверка перед пушем.

Проверяет:
- _has_trunc: шаблонные предупреждения без точки и строка цены — не обрыв;
- _card_allowed: карточные поля (items.json/title, trace.card) попадают в
  allowed_text, поэтому латиница из карточки не считается артефактом;
- compute_metrics: accessory_leak(+rate), коды причины отказа
  (rule/semantic/both/missing), совместимость baseline без новых ключей;
- bot.LAST_TRACE: _trace_reset/_trace_card/_trace_reject;
- eval/golden_check.py на фиксированных данных → rc=0.
"""
import io
import os
import subprocess
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

import bot
import eval_gate

fails = 0
passed = 0


def check(name, got, want):
    global fails, passed
    if got == want:
        passed += 1
        print("OK  ", name)
    else:
        fails += 1
        print("FAIL", name, "got=%r want=%r" % (got, want))


# --- _has_trunc ---
warn = ("Проектор Deltima, 1280x720\nЦена сейчас: 3 700 ₽\n"
        "⚠️ мало отзывов (0) — риск непредсказуемого качества\n"
        "⚠️ бренд no-name/неизвестен — сверь состав и продавца")
check("trunc: предупреждения и цена — не обрыв",
      eval_gate._has_trunc(warn), False)
check("trunc: рейтинг-предупреждение — не обрыв", eval_gate._has_trunc(
    "Цена сейчас: 5 000 ₽\n⚠️ подозрительно: рейтинг 5.0 при 2 отзывах"), False)
check("trunc: строка без точки и без ₽ — обрыв", eval_gate._has_trunc(
    "Проектор Deltima, разрешение 1280x720"), True)
check("trunc: обрыв перед предупреждением ловится", eval_gate._has_trunc(
    "Проектор Deltima, разрешение\n⚠️ бренд no-name/неизвестен"), True)
check("trunc: нормальный текст", eval_gate._has_trunc("Товар хороший."), False)
check("trunc: пусто", eval_gate._has_trunc(""), False)

# --- _card_allowed ---
r = {"key": "k1", "title": "Проектор Deltima HD",
     "trace": {"card": {"brand": "Deltima", "params": "1280x720"}}}
check("card_allowed: title результата + trace.card",
      "Проектор Deltima HD" in eval_gate._card_allowed(r, {})
      and "1280x720" in eval_gate._card_allowed(r, {}), True)
check("card_allowed: items_map",
      eval_gate._card_allowed({"key": "k2"}, {"k2": {"title": "Наушники Xiaomi"}}),
      "Наушники Xiaomi")

# --- compute_metrics ---

ACCESSORY_TXT = ("🚫 «Ремешок для часов» — это не сам товар (аксессуар, "
                 "запчасть, арт-объект или печатная продукция). Сравниваю "
                 "только целые товары.")
REPLICA_TXT = "🚫 «Духи» — реплика или «по мотивам»: это не оригинал."
COMPARE_TXT = "🔀 Где дешевле\nО товаре\n"


def row(key, text, trace=None, reject=None, ok=True):
    d = {"key": key, "ok": ok, "input": "", "replies": [{"text": text}]}
    if trace:
        d["trace"] = trace
    if reject:
        d["reject"] = reject
    return d


rows = [
    row("a1", COMPARE_TXT + "Проектор Deltima 1280x720 HD. Цена хорошая."),
    row("a2", COMPARE_TXT + "Проектор Deltima HD.\n⚠️ бренд no-name/неизвестен "
        "— сверь состав и продавца"),
    row("a3", ACCESSORY_TXT, reject={"kind": "accessory", "source": "rule"}),
    row("a4", ACCESSORY_TXT,
        reject={"kind": "accessory", "source": "semantic"}),
    row("a5", REPLICA_TXT,
        trace={"reject": {"kind": "replica", "source": "both"}}),
    row("a6", ACCESSORY_TXT),
    row("a7", COMPARE_TXT + "Проектор Deltima HD, разрешение"),
]
cmap = {
    "a1": {"kind_expected": "product"}, "a2": {"kind_expected": "product"},
    "a3": {"kind_expected": "accessory"}, "a4": {"kind_expected": "accessory"},
    "a5": {"kind_expected": "replica"}, "a6": {"kind_expected": "product"},
    "a7": {"kind_expected": "product"},
}
imap = {"a1": {"title": "Проектор Deltima 1280x720 HD"},
        "a2": {"title": "Проектор Deltima HD"},
        "a7": {"title": "Проектор Deltima HD"}}
m = eval_gate.compute_metrics(rows, cmap, imap)
check("metrics: compare", m.get("compare"), 3)
check("metrics: artifact=0 при карточных полях", m.get("artifact", 0), 0)
check("metrics: trunc=1 (только реальный обрыв)", m.get("trunc"), 1)
check("metrics: accessory_reject", m.get("accessory_reject"), 3)
check("metrics: false_accessory_reject (a6)",
      m.get("false_accessory_reject"), 1)
check("metrics: accessory_leak=0 (обе accessory-строки отказ)",
      m.get("accessory_leak", 0), 0)
check("metrics: reject_rule", m.get("reject_rule"), 1)
check("metrics: reject_semantic", m.get("reject_semantic"), 1)
check("metrics: reject_both", m.get("reject_both", 0), 0)
check("metrics: reject_missing_reason", m.get("reject_missing_reason"), 1)
check("metrics: accessory_leak_rate ключ есть",
      "accessory_leak_rate" in m, True)

# реплики: trace.reject source=both фиксируется и для не-accessory отказа
m3 = eval_gate.compute_metrics(
    [row("r1", REPLICA_TXT, trace={"reject": {"kind": "replica",
                                              "source": "both"}})],
    {"r1": {"kind_expected": "replica"}}, {})
check("metrics: реплика → OTHER, не false_accessory",
      (m3.get("accessory_reject", 0), m3.get("false_accessory_reject", 0)),
      (0, 0))

# утечка: accessory expected, но бот сравнил
m2 = eval_gate.compute_metrics(
    [row("b1", COMPARE_TXT + "Ремешок для часов. Цена ниже.")],
    {"b1": {"kind_expected": "accessory"}},
    {"b1": {"title": "Ремешок для часов"}})
check("metrics: accessory_leak=1", m2.get("accessory_leak"), 1)
check("metrics: accessory_leak_rate=1.0", m2.get("accessory_leak_rate"), 1.0)

check("GATE_KEYS: accessory_leak_rate включён",
      "accessory_leak_rate" in eval_gate.GATE_KEYS, True)

# --- bot trace ---
bot._trace_reset()
bot._trace_card("wb", "Ремешок для часов", "NoName", "силикон", 499)
bot._trace_reject("accessory", source="rule", rule_acc=True)
check("trace: card", bot.LAST_TRACE["card"]["title"], "Ремешок для часов")
check("trace: card brand", bot.LAST_TRACE["card"]["brand"], "NoName")
check("trace: reject source", bot.LAST_TRACE["reject"]["source"], "rule")
bot._trace_reset()
check("trace: reset", len(bot.LAST_TRACE), 0)

# --- golden_check: фиксированные данные, rc=0 ---
root = os.path.dirname(os.path.abspath(__file__))
p = subprocess.run([sys.executable, os.path.join(root, "eval", "golden_check.py")],
                   capture_output=True, text=True, encoding="utf-8",
                   errors="replace", cwd=root)
check("golden_check rc=0", p.returncode, 0)
check("golden_check GOLDEN RESULT OK", "GOLDEN RESULT: OK" in p.stdout, True)

print("PASSED=%d FAILS=%d" % (passed, fails))
sys.exit(1 if fails else 0)
