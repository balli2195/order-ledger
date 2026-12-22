#!/usr/bin/env python3
"""Daily QVC -> Amazon lead job (Dec 9, 2026). Posts QVC suggestions to the Lead DB (store QVC) for Nick to review.

Runs after the morning Chrome read of QVC (qvc_reader.js on the old MacBook: brand pages of the open brands, product pages
for S&H). Same rules as the Sephora daily run (jobs/sephora/daily_watch.py); what differs is the store side:

 1. Pairs: the Hub catalog with store QVC (qvc_build.py), active, sellable open, not marked wrong, listing alive.
 2. QVC price today: the latest brand-page read (<= 2 days old). An item missing from its brand page is not posted.
    cost = (today's price x Amazon pack) + S&H (Nick, Dec 9, 2026: QVC charges shipping). S&H comes from the product page
    read; a pair whose S&H hasn't been read is held and its product page goes on the reader's list (Hub doc
    reader/qvc_todo). QVC's Easy Pay is installments, not a discount; codes aren't applied (they exclude S&H and vary).
 3. Amazon: the Keepa recorder's latest pull (no tokens); pairs it hasn't pulled get a Keepa refresh within --max-tokens.
 4. ROI prefilter >= 15% (today's Buy Box, else lowest FBA, else the 90-day average Buy Box); SP-API live offers
    re-check; live Listing Restrictions check (only open listings are posted).
 5. Rank rule and size-free filters of daily_watch: rank_rule (no rank and no sales estimate fails; under 50% ROI needs a
    30-day rank under 300k), recent decisions (21 days, unless cheaper now), out of stock at QVC.
 6. Match-check gate: posted only when Nick marked the pair OK, the pair came from Nick's own QVC lead, or the match check
    passed it (extra.verified / extra.screened). Unchecked profitable pairs go to Hub doc qvc_jobs/check_queue.
 7. Lead Score (pred ROI >= 10% posts; unscored when scoring fails), slow-seller rule (Slow sellers tab).
 8. Post candidates; re-price or expire the open QVC candidates; write daily_summary.md.

  python3 -I qvc_daily.py [--dry-run] [--max-tokens 1500] [--no-score]
Env: ENGINE_KEY, KEEPA_KEY, SPAPI_CLIENT_ID, SPAPI_CLIENT_SECRET, SPAPI_REFRESH_TOKEN (never printed).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SEPH = os.path.join(HERE, "..", "sephora")
sys.path[:0] = [SEPH, os.path.join(SEPH, "catalog")]
import common as C  # noqa: E402
import slow_seller  # noqa: E402
from daily_watch import rank_rule, flags_of, COLLECTOR_MAX_HOURS, COLLECTOR_HOURS  # noqa: E402
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import qvc_match as QM  # noqa: E402
_env = {k: os.environ.get(k) for k in ("SEPH_DATA", "SEPH_STATE")}
from qvc_build import share_of_one, skip_brands  # noqa: E402
for _k, _v in _env.items():   # qvc_build points the Sephora modules at its own folder; this job keeps the shared one
    os.environ.pop(_k, None) if _v is None else os.environ.__setitem__(_k, _v)

PREFILTER, CAND_MIN, DECIDED_DAYS, READ_MAX_DAYS = 0.15, 0.10, 21, 2
GONE_DAYS = 14   # Nick, Dec 9, 2026 (option 1): sold out or off its brand page this long -> pair set inactive, never deleted
STORE = "QVC"


def hub_rows(path, key, **params):
    rows, off = [], 0
    while True:
        d = C.hub("GET", path, params={**params, "limit": 1000, "offset": off}, timeout=300)
        rows += d.get(key) or []
        if d.get("next_offset") is None:
            return rows
        off = d["next_offset"]


def qvc_reads(ids):
    out = {}
    for i in range(0, len(ids), 50):
        out.update({r["id"]: r for r in C.hub("GET", "/api/engine/qvc-pages", params={"ids": ",".join(ids[i:i + 50])})["rows"]})
    return out


def age_days(ts):
    try:
        return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))).total_seconds() / 86400
    except Exception:  # noqa: BLE001
        return 99


NOT_BUYABLE = re.compile(r"^\s*(waitlist|sold out|out of stock|coming soon)", re.I)


def shade_not_buyable(title, shade_stock, picked=None):
    """Why the QVC shade this Amazon listing needs can't be bought today, else None (Dec 11, 2026: four waitlisted shades
    were priced while only one other shade was in stock). The shade is the one the photo check picked, else the longest
    QVC shade name in the Amazon title. An unread status (None) never holds a pair."""
    stock = {k: v for k, v in (shade_stock or {}).items() if k}
    low = {k.lower().strip(): k for k in stock}
    if picked and picked.lower().strip() in low:
        names = [low[picked.lower().strip()]]
    else:
        t = (title or "").lower()
        hit = [x for x in stock if re.search(r"(?<!\w)" + re.escape(x.lower().strip()) + r"(?!\w)", t)]
        names = [x for x in hit if not any(x != y and x.lower() in y.lower() for y in hit)]   # "Rich" inside "Rich Radiance"
    if names and all(NOT_BUYABLE.search(stock[x] or "") for x in names):
        return "shade not in stock at QVC: " + ", ".join(f"{x} ({stock[x]})" for x in names)
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-tokens", type=int, default=1500)
    ap.add_argument("--no-score", action="store_true")
    a = ap.parse_args()
    C.need_env("ENGINE_KEY", "KEEPA_KEY", "SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET", "SPAPI_REFRESH_TOKEN")
    t0, day = time.time(), C.today()
    out = f"qvc/out/{day.isoformat()}"
    os.makedirs(os.path.join(C.DATA, out), exist_ok=True)
    problems, counts = [], {}
    brands_cfg = {b["name"]: b for b in json.load(open(os.path.join(HERE, "brands.json")))["brands"]}

    # ---- 1. pairs
    cat = hub_rows("/api/engine/sephora/catalog", "rows", store=STORE)
    pairs = [r for r in cat if r["active"] and r.get("sellable") == "open" and r.get("match_ok") is not False
             and not (r.get("extra") or {}).get("listing_dead")]
    C.log(f"QVC catalog: {len(cat)} pairs, {len(pairs)} watched")
    open_cands = C.hub("GET", "/api/engine/sephora/candidates", params={"status": "new", "store": STORE}).get("candidates") or []

    # ---- 2. QVC prices (brand reads) and S&H (product reads)
    slugs = sorted({(brands_cfg.get(r["brand"]) or {}).get("slug") for r in cat} - {None})   # all pairs: retired ones may come back
    breads = qvc_reads(["brand:" + s for s in slugs])
    today_px, stale_brands, skipped = {}, [], skip_brands()
    for s in slugs:
        rd = breads.get("brand:" + s)
        if not rd or age_days(rd["read_at"]) > READ_MAX_DAYS:
            if s not in skipped:
                stale_brands.append(s)
            continue
        for it in rd["data"].get("items") or []:
            today_px[it["item"]] = it
    if stale_brands:
        problems.append(f"{len(stale_brands)} brand pages not read in {READ_MAX_DAYS} days (their pairs aren't priced): {', '.join(stale_brands[:10])}")
    items = sorted({r["product_id"].split(":", 1)[1] for r in cat})
    preads = qvc_reads(items)

    def sh_of(item):
        p = preads.get(item)
        if not p:
            return None
        d = p["data"]
        return 0.0 if d.get("free_sh") else d.get("sh")

    def size_why(r):
        """None when the QVC size agrees with the Amazon size; else why the pair is held (Lead DB review, Dec 9, 2026:
        a QVC name without a size skipped the size check). QVC sizes: the item name, then the product page read
        (contents, description); reads are kept in the Hub, so an item is read once."""
        item = r["product_id"].split(":", 1)[1]
        pr = (preads.get(item) or {}).get("data") or {}
        inc = pr.get("includes") or (r.get("extra") or {}).get("qvc_includes") or []
        it = " ; ".join(inc)   # the Includes list comes first (Nick, Dec 9, 2026); the name and page text without it
        q = QM.sizes(it if it and (QM.sizes(it)["oz"] or QM.sizes(it)["g"]) else
                     " ; ".join([r.get("sephora_name") or ""] + list(pr.get("contents") or []) + [pr.get("desc") or ""]))
        am = QM.sizes(r.get("amazon_title") or "")
        unit = "oz" if am["oz"] else "g" if am["g"] else None
        if not unit:
            return "Amazon size not in its title"
        if not q[unit]:
            return "QVC size not on its product page" if pr else "QVC size unread"
        pq = int(C.fnum((r.get("extra") or {}).get("pack_qty")) or 1)
        a0 = am[unit][0]
        if any(abs(v - x) / max(v, x) <= 0.035 for x in q[unit] for v in (a0, a0 / pq)):
            return None
        if any(str(w).startswith("size differs") for w in (r.get("extra") or {}).get("check_why") or []) \
                or (r.get("extra") or {}).get("bundle"):
            return None   # one difference: the check decides (reformulated / one-size products; MATCHING_PRINCIPLES.md)
        return f"size differs: QVC {', '.join(f'{x:.2f}' for x in q[unit])} {unit}, Amazon {a0:.2f} {unit}"

    def qvc_price(r, sh_default=None, skip_size=False):
        """(cost, full, label, item) for one Amazon unit, or (None, why). sh_default prices a pair whose S&H isn't read
        (0 = the best case, to tell whether its product page is worth reading)."""
        bun = (r.get("extra") or {}).get("bundle")
        if bun:   # an Amazon set of QVC singles: one of each, prices (and each item's S&H) added (MATCHING_PRINCIPLES.md)
            tot = [0.0, 0.0]
            labs = []
            for b_ in bun:
                rr = {**r, "product_id": "qvc:" + b_["item"], "extra": {}}
                pp, why_ = qvc_price(rr, sh_default, skip_size=True)
                if not pp:
                    return None, f"bundle piece {b_['item']}: {why_}"
                tot[0] += pp[0]; tot[1] += pp[1]
                labs.append(f"{b_['name'][:40]} ({pp[2]})")
            item = r["product_id"].split(":", 1)[1]
            return (round(tot[0], 2), round(tot[1], 2), "bundle, one of each: " + "; ".join(labs), item), None
        item = r["product_id"].split(":", 1)[1]
        it = today_px.get(item)
        if not it or not it.get("price"):
            return None, "not on its QVC brand page today"
        if (preads.get(item) or {}).get("data", {}).get("oos"):
            # QVC's "SOLD OUT / We're sorry, the item is no longer available" page (no S&H on it): checked first, so a
            # sold-out item isn't held as "S&H not read" and re-queued every day (Nick, Dec 9, 2026, A455165)
            return None, "sold out at QVC"
        sh = sh_of(item)
        if sh is None:
            if sh_default is None:
                return None, "S&H not read yet"
            sh = sh_default
        if not skip_size:
            zw = size_why(r)
            if zw:
                return None, zw
            pd_ = ((preads.get(item) or {}).get("data") or {})
            # only reads with the swatch parser (shade_stock); older reads hold QVC's site menu, not shades
            shades = [x for x in (pd_.get("shades") or []) if x] if pd_.get("shade_stock") else []
            if shades and len(shades) > 1:
                # the item's shade list is read: an Amazon listing must name one of its shades (Lead DB round 4)
                t = (r.get("amazon_title") or "").lower()
                if not any(re.search(r"\b" + re.escape(x.lower()) + r"\b", t) for x in shades):
                    return None, "shade not sold at QVC"
            nb = shade_not_buyable(r.get("amazon_title"), pd_.get("shade_stock"),
                                   ((r.get("extra") or {}).get("photo_check") or {}).get("qvc_shade"))
            if nb:
                return None, nb
        ex = r.get("extra") or {}
        pq = int(C.fnum(ex.get("pack_qty")) or 1)
        price, was = it["price"], it.get("was")
        full = was if was and was > price else price
        # one QVC item = qvc_units Amazon units (a duo of one product = 2); a set of different pieces needs its price
        # share (extra.qvc_share, the fraction of the item's cost this listing takes) or it isn't priced
        u, share, same = share_of_one(ex, ((preads.get(item) or {}).get("data") or {}).get("includes") or ex.get("qvc_includes"), r.get("brand") or "")
        if ex.get("qvc_set") and not same and not share and r.get("match_ok") is not True:
            return None, ("QVC set of different pieces: set contents unread" if ex.get("set_hold")
                          else "QVC set of different pieces: price share of this piece not set")
        frac = share if share else 1 / u
        lab = (f"QVC ${price:.2f}" + (f" (was ${was:.2f})" if was and was > price else "")
               + (f" + S&H ${sh:.2f}" if sh else " + free S&H")
               + (f", {share * 100:.0f}% share of the set" if share else f", 1 of {u}" if u > 1 else "")
               + (f", x{pq} (Amazon {pq}-pack)" if pq > 1 else "")
               + ("; set of different pieces priced as one buy, pieces: " + ", ".join(
                   f"https://www.amazon.com/dp/{x['asin']} (Buy Box ${x.get('buybox') or 0:.2f})" for x in ex["set_pieces"])
                  if ex.get("set_split") and ex.get("set_pieces") and not same else ""))
        return (round((price + sh) * frac * pq, 2), round((full + sh) * frac * pq, 2), lab, item), None

    # ---- 3. Amazon prices: Keepa recorder, then own Keepa pulls
    asins = list(dict.fromkeys(r["asin"] for r in pairs))
    must_fresh = {o["asin"] for o in open_cands}
    kc = C.load_json(f"qvc/state/keepa_{day.isoformat()}.json", {}) or {}
    import keepa_pull as kp
    need = [x for x in asins if x not in kc]
    for i in range(0, len(need), 50):
        try:
            got = C.hub("POST", "/api/engine/keepa/latest", {"asins": need[i:i + 50], "max_age_hours": COLLECTOR_MAX_HOURS}, timeout=300).get("products") or {}
        except Exception as e:  # noqa: BLE001
            problems.append(f"Keepa recorder read failed: {e!r}"[:300])
            break
        for k, p in got.items():
            try:
                ts = dt.datetime.fromisoformat(p["pulled_at"]).timestamp()
            except Exception:  # noqa: BLE001
                ts = time.time()
            if time.time() - ts > COLLECTOR_HOURS * 3600 and k in must_fresh:
                continue
            kc[k] = {**kp.compact(p), "_ts": ts, "_src": "collector"}
    todo = [x for x in asins if x not in kc]
    tokens, kstop = 0, None
    if todo and a.max_tokens > 0:
        got, tokens, kstop = C.keepa_products(todo, a.max_tokens, max_wait_s=900)
        kc.update({k: {**v, "_ts": time.time()} for k, v in got.items()})
    C.save_json(f"qvc/state/keepa_{day.isoformat()}.json", kc)
    counts["keepa_tokens"], counts["keepa_unpriced"] = tokens, sum(1 for x in asins if x not in kc)

    amz, meta = {}, {}
    for r in pairs:
        k = kc.get(r["asin"]) or {}
        amz[r["asin"]] = {"buybox": k.get("buybox") if k else C.fnum(r.get("buybox")),
                          "fba_low": k.get("fba_low") or C.fnum(r.get("fba_low")),
                          "bb_avg90": k.get("bb_avg90") or k.get("fba_low_avg90") or C.fnum(r.get("bb_avg90")),
                          "referral_pct": round(k["referral_pct"] / 100, 4) if k.get("referral_pct") else C.fnum(r.get("referral_pct")),
                          "fba_fee": k["fba_fee"] if k.get("fba_fee") is not None else C.fnum(r.get("fba_fee"))}
        ex = r.get("extra") or {}
        meta[r["asin"]] = {"monthly_sold": k.get("monthlySold") if k else r.get("monthly_sold"),
                           "sales_rank": k.get("salesRank") if k else ex.get("sales_rank"),
                           "offers_fba": k.get("offers_fba") if k else r.get("offers_fba"),
                           "amazon_on": k.get("amazon_on") if k else r.get("amazon_on"),
                           "rank_avg30": k.get("rank_avg30") if k else ex.get("rank_avg30")}

    def econ(r, p):
        A = amz[r["asin"]]
        cost, full, lab, item = p
        rev = A["buybox"] or A["fba_low"]
        ref = C.referral_frac(A["referral_pct"], rev or A["bb_avg90"])
        now = C.roi(cost, rev, ref, A["fba_fee"]) if rev else None
        avg = C.roi(cost, A["bb_avg90"], ref, A["fba_fee"]) if A["bb_avg90"] else None
        return {"cost": cost, "label": lab, "item": item, "roi_now": now, "roi_avg90": avg,
                "q": now if now is not None else avg}

    # ---- 4. prefilter, live offers, live restrictions
    held = {"not_priced": [], "no_sh": [], "oos": [], "set": [], "size": [], "shade": [], "shade_oos": []}
    pre = []
    for r in pairs:
        p, why = qvc_price(r)
        if not p:
            held["shade_oos" if why.startswith("shade not in stock") else "no_sh" if why.startswith("S&H") else "oos" if "sold out" in why else "set" if "set of" in why
                 else "shade" if "shade" in why else "size" if "size" in why else "not_priced"].append((r, why))
            continue
        e = econ(r, p)
        if e["q"] is not None and e["q"] >= PREFILTER:
            pre.append((r, p))
    C.log(f"prefilter ROI >= 15%: {len(pre)} pairs; held: S&H unread {len(held['no_sh'])}, not on brand page {len(held['not_priced'])}, sold out {len(held['oos'])}")
    import sp_offers
    import sp_restrictions as spr
    live = sp_offers.offers(list(dict.fromkeys(r["asin"] for r, _ in pre))) if pre else {}
    passed, dead, gated = [], [], {}
    for r, p in pre:
        lv = live.get(r["asin"]) or {}
        if lv.get("invalid"):
            dead.append(r)
            continue
        if lv and lv.get("status") in (None, 200):
            if lv.get("buybox"):
                amz[r["asin"]]["buybox"] = lv["buybox"]
            if lv.get("fba_low"):
                amz[r["asin"]]["fba_low"] = lv["fba_low"]
            meta[r["asin"]]["offers_fba"] = lv.get("offers_fba", meta[r["asin"]]["offers_fba"])
        e = econ(r, p)
        if e["q"] is None or e["q"] < PREFILTER:
            continue
        if r["asin"] not in gated:
            gated[r["asin"]] = spr.check(r["asin"]).get("status")
        if gated[r["asin"]] != "open":
            continue
        passed.append((e["q"], r, e))
    # one pair per ASIN: Nick's OK / his lead first, then confidence, then ROI
    rank = {"high": 0, "medium": 1, "low": 2}
    best = {}
    for q, r, e in passed:
        k = (r.get("match_ok") is not True, not str(r.get("match_reason") or "").startswith("Nick lead"), rank.get(r.get("confidence"), 3), -q)
        if r["asin"] not in best or k < best[r["asin"]][0]:
            best[r["asin"]] = (k, (q, r, e))
    passed = sorted((v for _, v in best.values()), key=lambda x: -x[0])
    counts["prefilter_15"] = len(passed)
    counts["gated_today"] = sum(1 for v in gated.values() if v != "open")

    # ---- 5/6. decisions, rank rule, match-check gate
    decided = {}
    try:
        for d_ in C.hub("GET", "/api/engine/sephora/feedback", params={"since": (day - dt.timedelta(days=DECIDED_DAYS)).isoformat()}).get("decisions") or []:
            c_, prev = C.fnum(d_.get("cost")), decided.get(d_["asin"])
            if prev is None or (c_ is not None and (prev[1] is None or c_ < prev[1])):
                decided[d_["asin"]] = (d_["status"], c_)
    except Exception as e:  # noqa: BLE001
        problems.append(f"feedback read failed: {e!r}")

    def checked(r):
        # photo check gate (Nick, Dec 9, 2026): only Nick's own OK or a photo check that says "same" lets a pair post;
        # no exception for high confidence, his lead pairs or the older title-only screen
        return r.get("match_ok") is True or ((r.get("extra") or {}).get("photo_check") or {}).get("call") == "same"

    def photo_fail(r):
        pc = (r.get("extra") or {}).get("photo_check") or {}
        return f"photo check {pc['call']}: {pc.get('why') or ''}".strip() if pc.get("call") in ("different", "unsure", "unread") else None

    pool, held_rank, held_check, held_check_wrong, skipped = [], [], [], [], []
    for q, r, e in passed:
        dd = decided.get(r["asin"])
        if dd and (dd[1] is None or e["cost"] >= dd[1] - 0.01):
            skipped.append(r["asin"])
            continue
        rf = rank_rule(q, meta[r["asin"]])
        if rf:
            held_rank.append((q, r, rf))
            continue
        if r.get("match_ok") is not True and photo_fail(r):
            held_check_wrong.append((q, r, e))   # the photo check said different / unsure / QVC photo unread: Nick decides
            continue
        if not checked(r):
            held_check.append((q, r, e))
            continue
        pool.append((q, r, e))
    counts.update(held_rank=len(held_rank), held_unchecked=len(held_check), held_check_says_wrong=len(held_check_wrong),
                  skipped_recent_decision=len(skipped))

    # ---- 7. Lead Score + slow sellers
    scores = {}
    if pool and not a.no_score and not a.dry_run:
        for i in range(0, len(pool), 25):
            ch = pool[i:i + 25]
            body = {"rows": [{"asin": r["asin"], "cost": f"{e['cost']:.2f}", "url": r["sephora_url"], "date": day.isoformat()} for _, r, e in ch]}
            try:
                res = C.hub("POST", "/api/engine/sephora/score", body, timeout=900, tries=2)
                for (_, r, e), s in zip(ch, res.get("rows") or []):
                    scores[r["asin"]] = s
            except Exception as ex_:  # noqa: BLE001
                problems.append(f"Lead Score batch failed: {ex_!r}"[:300])

    def slow_of(asin, roi):
        if not slow_seller.worth_checking(meta.get(asin) or {}):
            return None
        try:
            g = C.hub("GET", "/api/engine/keepa/raw", params={"asin": asin, "max_age_hours": COLLECTOR_MAX_HOURS}, tries=2)
        except Exception:  # noqa: BLE001
            return None
        return slow_seller.reason(g["product"], roi, day) if g.get("found") else None

    cands, view = [], []
    for q, r, e in pool:
        s = scores.get(r["asin"])
        if s and s.get("ok"):
            if (s.get("pred_roi") or -9) < CAND_MIN:
                continue
            band, pred, notes, sc = s.get("band"), s.get("pred_roi"), s.get("notes"), None
        else:
            if q < CAND_MIN:
                continue
            band = pred = notes = None
            sc = "not scored" + (" (dry run)" if a.dry_run else "")
        A, m = amz[r["asin"]], meta[r["asin"]]
        rev = (f"Buy Box ${A['buybox']:.2f}" if A.get("buybox") else f"no Buy Box, lowest FBA ${A['fba_low']:.2f}" if A.get("fba_low")
               else f"no offers now, 90d avg Buy Box ${(A.get('bb_avg90') or 0):.2f}")
        bits = [e["label"], rev, f"ROI {C.pct(q)}", f"90d avg ROI {C.pct(e['roi_avg90'])}"]
        d_, thin = flags_of(A, m.get("monthly_sold"), m.get("sales_rank"), m.get("offers_fba"))
        if thin or not A.get("buybox") or not d_:
            bits.insert(0, "No competition / restock — check sales history and the price others sell at")
        if m.get("monthly_sold"):
            bits.append(f"~{m['monthly_sold']} sold/mo")
        if m.get("amazon_on"):
            bits.append("Amazon sells it")
        it = today_px.get(e["item"]) or {}
        if it.get("badges"):
            bits.append("QVC: " + "; ".join(it["badges"][:2]))
        if it.get("colors"):
            bits.insert(0, f"QVC item comes in {it['colors']} colors: pick the Amazon one")
        if sc:
            bits.append(sc)
        pc = (r.get("extra") or {}).get("photo_check") or {}
        bits.insert(0, f"Photo check: same ({pc.get('at')}): {pc.get('why')}" if pc.get("call") == "same" else "Matched by Nick")
        if pc.get("qvc_shade"):
            bits.insert(0, f"Buy QVC shade: {pc['qvc_shade']}")
        if (r.get("extra") or {}).get("special_edition"):   # never blocked, Nick decides (Dec 10, 2026)
            bits.insert(0, f"Special edition ({r['extra']['special_edition']}): Nick decides")
        if (r.get("extra") or {}).get("size_note"):
            bits.append(r["extra"]["size_note"])
        row = {"asin": r["asin"], "product_id": r["product_id"], "found_on": day.isoformat(),
               "reason": "sale" if it.get("was") else "price_watch", "cost": e["cost"], "price_basis": e["label"][:200],
               "buybox": A["buybox"] or A["fba_low"], "roi_now": q, "lead_score_band": band,
               "lead_score_pred_roi": round(pred, 4) if pred is not None else None, "lead_score_notes": notes,
               "note": ", ".join(bits)[:1000], "slow_reason": slow_of(r["asin"], q)}
        cands.append(row)
        view.append({**row, "brand": r["brand"], "qvc_name": r["sephora_name"], "amazon_title": r.get("amazon_title"),
                     "link": f"https://www.amazon.com/dp/{r['asin']}"})
    counts["posted"] = len(cands)

    # ---- 7b. sold out / gone (Nick, Dec 9, 2026, option 1): a pair whose QVC item is sold out or missing from its
    # (freshly read) brand page is checked for GONE_DAYS days, then set inactive with extra.qvc_retired. It stays in the
    # Lead DB. A retired pair whose item is back on its brand page and not sold out is switched on again. A product that
    # comes back under a new item number is matched as a new item by qvc_build.py --new-only (Nick's lead pairs relink).
    # a skipped page lists other brands' items: their prices are used while the read is fresh, but it says nothing about
    # its own brand's items (no sold-out marks from it)
    fresh_brand = {s_ for s_ in slugs if s_ not in skipped and s_ not in stale_brands and ("brand:" + s_) in breads}
    life = []
    for r in cat:
        slug = (brands_cfg.get(r["brand"]) or {}).get("slug")
        if slug not in fresh_brand:
            continue   # no fresh read of its brand page: can't tell
        item = r["product_id"].split(":", 1)[1]
        oos = bool((preads.get(item) or {}).get("data", {}).get("oos"))
        gone_why = "sold out at QVC" if oos else ("not on its QVC brand page" if item not in today_px else None)
        ex = dict(r.get("extra") or {})
        if r["active"] and gone_why:
            since = ex.get("qvc_gone_since") or day.isoformat()
            if (day - dt.date.fromisoformat(since)).days >= GONE_DAYS:
                ex["qvc_retired"] = {"date": day.isoformat(), "why": f"{gone_why} since {since}"}
                life.append({"asin": r["asin"], "product_id": r["product_id"], "active": False, "extra": ex})
            elif not ex.get("qvc_gone_since"):
                ex["qvc_gone_since"] = since
                life.append({"asin": r["asin"], "product_id": r["product_id"], "active": True, "extra": ex})
        elif r["active"] and not gone_why and ex.get("qvc_gone_since"):
            ex.pop("qvc_gone_since", None)
            life.append({"asin": r["asin"], "product_id": r["product_id"], "active": True, "extra": ex})
        elif not r["active"] and ex.get("qvc_retired") and not gone_why:
            ex.pop("qvc_retired", None); ex.pop("qvc_gone_since", None)
            ex["qvc_back"] = day.isoformat()
            life.append({"asin": r["asin"], "product_id": r["product_id"], "active": True, "extra": ex})
    counts["gone_marked"] = sum(1 for x in life if x["active"] and x["extra"].get("qvc_gone_since"))
    counts["retired"] = sum(1 for x in life if not x["active"])
    counts["back"] = sum(1 for x in life if x["extra"].get("qvc_back") == day.isoformat())

    # ---- 8. open QVC candidates: re-price or expire
    by_key = {(r["asin"], r["product_id"]): r for r in cat}
    posted = {c["asin"] for c in cands}
    recheck = []
    for oc in open_cands:
        r = by_key.get((oc["asin"], oc["product_id"]))
        if not r or oc["asin"] in posted:
            continue
        p, why = qvc_price(r)
        if not p:
            if why != "S&H not read yet" and "set of" not in why:
                recheck.append({"id": oc["id"], "expire": True, "why": f"{day:%b %-d}: {why}"})
            continue
        e = econ(r, p)
        if e["q"] is None:
            continue
        if r.get("match_ok") is not True and photo_fail(r):
            recheck.append({"id": oc["id"], "expire": True, "why": f"{day:%b %-d}: {photo_fail(r)}"[:300]})
        elif gated.get(r["asin"], "open") != "open":
            recheck.append({"id": oc["id"], "expire": True, "why": f"Gated on Amazon on {day:%b %-d}"})
        elif e["q"] < PREFILTER:
            recheck.append({"id": oc["id"], "expire": True,
                            "why": f"No longer profitable on {day:%b %-d}: cost ${e['cost']:.2f} ({e['label']}), ROI {e['q'] * 100:.0f}%"})
        else:
            recheck.append({"id": oc["id"], "cost": e["cost"], "price_basis": e["label"][:200],
                            "buybox": amz[r["asin"]]["buybox"] or amz[r["asin"]]["fba_low"], "roi_now": e["q"],
                            "slow_reason": slow_of(r["asin"], e["q"])})
    counts["recheck_expired"] = sum(1 for x in recheck if x.get("expire"))

    # product pages for tomorrow's read: unread S&H first (profitable-looking first), then open suggestions
    reread = []
    # an unread pair is worth a product page only if it reaches 15% ROI with free S&H (S&H can only lower it)
    worth = []
    for r, why in held["no_sh"]:
        p0, _ = qvc_price(r, sh_default=0.0, skip_size=True)
        if p0:
            e0 = econ(r, p0)
            if e0["q"] is not None and e0["q"] >= PREFILTER:
                worth.append((e0["q"], p0[3]))
    for q0, item in sorted(worth, reverse=True):
        it = today_px.get(item)
        reread.append({"item": item, "url": it.get("url") or f"/p/-/{item}"})
    counts["sh_worth_reading"] = len({i for _, i in worth})
    # then pairs held only because the QVC size isn't read, best ROI first, if they can reach 15% (Lead DB, Dec 9, 2026)
    sworth = []
    for r, why in held["size"]:
        if why != "QVC size unread":
            continue
        p0, _ = qvc_price(r, sh_default=0.0, skip_size=True)
        if p0:
            e0 = econ(r, p0)
            if e0["q"] is not None and e0["q"] >= PREFILTER:
                sworth.append((e0["q"], p0[3]))
    for q0, item in sorted(sworth, reverse=True):
        it = today_px.get(item)
        reread.append({"item": item, "url": it.get("url") or f"/p/-/{item}"})
    counts["size_unread"] = sum(1 for _, w in held["size"] if w == "QVC size unread")
    counts["size_worth_reading"] = len({i for _, i in sworth})
    # and pairs held only because their shade is waitlisted or sold out, if they reach 15%: without a new read of the page
    # a restock would never be seen (Dec 11, 2026)
    oworth = []
    for r, _ in held["shade_oos"]:
        p0, _ = qvc_price(r, skip_size=True)
        if p0:
            e0 = econ(r, p0)
            if e0["q"] is not None and e0["q"] >= PREFILTER:
                oworth.append((e0["q"], p0[3]))
    for q0, item in sorted(oworth, reverse=True):
        it = today_px.get(item)
        reread.append({"item": item, "url": it.get("url") or f"/p/-/{item}"})
    counts["shade_oos"] = len(held["shade_oos"])
    for c in cands + open_cands:
        item = c["product_id"].split(":", 1)[1]
        it = today_px.get(item)
        if it:
            reread.append({"item": item, "url": it.get("url") or f"/p/-/{item}"})
    queue = [{"asin": r["asin"], "product_id": r["product_id"], "roi": round(q, 4)} for q, r, _ in held_check]
    for oc in open_cands:
        r = by_key.get((oc["asin"], oc["product_id"]))
        if r and not checked(r) and not photo_fail(r):
            queue.append({"asin": r["asin"], "product_id": r["product_id"], "roi": oc.get("roi_now")})
    for q, r, _ in held_check_wrong:   # "QVC photo unread": check again once the page is read
        if (((r.get("extra") or {}).get("photo_check") or {}).get("call")) == "unread":
            queue.append({"asin": r["asin"], "product_id": r["product_id"], "roi": round(q, 4)})
    queue = list({(x["asin"], x["product_id"]): x for x in queue}.values())
    # product pages without photos for queued pairs go first in tomorrow's read (one page every 15 s, stop on 418)
    no_photo = []
    for x in queue:
        item = x["product_id"].split(":", 1)[1]
        if not ((preads.get(item) or {}).get("data") or {}).get("images"):
            it = today_px.get(item) or {}
            no_photo.append({"item": item, "url": it.get("url") or f"/p/-/{item}"})
    # then pairs held or blocked only because the name didn't settle what's in the item: their page's Includes list
    # decides (Nick, Dec 9, 2026); reads from before the Includes parser have no "includes" key
    CW = re.compile(r"set contents unread|QVC set of different pieces|Amazon listing is a set|mini / travel / trial|"
                    r"multi-unit item|QVC size unread|QVC size not on", re.I)
    no_inc = []
    for r in cat:
        ex = r.get("extra") or {}
        if str(r.get("match_reason") or "").startswith("Nick lead") or ex.get("photo_check") or r.get("match_ok") is not None:
            continue
        why = ex.get("qvc_gate") if not r.get("active", True) else (ex.get("set_hold") or "")
        item = r["product_id"].split(":", 1)[1]
        if item not in today_px or r.get("sellable") != "open":
            continue
        if why and CW.search(str(why)) and "includes" not in ((preads.get(item) or {}).get("data") or {}):
            it = today_px.get(item) or {}
            no_inc.append({"item": item, "url": it.get("url") or f"/p/-/{item}"})
    # at most contents_pages_per_day of them a day (read_plan.json), oldest queued first; the queue date is kept in
    # qvc_todo.contents_since (Lead DB, Dec 9, 2026: plan 1 reads ~23 pages a night per browser)
    try:
        cap = int(json.load(open(os.path.join(HERE, "read_plan.json"))).get("contents_pages_per_day") or 20)
    except Exception:  # noqa: BLE001
        cap = 20
    try:
        since = (C.hub("GET", "/api/engine/docs/reader/qvc_todo").get("data") or {}).get("contents_since") or {}
    except Exception:  # noqa: BLE001
        since = {}
    no_inc = list({x["item"]: x for x in no_inc}.values())
    since = {x["item"]: since.get(x["item"]) or day.isoformat() for x in no_inc}
    no_inc.sort(key=lambda x: (since[x["item"]], x["item"]))
    counts["contents_waiting_pages"] = max(0, len(no_inc) - cap)
    first = {x["item"] for x in no_photo} | {c["product_id"].split(":", 1)[1] for c in cands + open_cands}
    no_inc = [x for x in no_inc if x["item"] not in first][:cap]
    reread = list({x["item"]: x for x in no_photo + no_inc + reread}.values())
    counts["photo_unread_pages"] = len({x["item"] for x in no_photo})
    counts["contents_unread_pages"] = len({x["item"] for x in no_inc})
    C.save_json(f"{out}/candidates.json", view)
    C.save_json(f"{out}/check_queue.json", queue)
    C.save_json(f"{out}/product_todo.json", reread)
    C.save_json(f"{out}/pair_life.json", life)
    if not a.dry_run:
        try:
            if life:
                C.log("sold out / gone:", C.hub_upsert_catalog(life))
        except Exception as e:  # noqa: BLE001
            problems.append(f"sold-out marks not saved: {e!r}"[:300])
        try:
            if cands:
                C.log("candidates:", C.hub("POST", "/api/engine/sephora/candidates", {"rows": cands}, timeout=300))
            if recheck:
                C.log("recheck:", C.hub("POST", "/api/engine/sephora/candidates/recheck", {"rows": recheck}, timeout=300))
            C.hub("PUT", "/api/engine/docs/qvc_jobs/check_queue", {"items": queue, "at": day.isoformat()})
            C.hub("PUT", "/api/engine/docs/reader/qvc_todo", {"brands": slugs, "products": reread, "at": day.isoformat(),
                                                               "contents_since": since})
            C.hub("POST", "/api/engine/sephora/run", {"kind": "qvc_daily", "counts": counts})
        except Exception as e:  # noqa: BLE001
            problems.append(f"Hub write failed: {e!r}"[:300])
    counts["minutes"] = round((time.time() - t0) / 60, 1)
    L = [f"# QVC daily ({day.isoformat()})" + (" — dry run, nothing posted" if a.dry_run else ""), "",
         f"- Pairs watched: {len(pairs)}; priced today: {len(pairs) - sum(len(v) for v in held.values())}",
         f"- Held: S&H not read {len(held['no_sh'])}, not on the brand page {len(held['not_priced'])}, sold out {len(held['oos'])}, "
         f"sets of different pieces without a price share {len(held['set'])}, size not confirmed {len(held['size'])}, shade not sold at QVC {len(held['shade'])}, "
         f"shade waitlisted or sold out {len(held['shade_oos'])} "
         f"({counts.get('size_unread', 0)} QVC size unread; {counts.get('size_worth_reading', 0)} items queued for a product read)",
         f"- ROI >= 15% after live offers and restrictions: {len(passed)} ASINs ({counts['gated_today']} gated today)",
         f"- Not posted: rank rule {len(held_rank)}, photo check not done {len(held_check)}, photo check says different / unsure / QVC photo unread {len(held_check_wrong)}, decided recently {len(skipped)}",
         f"- Posted: {len(cands)} ({sum(1 for c in cands if c['slow_reason'])} to Slow sellers); open ones re-priced {len(recheck) - counts['recheck_expired']}, expired {counts['recheck_expired']}",
         f"- Sold out or off the brand page: {counts['gone_marked']} pairs newly marked; {counts['retired']} set inactive after {GONE_DAYS} days; {counts['back']} back on QVC and switched on",
         f"- Keepa tokens: {tokens}{' (' + kstop + ')' if kstop else ''}; product pages queued for the reader: {len(reread)} ({counts['sh_worth_reading']} unread S&H on pairs at 15%+ before S&H)", ""]
    for c in view[:40]:
        L.append(f"- [{c['asin']}]({c['link']}) {c['brand']}: {c['qvc_name'][:60]} — cost ${c['cost']:.2f}, ROI {C.pct(c['roi_now'])}")
    if problems:
        L += ["", "Problems:"] + [f"- {p}" for p in problems]
    open(os.path.join(C.DATA, out, "daily_summary.md"), "w").write("\n".join(L) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
