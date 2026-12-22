#!/usr/bin/env python3
"""Split the day's QVC reader list between two browsers (Nick, Dec 9, 2026: "Can we do some one each").

  python3 -I qvc_split.py [--only chrome_old_mac|builtin_this_mac] [--todo file.json (test a queue)] > /tmp/<run>/split.json

Reads read_plan.json (pace, page cap, which brands), brands.json (open brands, URLs),
Hub doc reader/qvc_todo (product pages and brands to read first) and the Hub's last brand-page reads (oldest first).
Product pages (in queue order), then brands, go to whichever browser has fewer estimated pages so far, so each
gets about half. --only gives everything to one browser (the other is unavailable). Output per browser:
{brands: [{slug, url}], products: [{item, url}], gap_ms, max_pages, est_pages}. Env: ENGINE_KEY (never printed).
"""
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "sephora")]
import common as C  # noqa: E402

QCAT = os.path.join(os.environ.get("SEPH_DATA") or os.path.join(HERE, "..", "sephora", ".data"), "qvc_cat")


def main():
    only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else None
    plan = json.load(open(os.path.join(HERE, "read_plan.json")))
    names = list(plan["browsers"])
    if only:
        if only not in names:
            sys.exit(f"--only must be one of {names}")
        names = [only]
    brands = [b for b in json.load(open(os.path.join(HERE, "brands.json")))["brands"] if b.get("status") == "open" and b.get("qvc_url")
              and b["slug"] not in (plan.get("skip_brands") or [])]
    try:
        todo = (json.load(open(sys.argv[sys.argv.index("--todo") + 1])) if "--todo" in sys.argv
                else C.hub("GET", "/api/engine/docs/reader/qvc_todo").get("data") or {})
    except Exception:  # noqa: BLE001
        todo = {}
    first = list(todo.get("brands") or [])
    read_at = {}
    try:
        for r in C.hub("GET", "/api/engine/qvc-pages", params={"ids": ",".join("brand:" + b["slug"] for b in brands)})["rows"]:
            read_at[r["id"].split(":", 1)[1]] = r.get("read_at") or ""
    except Exception:  # noqa: BLE001
        pass
    built = {f[:-5] for f in os.listdir(os.path.join(QCAT, "raw", "match"))} if os.path.isdir(os.path.join(QCAT, "raw", "match")) else set()
    order = sorted(brands, key=lambda b: (b["slug"] not in first, read_at.get(b["slug"], ""), not b.get("nick_qvc")))
    if plan.get("brands") == "built_plus_unbuilt":
        unb = [b for b in order if b["slug"] not in built][: int(plan.get("unbuilt_per_day") or 20)]
        order = [b for b in order if b["slug"] in built] + unb
    out = {n: {"brands": [], "products": [], "gap_ms": int(plan["browsers"][n]["gap_s"] * 1000),
               "max_pages": int(plan["browsers"][n]["max_pages"]), "est_pages": 0} for n in names}
    for p in todo.get("products") or []:   # product pages are shared like the brands (Lead DB, Dec 9, 2026), in queue order
        n = min(names, key=lambda x: out[x]["est_pages"])
        out[n]["products"].append(p)
        out[n]["est_pages"] += 1
    for b in order:   # the browser with fewer pages so far takes the next brand
        n = min(names, key=lambda x: out[x]["est_pages"])
        out[n]["brands"].append({"slug": b["slug"], "url": b["qvc_url"]})
        out[n]["est_pages"] += max(1, math.ceil((b.get("qvc_products") or 1) / 48))
    json.dump(out, sys.stdout, indent=1)


if __name__ == "__main__":
    C.need_env("ENGINE_KEY")
    main()
