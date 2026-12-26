# -*- coding: utf-8 -*-
"""wave32_selftest — offline golden match-accuracy harness (26.12.2026).

Checks:
  1. eval/match_golden_set.json schema valid (required fields, allowed
     label/platform values, qc_expect bool when present, non-empty why/id);
  2. no duplicate ids;
  3. required documented cases present (S24/S24+, RTX 4070/Ti, V15/Detect
     Absolute, 1tb/960GB, Пленка Hydrogel, 55OLED85/LA, Галакси translit,
     Dell XPS 13 9310 brandless);
  4. eval/match_golden.py executes (rc=0) and prints metrics;
  5. eval/match_golden_baseline.json written and labeled as baseline;
  6. existing eval/golden_check.py still passes (rc=0).

Run: python wave32_selftest.py   (offline, no network/LLM)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SET_PATH = os.path.join(HERE, "eval", "match_golden_set.json")
BASE_PATH = os.path.join(HERE, "eval", "match_golden_baseline.json")
RUNNER = os.path.join(HERE, "eval", "match_golden.py")
GOLDEN = os.path.join(HERE, "eval", "golden_check.py")

ALLOWED_LABELS = {"same", "diff", "accessory"}
ALLOWED_PLATFORMS = {"wb", "ozon", "avito", "ym"}
REQUIRED_FIELDS = ("id", "query", "cand_title", "cand_brand",
                   "platform", "label", "why")

ok = True


def check(name: str, cond: bool, detail: str = "") -> bool:
    global ok
    ok = ok and bool(cond)
    print(("PASS" if cond else "FAIL") + "  " + name +
          (("  [" + detail + "]") if detail else ""))
    return bool(cond)


def run_py(script: str, timeout: int = 120):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return subprocess.run([sys.executable, script], cwd=HERE, env=env,
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout)


def main() -> int:
    # 1-2. schema + unique ids
    doc = json.load(open(SET_PATH, encoding="utf-8"))
    items = doc.get("items") or []
    errs = []
    seen = set()
    for i, e in enumerate(items):
        for f in REQUIRED_FIELDS:
            if f not in e:
                errs.append("item %d missing %s" % (i, f))
        if e.get("label") not in ALLOWED_LABELS:
            errs.append("item %s bad label %r" % (e.get("id"), e.get("label")))
        if e.get("platform") not in ALLOWED_PLATFORMS:
            errs.append("item %s bad platform %r" % (e.get("id"), e.get("platform")))
        if "qc_expect" in e and not isinstance(e["qc_expect"], bool):
            errs.append("item %s qc_expect not bool" % e.get("id"))
        if not str(e.get("id", "")).strip():
            errs.append("item %d empty id" % i)
        if not str(e.get("why", "")).strip():
            errs.append("item %s empty why" % e.get("id"))
        if e.get("id") in seen:
            errs.append("duplicate id %s" % e.get("id"))
        seen.add(e.get("id"))
    check("set schema valid (%d items)" % len(items), not errs,
          "; ".join(errs[:5]))
    check("no duplicate ids", len(seen) == len(items))
    check("count >= 300 (or exact count reported)", len(items) >= 300,
          "count=%d" % len(items))

    # 3. required documented cases
    def has(qs: str, cs: str, label: str) -> bool:
        for e in items:
            if e.get("label") != label:
                continue
            a, b = e["query"], e["cand_title"]
            if (qs in a and cs in b) or (qs in b and cs in a):
                return True
        return False

    req = [
        ("S24 vs S24+ diff", has("Samsung Galaxy S24", "S24+", "diff")),
        ("RTX 4070 vs 4070 Ti diff",
         has("RTX 4070", "4070 Ti", "diff")),
        ("Dyson V15 vs V15 Detect Absolute diff",
         has("Dyson V15", "V15 Detect Absolute", "diff")),
        ("SSD 960GB vs query 1tb diff", has("1tb", "960GB", "diff")),
        ("Пленка Hydrogel для iPhone 15 accessory",
         has("iPhone 15", "Пленка Hydrogel для iPhone 15", "accessory")),
        ("LG 55OLED85 vs 55OLED85LA same",
         has("55OLED85", "55OLED85LA", "same")),
        ("Галакси S24 Ультра vs Galaxy S24 Ultra same",
         has("Галакси S24 Ультра", "Galaxy S24 Ultra", "same")),
        ("Dell XPS 13 9310 vs brandless XPS 13 9310 same",
         has("Dell XPS 13 9310", "XPS 13 9310", "same")),
    ]
    for name, cond in req:
        check("required case: " + name, cond)

    # 4-5. runner executes, prints metrics, baseline written
    r = run_py(RUNNER, timeout=90)
    check("runner executes rc=0", r.returncode == 0,
          "rc=%d tail=%s" % (r.returncode, (r.stderr or "")[-200:]))
    check("metrics printed",
          "TP=" in r.stdout and "F0.5=" in r.stdout
          and "target similar" in r.stdout and "target query_conflict" in r.stdout)
    check("baseline written and labeled", os.path.exists(BASE_PATH))
    if os.path.exists(BASE_PATH):
        base = json.load(open(BASE_PATH, encoding="utf-8"))
        check("baseline label marks it as baseline, not target",
              "baseline" in str(base.get("label", ""))
              and "not a target" in str(base.get("label", "")),
              str(base.get("label", "")))

    # 6. existing golden_check still OK
    g = run_py(GOLDEN, timeout=120)
    check("golden_check still OK rc=0", g.returncode == 0,
          "rc=%d tail=%s" % (g.returncode, (g.stdout or "")[-200:]))

    print("RESULT:", "ALL PASS" if ok else "FAILURES PRESENT")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
