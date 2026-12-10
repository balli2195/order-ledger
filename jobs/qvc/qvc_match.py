"""QVC match gate (Dec 9, 2026): checks the Sephora matcher's QVC pairs before they're stored or priced.

The Sephora matcher compares names; on QVC's names (duos, kits, super-sizes, few shade names) it paired one QVC item with
many unrelated listings (Lead DB session review, Dec 9, 2026: 30 of 47 pairs at 15%+ wrong or doubtful). A pair passes
only when nothing below says the Amazon unit is another product:
  1. product type: both sides name a type (scrub, butter, serum, mascara ...) and none is shared -> different;
     body vs face and lip vs eye on the two sides -> different.
  2. size: both sides state oz / ml (or g) -> they must agree within 3.5% (QVC sizes: the item name, plus the product
     page contents when read). Mini / super-size / mega-size / jumbo / travel on one side only -> different.
  3. sets: an Amazon set (set, kit, N-piece, two sizes or two products joined by & / +) matches only a QVC set of
     different pieces; a QVC duo of one product can fill a single listing.
  4. one side with no type word: kept only at the matcher's high confidence.
gate(...) -> None when it passes, else the reason (one short sentence).
"""
from __future__ import annotations

import re

TYPES = {
    "scrub": ["scrub", "exfoliator", "exfoliant", "polish", "gommage"],
    "butter": ["butter"],
    "balm": ["balm"],
    "cream": ["cream", "creme", "crème", "moisturizer", "moisturiser"],
    "lotion": ["lotion"],
    "serum": ["serum", "ampoule", "concentrate"],
    "essence": ["essence"],
    "cleanser": ["cleanser", "cleansing", "wash", "cleanse"],
    "mask": ["mask", "masque"],
    "primer": ["primer"],
    "mascara": ["mascara"],
    "gel": ["gel", "setter"],
    "pencil": ["pencil", "pen"],
    "liner": ["liner", "eyeliner", "lipliner"],
    "lipstick": ["lipstick"],
    "gloss": ["gloss", "lacquer"],
    "oil": ["oil"],
    "mist": ["mist", "spray"],
    "foundation": ["foundation"],
    "concealer": ["concealer", "corrector"],
    "powder": ["powder"],
    "blush": ["blush", "cheek"],
    "bronzer": ["bronzer"],
    "highlighter": ["highlighter", "illuminator"],
    "shampoo": ["shampoo"],
    "conditioner": ["conditioner", "conditioning"],
    "toner": ["toner", "tonic"],
    "pads": ["pads", "pad", "wipes", "discs"],
    "peel": ["peel"],
    "tint": ["tint", "tinted"],
    "palette": ["palette"],
    "shadow": ["shadow", "eyeshadow"],
    "brush": ["brush", "kabuki", "fan", "spoolie", "sharpener", "bag", "pouch"],
    "mitt": ["mitt", "applicator", "sponge"],
    "perfume": ["perfume", "parfum", "toilette", "cologne", "fragrance"],
    "treatment": ["treatment"],
    "sunscreen": ["sunscreen", "spf"],
    "tool": ["tool", "device", "dryer", "straightener", "curler", "iron", "tweezer"],
}
# line / variant words that must agree when either side names one (Lead DB review, Dec 9, 2026). Not "waterproof":
# Amazon adds it to Goof Proof pencils QVC sells without the word.
VARIANT = {"detailer", "microfine", "tinted", "rich", "ultra", "sheer", "matte", "shimmer",
           "glow", "hydrate", "advanced", "intense", "plus", "pro"}
# hard: on one side only = another product. Checked against Nick's 329 QVC lead pairs (Dec 9, 2026): pearl, lite and max
# never differ in a pair he bought; glow, hydrate, advanced, intense, plus, pro and light do, so those stay soft.
HARD_VARIANT = {"pearl", "lite", "max"}
WORD2TYPE = {w: t for t, ws in TYPES.items() for w in ws}
# words that look like a type but are an ingredient / use in front of another type ("argan oil body butter")
SOFT = {"oil", "tint", "cleansing", "conditioning", "spf", "treatment", "gel", "pen"}
BIG = re.compile(r"\b(queen[- ]?size[d]?|super[- ]?size[d]?|mega[- ]?size[d]?|mega|jumbo|supersize|value[- ]size|xl)\b", re.I)
SMALL = re.compile(r"\b(mini|minis|travel[- ]?size[d]?|deluxe|dlx|trial[- ]?size|trial|sample)\b", re.I)
SET = re.compile(r"\b(set|kit|collection|regimen|system|bundle|\d+[- ]?(piece|pc|pcs)|trio|quad)\b", re.I)
SAME_PACK = re.compile(r"\b(\d+[- ]?pack|pack of \d+|twin ?pack|duo|2[- ]?count|set of \d+)\b", re.I)
SIZE = re.compile(r"(\d+(?:\.\d+)?|\.\d+)\s*-?\s*(fl\.?\s*oz|fluid ounces?|ounces?|oz|ml|milliliters?|g|grams?)\b", re.I)


