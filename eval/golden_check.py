# -*- coding: utf-8 -*-
"""Golden-проверка перед пушем (21.12.2026): без живого прогона.

1. Правила классификации источника (cross.is_source_accessory/is_replica) на
   фиксированном golden-корпусе (eval/golden_corpus.json, 450 кейсов) должны
   давать 0 расхождений с метками (иначе — как откат watchstrap 21.12).
2. Метрики eval_gate на фиксированных golden-результатах
   (eval/golden_results.jsonl, 400 строк h) не должны ухудшиться против
   eval/golden_baseline.json по GATE_KEYS.

Запуск (быстро, без сети/LLM):
  python eval/golden_check.py
Опционально семантика (LLM-роутер, кэш БД; медленно):
  python eval/golden_check.py --semantic
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

import cross  # noqa: E402
import eval_gate  # noqa: E402


def _rule_pred(title: str) -> str:
    if cross.is_source_accessory(title):
        return "accessory"
    if cross.is_replica(title):
        return "replica"
    return "product"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default=os.path.join(HERE, "golden_corpus.json"))
    ap.add_argument("--results", default=os.path.join(HERE, "golden_results.jsonl"))
    ap.add_argument("--baseline", default=os.path.join(HERE, "golden_baseline.json"))
    ap.add_argument("--semantic", action="store_true",
                    help="доп. прогон семантики по golden-корпусу (LLM)")
    args = ap.parse_args()

    data = json.load(open(args.corpus, encoding="utf-8"))
    items = data.get("items") or []
    errs = []
    for it in items:
        got = _rule_pred(it["title"])
        want = it.get("kind_expected") or "product"
        if got != want:
            errs.append("%s want=%s got=%s :: %s" % (
                it.get("key"), want, got, (it.get("title") or "")[:80]))
    n = len(items)
    acc = (n - len(errs)) / n if n else 0.0
    print("golden rules: n=%d accuracy=%.4f mismatches=%d" % (n, acc, len(errs)))
    for e in errs[:20]:
        print("  RULE_MISMATCH " + e)

    rows = [json.loads(l) for l in open(args.results, encoding="utf-8")
            if l.strip()]
    # 23.12.2026: ключи площадок в каноне (yandex→ym); старые golden-строки
    # без trace.card → artifact_unscored вместо ложного artifact.
    cmap = {eval_gate.norm_key(x["key"]): x for x in items}
    imap = {}
    for r in rows:
        k = r["key"]
        it = cmap.get(eval_gate.norm_key(k)) or {}
        imap[k] = {"title": r.get("title") or it.get("title") or ""}
    met = eval_gate.compute_metrics(rows, cmap, imap, legacy_no_card=True)
    rkeys = {eval_gate.norm_key(r["key"]) for r in rows}
    labeled = sum(1 for r in rows if eval_gate.norm_key(r["key"]) in cmap)
    untested = sum(1 for k in cmap if k not in rkeys)
    print("golden coverage: corpus=%d results=%d labeled=%d unlabeled=%d corpus_untested=%d" % (
        len(items), len(rows), labeled, len(rows) - labeled, untested))
    base = json.load(open(args.baseline, encoding="utf-8"))
    fails = []
    for k in eval_gate.GATE_KEYS:
        if k not in base:
            continue
        b, v = base.get(k, 0), met.get(k, 0)
        if isinstance(b, float) or isinstance(v, float):
            tol = 0.01
            bad = v > b + tol
        else:
            tol = 2
            bad = v > b + tol
        if bad:
            fails.append(k)
            print("  GATE FAIL %s: baseline=%s new=%s" % (k, b, v))
    print("golden metrics: rows=%d compare=%d artifact=%d unscored=%d prov=%d "
          "trunc=%d acc_reject=%d false_acc=%d acc_leak=%d "
          "rejects(rule=%d sem=%d both=%d text=%d miss=%d)" % (
              met.get("rows", 0), met.get("compare", 0), met.get("artifact", 0),
              met.get("artifact_unscored", 0), met.get("artifact_provisional", 0),
              met.get("trunc", 0), met.get("accessory_reject", 0),
              met.get("false_accessory_reject", 0), met.get("accessory_leak", 0),
              met.get("reject_rule", 0), met.get("reject_semantic", 0),
              met.get("reject_both", 0), met.get("reject_text_only", 0),
              met.get("reject_missing_reason", 0)))
    rc = 0
    if errs or fails:
        rc = 1
    if args.semantic:
        import asyncio
        cnt, serrs = asyncio.run(eval_gate._corpus_run(items, True))
        print("golden semantic: mismatches=%d" % len(serrs))
        for e in serrs[:20]:
            print("  SEM_MISMATCH " + e)
        if serrs:
            rc = 1
    print("GOLDEN RESULT: %s" % ("FAIL" if rc else "OK"))
    return rc


if __name__ == "__main__":
    sys.exit(main())
