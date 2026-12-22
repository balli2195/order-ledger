#!/usr/bin/env python3
"""QVC catalog build: match QVC beauty products to Amazon ASINs and put the pairs in the Lead DB (store = QVC).

QVC's own pages can't be read by scripts (HTTP 418), so this works from what the Chrome reader stored in the Hub
(qvc_reader.js -> GET /api/engine/qvc-pages): the brand pages (every product with price, was price, badges) and the
product pages (S&H, contents). The Amazon side and the matching are the Sephora pipeline, unchanged
(jobs/sephora/catalog: keepa_pull -> match -> sp_restrictions -> sp_offers -> build), run on a QVC data folder
(.data/qvc_cat) so nothing mixes with the Sephora files.

Per brand (brands.json status open; Nick's QVC brands first):
1. The brand's latest page read -> raw/sephora/<slug>.json in the matcher's product format:
   productId 'qvc:<item>', skuId = QVC item number, price = QVC's regular price ('was' when on sale, else price),
   sale_price = today's price when it's below 'was'.
2. Amazon listings of the brand: a Sephora Keepa pull of the same brand under 30 days old is reused (no tokens), else
   keepa_pull.pull_brand (about 3 tokens per ASIN), within --max-tokens.
3. match.py, Listing Restrictions, live offers, sibling fees, build.py, then common.hub_row.
4. QVC economics: cost = price + S&H (Nick, Dec 9, 2026: QVC charges shipping, so it belongs in the cost). S&H comes from
   the product page read; until it's read the pair is built with extra.sh_unknown and the daily run reads it first.
5. POST /api/engine/sephora/catalog with store 'QVC' (unless --dry-run).

Usage: ENGINE_KEY=.. KEEPA_KEY=.. SPAPI_*=.. python3 -I qvc_build.py [--brands a,b] [--max-tokens 3000] [--dry-run]
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import re
import shutil
import urllib.parse
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SEPH = os.path.join(HERE, "..", "sephora")
SEPH_DATA = os.environ.get("SEPH_DATA") or os.path.join(SEPH, ".data")
QCAT = os.path.join(SEPH_DATA, "qvc_cat")
os.environ["SEPH_DATA"] = QCAT          # the Sephora catalog modules read/write their raw files here
os.environ.setdefault("SEPH_STATE", "local")
sys.path[:0] = [SEPH, os.path.join(SEPH, "catalog")]
import common as C  # noqa: E402
sys.path.insert(0, HERE)
import qvc_match as QM  # noqa: E402

QVC = "https://www.qvc.com"
KEEPA_MAX_AGE_DAYS = 30


def norm(x):
    return re.sub(r"[^a-z0-9]", "", (x or "").lower())


def _catalog_store(store):
    rows, off = [], 0
    while True:
        d = C.hub("GET", "/api/engine/sephora/catalog", params={"limit": 1000, "offset": off, "store": store}, timeout=300)
        rows += d["rows"]
        if d.get("next_offset") is None:
            return rows
        off = d["next_offset"]


C.hub_catalog_store = _catalog_store


def qvc_reads(ids):
    out = {}
    for i in range(0, len(ids), 50):
        d = C.hub("GET", "/api/engine/qvc-pages", params={"ids": ",".join(ids[i:i + 50])})
        out.update({r["id"]: r for r in d["rows"]})
    return out


UNITS = [(re.compile(r"\b(duo|twin ?pack|2[ -]?pc|2[ -]?piece|2[ -]?pack|set of 2|double)\b", re.I), 2),
         (re.compile(r"\b(trio|triple ?pack|3[ -]?pc|3[ -]?piece|3[ -]?pack|set of 3)\b", re.I), 3),
         (re.compile(r"\b(4[ -]?pc|4[ -]?piece|4[ -]?pack|quad)\b", re.I), 4),
         (re.compile(r"\b(5[ -]?pc|5[ -]?piece|5[ -]?pack)\b", re.I), 5),
         (re.compile(r"\b(6[ -]?pc|6[ -]?piece|6[ -]?pack)\b", re.I), 6)]
MIXED = re.compile(r"(&|\+|\band\b|\bwith\b|\bset\b|\bkit\b|\bregimen\b|\bcollection\b|\bsystem\b|\bpc\b|\bpiece\b|\bbox\b)", re.I)


def units_of(name):
    """How many Amazon units one QVC item gives (Nick buys QVC duos / trios and sells the pieces; Dec 9, 2026).
    -> (units, mixed). units = pieces in the item (1 for a single). mixed = the pieces may be different products (a set,
    'X & Y Duo', a 3pc regimen): then the price share of one piece isn't known and the pair is held until it's set
    (extra.qvc_share, or Nick marks it). A plain 'Duo' / 'Trio' / 'Twinpack' of one product is the same item n times."""
    n = QM.no_extra(re.sub(r"\s+", " ", name or ""))   # "& Bag Set": a free bag, not a piece (Nick, Dec 10, 2026)
    for rx, k in UNITS:
        m = rx.search(n)
        if m:
            rest = n[:m.start()] + n[m.end():]
            return k, bool(MIXED.search(rest)) or bool(re.search(r"\d[ -]?(pc|piece)", m.group(0), re.I))
    parts = [x for x in re.split(r"\s(?:&|\+|with|and)\s", n, flags=re.I) if QM.types_of(x)]
    if len(parts) >= 2:   # "Brow Pencil & 24hr Brow Setter": two products in one item (Lead DB review, Dec 9, 2026)
        return len(parts), True
    return 1, bool(re.search(r"\b(set|kit|regimen|collection|system)\b", n, re.I))


NUMW = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "eight": 8, "ten": 10, "twelve": 12}
SIZE_TXT = re.compile(r"\(?\b\d+(?:\.\d+)?\s*-?\s*(?:fl\.?\s*)?(?:oz|ounces?|g|grams?|ml|lbs?|ct|count)\b\.?\)?", re.I)
ACCESSORY = re.compile(r"\b(bag|pouch|case|card|box|headband|mirror|tray|sharpener|spoolie|dust ?bag)\b", re.I)
CONTENTS_WHY = re.compile(r"set contents unread|QVC set of different pieces|Amazon listing is a set|mini / travel / trial|"
                          r"multi-unit item|QVC size unread|QVC size not on", re.I)


def include_pieces(lines, brand=""):
    """The pieces in a QVC item's Includes list (product page description, Nick, Dec 9, 2026): [{count, core, size,
    mini, line}]. "Two 4-oz Tinted Defense Day Creams SPF 40" = 2 of one piece. Accessories with no product type (bag,
    pouch, sharpener) are left out: they're free extras, not pieces to sell."""
    out = []
    bw = set(QM.words(brand))
    for ln in lines or []:
        s = re.sub(r"\s+", " ", str(ln)).strip()
        if not s:
            continue
        cnt = 1
        m = re.match(r"^\(?(one|two|three|four|five|six|eight|ten|twelve)\b\)?\s*(?:x\s+)?", s, re.I)
        if m:
            cnt, s = NUMW[m.group(1).lower()], s[m.end():]
        else:
            m = re.match(r"^\(?(\d+)\)?(?:\s*x\s*|\s+)(?=\S)", s, re.I)
            if m and not SIZE_TXT.match(s) and int(m.group(1)) <= 24:
                cnt, s = int(m.group(1)), s[m.end():]
        size = " ".join(x.strip("() ").lower() for x in SIZE_TXT.findall(s))
        core = SIZE_TXT.sub(" ", s)
        core = re.sub(r"\((?:[^)]*)\)", " ", core)
        ws = [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w for w in QM.words(core)]
        ws = [w for w in ws if w not in bw and w not in {"full", "size", "travel", "mini", "deluxe", "each", "of", "in", "the"}]
        if not ws:
            continue
        if ACCESSORY.search(core) and (not QM.types_of(core) or not size):   # a spoolie, a bag: no size, a free extra
            continue
        out.append({"count": cnt, "core": " ".join(ws), "size": size, "mini": bool(QM.SMALL.search(s)), "line": str(ln)[:200]})
    return out