def words(t):
    return re.findall(r"[a-zà-ÿ]+", (t or "").lower())


def types_of(t):
    """Canonical product types named in a title. Soft words (oil, tint, gel ...) count only when no other type is named,
    so 'Argan Oil Body Butter' is a butter, 'Cleansing Balm' a balm."""
    ws = words(t)
    found = [WORD2TYPE[w] for w in ws if w in WORD2TYPE]
    hard = {x for w, x in ((w, WORD2TYPE.get(w)) for w in ws) if x and w not in SOFT}
    return hard or set(found)


def area(t):
    ws = set(words(t))
    return {"body": bool(ws & {"body", "leg", "legs"}), "face": bool(ws & {"face", "facial"}),
            "lip": any(w.startswith("lip") for w in ws) or bool(ws & {"gloss"}),
            "eye": bool(ws & {"eye", "eyes", "undereye", "lash", "lashes", "brow", "brows", "eyebrow", "mascara", "eyeliner"})}


def sizes(t):
    """Distinct sizes in fl oz (ml converted) and grams: {'oz': [...], 'g': [...]}."""
    out = {"oz": [], "g": []}
    for n, u in SIZE.findall(t or ""):
        v, u = float(n), u.lower()
        if u.startswith("m"):
            out["oz"].append(v / 29.5735)
        elif u.startswith("g"):
            out["g"].append(v)
        else:
            out["oz"].append(v)
    for k in out:
        d = []
        for v in sorted(out[k]):
            if v > 0 and not any(abs(v - x) / max(v, x) <= 0.035 for x in d):
                d.append(v)
        out[k] = d
    return out


def amazon_set(title):
    """Why an Amazon title reads as a set of different pieces, or None."""
    t = title or ""
    if re.search(r"\bfull[- ]size\b.*\bmini\b|\bmini\b.*\bfull[- ]size\b", t, re.I):
        return "full size and mini together"
    m = SET.search(t)
    if m and not SAME_PACK.search(t):
        return f"'{m.group(0)}'"
    parts = [p for p in re.split(r"\s(?:&|\+|and)\s", t) if types_of(p)]
    if len(parts) >= 2 and len({frozenset(types_of(p)) for p in parts}) >= 2:
        return "two products joined by & / +"
    s = sizes(t)["oz"]
    if len(s) >= 2 and re.search(r"\d\s*(?:fl\.?\s*)?(?:oz|ml)\.?\s*(?:&|\+|and)\s*\d", t, re.I):
        return "two sizes joined by & / +"
    return None


def size_off(qtext, atext, pack_qty=1):
    """Size check: False = both sides state a size and they agree within 3.5% (pack count counts like size);
    a reason string = they disagree; None = a side has no size."""
    qs, as_ = sizes(qtext), sizes(atext)
    for k in ("oz", "g"):
        if qs[k] and len(as_[k]) == 1:
            want = as_[k][0] / max(int(pack_qty or 1), 1)
            if any(abs(v - x) / max(v, x) <= 0.035 for x in qs[k] for v in (want, as_[k][0])):
                return False
            return f"size differs: QVC {', '.join(f'{x:.2f}' for x in qs[k])} {k}, Amazon {as_[k][0]:.2f} {k}" + (f" (pack of {pack_qty})" if (pack_qty or 1) > 1 else "")
    return None


