"""QVC duos / trios / sets: how many Amazon units one QVC item gives (Dec 9, 2026)."""
import importlib.util
import os

_p = os.path.join(os.path.dirname(__file__), "..", "jobs", "qvc", "qvc_build.py")
_s = importlib.util.spec_from_file_location("qvc_build", _p)
qb = importlib.util.module_from_spec(_s)
_s.loader.exec_module(qb)


def test_same_item_multiples():
    assert qb.units_of("Westmore Beauty Super-Size 60 Second Eye Duo") == (2, False)
    assert qb.units_of("SERIOUS SKINCARE Lash Bath Twinpack") == (2, False)
    assert qb.units_of("SERIOUS SKINCARE C3 C-Cream SPF Duo") == (2, False)


def test_single():
    assert qb.units_of("SERIOUS SKINCARE Insta-Tox Facial Serum") == (1, False)


def test_mixed_sets_are_held():
    assert qb.units_of("SERIOUS SKINCARE Reverse Lift & Firming Trio") == (3, True)
    assert qb.units_of("SERIOUS SKINCARE C3 Vitamin C 5-Piece Set") == (5, True)
    assert qb.units_of("Westmore Beauty 60 Second Blush Effects Set")[1] is True


def test_requalify_divides_by_units_and_adds_sh():
    row = {"price_hi": 54.0, "price_lo": 54.0, "on_sale": False, "sale_price": None, "buybox": 40.0, "fba_low": None,
           "bb_avg90": None, "referral_pct": 0.15, "fba_fee": 5.0, "extra": {"pack_qty": 1, "qvc_units": 2}}
    qb.requalify(row, 6.0)
    assert row["extra"]["cost"] == 30.0   # (54 + 6) / 2


def test_mixed_set_without_share_has_no_roi():
    row = {"price_hi": 90.0, "roi_now": 1.0, "roi_avg90": 1.0, "watch_price": 10.0, "extra": {"qvc_set": True, "qvc_units": 3}}
    qb.requalify(row, 5.0)
    assert row["roi_now"] is None and row["watch_price"] is None


def _p(item, name):
    return {"skuId": item, "name": name}


def test_relink_follows_product_to_new_item():
    prods = [_p("A800001", "SERIOUS SKINCARE Reverse Lift Serum Super-Size Duo"), _p("A800002", "SERIOUS SKINCARE Lash Bath Twinpack")]
    got = qb.relink("serious-skincare-reverse-lift-serum-duo", "Serious Skincare", prods)
    assert got and got["skuId"] == "A800001"


def test_relink_needs_a_clear_match():
    prods = [_p("A800003", "SERIOUS SKINCARE Reverse Lift Cream In-Tense Duo"), _p("A800004", "SERIOUS SKINCARE C Serum Duo")]
    assert qb.relink("serious-skincare-reverse-lift-serum-duo", "Serious Skincare", prods) is None


import importlib.util as _iu, os as _os
_s = _iu.spec_from_file_location("qvc_match", _os.path.join(_os.path.dirname(__file__), "..", "jobs", "qvc", "qvc_match.py"))
QM = _iu.module_from_spec(_s); _s.loader.exec_module(QM)


def test_gate_catches_review_cases():
    g = QM.gate
    assert g("Josie Maran Mega-Size 24oz Argan Sugar Balm Body Scrub", "Josie Maran Whipped Argan Oil Body Butter 8 oz", "high")
    assert g("Westmore Beauty Body Coverage Perfector", "Westmore Beauty Face Coverage Perfector", "high")
    # Nick, Dec 10, 2026: a title size plus a one-side word goes to the photo check, not a block
    assert g("Dr. Denese HydroShield Face Serum 1 oz", "Dr. Denese HydroShield Ultra Face Serum 1.7 oz", "high") is None
    assert g("Benefit They're Real! Mascara Mini", "Benefit They're Real Mascara Full Size and Mini", "high")
    assert g("Benefit Porefessional Primer Duo", "Benefit Prime & Set Pore Pack Primer Set", "high")
    assert g("Algenist GENIUS Liquid Collagen", "Algenist GENIUS Liquid Collagen Lip Serum", "high")
    assert g("Lawless Forget The Filler Lip Plumping Gloss", "Lawless Forget The Filler Tinted Lip Balm", "high")