def units_from_includes(lines, brand=""):
    """(units, mixed) from the Includes list, or None when it names no piece. units = pieces in the item; mixed = the
    pieces differ (other products, or the same product in other sizes: no equal unit share)."""
    ps = include_pieces(lines, brand)
    if not ps:
        return None
    return sum(x["count"] for x in ps), len({(x["core"], x["size"]) for x in ps}) >= 2


def share_of_one(ex, includes, brand=""):
    """(units, share, same_item) of a pair for pricing. When QVC's Includes list says the item is n of ONE product ("Two 8-oz Phyto
    Pumpkin Face + Body Scrubs"), the cost splits evenly and an old lead's or set's price share is ignored: B0DH98R2LJ kept
    a 28% share from an earlier QVC item and showed 125% ROI instead of 28% (routine check, Dec 22, 2026)."""
    uu = units_from_includes(includes, brand) if includes else None
    if uu and uu[0] >= 2 and not uu[1]:
        return uu[0], None, True
    try:
        u = int(float(ex.get("qvc_units") or 1))
    except (TypeError, ValueError):
        u = 1
    try:
        s = float(ex["qvc_share"]) if ex.get("qvc_share") not in (None, "") else None
    except (TypeError, ValueError):
        s = None
    return u, s, False


def skip_brands():
    """Brand slugs whose QVC page isn't the brand's any more (read_plan.json skip_brands): not read, built or priced."""
    return set(json.load(open(os.path.join(HERE, "read_plan.json"))).get("skip_brands") or [])


def products_file(slug, brand_read):
    """The matcher's Sephora-format product list from a QVC brand page read."""
    prods = []
    for it in brand_read["data"]["items"]:
        price, was = it.get("price"), it.get("was")
        if not price:
            continue
        regular = was if was and was > price else price
        on_sale = bool(was and was > price)
        prods.append({"productId": "qvc:" + it["item"], "skuId": it["item"], "name": it.get("name") or "",
                      "url": (it.get("url") if str(it.get("url") or "").startswith("http") else QVC + (it.get("url") or f"/p/-/{it['item']}")), "price_lo": regular, "price_hi": regular,
                      "sale_price": price if on_sale else None, "on_sale": on_sale, "brandName": brand_read.get("brand"),
                      "qvc": {"badges": it.get("badges") or [], "carts": it.get("carts"), "colors": it.get("colors"),
                              "units": units_of(it.get("name"))}})
    os.makedirs(os.path.join(QCAT, "raw", "sephora"), exist_ok=True)
    json.dump({"brand": slug, "read_at": brand_read["read_at"], "pulled_at": brand_read["read_at"], "products": prods},
              open(os.path.join(QCAT, "raw", "sephora", slug + ".json"), "w"), indent=1)
    return prods


