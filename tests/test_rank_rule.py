"""To review's rank rule (Nick, Nov 24 and Dec 8, 2026)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "jobs", "sephora"))
from daily_watch import rank_rule  # noqa: E402


def m(rank=None, rank30=None, sold=None):
    return {"sales_rank": rank, "rank_avg30": rank30, "monthly_sold": sold}


def test_no_rank_no_sales_fails_at_any_roi():
    for roi in (0.2, 0.5, 0.97, 5.0, None):
        assert rank_rule(roi, m())
        assert rank_rule(roi, m(0, 0, 0))
    assert rank_rule(0.97, {})


def test_high_roi_passes_with_any_rank_or_sales():
    assert rank_rule(0.97, m(rank=1_200_000)) is None
    assert rank_rule(0.97, m(rank30=1_200_000)) is None
    assert rank_rule(0.97, m(sold=50)) is None


def test_under_50_unchanged():
    assert rank_rule(0.3, m(rank30=299_999)) is None
    assert rank_rule(0.3, m(rank30=300_000, sold=50))
    assert rank_rule(0.3, m(rank=1000))
    assert rank_rule(0.3, m(sold=50)) is None
