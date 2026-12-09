#!/usr/bin/env python3
"""QVC beauty brand catalog (Nick, Dec 9, 2026: "catalog the brands first like we do with sephora"; beauty only).

Step one of the QVC version of the Sephora Lead DB: which QVC beauty brands Nick can sell on Amazon, before any
product is matched.

1. QVC's own sitemaps (allowed by robots.txt; one read a day, cached): the beauty brand list
   (sitemap-us-brand-meta-beauty.xml) and the beauty product list (sitemap-us-product-beauty.xml), counted per brand
   by URL. QVC's product and brand pages answer scripts with HTTP 418 (Akamai bot check), so nothing else is read here.
2. Nick's own QVC leads (GET /api/engine/leads, read-only): leads, bought, spend per brand.
3. Sellability on Amazon, cheapest source first:
   - brands Nick says he can't sell (Sephora job state brands_nick_cant_sell) -> screened_out;
   - the Sephora monthly restriction check (sephora_jobs/brand_restrictions) for brands both stores carry;
   - the Sephora weekly brand screen (sephora_jobs/brands_screened), if under 90 days old;
   - a brand built in the Sephora Lead DB (brands.json / brands_added) counts as open;
   - otherwise the same screen as Sephora's weekly job (weekly_new_products.screen_brand: Keepa finder in Beauty &
     Personal Care, Amazon Listing Restrictions on the top 5 listings), within --max-tokens Keepa tokens, Nick's QVC
     brands first, then the brands with the most QVC products.
   Results are kept in .data/qvc/brands_screened.json (and Hub doc qvc_jobs/brands_screened unless --local), so later
   runs only screen what's new or older than 90 days.
4. Writes jobs/qvc/brands.json (the QVC brand config, like jobs/sephora/brands.json) and .data/qvc/brand_catalog.md.

Usage: ENGINE_KEY=.. KEEPA_KEY=.. SPAPI_CLIENT_ID=.. SPAPI_CLIENT_SECRET=.. SPAPI_REFRESH_TOKEN=..
       python3 -I brand_catalog.py [--max-tokens 3000] [--local] [--no-screen]
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import gzip
import json
import os
import re
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SEPH = os.path.join(HERE, "..", "sephora")
sys.path[:0] = [SEPH, os.path.join(SEPH, "catalog")]
import common as C  # noqa: E402

QDATA = os.path.join(C.DATA, "qvc")
UA = "Mozilla/5.0 (compatible; myrddin-qvc-catalog/1; sitemap reader)"
BRAND_SM = "https://www.qvc.com/sitemap-us-brand-meta-beauty.xml"
PRODUCT_SM = "https://www.qvc.com/sitemap-us-product-beauty.xml"
RESCREEN_DAYS = 90
# Words QVC adds to a brand's URL that the product URLs and Amazon don't always use
SUFFIXES = ("skincare", "skin-care", "skin", "beauty", "cosmetics", "fragrances", "fragrance", "parfums", "co", "md", "nyc", "usa")
SMALL = {"and", "of", "by", "the", "for", "de", "la", "le"}


def norm(x):
    return re.sub(r"[^a-z0-9]", "", (x or "").lower().replace("&", "and"))


def core(x):
    """Brand name with store suffixes and 'and' dropped: 'Westmore Beauty' -> 'westmore', 'Iris & Romeo' -> 'irisromeo'."""
    w = [t for t in re.split(r"[^a-z0-9]+", (x or "").lower().replace("&", " and ")) if t]
    while len(w) > 1 and w[-1] in SUFFIXES:
        w.pop()
    return "".join(t for t in w if t != "and")


def fetch(url, name):
    os.makedirs(QDATA, exist_ok=True)
    p = os.path.join(QDATA, f"{name}_{C.today().isoformat()}.xml")
    if os.path.exists(p):
        return open(p).read()
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=60) as r:
        b = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            b = gzip.decompress(b)
    t = b.decode("utf-8", "replace")
    if "<urlset" not in t:
        raise RuntimeError(f"{url}: not a sitemap (blocked?)")
    open(p, "w").write(t)
    return t


def slug_name(slug):
    w = slug.split("-")
    return " ".join(t if t in SMALL and i else t.capitalize() for i, t in enumerate(w))


def qvc_brands():
    bsm = fetch(BRAND_SM, "brands")
    psm = fetch(PRODUCT_SM, "products")
    brands = {}
    for u in re.findall(r"<loc>([^<]+)</loc>", bsm):
        m = re.match(r"https://www\.qvc\.com/c/beauty/([^/]+)/-/([^/]+)/c\.html", u)
        if m:
            brands[m.group(1)] = {"slug": m.group(1), "name": slug_name(m.group(1)), "url": u, "products": []}
    # product URL slugs start with the brand's words, but '&' becomes '--' and suffixes come and go
    keys = []
    for s in brands:
        w = [t for t in s.split("-") if t and t != "and"]
        keys.append((w, s))
        c = [t for t in w]
        while len(c) > 1 and c[-1] in SUFFIXES:
            c = c[:-1]
            keys.append((c, s))
    keys.sort(key=lambda k: -len(k[0]))
    unmatched = 0
    for u in re.findall(r"<loc>([^<]+)</loc>", psm):
        m = re.match(r"https://www\.qvc\.com/p/([^/]+)/(\w+)", u)
        if not m:
            continue
        ps, item = m.groups()
        pw = [t for t in ps.split("-") if t and t != "and"]
        hit = next((s for w, s in keys if pw[:len(w)] == w), None)
        if hit:
            brands[hit]["products"].append({"item": item, "slug": ps, "url": u})
        else:
            unmatched += 1
    return brands, unmatched


def nick_leads():
    out, off = [], 0
    while True:
        d = C.hub("GET", "/api/engine/leads", params={"limit": 5000, "offset": off})
        out += d["leads"]
        if not d.get("next_offset") or not d["leads"]:
            break
        off = d["next_offset"]
    per = collections.defaultdict(lambda: {"leads": 0, "bought": 0, "spend": 0.0, "names": set(), "last": "", "asins": {}})
    for l in out:
        if not any("qvc" in (s or "").lower() for s in l.get("stores") or []):
            continue
        for b in (l.get("brands") or [l.get("brand")] if (l.get("brands") or l.get("brand")) else []):
            if not b or b.upper() == "QVC":
                continue
            x = per[core(b)]
            x["leads"] += 1
            x["names"].add(b)
            q = C.fnum(l.get("qty_ordered")) or 0
            if q > 0:
                x["bought"] += 1
                x["spend"] += q * (C.fnum(l.get("cost")) or 0)
            d_ = (l.get("date") or l.get("created_at") or "")[:10]
            x["last"] = max(x["last"], d_)
            if l.get("asin"):
                x["asins"][l["asin"]] = max(x["asins"].get(l["asin"], ""), d_)
    return per


def sephora_status():
    """What the Sephora jobs already know about a brand's sellability, keyed by core(name)."""
    st = {}
    cfg = C.load_brands()
    for b in cfg["brands"]:
        st[core(b["name"])] = ("open", f"built in the Sephora Lead DB ({b['name']})", b.get("keepa_brands") or [])
    for bn, x in (C.state_get("brands_screened", {}) or {}).items():
        try:
            age = (C.today() - dt.date.fromisoformat(x.get("date", "2000-01-01"))).days
        except ValueError:
            age = 999
        if age <= RESCREEN_DAYS:
            s = {"auto_added": "open", "screened_out": "restricted", "for_nick": "for_nick"}[x["status"]]
            st.setdefault(core(bn), (s, f"Sephora brand screen {x.get('date')}: {x.get('reason')}", x.get("amazon_brands") or []))
    for bn, x in ((C.state_get("brand_restrictions", {}) or {}).get("brands") or {}).items():
        s = {"restricted": "restricted", "mostly_restricted": "restricted", "approval": "for_nick", "open": "open"}.get(x["status"])
        if s:   # the monthly check is newer and per-listing: it wins over the screen
            st[core(bn)] = (s, f"Sephora monthly restriction check: {x['open']} open, {x['approval_required']} approval, "
                               f"{x['restricted']} restricted of {x['listings']} listings", st.get(core(bn), (0, 0, []))[2])
    for bn in (C.state_get("brands_nick_cant_sell", {}) or {}):
        st[core(bn)] = ("restricted", "Nick can't sell this brand", [])
    return st