def keepa_for(b, budget_left):
    """raw/keepa/<slug>.json: reuse a fresh Sephora pull of the same brand, else pull (tokens)."""
    import keepa_pull as kp
    dst = os.path.join(QCAT, "raw", "keepa", b["slug"] + ".json")
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    fresh = lambda p: os.path.exists(p) and time.time() - os.path.getmtime(p) < KEEPA_MAX_AGE_DAYS * 86400
    if fresh(dst):
        return "cached", 0
    sdir = os.path.join(SEPH_DATA, "raw", "keepa")
    names = {norm(x) for x in [b["name"]] + b.get("keepa_brands", [])}
    if os.path.isdir(sdir):
        for f in os.listdir(sdir):
            p = os.path.join(sdir, f)
            if f.endswith(".json") and not f.startswith("_") and fresh(p):
                try:
                    if norm(json.load(open(p)).get("brand")) in names:
                        shutil.copy(p, dst)
                        return "sephora pull " + f, 0
                except Exception:  # noqa: BLE001
                    continue
    if budget_left < 150:
        return None, 0
    kp.OUT = os.path.dirname(dst)
    kp.RESERVE = C.KEEPA_RESERVE
    before = kp.state["used"]
    kp.pull_brand(b, max_asins=min(420, max(30, (budget_left - 20) // 3)))
    return "keepa", kp.state["used"] - before


def decide(row, p, prods, brand, mixed, inc):
    """The gate for one pair, in place: sets row active / confidence and extra qvc_gate, check_why, bundle,
    special_edition. Used by the build and by regate_blocked (Nick's block review, Dec 10, 2026: 12 of 22 blocks were
    wrong). Blocks only on a real other product; a word, a title size, low confidence or a set piece goes to the
    photo check, which reads the Amazon label photos and QVC's Includes."""
    ex = row["extra"]
    for k in ("qvc_gate", "bundle", "special_edition", "variant_words"):
        ex.pop(k, None)
    sold = sold_sizes(p, prods, brand) if p else None
    why = QM.gate(row.get("sephora_name"), row.get("amazon_title"), row.get("confidence"), bool(mixed),
                  inc or None, ex.get("pack_qty") or 1, sold_sizes=sold)
    if why and why.startswith("Amazon listing is a set"):
        # an Amazon set of items QVC sells as singles is a bundle lead at the real cost (one of each, prices added);
        # no lead if any piece isn't sold at QVC (MATCHING_PRINCIPLES.md, Sets)
        bun = bundle_of(row.get("amazon_title"), prods, brand) if prods else None
        if bun:
            why = None
            ex["bundle"] = bun
            row["confidence"] = "medium"
        else:
            why = "Amazon listing is a set with a piece QVC doesn't sell on its own"
    a_t = QM.no_gift(row.get("amazon_title"))
    vc = QM.variant_conflict(QM.no_extra(row.get("sephora_name")), a_t)
    so = QM.size_off(qvc_size_text(row.get("sephora_name"), inc), a_t, ex.get("pack_qty") or 1)
    cw = list(vc) + ([so] if so else [])
    if mixed:
        cw.append("QVC set: this listing is one piece of it")   # split the set (Nick's rule 1, Dec 10, 2026)
    se = QM.special_edition(a_t, row.get("sephora_name"))
    if se:
        ex["special_edition"] = se
        cw.append(f"Special edition ({se}): Nick decides")
    if row.get("confidence") == "low":
        cw.append("low confidence")   # the photo check decides, not inactive (Nick, Dec 10, 2026)
    if cw and not why:
        row["confidence"] = "medium" if row.get("confidence") == "high" else row.get("confidence")
        ex["variant_words"] = vc
        ex["check_why"] = list(dict.fromkeys(cw))
    else:
        ex.pop("check_why", None)
    row["active"] = not why
    if why:
        ex["qvc_gate"] = why   # kept off: never priced, posted or queued for the match check
    return why


def build_brand(b, prods, sh_by_item):
    import match as M
    import build as B
    import sp_restrictions as spr
    import sp_offers
    r = M.match_brand(b["slug"], b)
    os.makedirs(os.path.join(QCAT, "raw", "match"), exist_ok=True)
    json.dump(r, open(os.path.join(QCAT, "raw", "match", b["slug"] + ".json"), "w"), indent=1)
    asins = [m["asin"] for m in r["matches"]]
    restr = spr.run(asins) if asins else {}
    offers = sp_offers.offers(asins) if asins else {}
    r2 = B.fill_family_fees(b["slug"])
    json.dump(r2, open(os.path.join(QCAT, "raw", "match", b["slug"] + ".json"), "w"), indent=1)
    out = B.build(b["slug"], b, restr, set(), offers)
    byid = {p["productId"]: p for p in prods}
    rows = []
    for m in out["matches"]:
        row = C.hub_row(m, b["name"], byid.get(m["productId"]))
        row["store"] = "QVC"
        item = m["productId"].split(":", 1)[1]
        p = byid.get(m["productId"]) or {}
        ex = row["extra"]
        ex["qvc_item"] = item
        if p.get("qvc", {}).get("carts"):
            ex["qvc_carts"] = int(p["qvc"]["carts"])
        if p.get("qvc", {}).get("badges"):
            ex["qvc_badges"] = p["qvc"]["badges"]
        u, mixed = (p.get("qvc") or {}).get("units") or (1, False)
        ex["qvc_units"] = u
        inc = (p.get("qvc") or {}).get("includes") or []
        if inc:
            ex["qvc_includes"] = inc   # the product page's Includes list: units, sizes and set pieces come from it
        if mixed:
            ex["qvc_set"] = True   # pieces may differ: held by the daily run until a price share is set
        sh = sh_by_item.get(item)
        if sh is None:
            ex["sh_unknown"] = True   # catalog ROI without S&H until the product page is read; the daily run holds it
        else:
            ex["sh"] = sh
        au = QM.amazon_units(row.get("amazon_title"))
        if au > (ex.get("pack_qty") or 1):
            ex["pack_qty"] = au   # an Amazon duo / 2-pack takes that many QVC units
        decide(row, p, prods, b["name"], bool(mixed), inc)
        requalify(row, sh or 0.0)
        rows.append(row)
    return rows, r


ITEM_RE = re.compile(r"\b(A\d{6})\b", re.I)


def nick_qvc_leads():
    """{(asin, item): {date, cost, name}} from Nick's QVC leads (latest lead per pair)."""
    out, off, res = [], 0, {}
    while True:
        d = C.hub("GET", "/api/engine/leads", params={"limit": 5000, "offset": off})
        out += d["leads"]
        if not d.get("next_offset") or not d["leads"]:
            break
        off = d["next_offset"]
    for l in out:
        if not l.get("asin") or not any("qvc" in (s or "").lower() for s in l.get("stores") or []):
            continue
        m = ITEM_RE.search(str(l.get("store_link") or ""))
        if not m:
            continue
        k = (l["asin"], m.group(1).upper())
        d = str(l.get("date") or l.get("lead_date") or "")[:10]
        link = urllib.parse.unquote(str(l.get("store_link") or "")).lower()
        sm = re.search(r"qvc\.com/(?:p/)?([a-z0-9%&+.,'-]+?)(?:/a\d{6}|\.product\.a\d{6})", link)
        if k not in res or d > res[k]["date"]:
            res[k] = {"date": d, "cost": C.fnum(l.get("cost")), "name": l.get("product_name"), "slug": sm.group(1) if sm else ""}
    return res


NOISE = set("""duo trio set kit super size supersize mega jumbo mini travel twinpack twin pack piece pc pcs with w the and of
auto delivery holiday box gift collection value exclusive edition limited by uva uvb broad spectrum oz fl
new improved reformulated original version packaging formula""".split())   # versions match (MATCHING_PRINCIPLES.md)


def core_words(text, brand):
    t = re.sub(r"[^a-z0-9 ]", " ", (text or "").lower().replace("-", " "))
    bw = set(re.sub(r"[^a-z0-9 ]", " ", (brand or "").lower()).split())
    return {w for w in t.split() if w not in NOISE and w not in bw and not re.search(r"\d", w) and len(w) > 1}


def sold_sizes(p, prods, brand):
    """Sizes QVC sells for the same product as other items (a real second size), {"oz": [...], "g": [...]}."""
    a = core_words((p or {}).get("name"), brand)
    out = {"oz": [], "g": []}
    if len(a) < 2:
        return out
    for o in prods:
        if o is p or o.get("productId") == (p or {}).get("productId"):
            continue
        if SMALL_RE.search(o.get("name") or ""):
            continue   # a mini is its own rule
        w = core_words(o.get("name"), brand)
        if w and len(a & w) / len(a | w) >= 0.75:
            z = QM.sizes(o.get("name") or "")
            for k in out:
                out[k] += z[k]
    return out


SMALL_RE = QM.SMALL


def bundle_of(title, prods, brand):
    """The QVC single items an Amazon set is made of: [{item, name}] when every piece is sold at QVC on its own, else None.
    Pieces: the title (before ' - ' / ',' / '|') split on & / + / and / with, each naming a product type."""
    head = re.split(r"\s[-|]\s|,", title or "")[0]
    head = re.sub(r"(?i)\b(gift |value |holiday )?(set|kit|bundle|duo|trio|collection)\b", "", head)
    parts = [x.strip() for x in re.split(r"\s(?:&|\+|and|with|w/)\s", head, flags=re.I) if x.strip()]
    if len(parts) < 2 or not all(QM.types_of(x) for x in parts):
        return None
    out = []
    for part in parts:
        a = core_words(part, brand)
        best = None
        for o in prods:
            u, mixed = (o.get("qvc") or {}).get("units") or (1, False)
            if mixed or u != 1:
                continue
            w = core_words(o.get("name"), brand)
            if not w or not a:
                continue
            j = len(a & w) / len(a | w)
            if (j >= 0.6 or (w <= a and len(w) >= 2)) and not QM.gate(o["name"], part, "high"):
                if not best or j > best[0]:
                    best = (j, o)
        if not best:
            return None
        out.append({"item": best[1]["skuId"], "name": best[1]["name"]})
    return out if len({x["item"] for x in out}) == len(out) else None


def relink(old_slug, brand, prods):
    """A lead's QVC item that's gone from the brand page -> the one current item with the same product words (Dec 9, 2026:
    QVC gives a returning product a new item number). Words: the old link's slug vs each item name, without duo / size /
    set words and the brand. Needs a Jaccard overlap >= 0.75 over >= 2 words and a clear best."""
    a = core_words(old_slug, brand)
    if len(a) < 2:
        return None
    def score(w):
        j = len(a & w) / len(a | w)
        # the single's words all in this name plus at most one more word (e.g. "Hydrating", "with Brush"): same product
        return max(j, 0.76) if len(w) >= 3 and w <= a and len(a - w) <= 1 else j
    sc = sorted(((score(core_words(p["name"], brand)), p) for p in prods if core_words(p["name"], brand)), key=lambda x: -x[0])
    if not sc or sc[0][0] < 0.75 or (len(sc) > 1 and sc[1][0] == sc[0][0]):
        return None
    return sc[0][1]


def expand_multiples(b, prods, rows, sh_by_item):
    """A QVC duo / trio / twinpack of one product gets the Amazon ASINs of that product's single QVC item (Dec 9, 2026,
    from Nick's leads: the matcher gives each ASIN one QVC item, the single, while Nick bought the duos). The single is the
    item with the same product words (relink rules). Each copy goes through the gate again; cost = duo price / units."""
    singles = [p for p in prods if ((p.get("qvc") or {}).get("units") or (1, False))[0] == 1]
    by_item = collections.defaultdict(list)
    for r in rows:
        by_item[r["product_id"].split(":", 1)[1]].append(r)
    have = {(r["asin"], r["product_id"]) for r in rows}
    add = []
    for p in prods:
        u, mixed = (p.get("qvc") or {}).get("units") or (1, False)
        if mixed:
            # a set's pieces (Nick, Dec 9, 2026): each part of the name ("Foundation" / "Brush") gets the ASINs of the
            # single QVC item it names; share_sets prices the set as one buy
            parts = set_parts(p["name"])
            if not parts:
                continue
            for part in parts:
                one = relink(part, b["name"], [x for x in prods if x["skuId"] != p["skuId"]
                                               and not ((x.get("qvc") or {}).get("units") or (1, False))[1]])
                if not one:
                    continue
                for src in by_item.get(one["skuId"], []):
                    if not src.get("active", True) or (src["asin"], "qvc:" + p["skuId"]) in have:
                        continue
                    if QM.gate(part, src.get("amazon_title"), src.get("confidence"), True):
                        continue
                    row = json.loads(json.dumps(src))
                    row.update({"product_id": "qvc:" + p["skuId"], "sku_id": p["skuId"], "sephora_name": p["name"],
                                "sephora_url": p["url"], "price_lo": p["price_lo"], "price_hi": p["price_hi"],
                                "sale_price": p.get("sale_price"), "on_sale": p.get("on_sale")})
                    row["match_reason"] = f"piece '{part.strip()[:40]}' of the QVC set, as QVC item {one['skuId']}; " + str(src.get("match_reason") or "")
                    ex = row["extra"]
                    for k_ in ("qvc_carts", "qvc_badges", "sh", "sh_unknown", "qvc_gate", "qvc_share"):
                        ex.pop(k_, None)
                    ex.update({"qvc_item": p["skuId"], "qvc_units": u, "qvc_set": True, "piece_of_set": one["skuId"]})
                    add.append(row)
                    have.add((row["asin"], row["product_id"]))
            continue
        # duo / trio of one product, or another QVC listing of the same product (Auto-Delivery, TSV, a reworded name)
        one = relink(p["name"], b["name"], [x for x in singles if x["skuId"] != p["skuId"]])
        if not one:
            continue
        for src in by_item.get(one["skuId"], []):
            if not src.get("active", True) or (src["asin"], "qvc:" + p["skuId"]) in have:
                continue
            row = json.loads(json.dumps(src))
            row.update({"product_id": "qvc:" + p["skuId"], "sku_id": p["skuId"], "sephora_name": p["name"], "sephora_url": p["url"],
                        "price_lo": p["price_lo"], "price_hi": p["price_hi"], "sale_price": p.get("sale_price"), "on_sale": p.get("on_sale")})
            row["match_reason"] = (f"{u}-unit QVC item of {one['skuId']}" if u > 1 else f"same product as QVC item {one['skuId']}") + f" ({one['name'][:50]}); " + str(src.get("match_reason") or "")
            ex = row["extra"]
            for k_ in ("qvc_carts", "qvc_badges", "sh", "sh_unknown", "qvc_gate"):
                ex.pop(k_, None)
            ex.update({"qvc_item": p["skuId"], "qvc_units": u, "multiple_of": one["skuId"]})
            if p.get("qvc", {}).get("carts"):
                ex["qvc_carts"] = int(p["qvc"]["carts"])
            why = QM.gate(re.sub(r"(?i)\b(duo|trio|twin ?pack)\b", "", p["name"]), row.get("amazon_title"), row.get("confidence"),
                          False, None, ex.get("pack_qty") or 1)
            if why:
                continue
            sh = sh_by_item.get(p["skuId"])
            if sh is None:
                ex["sh_unknown"] = True
            else:
                ex["sh"] = sh
            requalify(row, sh or 0.0)
            add.append(row)
            have.add((row["asin"], row["product_id"]))
    rows += add
    return len(add)


def set_parts(name):
    """The pieces a QVC set's name names: split on & / + / with / w/ only when every part names a product type
    ("Brow Pencil & 24hr Brow Setter", "Foundation with Brush"). '&' inside a product or line name never splits
    ("Home & Away", "Hair & Scalp", "Shape & Fill"; Lead DB review, Dec 9, 2026). [] = pieces not clear from the name:
    the set waits for its product page contents ("set contents unread")."""
    parts = [x for x in re.split(r"\s(?:&|\+|with|w/)\s", name or "", flags=re.I) if x.strip()]
    if len(parts) >= 2 and all(QM.types_of(x) for x in parts):
        return parts
    return []


def net_of(row):
    """Amazon net proceeds of one unit: Buy Box (else lowest FBA) minus referral and FBA fees; None if unknown."""
    rev = row.get("buybox") or row.get("fba_low")
    fee = row.get("fba_fee")
    if not rev or fee is None:
        return None
    return rev - rev * C.referral_frac(row.get("referral_pct"), rev) - fee


def share_sets(rows, brand):
    """Split pricing for QVC sets of different pieces (Nick, Dec 9, 2026: "this is okay because if the price is low
    enough i can still make a profit. however if the other product in the set is also on amazon then we need to include
    that one too."). Each matched piece is its own Amazon listing; the set is one buy: cost = QVC price + S&H, proceeds =
    the sum of each piece's net. Cost is shared in proportion to each piece's net, so every piece's ROI equals the set's
    ROI. ASINs that are the same piece (shades, sizes: same product words) are alternatives, not added. A lone matched
    piece carries the whole cost. Nick's lead pairs keep their qvc_share (from his cost). Sets whose pieces have no
    Amazon net yet stay unpriced. extra.set_pieces lists every piece for the Lead DB."""
    by_item = collections.defaultdict(list)
    for r in rows:
        ex = r.get("extra") or {}
        if ex.get("qvc_set") and r.get("active", True) and not str(r.get("match_reason") or "").startswith("Nick lead"):
            if set_parts(r.get("sephora_name")) or len({(x["core"], x["size"]) for x in include_pieces(ex.get("qvc_includes"), brand)}) >= 2:
                by_item[r["product_id"]].append(r)
            else:
                ex.pop("qvc_share", None); ex.pop("set_split", None); ex.pop("set_pieces", None)
                # pieces not clear from the name or the Includes list: wait for the product page
                ex["set_hold"] = "set contents unread"
    n = 0
    for item, rs in by_item.items():
        groups = []   # [[rows of one piece]]
        for r in rs:
            w = core_words(r.get("amazon_title") or "", brand)
            for g in groups:
                gw = core_words(g[0].get("amazon_title") or "", brand)
                if w and gw and len(w & gw) / len(w | gw) >= 0.5:
                    g.append(r)
                    break
            else:
                groups.append([r])
        nets = []
        for g in groups:
            vals = [x for x in (net_of(r) for r in g) if x is not None]
            nets.append(max(vals) if vals else None)
        if any(v is None for v in nets) or sum(nets) <= 0:
            continue
        pieces = [{"asin": max(g, key=lambda r: net_of(r) or -1e9)["asin"], "alternatives": [r["asin"] for r in g],
                   "buybox": max(g, key=lambda r: net_of(r) or -1e9).get("buybox"), "net": round(v, 2)} for g, v in zip(groups, nets)]
        total = sum(max(v, 0.0) for v in nets)
        for g, v in zip(groups, nets):
            for r in g:
                r["extra"]["qvc_share"] = round(max(v, 0.0) / total, 4) if total else None
                r["extra"]["set_split"] = True
                r["extra"]["set_pieces"] = pieces
                n += 1
    return n


def add_lead_pairs(b, prods, rows, leads, sh_by_item):
    """Nick's own QVC leads for this brand's items become trusted pairs (match_reason 'Nick lead <date>'), like the
    Sephora seed_from_leads.py. A lead on a set of different pieces keeps Nick's split: qvc_share = his lead cost over
    the item's regular price + S&H (the part of the set this listing took)."""
    import sp_restrictions as spr
    byitem = {p["skuId"]: p for p in prods}
    have = {(r["asin"], r["product_id"]): r for r in rows}
    n = 0
    brand_items = {it for it in byitem}
    # the brand's Keepa pull has titles for lead ASINs the matcher didn't pair (round 4: 13 lead pairs had no title)
    kpath = os.path.join(QCAT, "raw", "keepa", b["slug"] + ".json")
    pulled = {x["asin"]: x for x in (json.load(open(kpath)).get("asins") or []) if isinstance(x, dict)} if os.path.exists(kpath) else {}
    for (asin, item), v in leads.items():
        p = byitem.get(item)
        relinked = None
        if not p:
            # the lead's item is gone from this brand's page: follow the product to its new item number, if it's this brand's
            if not v.get("slug") or not core_words(v["slug"], b["name"]) or re.sub(r"[^a-z0-9]", "", b["name"].lower().split()[0]) not in v["slug"]:
                continue
            p = relink(v["slug"], b["name"], prods)
            if not p or p["skuId"] in brand_items and (asin, "qvc:" + p["skuId"]) in have and \
                    str(have[(asin, "qvc:" + p["skuId"])].get("match_reason") or "").startswith("Nick lead"):
                continue
            relinked, item = item, p["skuId"]
        key = (asin, "qvc:" + item)
        row = have.get(key)
        pre = row is not None and not str(row.get("match_reason") or "").startswith("Nick lead")
        if row is None:
            tmpl = next((r for r in rows if r["asin"] == asin), None)
            row = json.loads(json.dumps(tmpl)) if tmpl else {
                "asin": asin, "brand": b["name"], "amazon_title": v.get("name") or pulled.get(asin, {}).get("title"),
                "active": True, "extra": {"pack_qty": 1}, "sellable": spr.check(asin).get("status")}
            row.update({"product_id": "qvc:" + item, "sku_id": item, "sephora_name": p["name"], "sephora_url": p["url"],
                        "price_lo": p["price_lo"], "price_hi": p["price_hi"], "sale_price": p.get("sale_price"),
                        "on_sale": p.get("on_sale"), "store": "QVC", "shade": None, "size_guess": None, "needs_size": False})
            row["extra"] = {k: v_ for k, v_ in (row.get("extra") or {}).items() if k not in ("qvc_carts", "qvc_badges", "sh", "sh_unknown", "qvc_share")}
            rows.append(row)
            have[key] = row
        if pre:
            row["extra"]["matcher_found"] = bool(row.get("active", True)) or "gated"   # the matcher had this pair on its own (qvc_score.py)
        row["confidence"] = "high"
        row["active"] = True
        row["extra"].pop("qvc_gate", None)
        row["match_reason"] = f"Nick lead {v['date']}" + (f", relinked from QVC item {relinked} (gone from the brand page)" if relinked else "")
        ex = row["extra"]
        ex["source"], ex["lead_cost"], ex["qvc_item"] = "nick_lead", v["cost"], item
        if relinked:
            ex["relinked_from"] = relinked
        u, mixed = (p.get("qvc") or {}).get("units") or (1, False)
        ex["qvc_units"] = u
        sh = sh_by_item.get(item)
        if mixed:
            ex["qvc_set"] = True
            if v["cost"] and p["price_hi"]:
                ex["qvc_share"] = round(min(1.0, max(0.05, v["cost"] / (p["price_hi"] + (sh or 0)))), 3)
        if sh is None:
            ex["sh_unknown"] = True
        else:
            ex["sh"] = sh
        requalify(row, sh or 0.0)
        n += 1
    return n


def add_replacements(dry_run=False):
    """No near-misses (Nick, Nov 17): when the check calls a pair wrong and names the right ASIN for that QVC item
    (Hub doc qvc_jobs/replacements), add that pair: medium confidence, its own check before it can post. Amazon data comes
    from the SP-API catalog (title) and the daily run's Keepa refresh (prices); the QVC side is copied from the wrong pair."""
    import sp_restrictions as spr
    import qvc_check as QC
    try:
        reps = (C.hub("GET", "/api/engine/docs/qvc_jobs/replacements").get("data") or {}).get("items") or []
    except Exception:  # noqa: BLE001
        return 0
    if not reps:
        return 0
    cat = {(r["asin"], r["product_id"]): r for r in C.hub_catalog_store("QVC")}
    out, left = [], []
    for x in reps:
        if (x["asin"], x["product_id"]) in cat:
            continue   # already there
        t = cat.get((x["replaces"], x["product_id"]))
        if not t:
            left.append(x)
            continue
        title = ((QC.sp_item(x["asin"]).get("summaries") or [{}])[0]).get("itemName")
        if not title:
            left.append(x)
            continue
        ex = {k: v for k, v in (t.get("extra") or {}).items() if k in ("qvc_item", "qvc_units", "qvc_set", "qvc_share", "sh", "sh_unknown")}
        ex.update({"pack_qty": QM.amazon_units(title), "replaces": x["replaces"], "check_why": ["named by the check as the right ASIN"]})
        row = {k: t.get(k) for k in ("product_id", "sku_id", "sephora_name", "sephora_url", "price_lo", "price_hi", "sale_price",
                                     "on_sale", "store", "brand")}
        row.update({"asin": x["asin"], "amazon_title": title, "confidence": "medium", "active": True, "extra": ex,
                    "match_reason": f"named by the photo / verify check ({x['at']}) as the right ASIN; {x['replaces']} was wrong",
                    "sellable": spr.check(x["asin"]).get("status"), "buybox": None, "fba_low": None, "roi_now": None})
        why = QM.gate(row["sephora_name"], title, "high", bool(ex.get("qvc_set")), None, ex["pack_qty"])
        if why:
            row["active"] = False
            ex["qvc_gate"] = why
        out.append(row)
    if out and not dry_run:
        C.log("replacement pairs:", len(out), C.hub_upsert_catalog(out))
        C.hub("PUT", "/api/engine/docs/qvc_jobs/replacements", {"items": left, "at": str(C.today())})
    return len(out)


PAGE_TEXT = {}   # QVC item -> product page contents + description (read pages only)


def qvc_size_text(name, includes=None, page=""):
    """The text QVC sizes are read from: the Includes list when it states a size, else the name and the page text."""
    it = " ; ".join(includes or [])
    if it and (QM.sizes(it)["oz"] or QM.sizes(it)["g"]):
        return it
    return " ; ".join(x for x in (name or "", page or "") if x)


def requalify(row, sh):
    """Add S&H to the cost and recompute ROI and watch price (build.py priced the item alone)."""
    if row["extra"].get("qvc_set") and not row["extra"].get("qvc_share"):
        row["roi_now"] = row["roi_avg90"] = row["watch_price"] = None   # one piece's share of a mixed set isn't known
        return
    pq = row["extra"].get("pack_qty") or 1
    full = row.get("price_hi") or row.get("price_lo")
    price = row["sale_price"] if row.get("on_sale") and row.get("sale_price") else full
    if not price:
        return
    frac = row["extra"].get("qvc_share") or 1 / (row["extra"].get("qvc_units") or 1)
    cost = round((price + sh) * frac * pq, 2)
    cost_full = round((full + sh) * frac * pq, 2) if full else None
    ref = C.referral_frac(row.get("referral_pct"), row.get("buybox") or row.get("fba_low"))
    fee = row.get("fba_fee")
    rev = row.get("buybox") or row.get("fba_low")
    row["extra"]["cost"] = cost
    row["roi_now"] = C.roi(cost, rev, ref, fee)
    row["roi_avg90"] = C.roi(cost, row.get("bb_avg90"), ref, fee) if row.get("bb_avg90") else None
    row["watch_price"] = C.watch_price(cost_full, ref, fee) if cost_full else None
    # QVC size not known yet (not in the name, product page not read or silent): no catalog ROI until it is (Lead DB
    # review round 2/3, Dec 9, 2026: Westmore A647342 was priced on 6.8 and 7 oz ASINs). The daily run queues the read.
    item = str(row.get("product_id") or "").split(":", 1)[-1]
    am = QM.sizes(row.get("amazon_title") or "")
    unit = "oz" if am["oz"] else "g" if am["g"] else None
    ex = row["extra"]
    q = QM.sizes(qvc_size_text(row.get("sephora_name"), ex.get("qvc_includes"), PAGE_TEXT.get(item, "")))
    ex.pop("qvc_size", None)
    ex.pop("roi_if_size_ok", None)
    if not unit or not q[unit]:
        ex["qvc_size"] = ("Amazon size not in its title" if not unit else
                          "QVC size not on its product page" if item in PAGE_TEXT else "QVC size unread")
        ex["roi_if_size_ok"] = row["roi_now"]
        row["roi_now"] = row["roi_avg90"] = row["watch_price"] = None


def _same_core(t1, t2, brand):
    w1, w2 = core_words(t1, brand), core_words(t2, brand)
    return bool(w1 and w2 and len(w1 & w2) / len(w1 | w2) >= 0.5)


def better_pairs(rows):
    """A bigger QVC item on a smaller Amazon listing can fill it, but a listing with the QVC size comes first (Nick,
    Dec 10, 2026). When the same QVC item has an active pair whose size agrees (or a full-size pair while this listing
    is a mini / travel size), this smaller listing is blocked and names the better pair; otherwise it stays with a
    note. A QVC item smaller than the Amazon unit is left to the gate and the photo check."""
    by = collections.defaultdict(list)
    for r in rows:
        if r.get("active", True) and not str(r.get("match_reason") or "").startswith("Nick lead"):
            by[r["product_id"]].append(r)
    n = 0
    for item, rs in by.items():
        for r in rs:
            ex = r.get("extra") or {}
            qt = qvc_size_text(r.get("sephora_name"), ex.get("qvc_includes"))
            a = QM.no_gift(r.get("amazon_title"))
            pq = ex.get("pack_qty") or 1
            qs, as_ = QM.sizes(qt), QM.sizes(a)
            k = "oz" if qs["oz"] and as_["oz"] else "g" if qs["g"] and as_["g"] else None
            small_a = bool(QM.SMALL.search(a)) and not QM.SMALL.search(r.get("sephora_name") or "")
            bigger = small_a or (k and QM.size_off(qt, a, pq) and max(qs[k]) > as_[k][0] / max(pq, 1) * 1.035)
            if not bigger:
                continue
            best = None
            for o in rs:
                if o is r:
                    continue
                ot = QM.no_gift(o.get("amazon_title"))
                if QM.size_off(qt, ot, (o.get("extra") or {}).get("pack_qty") or 1) is False or \
                        (small_a and not QM.SMALL.search(ot) and _same_core(ot, a, r.get("brand") or "")):
                    best = o
                    break
            if best:
                r["active"] = False
                ex["qvc_gate"] = f"a listing with the QVC size is paired ({best['asin']}): that pair is the better one"
                n += 1
            else:
                ex["size_note"] = "QVC item is bigger than the Amazon unit; no same-size listing paired"
    return n


def recheck_contents(dry_run=False):
    """Pairs held or blocked only because the item name didn't settle what's in the item (set pieces, mini vs full, piece
    count, size) are decided again once the product page's Includes list is read (Nick, Dec 9, 2026). Updates only
    units, set flags, the gate and active; a pair that now passes comes back at medium so the photo check decides.
    Nick's lead pairs and pairs a check or Nick already decided are left alone. Returns (reopened, closed, updated)."""
    cat = [r for r in C.hub_catalog_store("QVC") if not str(r.get("match_reason") or "").startswith("Nick lead")]
    todo = []
    for r in cat:
        ex = r.get("extra") or {}
        why = ex.get("qvc_gate") if not r.get("active", True) else (ex.get("set_hold") or ex.get("qvc_size") or "")
        if not why or not CONTENTS_WHY.search(str(why)) or ex.get("photo_check") or r.get("match_ok") is not None:
            continue
        todo.append(r)
    if not todo:
        return 0, 0, 0
    reads = qvc_reads(sorted({r["product_id"].split(":", 1)[1] for r in todo}))
    out, reopened, closed = [], 0, 0
    for r in todo:
        item = r["product_id"].split(":", 1)[1]
        inc = ((reads.get(item) or {}).get("data") or {}).get("includes") or []
        ex = dict(r.get("extra") or {})
        if not inc or ex.get("qvc_includes") == inc and ex.get("contents_rechecked"):
            continue
        uu = units_from_includes(inc, r.get("brand") or "")
        if not uu:
            continue
        u, mixed = uu
        ex.update({"qvc_includes": inc, "qvc_units": u, "contents_rechecked": str(C.today())})
        if mixed:
            ex["qvc_set"] = True
        else:
            for k in ("qvc_set", "set_hold", "qvc_share", "set_split", "set_pieces"):
                ex.pop(k, None)
        if mixed and len({(x["core"], x["size"]) for x in include_pieces(inc, r.get("brand") or "")}) >= 2:
            ex.pop("set_hold", None)   # pieces now known; the next build prices the set (share_sets)
        why = QM.gate(r.get("sephora_name"), r.get("amazon_title"), r.get("confidence"), bool(mixed), inc,
                      ex.get("pack_qty") or 1)
        was_active = r.get("active", True)
        if why:
            ex["qvc_gate"] = f"{why} (from the Includes list, {C.today()})"
            active = False
            closed += was_active
        else:
            ex.pop("qvc_gate", None)
            active = r.get("confidence") != "low"
            reopened += (not was_active) and active
        row = {"asin": r["asin"], "product_id": r["product_id"], "active": active, "extra": ex}
        if active and not was_active and r.get("confidence") == "high":
            row["confidence"] = "medium"   # the photo check decides before it's posted
        out.append(row)
    if out and not dry_run:
        C.log("contents recheck:", C.hub_upsert_catalog(out))
    return reopened, closed, len(out)


def regate_blocked(dry_run=False, only=None):
    """Run the current gate again on every blocked QVC pair (Nick's block review, Dec 10, 2026). Pairs blocked by a
    gate rule are decided again from their stored names, the brand page read (sold sizes, bundles) and the Includes
    list; a pair that now passes comes back (high becomes medium, so the photo check decides). Pairs off for other
    reasons (not made by the latest build, listing dead, Nick's marks) are left alone. Returns ({old rule: back}, rows)."""
    cfg = {b["name"]: b for b in json.load(open(os.path.join(HERE, "brands.json")))["brands"]}
    cat = C.hub_catalog_store("QVC")
    skip = re.compile(r"not made by the latest build|listing dead|Nick", re.I)
    todo = [r for r in cat if not r.get("active", True) and (r.get("extra") or {}).get("qvc_gate")
            and not skip.search(str(r["extra"]["qvc_gate"])) and r.get("match_ok") is not False
            and not str(r.get("match_reason") or "").startswith("Nick lead")
            and (only is None or (r["asin"], r["product_id"]) in only)]
    slugs = {(cfg.get(r["brand"]) or {}).get("slug") for r in todo} - {None}
    breads = qvc_reads(["brand:" + s for s in slugs])
    prods_by = {}
    for s in slugs:
        rd = breads.get("brand:" + s)
        if rd and rd["data"].get("items"):
            rd["brand"] = next(n for n, b in cfg.items() if b["slug"] == s)
            prods_by[rd["brand"]] = products_file(s, rd)
    preads = qvc_reads(sorted({r["product_id"].split(":", 1)[1] for r in todo}))
    back, changed = collections.Counter(), []
    for r in todo:
        row = {k: v for k, v in r.items()}
        row["extra"] = dict(r.get("extra") or {})
        old = re.sub(r"\s*[:(].*", "", row["extra"]["qvc_gate"])[:70]
        prods = prods_by.get(r["brand"]) or []
        p = next((x for x in prods if x["productId"] == r["product_id"]), None)
        inc = ((preads.get(r["product_id"].split(":", 1)[1]) or {}).get("data") or {}).get("includes") or []
        uu = (units_from_includes(inc, r["brand"]) if inc else None) or units_of(r.get("sephora_name"))
        row["extra"]["qvc_units"] = uu[0]
        if uu[1]:
            row["extra"]["qvc_set"] = True
        else:
            row["extra"].pop("qvc_set", None)
        if inc:
            row["extra"]["qvc_includes"] = inc
        decide(row, p, prods, r["brand"], uu[1], inc)
        if row["active"]:
            back[old] += 1
            row["extra"]["regated"] = f"{C.today()}: was '{row['extra'].get('qvc_gate_was') or r['extra']['qvc_gate']}'"
            row["extra"]["qvc_gate_was"] = r["extra"]["qvc_gate"]
        changed.append(row)
    # the better-pair rule needs every active pair of the item
    act = collections.defaultdict(list)
    for r in cat:
        if r.get("active", True):
            act[r["product_id"]].append(r)
    for row in changed:
        if row["active"]:
            act[row["product_id"]].append(row)
    for item, rs in act.items():
        if any(x in changed for x in rs):
            before = {id(x): x.get("active", True) for x in rs}
            better_pairs(rs)
            for x in rs:
                if x in changed and before[id(x)] and not x["active"]:
                    back[re.sub(r"\s*[:(].*", "", x["extra"]["qvc_gate_was"])[:70]] -= 1
    out = [{"asin": x["asin"], "product_id": x["product_id"], "active": x["active"], "confidence": x.get("confidence"),
            "extra": x["extra"]} for x in changed if x["active"] or x["extra"].get("qvc_gate") != (dict(next(
                c for c in todo if c is not None and c["asin"] == x["asin"] and c["product_id"] == x["product_id"]).get("extra") or {})).get("qvc_gate")]
    if out and not dry_run:
        C.log("regate:", C.hub_upsert_catalog(out))
    return back, out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--brands", default="", help="slugs (comma-separated); default: open brands, Nick's first")
    ap.add_argument("--max-tokens", type=int, default=3000)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--new-only", action="store_true", help="daily routine: open brands whose page shows items the matcher hasn't seen; posts only pairs the Hub doesn't have")
    a = ap.parse_args()
    C.need_env("ENGINE_KEY", "KEEPA_KEY", "SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET", "SPAPI_REFRESH_TOKEN")
    cfg = json.load(open(os.path.join(HERE, "brands.json")))
    want = [s for s in a.brands.split(",") if s]
    brands = [b for b in cfg["brands"] if (b["slug"] in want if want else b["status"] == "open")]
    have_keys = set()
    seen_path = os.path.join(QCAT, "seen_items.json")
    seen = json.load(open(seen_path)) if os.path.exists(seen_path) else {}
    if a.new_only:
        have_keys = {(r["asin"], r["product_id"]) for r in C.hub_catalog_store("QVC")}
    brands = [b for b in brands if b["slug"] not in skip_brands()]
    brands.sort(key=lambda b: -(b.get("nick_qvc") or {}).get("spend", 0))
    reads = qvc_reads(["brand:" + b["slug"] for b in brands])
    used, summary, all_rows = 0, [], []
    leads = nick_qvc_leads()
    try:
        nrep = add_replacements(a.dry_run)
        if nrep:
            C.log("right ASINs added for pairs the check called wrong:", nrep)
    except Exception as e:  # noqa: BLE001
        C.log("replacements failed:", repr(e)[:200])
    try:
        rc = recheck_contents(a.dry_run)
        if rc[2]:
            C.log("pairs decided again from QVC Includes lists (reopened, closed, updated):", rc)
    except Exception as e:  # noqa: BLE001
        C.log("contents recheck failed:", repr(e)[:200])
    for b in brands:
        rd = reads.get("brand:" + b["slug"])
        if not rd or not rd["data"].get("items"):
            summary.append((b["name"], "brand page not read yet"))
            continue
        rd["brand"] = b["name"]
        now_items = {it["item"] for it in rd["data"]["items"]}
        if a.new_only and now_items <= set(seen.get(b["slug"], [])):
            summary.append((b["name"], "no new QVC items"))
            continue
        prods = products_file(b["slug"], rd)
        src, t = keepa_for(b, a.max_tokens - used)
        used += t
        if not src:
            summary.append((b["name"], "Keepa budget used up; next run"))
            continue
        items = [p["skuId"] for p in prods]
        pr = qvc_reads(items)
        for i_, v_ in pr.items():
            d_ = v_.get("data") or {}
            if not d_.get("blocked"):
                PAGE_TEXT[i_] = " ; ".join(list(d_.get("contents") or []) + [d_.get("desc") or ""])
        for p_ in prods:   # Includes list first: piece count, mini vs full, set pieces (Nick, Dec 9, 2026)
            inc_ = (((pr.get(p_["skuId"]) or {}).get("data") or {}).get("includes")) or []
            if inc_:
                uu = units_from_includes(inc_, b["name"])
                if uu:
                    p_["qvc"]["units"] = uu
                p_["qvc"]["includes"] = inc_
        sh = {i: pr[i]["data"].get("sh") if not pr[i]["data"].get("free_sh") else 0.0 for i in pr if pr[i]["data"].get("sh") is not None or pr[i]["data"].get("free_sh")}
        rows, r = build_brand(b, prods, sh)
        nx = expand_multiples(b, prods, rows, sh)
        nl = add_lead_pairs(b, prods, rows, leads, sh)
        for x in rows:   # size outside 3.5% after duo copies and leads: the check decides, except on multi-unit items
            ex_ = x.get("extra") or {}
            if not x.get("active", True) or str(x.get("match_reason") or "").startswith("Nick lead") or ex_.get("bundle"):
                continue
            so_ = QM.size_off(qvc_size_text(x.get("sephora_name"), ex_.get("qvc_includes"), PAGE_TEXT.get(x["product_id"].split(":", 1)[1], "")),
                              x.get("amazon_title"), ex_.get("pack_qty") or 1)
            if not so_:
                continue
            # a title size never blocks, multi-unit items too (Westmore: title 7 fl oz, label 3.4 fl oz; Nick, Dec 10):
            # the photo check reads the Amazon label
            x["confidence"] = "medium" if x.get("confidence") == "high" else x.get("confidence")
            ex_["check_why"] = list(dict.fromkeys(list(ex_.get("check_why") or []) + [so_]))
        better_pairs(rows)
        ns = share_sets(rows, b["name"])
        for x in rows:
            if (x.get("extra") or {}).get("set_split"):
                requalify(x, sh.get(x["product_id"].split(":", 1)[1]) or 0.0)
        if a.new_only:   # only pairs the Hub doesn't have: never overwrite a pair's checks, marks or sold-out state
            rows = [x for x in rows if (x["asin"], x["product_id"]) not in have_keys and x.get("active", True)]
            nl = sum(1 for x in rows if str(x.get("match_reason") or "").startswith("Nick lead"))
        seen[b["slug"]] = sorted(now_items | set(seen.get(b["slug"], [])))
        all_rows += rows
        conf = {}
        for x in rows:
            conf[x.get("confidence")] = conf.get(x.get("confidence"), 0) + 1
        summary.append((b["name"], f"{len(prods)} QVC products, {len(r['matches'])} ASINs matched, {len(rows)} pairs {conf}, {nx} duo/trio copies, {ns} set pieces split-priced, {nl} from Nick's leads (Amazon: {src})"))
        C.log(b["name"], summary[-1][1])
    empty = sorted({r["asin"] for r in all_rows if not r.get("amazon_title")})
    if empty:   # titles the brand pull lacks: the Keepa recorder (no tokens)
        try:
            got = {}
            for i in range(0, len(empty), 50):
                got.update(C.hub("POST", "/api/engine/keepa/latest", {"asins": empty[i:i + 50], "max_age_hours": 24 * 180},
                                 timeout=300).get("products") or {})
            for r in all_rows:
                if not r.get("amazon_title") and (got.get(r["asin"]) or {}).get("title"):
                    r["amazon_title"] = got[r["asin"]]["title"]
        except Exception as e:  # noqa: BLE001
            C.log("titles from the Keepa recorder failed:", repr(e)[:200])
    C.save_json("qvc_build_rows.json", all_rows)
    if not a.dry_run and not a.new_only and all_rows:
        # a full rebuild of a brand replaces its pairs: Hub pairs of the rebuilt brands that this build no longer makes
        # are set inactive (never deleted). Round 5 review: stale copies from earlier builds were still active.
        built_brands = {r["brand"] for r in all_rows}
        made = {(r["asin"], r["product_id"]) for r in all_rows}
        stale = []
        for r in C.hub_catalog_store("QVC"):
            if r["brand"] in built_brands and r.get("active") and (r["asin"], r["product_id"]) not in made:
                ex = dict(r.get("extra") or {})
                ex["qvc_gate"] = f"not made by the latest build ({C.today()})"
                stale.append({"asin": r["asin"], "product_id": r["product_id"], "active": False, "extra": ex})
        if stale:
            C.log("stale pairs set inactive:", len(stale), C.hub_upsert_catalog(stale))
    if not a.dry_run:
        if all_rows:
            C.log("Hub:", C.hub_upsert_catalog(all_rows))
        os.makedirs(QCAT, exist_ok=True)
        json.dump(seen, open(seen_path, "w"))
    L = [f"# QVC catalog build ({C.today()})", "", f"- Keepa tokens used: {used}; pairs: {len(all_rows)}" + (" (dry run, nothing posted)" if a.dry_run else ""), ""]
    L += [f"- {n}: {s}" for n, s in summary]
    os.makedirs(QCAT, exist_ok=True)
    open(os.path.join(QCAT, "build_summary.md"), "w").write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
