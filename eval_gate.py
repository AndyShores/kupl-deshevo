# -*- coding: utf-8 -*-
"""Золотой корпус и метрики качества бота (17.12.2026).

CLI:
  python eval_gate.py build-corpus <items.json> <corpus.json>
      собрать корпус из items-файла (key/platform/cat/title) с ожидаемым
      классом товара по текущим правилам (product/accessory/replica).
  python eval_gate.py corpus <corpus.json> [--semantic] [--limit N]
       точность классификации «самостоятельный товар / аксессуар / реплика»:
       по правилам (быстро) или с семантическим слоем (LLM, кэш в БД).
  python eval_gate.py results <results.jsonl> [--corpus corpus.json]
                             [--baseline baseline_metrics.json]
                             [--out metrics.json]
       метрики живого прогона: доля артефактов LLM, иероглифов, обрывов
       «О товаре», ложных отказов по аксессуарам, флагов на исходной карточке,
       противоречивой медианы, инфраструктурных сбоев. С --baseline — гейт:
       rc=1 при регрессии любого ключевого показателя.

Корпус нарастающий: старые и новые товары дописываются в corpus.json, метки
expected правятся вручную (kind_expected: product|accessory|replica).
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
import cross  # noqa: E402
import strategies  # noqa: E402
import verdict  # noqa: E402

CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)([^>]*)>")
ALLOWED_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
                "span", "tg-spoiler", "blockquote", "code", "pre", "a"}
INFRA_PATS = ("нет свежего куки-токена", "WB сейчас недоступна",
              "Сейчас не отвечает", "Не удалось получить карточку",
              "Не смог разобрать карточку", "капча", "релей недоступен")


def _strip_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s or "")


def _html_ok(text: str) -> bool:
    if not text:
        return True
    if "&" in re.sub(r"&(amp|lt|gt|quot|#\d+);", "", text):
        return False
    pos, stack = 0, []
    for m in TAG_RE.finditer(text):
        before = text[pos:m.start()]
        if "<" in before or ">" in before:
            return False
        pos = m.end()
        closing, name, attrs = m.group(1) == "/", m.group(2).lower(), m.group(3)
        if name not in ALLOWED_TAGS:
            return False
        if attrs.strip() and not closing and name != "a" and not (
                name == "blockquote" and attrs.strip() == " expandable"):
            return False
        if closing:
            if not stack or stack[-1] != name:
                return False
            stack.pop()
        else:
            stack.append(name)
    tail = text[pos:]
    if "<" in tail or ">" in tail:
        return False
    return not stack


# ---------------- корпус ----------------

def _explicit_kind(it: dict) -> str:
    """Метка из входных данных (ручная/источник) БЕЗ прогона через правила:
    строить kind_expected через _expected_rule циркулярно нельзя (22.12.2026)."""
    for key in ("kind_expected", "expected", "kind", "label", "class"):
        v = str(it.get(key) or "").strip().lower()
        if v in ("product", "accessory", "replica"):
            return v
    return ""


def cmd_build_corpus(args) -> int:
    data = json.load(io.open(args.src, encoding="utf-8"))
    items = data.get("items") if isinstance(data, dict) else data
    base = []
    if args.merge:
        try:
            old = json.load(io.open(args.merge, encoding="utf-8"))
            base = old.get("items") or []
        except (OSError, ValueError):
            base = []
    by_key = {it["key"]: it for it in base}
    unlabeled = 0
    for it in items or []:
        title = it.get("title") or ""
        if not title or not it.get("key"):
            continue
        k = it["key"]
        if k in by_key:
            continue  # нарастающий итог: старые метки не перетираем
        want = _explicit_kind(it)
        if not want:
            # Без явной метки не подставляем предсказание правил (циркулярность):
            # такой кейс ждёт ручной разметки и в метриках не учитывается.
            unlabeled += 1
        by_key[k] = {"key": k, "platform": it.get("platform") or "",
                     "cat": it.get("cat") or "", "title": title,
                     "input": it.get("input") or "",
                     "kind_expected": want}
    out = {"items": sorted(by_key.values(), key=lambda x: x["key"])}
    _od = os.path.dirname(os.path.abspath(args.out))
    if _od and not os.path.isdir(_od):
        os.makedirs(_od, exist_ok=True)
    with io.open(args.out, "w", encoding="utf-8") as fo:
        json.dump(out, fo, ensure_ascii=False, indent=1)
    cnt = Counter(x.get("kind_expected") or "unlabeled" for x in out["items"])
    print("corpus: %d items (%s) -> %s" % (len(out["items"]), dict(cnt), args.out))
    if unlabeled:
        print("  unlabeled (нужна ручная метка): %d" % unlabeled)
    return 0


def _rule_pred(title: str) -> str:
    if cross.is_source_accessory(title):
        return "accessory"
    if cross.is_replica(title):
        return "replica"
    return "product"


async def _sem_pred(title: str) -> str:
    import semantic
    r = await semantic.source_kind(title)
    if not r:
        return _rule_pred(title)
    return r["kind"]


async def _corpus_run(items, semantic: bool):
    errs = []
    cnt = Counter()
    for it in items:
        want = it.get("kind_expected")
        if want not in ("product", "accessory", "replica"):
            continue  # без ручной метки кейс не оценивается
        if semantic:
            got = await _sem_pred(it["title"])
        else:
            got = _rule_pred(it["title"])
        cnt[(want, got)] += 1
        if got != want:
            errs.append("%s want=%s got=%s :: %s" % (
                it.get("key"), want, got, (it.get("title") or "")[:90]))
    return cnt, errs


def cmd_corpus(args) -> int:
    data = json.load(io.open(args.corpus, encoding="utf-8"))
    items = data.get("items") or []
    if args.limit:
        items = items[:args.limit]
    cnt, errs = asyncio.run(_corpus_run(items, args.semantic))
    n = len(items)
    acc = sum(v for (w, g), v in cnt.items() if w == g)
    print("corpus n=%d accuracy=%.3f" % (n, acc / n if n else 0.0))
    for (w, g), v in sorted(cnt.items()):
        if w != g:
            print("  mismatch want=%s got=%s: %d" % (w, g, v))
    for e in errs[:40]:
        print("  ERR " + e)
    if args.out:
        with io.open(args.out, "w", encoding="utf-8") as fo:
            json.dump({"n": n, "accuracy": (acc / n if n else 0.0),
                       "confusion": {"%s->%s" % k: v for k, v in cnt.items()},
                       "errors": errs}, fo, ensure_ascii=False, indent=1)
    return 0


# ---------------- метрики живого прогона ----------------

def _kind(row, text):
    """Класс ответа. 22.12.2026: сначала trace.reject.kind и признаки сравнения,
    только потом текстовый маркер «не сам товар» — иначе отказ с упоминанием
    сравнения в тексте считался ложным отказом."""
    if "Не удалось получить карточку" in text or "Не смог разобрать карточку" in text:
        return "CARD_FAIL"
    rej = row.get("reject") or (row.get("trace") or {}).get("reject") or {}
    if isinstance(rej, dict) and rej.get("kind") == "accessory":
        return "ACCESSORY_REJECT"
    if "Где дешевле" in text or "Сравниваю цены" in text:
        return "COMPARE"
    if "не сам товар" in text:
        return "ACCESSORY_REJECT"
    if "Нечего посоветовать" in text:
        return "SEARCH_EMPTY"
    return "OTHER"


# 21.12.2026: шаблонные предупреждения в конце «О товаре» не имеют финальной
# точки — это не обрыв текста. Эвристика trunc их больше не считает обрывом.
_TRUNC_TAIL_RE = re.compile(
    r"^(?:⚠️\s*)?(?:бренд no-name|мало отзывов|подозрительно:\s*рейтинг)",
    re.I)


def _has_trunc(iv: str) -> bool:
    """Обрыв «О товаре»: последняя содержательная строка без знака конца."""
    lines = [ln.strip() for ln in (iv or "").splitlines() if ln.strip()]
    while lines and _TRUNC_TAIL_RE.match(lines[-1]):
        lines.pop()
    if not lines:
        return False
    # «Цена сейчас: 3 700 ₽» — законченная строка, не обрыв.
    return lines[-1][-1] not in '.!?…»)"\'₽'


def _card_allowed(r, items_map):
    """Текст карточки, который LLM законно цитирует в «О товаре»: поля
    карточки + тексты отзывов (22.12.2026: «Flickr»/«Samsung» из отзыва —
    не артефакт)."""
    parts = []
    it = (items_map or {}).get(r.get("key")) or {}
    if it.get("title"):
        parts.append(str(it["title"]))
    if r.get("title"):
        parts.append(str(r["title"]))
    tr = r.get("trace") if isinstance(r.get("trace"), dict) else {}
    card = r.get("card") or tr.get("card") or {}
    if isinstance(card, dict):
        for k in ("title", "brand", "params"):
            v = card.get(k)
            if v:
                parts.append(str(v))
        for rv in card.get("reviews") or []:
            if isinstance(rv, dict) and rv.get("text"):
                parts.append(str(rv["text"]))
            elif isinstance(rv, str):
                parts.append(rv)
    for src in (r, tr, card if isinstance(card, dict) else {}):
        if not isinstance(src, dict):
            continue
        for k in ("reviews", "review_texts", "feedbacks_text", "reviews_txt"):
            v = src.get(k)
            if isinstance(v, str):
                parts.append(v)
            elif isinstance(v, list):
                for rv in v:
                    if isinstance(rv, dict) and rv.get("text"):
                        parts.append(str(rv["text"]))
                    elif isinstance(rv, str):
                        parts.append(rv)
    return "\n".join(parts)


_PLAT_CANON = {"wb": "wb", "oz": "ozon", "ozon": "ozon",
               "ym": "ym", "yandex": "ym"}


def norm_platform(p: str) -> str:
    """Канон площадки: yandex→ym, oz→ozon (23.12.2026: ключи корпуса
    собраны как ym, а живые прогоны/карточки местами пишут yandex)."""
    s = (p or "").strip().lower()
    return _PLAT_CANON.get(s, s)


def norm_key(key: str) -> str:
    parts = str(key or "").split("|")
    if len(parts) > 1:
        parts[1] = norm_platform(parts[1])
    return "|".join(parts)


def _norm_corpus_map(corpus_map: dict) -> dict:
    out = {}
    for k, v in (corpus_map or {}).items():
        out[norm_key(k)] = v
    return out


def compute_metrics(rows, corpus_map=None, items_map=None, live=None,
                    legacy_no_card: bool = False):
    """Метрики прогона + (P2) скорость/продуктовые/виральные метрики.

    live — снимок store.analytics_overview() (необязателен): продуктовые
    метрики добавляются в отчёт как product_* и не ломают baseline-гейт.
    legacy_no_card — старые golden-строки без trace.card (23.12.2026):
    иноязычные слова из карточки без снимка карточки не отличить от
    артефакта, поэтому такие строки идут в artifact_unscored, а не в
    artifact; отказ без trace.reject считается текстовым (reject_text_only).
    """
    corpus_map = _norm_corpus_map(corpus_map or {})
    items_map = items_map or {}
    m = Counter()
    compare_rows = 0
    exp_acc = 0
    total_ms_list = []
    for r in rows:
        reps = r.get("replies") or []
        raw = "\n".join(x.get("text") or "" for x in reps)
        txt = _strip_tags(raw)
        m["rows"] += 1
        if not r.get("ok"):
            m["err_rows"] += 1
        k = _kind(r, txt)
        cit = corpus_map.get(norm_key(r.get("key")))
        want = (cit or {}).get("kind_expected")
        if want in ("product", "accessory", "replica"):
            m["rows_labeled"] += 1
        else:
            m["rows_unlabeled"] += 1
        if want == "accessory":
            exp_acc += 1
        if k == "CARD_FAIL":
            m["card_fail"] += 1
        if k == "COMPARE":
            m["compare"] += 1
            compare_rows += 1
            if want == "accessory":
                m["accessory_leak"] += 1
        if k == "ACCESSORY_REJECT":
            m["accessory_reject"] += 1
            if want != "accessory":
                m["false_accessory_reject"] += 1
            rej = r.get("reject") or (r.get("trace") or {}).get("reject") or {}
            src = rej.get("source") if isinstance(rej, dict) else None
            if src in ("rule", "semantic", "both"):
                m["reject_" + src] += 1
            elif legacy_no_card and not (isinstance(rej, dict) and rej):
                # старый golden без trace: источник отказа не записан,
                # но текст отказа однозначен — не «нет причины»
                m["reject_text_only"] += 1
            else:
                m["reject_missing_reason"] += 1
        if any(p in txt for p in INFRA_PATS):
            m["infra_fail"] += 1
        if CJK_RE.search(raw):
            m["cjk"] += 1
        if any(not _html_ok(x.get("text") or "") for x in reps):
            m["html_bad"] += 1
        # P2: скорость/виральность/экономия из метаданных строки (если есть).
        st = (r.get("stages") or (r.get("trace") or {}).get("stages")
              or (r.get("meta") or {}).get("stages") or {})
        if isinstance(st, dict) and st.get("total") is not None:
            try:
                total_ms_list.append(float(st["total"]) * 1000.0)
            except (TypeError, ValueError):
                pass
        if r.get("shared") or r.get("share") or r.get("share_clicked"):
            m["shares"] += 1
        try:
            sv = r.get("saved_u")
            if sv:
                m["saved_u"] += int(sv)
                m["savings_rows"] += 1
        except (TypeError, ValueError):
            pass
        if r.get("inline"):
            m["inline_rows"] += 1
        if r.get("feedback"):
            m["feedback_rows"] += 1
            if str(r.get("feedback")).lower() == "same":
                m["feedback_same"] += 1
        idx = next((i for i, x in enumerate(reps)
                    if "О товаре" in (x.get("text") or "")), None)
        if idx is not None:
            allowed = (r.get("input") or "") + "\n" + "\n".join(
                x.get("text") or "" for x in reps[:idx])
            extra = _card_allowed(r, items_map)
            if extra:
                allowed += "\n" + extra
            iv = _strip_tags(reps[idx].get("text") or "").split(
                "О товаре", 1)[-1].strip()
            tr_c = r.get("trace") if isinstance(r.get("trace"), dict) else {}
            card_c = r.get("card") or tr_c.get("card") or {}
            has_card = isinstance(card_c, dict) and any(
                card_c.get(f) for f in ("title", "brand", "params", "reviews"))
            bad_iv = verdict._has_artifacts(iv, allowed_text=allowed)
            if legacy_no_card and not has_card:
                m["artifact_unscored"] += 1
                if bad_iv:
                    m["artifact_provisional"] += 1
            elif bad_iv:
                m["artifact"] += 1
            if _has_trunc(iv):
                m["trunc"] += 1
        for x in reps:
            t = _strip_tags(x.get("text") or "")
            for ln in t.splitlines():
                if "· исходная карточка" in ln and (
                        "подозрительно" in ln or "не подтверждён" in ln
                        or "другой товар" in ln):
                    m["source_flag"] += 1
                mm = re.search(
                    r":\s*(\d[\d\s\u00a0]*)\s*₽.*подозрительно дешево \(медиана (\d[\d\s\u00a0]*)",
                    ln)
                if mm and re.sub(r"\D", "", mm.group(1)) == re.sub(r"\D", "", mm.group(2)):
                    m["bad_median_label"] += 1
    out = dict(m)
    out["rows"] = len(rows)
    denom = compare_rows or 1
    for key in ("artifact", "cjk", "trunc", "source_flag"):
        out[key + "_rate"] = round(out.get(key, 0) / denom, 4)
    out["infra_fail_rate"] = round(out.get("infra_fail", 0) / max(1, len(rows)), 4)
    out["false_accessory_rate"] = round(
        out.get("false_accessory_reject", 0) / max(1, len(rows)), 4)
    out["accessory_leak_rate"] = round(
        out.get("accessory_leak", 0) / max(1, exp_acc), 4)
    # P2: скорость (p50/p90 total, доля >150 с) и виральные/продуктовые.
    if total_ms_list:
        xs = sorted(total_ms_list)

        def _pct(q: float) -> float:
            k = max(0, min(len(xs) - 1, int(round(q * (len(xs) - 1)))))
            return xs[k]

        out["p50_ms"] = round(_pct(0.50), 1)
        out["p90_ms"] = round(_pct(0.90), 1)
        out["slow_share"] = round(
            sum(1 for x in xs if x > 150000.0) / float(len(xs)), 4)
        out["speed_n"] = len(xs)
    else:
        out["p50_ms"] = 0.0
        out["p90_ms"] = 0.0
        out["slow_share"] = 0.0
        out["speed_n"] = 0
    out["feedback_share"] = (
        round(out.get("feedback_same", 0) / float(max(1, out.get("feedback_rows", 0))), 4)
        if out.get("feedback_rows") else 0.0)
    if isinstance(live, dict):
        _fill_product_metrics(out, live)
    return out


def _fill_product_metrics(out: dict, live: dict) -> None:
    """P2: продуктовые и виральные метрики из analytics_overview()."""
    try:
        totals = live.get("totals") or {}
        fnl = live.get("funnel") or {}
        viral = live.get("viral") or {}
        sav = live.get("savings") or {}
        fb = live.get("feedback") or {}
        tim = live.get("timings") or {}
        users = int(totals.get("users") or 0)
        out["product_users"] = users
        out["product_events"] = int(totals.get("events") or 0)
        cmp_n = int(fnl.get("compare") or 0)
        w_n = int(fnl.get("watch_add") or 0)
        p_n = int(fnl.get("pay_ok") or 0)
        out["product_compare"] = cmp_n
        out["product_watch_add"] = w_n
        out["product_pay_ok"] = p_n
        out["product_compare_to_watch"] = round(
            w_n / float(cmp_n), 4) if cmp_n else 0.0
        out["product_compare_to_pay"] = round(
            p_n / float(cmp_n), 4) if cmp_n else 0.0
        out["product_saved_u"] = int(sav.get("saved_u") or 0)
        out["product_save_count"] = int(sav.get("save_count") or 0)
        cnt = int(sav.get("save_count") or 0)
        out["product_avg_saving_u"] = (
            round(int(sav.get("saved_u") or 0) / float(cnt), 1)
            if cnt else 0.0)
        out["viral_shares"] = int(viral.get("shares") or 0)
        out["viral_share_visits"] = int(viral.get("share_visits") or 0)
        out["viral_referrals"] = int(viral.get("referrals") or 0)
        out["viral_k_factor"] = float(viral.get("k_factor") or 0.0)
        out["viral_inline_queries"] = int(viral.get("inline_queries") or 0)
        out["feedback_total"] = int(fb.get("total") or 0)
        out["feedback_same_share"] = float(fb.get("same_share") or 0.0)
        ab = live.get("ab") or {}
        for var in ("A", "B"):
            v = ab.get(var)
            if isinstance(v, dict):
                out["ab_%s_same" % var] = int(v.get("same") or 0)
                out["ab_%s_total" % var] = int(sum(
                    int(x or 0) for x in v.values()
                    if isinstance(x, (int, float))))
            elif isinstance(v, (int, float)):
                out["ab_%s_total" % var] = int(v)
        tt = (tim.get("total") or {}) if isinstance(tim, dict) else {}
        if tt:
            out["product_p50_ms"] = float(tt.get("p50") or 0.0)
            out["product_p90_ms"] = float(tt.get("p90") or 0.0)
    except Exception:  # noqa: BLE001
        pass


GATE_KEYS = ("artifact_rate", "cjk_rate", "trunc_rate", "source_flag_rate",
             "infra_fail_rate", "false_accessory_rate", "accessory_leak_rate",
             "html_bad", "bad_median_label")
# P2: аддитивные ключи скорости (проверяются, только если есть в baseline).
GATE_KEYS = GATE_KEYS + ("p50_ms", "p90_ms", "slow_share")
# Продуктовые/виральные ключи — отчётные (направление «больше лучше»,
# поэтому в регрессионный гейт «n > b + tol» не входят).
PRODUCT_KEYS = ("product_users", "product_compare", "product_watch_add",
                "product_pay_ok", "product_compare_to_watch",
                "product_compare_to_pay", "product_saved_u",
                "product_save_count", "product_avg_saving_u",
                "viral_shares", "viral_share_visits", "viral_referrals",
                "viral_k_factor", "viral_inline_queries", "feedback_total",
                "feedback_same_share", "ab_A_total", "ab_B_total",
                "product_p50_ms", "product_p90_ms")


def cmd_results(args) -> int:
    rows = [json.loads(l) for l in io.open(args.results, encoding="utf-8")
            if l.strip()]
    corpus_map = {}
    corpus_path = args.corpus
    if not corpus_path:
        import os
        cand = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "eval", "corpus_300.json")
        if os.path.exists(cand):
            corpus_path = cand
    if corpus_path:
        try:
            cdata = json.load(io.open(corpus_path, encoding="utf-8"))
            corpus_map = {x["key"]: x for x in (cdata.get("items") or [])}
        except (OSError, ValueError):
            corpus_map = {}
    items_map = {}
    if getattr(args, "items", ""):
        try:
            idata = json.load(io.open(args.items, encoding="utf-8"))
            items_map = {x["key"]: x for x in (idata.get("items") or [])
                         if x.get("key")}
        except (OSError, ValueError):
            items_map = {}
    live = None
    live_path = getattr(args, "live", "") or ""
    if live_path:
        try:
            live = json.load(io.open(live_path, encoding="utf-8"))
        except (OSError, ValueError):
            live = None
    met = compute_metrics(rows, corpus_map, items_map, live=live)
    print(json.dumps(met, ensure_ascii=False, indent=1))
    if args.out:
        with io.open(args.out, "w", encoding="utf-8") as fo:
            json.dump(met, fo, ensure_ascii=False, indent=1)
    rc = 0
    if args.baseline:
        base = json.load(io.open(args.baseline, encoding="utf-8"))
        fails = []
        for k in GATE_KEYS:
            if isinstance(base, dict) and k not in base:
                continue
            b, n = base.get(k, 0), met.get(k, 0)
            if isinstance(b, float) or isinstance(n, float):
                tol = 0.01
                bad = n > b + tol
            else:
                tol = 2
                bad = n > b + tol
            if bad:
                fails.append(k)
                print("GATE FAIL %s: baseline=%s new=%s" % (k, b, n))
        if fails:
            print("GATE RESULT: REGRESSION (%s)" % ", ".join(fails))
            rc = 1
        else:
            print("GATE RESULT: OK")
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description="golden corpus & quality metrics")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build-corpus")
    b.add_argument("src")
    b.add_argument("out")
    b.add_argument("--merge", default="", help="existing corpus to keep labels")
    b.set_defaults(func=cmd_build_corpus)

    c = sub.add_parser("corpus")
    c.add_argument("corpus")
    c.add_argument("--semantic", action="store_true")
    c.add_argument("--limit", type=int, default=0)
    c.add_argument("--out", default="")
    c.set_defaults(func=cmd_corpus)

    r = sub.add_parser("results")
    r.add_argument("results")
    r.add_argument("--corpus", default="")
    r.add_argument("--items", default="",
                   help="probe_items.json: названия карточек для artifact")
    r.add_argument("--baseline", default="")
    r.add_argument("--out", default="")
    r.add_argument("--live", default="",
                   help="JSON analytics_overview() для продуктовых/виральных метрик")
    r.set_defaults(func=cmd_results)

    args = ap.parse_args()
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