def gate(qvc_name, amazon_title, confidence=None, qvc_mixed=False, contents=None, pack_qty=1, lead=False, sold_sizes=None):
    """None = the pair passes; else the reason it's another product. lead=True (Nick's own QVC lead): only the hard
    size rule applies when the product page contents are known (Nick bought it; the lead decides the match)."""
    q, a = qvc_name or "", amazon_title or ""
    if not a:
        return None if lead else "no Amazon title"
    qc = " ; ".join(contents or [])
    if not lead:
        tq, ta = types_of(q), types_of(a)
        if tq and ta and not (tq & ta):
            return f"product type differs: QVC {'/'.join(sorted(tq))}, Amazon {'/'.join(sorted(ta))}"
        aq, aa = area(q), area(a)
        for x, y in (("body", "face"), ("lip", "eye")):
            if (aq[x] and not aq[y] and aa[y] and not aa[x]) or (aq[y] and not aq[x] and aa[x] and not aa[y]):
                return f"{x} vs {y} product"
        for x in ("lip", "eye", "body"):
            if aa[x] and not aq[x] and not any(aq[y] for y in ("lip", "eye", "body", "face") if y != x):
                return f"Amazon listing is a {x} product; the QVC item doesn't say {x}"
        first = next((WORD2TYPE[w] for w in words(a) if w in WORD2TYPE and w not in SOFT), None)   # the title's head form
        if not tq and first in {"essence", "toner", "mist"}:
            # a distinct form (Liquid Collagen Essence vs Liquid Collagen): blocks even at high (Lead DB, Dec 9, 2026)
            return f"QVC name has no product type; Amazon is a {'/'.join(sorted(ta))}, a separate product form"
        if not tq and ta and not ta <= {"serum", "treatment", "oil", "gel"} and confidence != "high":
            return f"QVC name has no product type; Amazon is a {'/'.join(sorted(ta))}"   # high: variant_conflict lowers it
        TOOL = r"(brush|sharpener|spoolie|bag|pouch|applicator)"
        def tool_head(t):   # a tool word that isn't an add-on ("... with Brush", "& Sharpener")
            return [m.group(1).lower() for m in re.finditer(r"\b" + TOOL + r"\b", t, re.I)
                    if not re.search(r"(?:\bwith|\bw/|&|\+)\s*(?:\w+\s+){0,2}$", t[:m.start()], re.I)]
        th = tool_head(a)
        # Nick, Dec 9, 2026: a QVC set that includes the tool ("Foundation with Brush") may sell its tool alone
        if th and not re.search(r"\b" + re.escape(th[0]), q, re.I) and tq - {"brush", "tool", "mitt"}:
            return f"Amazon listing is the tool alone ({th[0]}); the QVC item is a cosmetic"
        wq = set(words(q + " " + qc))
        for m in re.finditer(r"\s(?:&|\+|with|w/)\s+([A-Za-z]+)", a):
            w = m.group(1).lower()
            seg = re.split(r"[-,(|]", a[m.end() - len(m.group(1)):])[0]
            if not types_of(seg) - types_of(q):   # "+ Vitamin E" is an ingredient, "& Fan" a piece (Dec 9, 2026)
                continue
            if types_of(seg) <= types_of(a[:m.start()]):   # "Serum, Firming & Hydrating Face Serum": one product described
                continue
            if w not in wq and w not in ("and", "the", "a") and not re.search(re.escape(m.group(0).strip()), q, re.I):
                if not (set(words(a[:m.start()])) & {"shape", "hair"}):   # "Easy Shape & Fill", "Hair & Scalp": one product
                    return f"Amazon listing adds a piece ('{m.group(0).strip()}') the QVC item doesn't name"
        # numbers must agree when both sides state them: % strength, counts (round 5 review).
        # SPF is left out: a different SPF is still an acceptable match (Nick, Dec 9, 2026)
        for rx, lab in ((r"(\d+(?:\.\d+)?)\s*%", "% strength"),
                        (r"(\d+)\s*-?\s*(?:ct|count|pairs|pads)\b", "count")):
            nq = set(re.findall(rx, q + " ; " + qc, re.I))
            na = set(re.findall(rx, a, re.I))
            if nq and na and not (nq & na):
                return f"{lab} differs: QVC {'/'.join(sorted(nq))}, Amazon {'/'.join(sorted(na))}"
        # a collab edition ("x LoveShackFancy") on Amazon only: QVC's shade line doesn't carry it until its shade list says so
        cm = re.search(r"\sx\s+([A-Z][A-Za-z]+)", a)
        if cm and cm.group(1).lower() not in q.lower():
            return f"collab edition (x {cm.group(1)}) not named on QVC"
        # soft line words are fine alone, but a soft word plus another product noun, or two soft words, is another product
        # (Pro Balm vs Primer, POREfectly Hydrated vs Porefessional)
        # MATCHING_PRINCIPLES.md (Nick, Nov 20): one difference can still be the same product (the check decides);
        # several together make it another product. Pearl / Lite / Max count like the other line words.
        soft = [v for v in sorted(VARIANT | HARD_VARIANT | {"hydrated", "hydrating"}) if (v in set(words(q))) != (v in set(words(a)))]
        if soft and ((tq and ta - tq) or len(soft) >= 2):   # tq empty: no QVC type to differ from (Algenist leads)
            return f"line word{'s' if len(soft) > 1 else ''} {'/'.join(soft)} on one side" + (f" with another product type ({'/'.join(sorted(ta - tq))})" if ta - tq else "")
        # a refill is a refill; "refillable" describes the jar (MATCHING_PRINCIPLES.md)
        if bool(re.search(r"\brefill\b", q, re.I)) != bool(re.search(r"\brefill\b", a, re.I)):
            return "refill on one side only"
        st = amazon_set(a)
        if st and not qvc_mixed:
            return f"Amazon listing is a set ({st}); the QVC item is one product"
        if (not tq or not ta) and confidence != "high":
            return "no product type on one side and the match isn't high confidence"
    # what's in the item: the product page's Includes list comes first (Nick, Dec 9, 2026: "the product information for
    # what is in the products or sets is typically on the product page description"); the item name only without it
    qz = qc if contents and (sizes(qc)["oz"] or sizes(qc)["g"]) else q + " ; " + qc
    qs, as_ = sizes(qz), sizes(a)
    # mini / trial / travel / deluxe on one side only: a block unless both sizes are stated and agree ("a Mini page never
    # matches a full-size listing"). Nick's leads bypass the gate (10 of his 329 QVC pairs differ on "mini").
    if not lead and bool(SMALL.search(qc if contents else q)) != bool(SMALL.search(a)):
        if size_off(qz, a, pack_qty) is not False:
            return "mini / travel / trial size on one side only"
    # a size outside 3.5% is a block only when QVC sells the Amazon size as its own item (a real second size); else the
    # check decides (reformulations: Studio Fix 15 g -> 12 g; one-size products: 4 g vs 5 g). size_off() tells the caller.
    so = size_off(qz, a, pack_qty)
    if so and sold_sizes:
        for k in ("oz", "g"):
            for x in as_[k][:1]:
                for v in (x, x / max(int(pack_qty or 1), 1)):
                    if any(abs(v - y) / max(v, y) <= 0.035 for y in sold_sizes.get(k, [])):
                        return f"{so}; QVC sells the Amazon size as another item"
    if so and not lead:
        vc = variant_conflict(q, a)
        if vc:   # several differences together make another product (Nick, Nov 20)
            return f"{so} and a line word differs ({', '.join(vc)})"
    # super-size / mini on one side only isn't a block (round 3: Nick's leads pair the Super-Size Eye Duo with 0.68 oz
    # listings): variant_conflict lowers the pair, and the daily run holds it until the QVC size is read and agrees
    return None


