"""A QVC shade that is waitlisted or sold out isn't priced (Dec 11, 2026: Westmore A717123)."""
import importlib.util
import os

_p = os.path.join(os.path.dirname(__file__), "..", "jobs", "qvc", "qvc_daily.py")
_s = importlib.util.spec_from_file_location("qvc_daily", _p)
qd = importlib.util.module_from_spec(_s)
_s.loader.exec_module(qd)
f = qd.shade_not_buyable
STOCK = {"2W Warm": "Waitlist", "Rich": "Sold Out", "Rich Radiance": "In Stock", "1N Light": None}


def test_waitlisted_and_sold_out_are_held():
    assert "Waitlist" in f("Westmore Body Coverage Perfector 2W Warm 7 oz", STOCK)
    assert f("Westmore Perfector, Rich", STOCK)


def test_longest_shade_name_wins():
    assert f("Westmore Perfector - Rich Radiance", STOCK) is None


def test_unread_or_unnamed_shade_never_holds():
    assert f("Westmore Perfector 1N Light", STOCK) is None
    assert f("Westmore Perfector", STOCK) is None
    assert f("Westmore Perfector 2W Warm", {}) is None


def test_photo_check_shade_beats_the_title():
    assert f("Westmore Perfector Rich Radiance", STOCK, "2W Warm")
    assert f("Westmore Perfector 2W Warm", STOCK, "Rich Radiance") is None
