#!/usr/bin/env python3
"""Match check for QVC pairs on the daily run's check queue (Hub doc qvc_jobs/check_queue) (Dec 9, 2026).

  python3 -I qvc_check.py prep  <work>          cases.json: each queued pair with the QVC item (name, pieces, contents,
                                                description from the product page read) and the Amazon listing
                                                (title, pack); one case per pair
  python3 -I qvc_check.py apply <work>          reads <work>/answers.json [{asin, product_id, call, why}] and records it:
                                                call "same" -> extra.screened (the daily run then posts it);
                                                "different" / "unsure" -> extra.qvc_check (held; listed for Nick)

The checker (Claude in the routine) decides per case: is one Amazon unit exactly the QVC piece (same product, size,
shade/scent when named)? A QVC duo of the same product fills a single listing (cost is shared by the job). A super-size
or mini on one side and the regular size on the other is "different". Unsure when contents and title don't settle it.
Writes only those two extra fields on pairs Nick hasn't decided (match_ok null). Env: ENGINE_KEY (never printed).
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "sephora")]
import common as C  # noqa: E402


def pair(asin, pid):
    return next((x for x in C.hub("GET", "/api/engine/sephora/catalog", params={"asin": asin, "store": "QVC"})["rows"]
                 if x["product_id"] == pid), None)


def prep(work):
    os.makedirs(work, exist_ok=True)
    q = (C.hub("GET", "/api/engine/docs/qvc_jobs/check_queue").get("data") or {}).get("items") or []
    items = sorted({x["product_id"].split(":", 1)[1] for x in q})
    reads = {}
    for i in range(0, len(items), 50):
        reads.update({r["id"]: r["data"] for r in C.hub("GET", "/api/engine/qvc-pages", params={"ids": ",".join(items[i:i + 50])})["rows"]})
    cases = []
    for x in q:
        r = pair(x["asin"], x["product_id"])
        if not r or r.get("match_ok") is not None:
            continue
        item = x["product_id"].split(":", 1)[1]
        d = reads.get(item) or {}
        ex = r.get("extra") or {}
        cases.append({"asin": x["asin"], "product_id": x["product_id"], "amazon": f"https://www.amazon.com/dp/{x['asin']}",
                      "amazon_title": r.get("amazon_title"), "amazon_pack": ex.get("pack_qty"), "amazon_size": ex.get("amazon_size"),
                      "qvc_name": r.get("sephora_name"), "qvc_url": r.get("sephora_url"), "qvc_pieces": ex.get("qvc_units"),
                      "qvc_contents": d.get("contents"), "qvc_description": (d.get("desc") or "")[:1200],
                      "matcher": f"{r.get('confidence')}: {r.get('match_reason')}"[:300], "roi": x.get("roi")})
    json.dump(cases, open(os.path.join(work, "cases.json"), "w"), indent=1)
    print(len(cases), "cases ->", os.path.join(work, "cases.json"))


def apply(work):
    ans = json.load(open(os.path.join(work, "answers.json")))
    up, n = [], {"same": 0, "different": 0, "unsure": 0}
    for a in ans:
        call = a.get("call")
        if call not in n:
            continue
        r = pair(a["asin"], a["product_id"])
        if not r or r.get("match_ok") is not None:
            continue
        rec = {"date": C.today().isoformat(), "call": call, "why": str(a.get("why") or "")[:300], "by": "qvc_check"}
        ex = dict(r.get("extra") or {})
        if call == "same":
            ex["screened"] = rec
            ex.pop("qvc_check", None)
        else:
            ex["qvc_check"] = rec
        up.append({"asin": r["asin"], "product_id": r["product_id"], "active": r["active"], "extra": ex})
        n[call] += 1
    if up:
        C.hub_upsert_catalog(up)
    print("recorded:", n)


if __name__ == "__main__":
    C.need_env("ENGINE_KEY")
    {"prep": prep, "apply": apply}[sys.argv[1]](sys.argv[2])