def amazon_units(title):
    """Units of the same product in one Amazon listing (duo, 2x, pack of 2 ...); 1 when not stated."""
    t = (title or "").lower()
    m = re.search(r"pack of (\d+)|(\d+)[- ]?pack\b|set of (\d+)|\((\d+)\s*[x×]\s*\d", t)
    if m:
        return int(next(g for g in m.groups() if g))
    if re.search(r"\b(duo|twin ?pack|2[- ]?count)\b", t):
        return 2
    if re.search(r"\btrio\b", t):
        return 3
    return 1


def variant_conflict(qvc_name, amazon_title):
    """A line / variant word on one side only (Detailer, Tinted, Rich ...): not a block, it lowers the pair to medium
    so the match check decides (Lead DB review round 3: Nick's lead pairs Tinted Day Defense Duo with B0BRQPPLPC)."""
    wq, wa = set(words(qvc_name)), set(words(amazon_title))
    out = [v for v in sorted(VARIANT | HARD_VARIANT) if (v in wq) != (v in wa)]
    if bool(BIG.search(qvc_name or "")) != bool(BIG.search(amazon_title or "")):
        out.append("super-size")
    tq, ta = types_of(qvc_name), types_of(amazon_title)
    if not tq and ta and not ta <= {"serum", "treatment", "oil", "gel"}:
        out.append("no QVC product type")
    return out