def test_gate_keeps_right_pairs():
    g = QM.gate
    assert g("Lawless Beauty Forget The Filler Lip Plumping Gloss", "Lawless Forget the Filler Lip Plumping Line Smoothing Gloss - Glazed", "high") is None
    assert g("Benefit Cosmetics Goof Proof Easy Shape & Fill Brow Pencil", "Benefit Goof Proof Brow Pencil, Medium, 0.01 Ounce", "high") is None
    assert QM.amazon_units("Benefit Badgal Bang! Mascara Duo Set (2×0.3 oz)") == 2


def test_review_round2():
    # round 3: variant words lower confidence (the check decides), never block: Nick's lead pairs Tinted with B0BRQPPLPC
    assert QM.variant_conflict("Benefit Precisely My Brow Pencil", "Benefit Precisely My Brow Detailer Microfine Pencil") == ["detailer", "microfine"]
    assert QM.variant_conflict("Dr. Denese SPF 40 Tinted Defense Day Cream", "Dr. Denese Broad Spectrum SPF 40 Defense Day Cream 2 oz") == ["tinted"]
    assert QM.gate("Lawless Forget The Filler Plumping Foundation", "Lawless Foundation Brush, 1 Count", "high")
    assert QM.gate("Westmore 60-Second Eye Effects Gel", "Westmore Beauty 60 Second Eye Effects Gel & Fan - 0.33 fl oz", "high")
    assert qb.units_of("Benefit Precisely My Brow Pencil & 24hr Brow Setter") == (2, True)
    assert qb.units_of("WEN by Chaz Dean 8-oz Botanical Hair & Scalp Tonic") == (1, False)


def test_set_split_a721753():
    # Nick, Dec 9, 2026: "Foundation with Brush" (A721753) -> the Foundation Brush listing is okay; if the foundation is
    # also on Amazon it's included. The set is one buy; each piece's cost share = its net / the pieces' total net.
    assert QM.gate("Lawless Forget The Filler Plumping Foundation with Brush", "LAWLESS Women's Foundation Brush, 1 Count", "high", True) is None
    assert QM.gate("Lawless Forget The Filler Plumping Foundation", "LAWLESS Women's Foundation Brush, 1 Count", "high")
    def row(asin, title, bb):
        return {"asin": asin, "product_id": "qvc:A721753", "sephora_name": "Lawless Forget The Filler Plumping Foundation with Brush", "amazon_title": title, "buybox": bb, "fba_fee": 5.0,
                "referral_pct": 0.15, "active": True, "match_reason": "score", "extra": {"qvc_set": True}}
    brush = row("B0CKY5144L", "LAWLESS Women's Foundation Brush, 1 Count", 30.0)
    found = row("B0FOUND001", "Lawless Forget The Filler Lip Plumping Foundation, Light", 50.0)
    found2 = row("B0FOUND002", "Lawless Forget The Filler Lip Plumping Foundation, Medium", 48.0)
    rows = [brush, found, found2]
    assert qb.share_sets(rows, "Lawless") == 3
    nb, nf = 30 - 4.5 - 5, 50 - 7.5 - 5
    assert abs(brush["extra"]["qvc_share"] - nb / (nb + nf)) < 1e-3
    assert found2["extra"]["qvc_share"] == found["extra"]["qvc_share"]   # shades: the same piece, not added
    assert len(brush["extra"]["set_pieces"]) == 2
    lone = [row("B0CKY5144L", "LAWLESS Women's Foundation Brush, 1 Count", 30.0)]
    qb.share_sets(lone, "Lawless")
    assert lone[0]["extra"]["qvc_share"] == 1.0   # the only piece on Amazon carries the whole cost


def test_set_parts_home_and_away():
    # Lead DB review, Dec 9, 2026: "&" inside a product or line name never splits a set
    assert qb.set_parts("Algenist GENIUS Liquid Collagen Home & Away Set") == []
    assert qb.set_parts("WEN by Chaz Dean 8-oz Botanical Hair & Scalp Tonic") == []
    assert qb.set_parts("Benefit Goof Proof Easy Shape & Fill Brow Pencil") == []
    assert len(qb.set_parts("Benefit Cosmetics Precisely My Brow Pencil & 24hr Brow Setter")) == 2
    assert len(qb.set_parts("Lawless Forget The Filler Plumping Foundation with Brush")) == 2
    rows = [{"asin": "B0B5FJ1GSV", "product_id": "qvc:A650679", "sephora_name": "Algenist GENIUS Liquid Collagen Home & Away Set",
             "amazon_title": "Algenist GENIUS Liquid Collagen Essence", "buybox": 60.0, "fba_fee": 5.0, "referral_pct": 0.15,
             "active": True, "match_reason": "score", "extra": {"qvc_set": True}}]
    assert qb.share_sets(rows, "Algenist") == 0 and rows[0]["extra"]["set_hold"] == "set contents unread"