def load_screened():
    p = os.path.join(QDATA, "brands_screened.json")
    local = json.load(open(p)) if os.path.exists(p) else {}
    if os.environ.get("QVC_STATE", "hub") == "hub":
        try:
            d = C.hub("GET", "/api/engine/docs/qvc_jobs/brands_screened").get("data") or {}
            for k, v in d.items():
                if v.get("date", "") >= local.get(k, {}).get("date", ""):
                    local[k] = v
        except Exception as e:  # noqa: BLE001
            C.log(f"qvc_jobs/brands_screened: Hub read failed ({e!r}); using the local copy")
    return local


def save_screened(d, local_only):
    os.makedirs(QDATA, exist_ok=True)
    json.dump(d, open(os.path.join(QDATA, "brands_screened.json"), "w"), indent=1, sort_keys=True)
    if not local_only:
        C.hub("PUT", "/api/engine/docs/qvc_jobs/brands_screened", d)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-tokens", type=int, default=3000, help="Keepa tokens for screening brands this run")
    ap.add_argument("--local", action="store_true", help="keep screen results in .data only (no Hub doc write)")
    ap.add_argument("--no-screen", action="store_true", help="no Keepa / SP-API; list brands with what is known")
    a = ap.parse_args()
    C.need_env("ENGINE_KEY")
    if a.local:
        os.environ["QVC_STATE"] = "local"
    day = C.today()
    brands, unmatched = qvc_brands()
    C.log(f"QVC beauty: {len(brands)} brands, {sum(len(b['products']) for b in brands.values())} products matched to a brand, {unmatched} not")
    leads = nick_leads()
    seph = sephora_status()
    screened = load_screened()

    # Nick's QVC brands map to QVC brand slugs by core name (prefix either way for 5+ letters: 'Westmore' / 'westmore-beauty')
    def lead_for(slug):
        c = core(slug.replace("-", " "))
        if c in leads:
            return leads[c]
        for k, v in leads.items():
            if len(k) >= 5 and len(c) >= 5 and (k.startswith(c) or c.startswith(k)):
                return v
        return None

    rows = []
    for s, b in brands.items():
        c = core(s.replace("-", " "))
        L = lead_for(s)
        known = seph.get(c)
        if known is None:
            known = next((v for k, v in seph.items() if len(k) >= 6 and len(c) >= 6 and (k.startswith(c) or c.startswith(k))), None)
        q = screened.get(s)
        if q and "date" in q and (day - dt.date.fromisoformat(q["date"])).days > RESCREEN_DAYS:
            q = None
        rows.append({"slug": s, "name": (sorted(L["names"], key=len)[0] if L else b["name"]), "qvc_url": b["url"],
                     "qvc_products": len(b["products"]), "nick": L, "sephora": known, "screen": q})

    # 3. screen brands nothing is known about: Nick's first (by spend), then by QVC product count
    todo = [r for r in rows if not r["sephora"] and not r["screen"] and r["qvc_products"] > 0 and not r["slug"].startswith("_")]
    todo.sort(key=lambda r: (-(r["nick"] or {}).get("spend", 0), -r["qvc_products"]))
    if not a.no_screen and todo:
        C.need_env("KEEPA_KEY", "SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET", "SPAPI_REFRESH_TOKEN")
        import weekly_new_products as W
        start = C.keepa_tokens().get("tokensLeft", 0)
        excl = {W.norm(x) for x in C.load_brands()["exclude_brands"]}
        for i, r in enumerate(todo):
            left = C.keepa_tokens().get("tokensLeft", 0)
            if start - left >= a.max_tokens or left < C.KEEPA_RESERVE + 40:
                C.log(f"Keepa budget reached after {i} brands ({start - left} tokens); {len(todo) - i} left for the next run")
                break
            try:
                stt, why, det = W.screen_brand(r["name"], excl, day)
            except Exception as e:  # noqa: BLE001
                C.log(f"screening {r['name']} failed: {e!r}")
                continue
            r["screen"] = screened[r["slug"]] = {"status": stt, "reason": why, "date": day.isoformat(), **det}
            C.log(f"  {r['name']}: {stt} ({why})")
            if (i + 1) % 10 == 0:
                save_screened(screened, a.local)
        save_screened(screened, a.local)

    # 3b. brands Nick has bought at QVC: his own lead ASINs decide (up to 10 newest, SP-API only). A brand whose top 5
    # Amazon listings are restricted can still have listings he sells (Laura Geller: restricted top 5, $23k of QVC buys).
    if not a.no_screen:
        C.need_env("SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET", "SPAPI_REFRESH_TOKEN")
        import sp_restrictions as spr
        for r in rows:
            if not r["nick"] or not r["nick"]["asins"]:
                continue
            asins = sorted(r["nick"]["asins"], key=lambda x: r["nick"]["asins"][x], reverse=True)[:10]
            res = {x: spr.check(x)["status"] for x in asins}
            c = collections.Counter(res.values())
            r["lead_check"] = {"date": day.isoformat(), "counts": dict(c),
                               "open_asins": [x for x, v in res.items() if v == "open"]}
            screened.setdefault("_lead_checks", {})[r["slug"]] = r["lead_check"]
            C.log(f"  {r['name']}: Nick's lead ASINs {dict(c)}")
        save_screened(screened, a.local)
    else:
        for r in rows:
            r["lead_check"] = (screened.get("_lead_checks") or {}).get(r["slug"])

    # 4. status per brand and outputs
    for r in rows:
        if r["sephora"]:
            r["status"], r["why"], r["amazon_brands"] = r["sephora"]
            r["source"] = "sephora"
        elif r["screen"]:
            r["status"] = {"auto_added": "open", "screened_out": "restricted", "for_nick": "for_nick"}[r["screen"]["status"]]
            r["why"], r["amazon_brands"], r["source"] = r["screen"]["reason"], r["screen"].get("amazon_brands") or [], "screen"
        else:
            r["status"], r["why"], r["amazon_brands"], r["source"] = "not_screened", "not screened yet", [], ""
        lc = r.get("lead_check")
        if lc:
            c = collections.Counter(lc["counts"])
            n = sum(v for k, v in c.items() if k != "error")
            if n:
                msg = f"Nick's QVC lead ASINs ({lc['date']}): {c['open']} open, {c['approval_required']} approval, {c['restricted']} restricted of {n}"
                new = "open" if c["open"] else "for_nick" if c["approval_required"] else "restricted"
                r["why"] = msg + ("" if new == r["status"] else f"; was {r['status']}: {r['why']}")
                r["status"], r["source"] = new, "lead_check"
    order = {"open": 0, "for_nick": 1, "not_screened": 2, "restricted": 3}
    rows.sort(key=lambda r: (order[r["status"]], -(r["nick"] or {}).get("spend", 0), -r["qvc_products"]))
    cfg = {"_doc": "QVC beauty brand config, written by brand_catalog.py from QVC's beauty sitemaps and the Amazon "
                   "sellability screen. status: open (match its products) / for_nick (approval required or no listings "
                   "found: Nick decides) / restricted (skip) / not_screened. keepa_brands = Amazon brand spellings.",
           "updated": day.isoformat(),
           "brands": [{"name": r["name"], "slug": r["slug"], "qvc_url": r["qvc_url"], "qvc_products": r["qvc_products"],
                       "status": r["status"], "why": r["why"],
                       "keepa_brands": list(dict.fromkeys([r["name"]] + list(r["amazon_brands"] or []))),
                       **({"nick_qvc": {"leads": r["nick"]["leads"], "bought": r["nick"]["bought"],
                                        "spend": round(r["nick"]["spend"]), "last": r["nick"]["last"]}} if r["nick"] else {})}
                      for r in rows]}
    json.dump(cfg, open(os.path.join(HERE, "brands.json"), "w"), indent=1)

    st = collections.Counter(r["status"] for r in rows)
    pr = collections.Counter()
    for r in rows:
        pr[r["status"]] += r["qvc_products"]
    nick_brands = [r for r in rows if r["nick"]]
    unmapped = [k for k, v in leads.items() if not any(r["nick"] is v for r in rows)]
    L = [f"# QVC beauty brand catalog ({day})", "",
         f"- QVC beauty brands: {len(rows)}; products in the beauty sitemap matched to a brand: {sum(r['qvc_products'] for r in rows)} ({unmatched} not matched).",
         "- Status (brands / QVC products): " + ", ".join(f"{k} {st[k]} / {pr[k]}" for k in order if st[k]),
         f"- Nick's QVC brands found on QVC: {len(nick_brands)}; his QVC lead brands not on QVC's beauty list: "
         + (", ".join(sorted(n for k in unmapped for n in leads[k]["names"])) or "none"), "",
         "| Brand | Status | QVC products | Nick: leads / bought / spend | Why |", "|---|---|---:|---|---|"]
    for r in rows:
        n = r["nick"]
        L.append(f"| [{r['name']}]({r['qvc_url']}) | {r['status']} | {r['qvc_products']} | "
                 f"{(str(n['leads']) + ' / ' + str(n['bought']) + ' / $' + format(round(n['spend']), ',')) if n else ''} | {r['why'][:140]} |")
    os.makedirs(QDATA, exist_ok=True)
    open(os.path.join(QDATA, "brand_catalog.md"), "w").write("\n".join(L) + "\n")
    print("\n".join(L[:6]))


if __name__ == "__main__":
    main()
