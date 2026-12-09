"""Score the QVC matcher against Nick's QVC leads (Lead DB review, Dec 9, 2026: "use my past qvc leads as help").

Each lead is a pair Nick checked himself: QVC item (A123456 in store_link) <-> ASIN. For lead pairs whose QVC item is on a
read brand page of a built brand, the matcher's own output (raw/match/<slug>.json, without the lead pairs) is scored:
  found  = the matcher paired the lead ASIN with Nick's QVC item (it picks one QVC item per ASIN, so found = ranked first)
  kept   = found and it passes the QVC gate (qvc_match.gate, not low confidence)
  false  = other ASINs the kept pairs attach to that QVC item that Nick never bought from it
Sample: up to --n pairs, spread across brands, fixed seed, so rounds compare. Reads only (leads via the engine API).

  python3 -I qvc_score.py [--n 60] [--seed 7] [--all]
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import random
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SEPH = os.path.join(HERE, "..", "sephora")
os.environ.setdefault("SEPH_DATA", os.path.join(SEPH, ".data", "qvc_cat"))
sys.path[:0] = [SEPH, HERE]
import common as C  # noqa: E402
import qvc_match as QM  # noqa: E402

QCAT = os.environ["SEPH_DATA"]


def lead_pairs():
    leads, off = [], 0
    while True:
        d = C.hub("GET", "/api/engine/leads", params={"limit": 1000, "offset": off, "store": "QVC"}, timeout=300)
        leads += d.get("leads") or []
        if not d.get("next_offset"):
            break
        off = d["next_offset"]
    out = {}
    for l in leads:
        if "QVC" not in (l.get("stores") or [l.get("store")]):
            continue
        m = re.search(r"\b(A\d{6})\b", str(l.get("store_link") or ""), re.I)
        if m and l.get("asin"):
            out[(l["asin"], m.group(1).upper())] = l
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--write-gold", action="store_true", help="write the Hub doc match_gold/QVC")
    a = ap.parse_args()
    cfg = {b["slug"]: b for b in json.load(open(os.path.join(HERE, "brands.json")))["brands"]}
    item_brand, match, names = {}, {}, {}
    for f in os.listdir(os.path.join(QCAT, "raw", "match")):
        slug = f[:-5]
        prods = json.load(open(os.path.join(QCAT, "raw", "sephora", slug + ".json")))
        prods = prods.get("products", prods) if isinstance(prods, dict) else prods
        for p in prods:
            item_brand[p["skuId"]] = slug
            names[p["skuId"]] = p.get("name")
        for m in json.load(open(os.path.join(QCAT, "raw", "match", f)))["matches"]:
            match[m["asin"]] = m
    leads = lead_pairs()
    pool = sorted(k for k in leads if k[1] in item_brand)
    by_brand = collections.defaultdict(list)
    for k in pool:
        by_brand[item_brand[k[1]]].append(k)
    rnd = random.Random(a.seed)
    sample = []
    if a.all or len(pool) <= a.n:
        sample = pool
    else:   # round-robin across brands
        for v in by_brand.values():
            rnd.shuffle(v)
        while len(sample) < a.n:
            for v in by_brand.values():
                if v and len(sample) < a.n:
                    sample.append(v.pop())
    nick_by_item = collections.defaultdict(set)
    for asin, item in leads:
        nick_by_item[item].add(asin)
    # the build's rows (qvc_build_rows.json): the matcher's pairs incl. duo/trio copies, with the gate applied; lead-only
    # rows (added from the leads, extra.matcher_found unset) don't count
    built = json.load(open(os.path.join(QCAT, "qvc_build_rows.json")))
    mine = {(r["asin"], r["product_id"].split(":", 1)[1]): r for r in built
            if not str(r.get("match_reason") or "").startswith("Nick lead") or (r.get("extra") or {}).get("matcher_found")}
    found = kept = 0
    rows = []
    for asin, item in sample:
        r = mine.get((asin, item))
        f = bool(r)
        k = bool(r and (r["extra"].get("matcher_found") is True if str(r.get("match_reason") or "").startswith("Nick lead") else r.get("active", True)))
        found += f
        kept += k
        other = [x for (a_, i_), x in mine.items() if a_ == asin and x.get("active", True)]
        got = "" if k else (f"gate: {r['extra'].get('qvc_gate')}" if f else
                            (f"matcher has it on {', '.join(x['product_id'][4:] + ' ' + x['sephora_name'][:30] for x in other[:2])}" if other else "ASIN not matched"))
        rows.append((item_brand[item], asin, item, f, k, (names.get(item) or "")[:45], got))
    false_by_item = {}
    for item in {i for _, i in sample}:
        false_by_item[item] = sum(1 for (a_, i_), x in mine.items() if i_ == item and x.get("active", True) and a_ not in nick_by_item[item])
    # gold doc (Hub match_gold/QVC): Nick's lead pairs = correct; pairs the Lead DB review named = wrong
    wrong = json.load(open(os.path.join(HERE, "gold_wrong.json")))
    gold = [{"asin": k[0], "product_id": "qvc:" + k[1], "label": "correct", "rule": "Nick bought it",
             "source": "Nick lead", "date": str(v.get("date") or "")[:10]} for k, v in sorted(leads.items())]
    gold += [{**w, "label": "wrong", "source": "Lead DB review"} for w in wrong]
    if a.write_gold:
        C.hub("PUT", "/api/engine/docs/match_gold/QVC", {"pairs": gold, "at": str(C.today())})
    still_wrong = [w for w in wrong if (w["asin"], w["product_id"].split(":", 1)[1]) in mine
                   and mine[(w["asin"], w["product_id"].split(":", 1)[1])].get("active", True)]
    # lead pairs a gate rule blocks (sets of different pieces aside: their pieces can't match a set name)
    exc = {(x["asin"], x["product_id"]): x["why"] for x in json.load(open(os.path.join(HERE, "lead_exceptions.json")))}
    blocked = []
    for r in built:
        if not str(r.get("match_reason") or "").startswith("Nick lead") or (r.get("extra") or {}).get("qvc_set"):
            continue
        why = QM.gate(r["sephora_name"], r.get("amazon_title"), "high", False, None, (r.get("extra") or {}).get("pack_qty") or 1)
        if why and r.get("amazon_title") and (r["asin"], r["product_id"]) not in exc:
            blocked.append((r["asin"], r["product_id"], r["sephora_name"][:45], why))
    n = len(sample)
    L = [f"# QVC matcher vs Nick's leads ({C.today()}, seed {a.seed})", "",
         f"- QVC lead pairs: {len(leads)}; on a read page of a built brand: {len(pool)} ({len(by_brand)} brands); scored: {n}",
         f"- found by the matcher (incl. duo/trio copies): {found}/{n}; kept active after the gate: {kept}/{n}",
         f"- false ASINs on the sampled lead items: {sum(false_by_item.values())} over {len(false_by_item)} items "
         f"(max {max(false_by_item.values() or [0])})", ""]
    L += [f"- gold doc: {len(gold)} pairs ({len(leads)} correct, {len(wrong)} wrong)" + (" (written)" if a.write_gold else ""),
          f"- wrong pairs still active: {len(still_wrong)}" + "".join(f"\n  - {w['asin']} {w['product_id']} ({w['rule']})" for w in still_wrong),
          f"- lead pairs a gate rule blocks: {len(blocked)}" + "".join(f"\n  - {b_[0]} {b_[1]} {b_[2]}: {b_[3]}" for b_ in blocked), ""]
    L += [f"- {'KEPT ' if k else 'found' if f else 'miss '} {b} https://www.amazon.com/dp/{asin} {item} {nm} {got}" for b, asin, item, f, k, nm, got in rows]
    open(os.path.join(QCAT, "lead_score.md"), "w").write("\n".join(L) + "\n")
    print("\n".join(L))
    if blocked:
        sys.exit(f"FAIL: a gate rule blocks {len(blocked)} lead pair(s); every rule must keep Nick's lead pairs passing")


if __name__ == "__main__":
    main()
