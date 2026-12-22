"""Category-wide Sephora codes (ALLSCENTS, Dec 2026) and QVC cost shares / skipped brand pages (Dec 22, 2026)."""
import json
import os
import sys

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path[:0] = [os.path.join(ROOT, "jobs", "sephora"), os.path.join(ROOT, "jobs", "qvc")]
import common as C  # noqa: E402
import qvc_build as QB  # noqa: E402


def deals(*texts):
    return C.parse_deals([{"page": "home", "text": t} for t in texts], ["CHANEL", "KAYALI"])


def test_all_fragrance_code_is_priced():
    priced, rest = C.category_codes(deals("Get 20% off^‡^ ALL Fragrance", "Plus get 20% off^‡^ ALL fragrance with code ALLSCENTS."))
    assert [(x["category"], x["pct"], x["code"]) for x in priced] == [("fragrance", 0.2, "ALLSCENTS")] and not rest


def test_no_code_select_or_up_to_is_not_priced():
    assert C.category_codes(deals("Get 20% off ALL Fragrance"))[0] == []
    assert C.category_codes(deals("Up to 30% off all fragrance with code SCENTS30"))[0] == []
    assert C.category_codes(deals("20% off select fragrance with code SCENTS30"))[0] == []
    priced, rest = C.category_codes(deals("20% off all makeup with code MAKEUP20"))
    assert priced == [] and len(rest) == 1


def test_fragrance_names():
    f = lambda n: C.in_category({"sephora_name": n}, "fragrance")
    for n in ("CHANCE Eau de Toilette", "Skylar Black Sugar Hair & Body Mist", "Orange Blossom Cologne with White Lilac",
              "Bohemian Fig - Body + Hair Fragrance Mist", "Fragrance Sampler Set"):
        assert f(n), n
    for n in ("The Body Lotion Fragrance-Free – With 5 Peptides", "SPF 50 Mineral Fragrance Free Facial Sunscreen", "Blanche Body Wash",
              "Intense & Juicy Fragrance & Lip Oil Duo"):
        assert not f(n), n


def test_two_of_one_product_ignores_old_share():
    ex = {"qvc_set": True, "qvc_units": 2, "qvc_share": 0.285}
    assert QB.share_of_one(ex, ["Two 8-oz Phyto Pumpkin Face + Body Scrubs"], "Serious Skincare") == (2, None, True)
    assert QB.share_of_one(ex, [], "Serious Skincare") == (2, 0.285, False)
    assert QB.share_of_one(ex, ["2-oz Face Serum", "8-oz Body Cream"], "Serious Skincare") == (2, 0.285, False)


def test_skipped_brands_are_in_brands_json():
    slugs = {b["slug"] for b in json.load(open(os.path.join(ROOT, "jobs", "qvc", "brands.json")))["brands"]}
    assert QB.skip_brands() and QB.skip_brands() <= slugs