def test_round5_review():
    g = QM.gate
    assert g("Benefit Cosmetics Roller Lash Curling & Lifting Mini", "Benefit Roller Lash Curling Mascara 0.3 oz", "high")
    assert g("Benefit Cosmetics The Porefessional Pore Minimizing Primer Mini", "Benefit POREfessional Primer Standard Size 0.75 oz", "high")
    assert g("Benefit Cosmetics They're Real! Mascara Mini", "Benefit They're Real Mascara", "high")
    # Nick, Dec 10, 2026: an Amazon mini under a bigger QVC item, one-side words and collab editions aren't blocks
    assert g("Benefit Cosmetics BADgal BANG! Volumizing Mascara Duo", "Benefit BADgal BANG Mascara Mini 0.14 oz", "high") is None
    assert g("Benefit Cosmetics The Porefessional Pore Minimizing Primer Duo", "BENEFIT POREfectly Hydrated - Porefessional Hydrating & smoothing pore primer duo", "medium") is None
    assert g("Dr. Denese - SPF 40 Tinted Defense Day Cream", "Dr. Denese Advanced SPF 30 Defense Day Cream | 2oz", "medium") is None
    a = "Lawless Women's x LoveShackFancy Forget The Filler Lip Plumping Gloss, Happy Thoughts"
    assert g("Lawless Beauty Forget The Filler Lip Plumping Gloss", a, "high") is None
    assert QM.special_edition(a, "Lawless Beauty Forget The Filler Lip Plumping Gloss") == "x LoveShackFancy"
    assert g("Lawless Beauty Forget The Filler Lip Plumping Gloss", "Lawless Forget the Filler Lip Plumping Line Smoothing Gloss - Glazed", "high") is None


def test_essence_is_its_own_product():
    assert QM.gate("Algenist GENIUS Liquid Collagen", "Algenist GENIUS Liquid Collagen Essence", "high")
    assert QM.gate("Algenist GENIUS Liquid Collagen", "Algenist GENIUS Liquid Collagen Serum - Firming and Hydrating Face Serum with Collagen + Vitamin E (30ml)", "high") is None


def test_photo_check_amazon_images_all_slots():
    # Nick, Dec 9, 2026: every Amazon image, largest variant per slot, MAIN first, as a 1000 px URL
    import importlib.util, io, json as _j, os as _o
    spec = importlib.util.spec_from_file_location("qvc_check", _o.path.join(_o.path.dirname(__file__), "..", "jobs", "qvc", "qvc_check.py"))
    qc = importlib.util.module_from_spec(spec); spec.loader.exec_module(qc)
    body = {"images": [{"images": [
        {"variant": "PT01", "link": "https://m.media-amazon.com/images/I/51pe7Y8q7rL.jpg", "width": 500},
        {"variant": "PT01", "link": "https://m.media-amazon.com/images/I/71VwLjxFs2L.jpg", "width": 2000},
        {"variant": "MAIN", "link": "https://m.media-amazon.com/images/I/7191MPbg+mL.jpg", "width": 2000},
        {"variant": "MAIN", "link": "https://m.media-amazon.com/images/I/415vlfisiaL._SL75_.jpg", "width": 75}]}]}
    qc.sp_token = lambda: "t"
    old = qc.urllib.request.urlopen
    qc.urllib.request.urlopen = lambda *a, **k: io.BytesIO(_j.dumps(body).encode())
    try:
        got = qc.amazon_images("B0FX6TQSQ3")
    finally:
        qc.urllib.request.urlopen = old
    assert got == ["https://m.media-amazon.com/images/I/7191MPbg+mL._SL1000_.jpg",
                   "https://m.media-amazon.com/images/I/71VwLjxFs2L._SL1000_.jpg"], got


