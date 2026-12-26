# -*- coding: utf-8 -*-
"""eval/match_golden.py — offline runner of match accuracy (wave32, 26.12.2026).

Loads eval/match_golden_set.json (provably labeled golden set), runs
cross._similar and search_spec.query_conflict per entry, prints per-target
TP/FP/FN/precision/recall/F0.5 and the worst failures with `why`, compares
against eval/match_golden_baseline.json (a snapshot of current numbers,
NOT an accuracy target). Fully offline and deterministic (<60 s).

Usage:
  python eval/match_golden.py               # run + compare with baseline
  python eval/match_golden.py --write-baseline   # (re)write baseline snapshot
  python eval/match_golden.py --strict      # exit 1 on regression vs baseline

Metric conventions:
  target similar:        positive = label "same"; prediction = _similar is True.
                         accessory/diff predicted True = FP.
  target query_conflict: only entries with optional "qc_expect" field are
                         scored; positive = qc_expect True; prediction =
                         query_conflict True.
  F0.5 = 1.25*P*R/(0.25*P + R).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import cross  # noqa: E402
import search_spec  # noqa: E402

BASELINE_LABEL = "baseline 26.12.2026, not a target"


def load_set(path: str) -> list:
    doc = json.load(open(path, encoding="utf-8"))
    items = doc.get("items") or []
    if not items:
        raise SystemExit("golden set is empty: %s" % path)
    return items


def prf(tp: int, fp: int, fn: int) -> tuple:
    p = tp / (tp + fp) if (tp + fp) else 0.0
    r = tp / (tp + fn) if (tp + fn) else 0.0
    f = (1.25 * p * r / (0.25 * p + r)) if (p + r) else 0.0
    return p, r, f


def run(items: list) -> dict:
    sim = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    sim_spec = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}  # волна 38: prod-режим
    qc = {"tp": 0, "fp": 0, "fn": 0, "tn": 0}
    errors = []
    failures = []  # (severity, entry, detail)
    for e in items:
        q, c = e["query"], e["cand_title"]
        lab = e["label"]
        try:
            pred = cross._similar(q, c, e.get("cand_brand", ""), "")
            pred = bool(pred)
        except Exception as exc:  # noqa: BLE001
            errors.append("%s _similar raised: %s" % (e["id"], exc))
            pred = None
        # Волна 38: prod (cross._wb/_ozon/_avito/_yandex_offers) передаёт
        # src_spec_text (params карточки источника) в _similar; хараес
        # раньше всегда передавал "" и мерил оптимистично. Считаем ОБА
        # режима: spec-режим использует поле "src_spec" записи (если есть),
        # иначе "" — добавочное изменение, baseline-сравнение не ломается.
        spec = e.get("src_spec") or ""
        try:
            pred_spec = bool(cross._similar(q, c, e.get("cand_brand", ""), spec))
        except Exception as exc:  # noqa: BLE001
            errors.append("%s _similar(spec) raised: %s" % (e["id"], exc))
            pred_spec = None
        if pred is not None:
            pos = lab == "same"
            if pos and pred:
                sim["tp"] += 1
            elif pos and not pred:
                sim["fn"] += 1
                failures.append((1, e, "similar FN: same product rejected"))
            elif not pos and pred:
                sim["fp"] += 1
                failures.append((0, e, "similar FP: %s accepted as same" % lab))
            else:
                sim["tn"] += 1
        if pred_spec is not None:
            pos = lab == "same"
            if pos and pred_spec:
                sim_spec["tp"] += 1
            elif pos and not pred_spec:
                sim_spec["fn"] += 1
            elif not pos and pred_spec:
                sim_spec["fp"] += 1
            else:
                sim_spec["tn"] += 1
        if "qc_expect" in e:
            want = bool(e["qc_expect"])
            try:
                got = bool(search_spec.query_conflict(q, c))
            except Exception as exc:  # noqa: BLE001
                errors.append("%s query_conflict raised: %s" % (e["id"], exc))
                got = None
            if got is not None:
                if want and got:
                    qc["tp"] += 1
                elif want and not got:
                    qc["fn"] += 1
                    failures.append((1, e, "qc FN: conflict expected, none"))
                elif not want and got:
                    qc["fp"] += 1
                    failures.append((0, e, "qc FP: false conflict"))
                else:
                    qc["tn"] += 1
    return {"similar": sim, "similar_spec": sim_spec,
            "qc": qc, "errors": errors, "failures": failures}


def metrics_of(counts: dict) -> dict:
    tp, fp, fn = counts["tp"], counts["fp"], counts["fn"]
    p, r, f = prf(tp, fp, fn)
    return {"tp": tp, "fp": fp, "fn": fn, "tn": counts["tn"],
            "precision": round(p, 4), "recall": round(r, 4), "f05": round(f, 4)}


def print_metrics(res: dict, n: int, n_qc: int) -> None:
    s = metrics_of(res["similar"])
    q = metrics_of(res["qc"])
    print("== target similar (n=%d, positive=same, src_spec_text=\"\") ==" % n)
    print("TP=%d FP=%d FN=%d TN=%d Precision=%.4f Recall=%.4f F0.5=%.4f" % (
        s["tp"], s["fp"], s["fn"], s["tn"],
        s["precision"], s["recall"], s["f05"]))
    ss = metrics_of(res.get("similar_spec") or res["similar"])
    print("== target similar, prod-mode (src_spec_text from entry, wave38) ==")
    print("TP=%d FP=%d FN=%d TN=%d Precision=%.4f Recall=%.4f F0.5=%.4f" % (
        ss["tp"], ss["fp"], ss["fn"], ss["tn"],
        ss["precision"], ss["recall"], ss["f05"]))
    print("== target query_conflict (scored=%d, positive=qc_expect) ==" % n_qc)
    print("TP=%d FP=%d FN=%d TN=%d Precision=%.4f Recall=%.4f F0.5=%.4f" % (
        q["tp"], q["fp"], q["fn"], q["tn"],
        q["precision"], q["recall"], q["f05"]))
    if res["errors"]:
        print("ERRORS: %d" % len(res["errors"]))
        for er in res["errors"][:10]:
            print("  " + er)


def print_failures(res: dict, top: int) -> None:
    fails = sorted(res["failures"], key=lambda x: (x[0], x[1]["id"]))
    print("== worst %d failures (FP first) ==" % top)
    for sev, e, detail in fails[:top]:
        print("  [%s] %s label=%s platform=%s | %s | %s | why: %s | %s" % (
            "FP" if sev == 0 else "FN", e["id"], e["label"], e["platform"],
            e["query"], e["cand_title"], e.get("why", ""), detail))


def write_baseline(path: str, res: dict, n: int) -> None:
    snap = {
        "label": BASELINE_LABEL,
        "note": "snapshot of current runner numbers on 26.12.2026; "
                "records where the matcher stands today, not an accuracy target",
        "created": "2026-12-26",
        "set_count": n,
        "similar": metrics_of(res["similar"]),
        "similar_spec_prod_mode": metrics_of(res.get("similar_spec")
                                             or res["similar"]),
        "query_conflict": metrics_of(res["qc"]),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(snap, f, ensure_ascii=False, indent=1)
    print("baseline written: %s (%s)" % (path, BASELINE_LABEL))


def compare_baseline(path: str, res: dict) -> int:
    if not os.path.exists(path):
        print("baseline missing: %s (run --write-baseline)" % path)
        return 0
    base = json.load(open(path, encoding="utf-8"))
    regs = []
    for key, tgt in (("similar", "similar"), ("query_conflict", "qc")):
        b = base.get(key) or {}
        cur = metrics_of(res[tgt])
        for mk in ("precision", "recall", "f05"):
            bv, cv = b.get(mk), cur.get(mk)
            if bv is None or cv is None:
                continue
            if cv < bv - 0.005:
                regs.append("%s.%s: baseline=%.4f current=%.4f" % (
                    key, mk, bv, cv))
    if regs:
        print("REGRESSION vs baseline (%s):" % BASELINE_LABEL)
        for r in regs:
            print("  " + r)
        return 1
    print("no regression vs baseline (%s)" % BASELINE_LABEL)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default=os.path.join(HERE, "match_golden_set.json"))
    ap.add_argument("--baseline",
                    default=os.path.join(HERE, "match_golden_baseline.json"))
    ap.add_argument("--write-baseline", action="store_true")
    ap.add_argument("--strict", action="store_true",
                    help="exit nonzero on regression vs baseline")
    ap.add_argument("--top", type=int, default=15)
    args = ap.parse_args()

    t0 = time.time()
    items = load_set(args.set)
    n = len(items)
    n_qc = sum(1 for e in items if "qc_expect" in e)
    res = run(items)
    print("MATCH GOLDEN RUN 26.12.2026 (offline, deterministic)")
    print("set: %d entries, qc-scored: %d" % (n, n_qc))
    print_metrics(res, n, n_qc)
    print_failures(res, args.top)
    if args.write_baseline:
        write_baseline(args.baseline, res, n)
    rc = compare_baseline(args.baseline, res)
    print("elapsed: %.1f s" % (time.time() - t0))
    if args.strict and rc:
        print("RESULT: FAIL (strict)")
        return 1
    print("RESULT: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
