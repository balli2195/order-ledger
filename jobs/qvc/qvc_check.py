#!/usr/bin/env python3
"""Match check for QVC pairs on the daily run's check queue (Hub doc qvc_jobs/check_queue) (Dec 9, 2026).

  python3 -I qvc_check.py prep  <work>          cases.json: each queued pair with the QVC item (name, pieces, contents,
                                                description from the product page read) and the Amazon listing
                                                (title, pack); one case per pair
  python3 -I qvc_check.py prep  <work> --pairs ASIN:A123456,...   the same for named pairs (tests), queue or not
  python3 -I qvc_check.py apply <work>          reads <work>/answers.json [{asin, product_id, call, why}] and records it in
                                                extra.photo_check {call, why, at, images}: "same" -> the daily run may post
                                                it; "different" / "unsure" -> held, listed for Nick with the why.
                                                A case without QVC photos is recorded "unread" ("QVC photo unread") whatever
                                                the answer says.

Each case also carries the live Amazon page (verify_prompt.md): title, selected variation, bullets, model / part number,
Product details rows. Evidence order (MATCHING_PRINCIPLES.md): model number = QVC item number, printed packaging, the
brand's page (web search), the Amazon page, the title, Keepa. The UPC is only a clue. A different SPF is checked, not
skipped: same line in another version = same; a sibling product with another SPF = different; can't tell = unsure. Answers may add principle, evidence,
sources [urls] and, for "different", correct_asin (the right listing for that QVC item, if found).

Photo check (Nick, Dec 9, 2026: "It's important that we are very confident that a pair matches so don't be conservative
with image checking. The ROI is useless if we don't even know a pair match."): every case carries all Amazon images (SP-API
catalog, free) and all QVC images (from the product page read, scene7 CDN), downloaded to <work>/img (no contact sheets: Pillow isn't
installed for the routine's python; the checker opens each photo). qvc_image_shades says which QVC photo shows which
shade, qvc_shade_for_listing which QVC shade fits the listing. The checker looks at every photo, reads the label text (size, mini / travel,
shade name, set contents; a different SPF is checked: same line in another version = same, sibling = different) and answers "same" only when the photos agree with each other and
with the titles; anything it can't settle is "unsure".

The checker (Claude in the routine) decides per case: is one Amazon unit exactly the QVC piece (same product, size,
shade/scent when named)? A QVC duo of the same product fills a single listing (cost is shared by the job). A super-size
or mini on one side and the regular size on the other is "different". Unsure when contents and title don't settle it.
Writes only those two extra fields on pairs Nick hasn't decided (match_ok null). Env: ENGINE_KEY (never printed).
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, "..", "sephora")]
import common as C  # noqa: E402


def pair(asin, pid):
    return next((x for x in C.hub("GET", "/api/engine/sephora/catalog", params={"asin": asin, "store": "QVC"})["rows"]
                 if x["product_id"] == pid), None)


SP = "https://sellingpartnerapi-na.amazon.com"
_tok = {}


def sp_token():
    if not _tok.get("t") or _tok["exp"] < time.time() + 60:
        body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": os.environ["SPAPI_REFRESH_TOKEN"],
                                       "client_id": os.environ["SPAPI_CLIENT_ID"],
                                       "client_secret": os.environ["SPAPI_CLIENT_SECRET"]}).encode()
        d = json.loads(urllib.request.urlopen(urllib.request.Request("https://api.amazon.com/auth/o2/token", data=body),
                                              timeout=60).read())
        _tok.update(t=d["access_token"], exp=time.time() + int(d.get("expires_in") or 3600))
    return _tok["t"]


_cat = {}


def sp_item(asin):
    """SP-API catalog item (images, attributes, summaries): free, no Keepa tokens. Cached per run."""
    if asin in _cat:
        return _cat[asin]
    d = {}
    for attempt in range(5):
        try:
            req = urllib.request.Request(f"{SP}/catalog/2022-04-01/items/{asin}?marketplaceIds=ATVPDKIKX0DER"
                                         "&includedData=images,attributes,summaries", headers={"x-amz-access-token": sp_token()})
            d = json.loads(urllib.request.urlopen(req, timeout=60).read())
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503):
                time.sleep(2 * (attempt + 1))
                continue
            break
    _cat[asin] = d
    return d


def amazon_listing(asin):
    """The listing's own data (MATCHING_PRINCIPLES.md evidence 4-5): bullets, model / part number, color (shade), size,
    item form, unit and item counts, description, from the SP-API catalog attributes."""
    at = sp_item(asin).get("attributes") or {}
    val = lambda k: [str(x.get("value"))[:300] for x in at.get(k) or [] if x.get("value") is not None]
    out = {k: val(k) for k in ("item_name", "bullet_point", "model_number", "part_number", "color", "size", "scent",
                               "item_form", "unit_count", "number_of_items", "item_package_quantity", "product_description")}
    return {k: v for k, v in out.items() if v}


def amazon_images(asin):
    """Every image slot of the listing (MAIN, PT01..), largest variant, as a 1000 px URL. SP-API catalog: no Keepa tokens."""
    d = sp_item(asin)
    best = {}
    for grp in d.get("images") or []:
        for im in grp.get("images") or []:
            v = im.get("variant")
            if v and (v not in best or (im.get("width") or 0) > (best[v].get("width") or 0)):
                best[v] = im
    order = sorted(best, key=lambda v: (v != "MAIN", v))
    out = []
    for v in order:
        m = re.search(r"/images/I/([^./]+)", best[v]["link"])
        if m:
            out.append(f"https://m.media-amazon.com/images/I/{m.group(1)}._SL1000_.jpg")
    return out[:9]


def amazon_page(asin):
    """The live Amazon page (verify_prompt.md step 1): title, selected variation, bullets, model / part number and the
    Product details rows. Desktop Safari user agent, one page at a time with a pause; one retry after a pause if blocked."""
    import html as H
    ua = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_6) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15")
    for attempt in range(2):
        time.sleep(4 + 20 * attempt)
        try:   # curl as verify_prompt.md says: --compressed, a fresh cookie jar, no Accept header
            import subprocess
            import tempfile
            with tempfile.TemporaryDirectory() as td:
                t = subprocess.run(["curl", "-sL", "--compressed", "-H", "Accept:", "-A", ua, "-c", os.path.join(td, "j"),
                                    "-b", os.path.join(td, "j"), "--max-time", "60", f"https://www.amazon.com/dp/{asin}"],
                                   capture_output=True, timeout=90).stdout.decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            t, err = "", repr(e)[:120]
            continue
        if "productTitle" not in t:
            err = "no product title (blocked or captcha)"
            continue
        clean = lambda x: re.sub(r"\s+", " ", H.unescape(re.sub(r"<[^>]+>", " ", x or ""))).strip()
        title = clean((re.search(r'id="productTitle"[^>]*>(.*?)</span>', t, re.S) or [None, ""])[1])
        bul = re.search(r'id="feature-bullets"(.*?)</ul>', t, re.S)
        bullets = [clean(x) for x in re.findall(r"<li[^>]*>(.*?)</li>", bul.group(1), re.S)] if bul else []
        rows = {}
        for k, v in re.findall(r"<tr[^>]*>\s*<th[^>]*>(.*?)</th>\s*<td[^>]*>(.*?)</td>", t, re.S):
            k, v = clean(k), clean(v)
            if k and v and len(k) < 50:
                rows[k] = v[:200]
        for k, v in re.findall(r'<span class="a-text-bold">\s*(.*?)\s*</span>\s*<span[^>]*>(.*?)</span>', t, re.S):
            k, v = clean(k).strip(":\u200f\u200e "), clean(v)
            if k and v and len(k) < 50:
                rows.setdefault(k, v[:200])
        sel = {clean(k).rstrip(":"): clean(v) for k, v in
               re.findall(r'<label class="a-form-label">(.*?)</label>\s*<span class="selection">(.*?)</span>', t, re.S)}
        model = next((rows[k] for k in rows if re.search(r"model|part number", k, re.I)), None)
        return {"read": True, "title": title, "bullets": [b for b in bullets if b][:10], "selected": sel,
                "model": model, "details": rows}
    return {"read": False, "why": err}


class QvcStop(Exception):
    pass


_last_qvc = [0.0]


def download(url, path, qvc=False):
    if os.path.exists(path):
        return path
    if qvc:   # QVC's image CDN: one image every 4 s; a block answer stops every QVC download this run (never worked around)
        w = _last_qvc[0] + 4 - time.time()
        if w > 0:
            time.sleep(w)
        _last_qvc[0] = time.time()
    try:
        req = urllib.request.Request(url + ("?wid=1000" if qvc else ""), headers={"User-Agent": "Mozilla/5.0"})
        data = urllib.request.urlopen(req, timeout=60).read()
    except urllib.error.HTTPError as e:
        if qvc and e.code in (403, 418, 429):
            raise QvcStop(f"QVC image HTTP {e.code}")
        return None
    except Exception:  # noqa: BLE001
        return None
    with open(path, "wb") as f:
        f.write(data)
    return path


def prep(work, pairs=None):
    os.makedirs(os.path.join(work, "img"), exist_ok=True)
    if pairs:
        q = [{"asin": p.split(":")[0], "product_id": "qvc:" + p.split(":")[1], "roi": None} for p in pairs]
    else:
        q = (C.hub("GET", "/api/engine/docs/qvc_jobs/check_queue").get("data") or {}).get("items") or []
    items = sorted({x["product_id"].split(":", 1)[1] for x in q})
    reads = {}
    for i in range(0, len(items), 50):
        reads.update({r["id"]: r["data"] for r in C.hub("GET", "/api/engine/qvc-pages", params={"ids": ",".join(items[i:i + 50])})["rows"]})
    cases = []
    for x in q:
        r = pair(x["asin"], x["product_id"])
        if not r or (r.get("match_ok") is not None and not pairs):
            continue
        item = x["product_id"].split(":", 1)[1]
        d = reads.get(item) or {}
        ex = r.get("extra") or {}
        cases.append({"asin": x["asin"], "product_id": x["product_id"], "amazon": f"https://www.amazon.com/dp/{x['asin']}",
                      "amazon_title": r.get("amazon_title"), "amazon_pack": ex.get("pack_qty"), "amazon_size": ex.get("amazon_size"),
                      "qvc_name": r.get("sephora_name"), "qvc_url": r.get("sephora_url"), "qvc_pieces": ex.get("qvc_units"),
                      "qvc_contents": d.get("contents"), "qvc_description": (d.get("desc") or "")[:1200],
                      "matcher": f"{r.get('confidence')}: {r.get('match_reason')}"[:300], "roi": x.get("roi"),
                      "qvc_shades": (d.get("shades") or []) if d.get("shade_stock") else [],   # older reads: site menu
                      "qvc_shade_stock": d.get("shade_stock") or {},
                      "qvc_image_urls": d.get("images") or [],
                      "amazon_image_urls": amazon_images(x["asin"])})
    stop = None
    for c in cases:
        item = c["product_id"].split(":", 1)[1]
        c["amazon_listing"] = amazon_listing(c["asin"])
        c["amazon_images"] = [p for p in (download(u, os.path.join(work, "img", f"{c['asin']}_{i + 1}.jpg"))
                                          for i, u in enumerate(c["amazon_image_urls"])) if p]
        c["qvc_images"] = []
        for i, u in enumerate(c["qvc_image_urls"]):
            if stop:
                break
            try:
                p = download(u, os.path.join(work, "img", f"{item}_{i + 1}.jpg"), qvc=True)
            except QvcStop as e:
                stop = str(e)
                break
            if p:
                c["qvc_images"].append(p)
        # which QVC photo shows which shade (<item>_<code>.10x -> the swatch's name; A734795: _848 Natural, _849 Rich)
        smap = (reads.get(item) or {}).get("shade_images") or {}
        c["qvc_image_shades"] = {}
        for u, pth in zip(c["qvc_image_urls"], c["qvc_images"]):
            m = re.search(r"_(\d{2,5})\.1\d\d", u)
            if m and smap.get(m.group(1)):
                c["qvc_image_shades"][os.path.basename(pth)] = smap[m.group(1)]
        # the QVC shade that fits this listing (named in its title or its SP-API color), so the lead says what to buy
        names = [n for n in c["qvc_shades"] if n]
        acol = " ".join((c.get("amazon_listing") or {}).get("color") or []) if c.get("amazon_listing") else ""
        hay = f"{c.get('amazon_title') or ''} {acol}".lower()
        c["qvc_shade_for_listing"] = next((n for n in sorted(names, key=len, reverse=True)
                                           if re.search(r"\b" + re.escape(n.lower()) + r"\b", hay)), None)
        c["qvc_photo_missing"] = not c["qvc_images"]
        c["amazon_page"] = amazon_page(c["asin"])   # live page (selected variation); read:false = decide without it (Chrome can't open amazon.com)
    json.dump(cases, open(os.path.join(work, "cases.json"), "w"), indent=1)
    print(len(cases), "cases ->", os.path.join(work, "cases.json"), "| without QVC photos:",
          sum(1 for c in cases if c["qvc_photo_missing"]), "| without Amazon photos:", sum(1 for c in cases if not c["amazon_images"]),
          ("| QVC image downloads stopped: " + stop) if stop else "")


def apply(work):
    cases = {(c["asin"], c["product_id"]): c for c in json.load(open(os.path.join(work, "cases.json")))}
    ans = {(a["asin"], a["product_id"]): a for a in json.load(open(os.path.join(work, "answers.json")))}
    for k, c in cases.items():   # no QVC photo: never passed, whatever the answer
        if c.get("qvc_photo_missing"):
            ans[k] = {"asin": k[0], "product_id": k[1], "call": "unread", "why": "QVC photo unread"}
    up, n = [], {"same": 0, "different": 0, "unsure": 0, "unread": 0}
    for k, a in ans.items():
        call = a.get("call")
        if call not in n or k not in cases:
            continue
        r = pair(a["asin"], a["product_id"])
        if not r or r.get("match_ok") is not None:
            continue
        c = cases[k]
        rec = {"call": call, "why": str(a.get("why") or "")[:400], "at": C.today().isoformat(), "by": "qvc_check",
               "principle": str(a.get("principle") or "")[:200] or None, "evidence": str(a.get("evidence") or "")[:400] or None,
               "sources": [str(x)[:300] for x in (a.get("sources") or [])][:10],
               "correct_asin": a.get("correct_asin") if call == "different" else None,
               "qvc_shade": a.get("qvc_shade") or c.get("qvc_shade_for_listing"),
               "images": {"amazon": c.get("amazon_image_urls") or [], "qvc": [u for u, _ in zip(c.get("qvc_image_urls") or [], c.get("qvc_images") or [])]}}
        ex = dict(r.get("extra") or {})
        ex["photo_check"] = rec
        if call == "same":
            ex["screened"] = {k_: rec[k_] for k_ in ("call", "why", "by")} | {"date": rec["at"]}
            ex.pop("qvc_check", None)
        elif call in ("different", "unsure"):
            ex["qvc_check"] = {k_: rec[k_] for k_ in ("call", "why", "by")} | {"date": rec["at"]}
            ex.pop("screened", None)
        else:
            ex.pop("screened", None)
        up.append({"asin": r["asin"], "product_id": r["product_id"], "active": r["active"], "extra": ex})
        n[call] += 1
    if up:
        C.hub_upsert_catalog(up)
    # no near-misses (Nick, Nov 17): the right ASIN the check found for a wrong pair's QVC item is added by the next
    # qvc_build.py run (Hub doc qvc_jobs/replacements); it gets its own check before it can post
    reps = [{"asin": str(a["correct_asin"]).strip().upper(), "product_id": a["product_id"], "replaces": a["asin"],
             "at": C.today().isoformat()} for k, a in ans.items()
            if a.get("call") == "different" and re.fullmatch(r"B0[0-9A-Z]{8}", str(a.get("correct_asin") or "").strip().upper())]
    if reps:
        try:
            old = (C.hub("GET", "/api/engine/docs/qvc_jobs/replacements").get("data") or {}).get("items") or []
        except Exception:  # noqa: BLE001  (no doc yet)
            old = []
        allr = list({(x["asin"], x["product_id"]): x for x in old + reps}.values())
        C.hub("PUT", "/api/engine/docs/qvc_jobs/replacements", {"items": allr, "at": C.today().isoformat()})
    print("recorded:", n, "| right ASINs named for wrong pairs:", len(reps))


if __name__ == "__main__":
    C.need_env("ENGINE_KEY")
    if sys.argv[1] == "prep":
        prs = sys.argv[sys.argv.index("--pairs") + 1].split(",") if "--pairs" in sys.argv else None
        C.need_env("SPAPI_CLIENT_ID", "SPAPI_CLIENT_SECRET", "SPAPI_REFRESH_TOKEN")
        prep(sys.argv[2], prs)
    else:
        apply(sys.argv[2])