def test_principles_alignment():
    # MATCHING_PRINCIPLES.md (Nov 20, 2026), applied to QVC (Lead DB, Dec 9, 2026)
    g, so = QM.gate, QM.size_off
    # 1. a word on one side only goes to the check, never a block (Nick, Dec 10, 2026)
    assert g("Benefit Precisely My Brow Pencil", "Benefit Precisely My Brow Pencil Max", "high") is None
    assert "max" in QM.variant_conflict("Benefit Precisely My Brow Pencil", "Benefit Precisely My Brow Pencil Max")
    assert g("Benefit Precisely My Brow Pencil", "Benefit Precisely My Brow Detailer Microfine Pencil", "high") is None
    assert QM.variant_conflict("Benefit Precisely My Brow Pencil", "Benefit Precisely My Brow Detailer Microfine Pencil")
    assert g("Benefit They're Real! Mascara Mini", "Benefit They're Real Mascara 0.3 oz", "high")   # mini still blocks
    # 2. size outside 3.5% goes to the check (reformulation, one-size product) unless QVC sells that size as its own item
    assert so("MAC Studio Fix Powder 15 g", "MAC Studio Fix Powder Plus Foundation 12 g")
    assert g("MAC Studio Fix Powder Plus Foundation 15 g", "MAC Studio Fix Powder Plus Foundation 12 g", "high") is None
    assert g("Josie Maran Argan Body Butter 8 oz", "Josie Maran Argan Body Butter 4 oz", "high", sold_sizes={"oz": [4.0], "g": []})
    assert g("Dr. Denese HydroShield Face Serum 1 oz", "Dr. Denese HydroShield Ultra Face Serum 1.7 oz", "high") is None  # size + word: check
    # 3. an Amazon set of QVC singles is a bundle; a piece QVC doesn't sell = no lead
    prods = [{"productId": "qvc:A1", "skuId": "A1", "name": "Benefit Precisely My Brow Pencil", "qvc": {"units": (1, False)}},
             {"productId": "qvc:A2", "skuId": "A2", "name": "Benefit 24hr Brow Setter Gel", "qvc": {"units": (1, False)}}]
    b = qb.bundle_of("Benefit Precisely My Brow Pencil & 24hr Brow Setter Gel Set", prods, "Benefit")
    assert b and [x["item"] for x in b] == ["A1", "A2"], b
    assert qb.bundle_of("Benefit Precisely My Brow Pencil & Gimme Brow Volumizing Gel", prods, "Benefit") is None
    # 4. versions match: renamed / reformulated / new packaging, and a different SPF
    assert g("Dr. Denese SPF 40 Defense Day Cream 4 oz", "NEW Dr. Denese Defense Day Cream SPF 30 Reformulated 4 oz", "high") is None
    # 6. refill isn't the jar; pack count counts like size
    assert g("Josie Maran Whipped Argan Body Butter 8 oz", "Josie Maran Whipped Argan Body Butter Refill 8 oz", "high")
    assert g("Josie Maran Whipped Argan Body Butter 8 oz", "Josie Maran Whipped Argan Body Butter Refillable Jar 8 oz", "high") is None
    assert so("Benefit Mascara 0.3 oz", "Benefit Mascara 0.6 oz (Pack of 2)", 2) is False


def test_includes_pieces_and_units():
    import qvc_build as B
    # A734795: "Includes: Two 4-oz Tinted Defense Day Creams SPF 40" = 2 of one product
    assert B.units_from_includes(["Two 4-oz Tinted Defense Day Creams SPF 40"], "Dr. Denese") == (2, False)
    # a brow set: two products, the spoolie is a free extra
    u, mixed = B.units_from_includes(["0.002-oz Precisely My Brow Pencil", "0.04-oz 24HR Brow Setter Clear", "Spoolie"], "Benefit")
    assert mixed and u == 2, (u, mixed)
    # the same cream in two sizes: mixed (no equal unit share)
    assert B.units_from_includes(["1.7-oz C-Restore Night Cream", "0.5-oz C-Restore Night Cream (travel size)"]) == (2, True)
    assert B.units_from_includes(["2 4-oz Body Lotions"]) == (2, False)
    assert B.units_from_includes(["4 oz Body Lotion"]) == (1, False)
    assert B.units_from_includes(["Cosmetic bag"]) is None


def test_includes_first_for_size_and_mini():
    import qvc_match as QM
    import qvc_build as B
    # the name says nothing about size; the Includes list does: sizes agree, so no size reason
    assert QM.size_off(B.qvc_size_text("Night Cream Duo", ["Two 1.7-oz Night Creams"]), "Brand Night Cream 1.7 oz") is False
    # Includes list beats a misleading name ("Mini" in a line name): full-size pieces of the Amazon size pass the mini rule
    why = QM.gate("Mini Miracle Night Cream", "Brand Mini Miracle Night Cream 1.7 oz", "high", False, ["1.7-oz Mini Miracle Night Cream"])
    assert not (why or "").startswith("mini"), why
    why = QM.gate("Miracle Night Cream Kit", "Brand Miracle Night Cream 1.7 oz", "high", False, ["0.5-oz Miracle Night Cream (travel size)"])
    assert why and "mini" in why, why


def test_block_review_dec10():
    """Nick's review of 22 blocked QVC pairs (Dec 10, 2026): 12 wrong blocks, 10 right."""
    g = QM.gate
    # free gift in the Amazon title
    assert g("Lawless Beauty Forget The Filler Lip Plumping Gloss",
             "Lawless Women's Queen Size Forget The Filler Lip Plumper Line Gloss With Mini Mascara Gift", "low") is None
    # a bag is a free extra, not a piece; "Sheer" goes to the check
    assert qb.units_of("Benefit Cosmetics Juice Stick Dewy Sheer Gel Blush & Bag Set") == (1, False)
    assert g("Benefit Cosmetics Juice Stick Dewy Sheer Gel Blush & Bag Set",
             "BENEFIT Juice Stick Dewy Gel Blush #Crystah (Strawberry Pink), 0.28 Ounce / 8 g", "low") is None
    # '&' between product words isn't a set (WEN cowash); '+' is
    assert QM.amazon_set("WEN 319 by Chaz Dean Daily Cleansing Treatment - Cleansing Conditioner for Hair, Shampoo & Conditioner Cowash, 32 oz") is None
    assert QM.amazon_set("Serious Skincare INSTA-TOX Wrinkle Smoothing Serum + Face Makeup Primer Set")
    # title size never blocks (Glycolic Cleanser: title 32 oz, label 12 fl oz)
    assert g("SERIOUS SKINCARE Super-Size Glycolic Cleanser 12oz", "Serious Skincare Glycolic Cleanser, 32 Ounce", "low") is None
    # Benetint "Rose-tinted"; Bella Spirit "Hydrating ... Shampoo Alternative"
    assert g("Benefit Cosmetics Benetint Cheek & Lip Stain", "Benefit Bene Tint Rose-tinted Lip & Cheek Stain, 0.2 Fl Oz", "medium") is None
    # right blocks stay
    assert g("Benefit Cosmetics The Porefessional Pore Minimizing Primer", "Benefit Cosmetics The POREfessional Good Cleanup Foaming Cleanser 5 oz / 147 mL", "low")
    assert g("Benefit Cosmetics 24hr Brow Setter Gel Mini", "Benefit 24-HR Brow Setter setting gel Clear 0.24 oz", "medium")
    assert g("SERIOUS SKINCARE Insta-Tox Facial Serum", "Serious Skincare INSTA-TOX Wrinkle Smoothing Serum + Face Makeup Primer Set", "medium")
    # better pair: a smaller listing is blocked when a listing with the QVC size is paired to the same item
    rows = [{"asin": "B00GX85PKI", "product_id": "qvc:A91087", "brand": "Dr. Denese", "active": True, "extra": {},
             "sephora_name": "Dr. Denese Super Size HydroShield Dream Cream 3.4 oz", "amazon_title": "Dr. Denese HydroShield Dream Cream 1.7 oz"},
            {"asin": "B07DD178TB", "product_id": "qvc:A91087", "brand": "Dr. Denese", "active": True, "extra": {},
             "sephora_name": "Dr. Denese Super Size HydroShield Dream Cream 3.4 oz", "amazon_title": "Dr. Denese HydroShield Dream Cream 3.4 oz"}]
    assert qb.better_pairs(rows) == 1 and not rows[0]["active"] and rows[1]["active"]
