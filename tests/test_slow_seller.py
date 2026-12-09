"""Slow-seller rule (Nick, Dec 8, 2026)."""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "jobs", "sephora"))
import slow_seller as S  # noqa: E402

T = dt.date(2026, 12, 8)
NOW = S._km(T)


def at(days_ago):
    return NOW - days_ago * S.DAY


def product(rank, bb, offers=None, sold=None):
    """rank = [(days ago, rank)], bb = [(days ago, price or -1)]"""
    cs = [None] * 19
    cs[3] = [x for d, v in rank for x in (at(d), v)]
    cs[18] = [x for d, v in bb for x in (at(d), v, 0)]
    return {"csv": cs, "offers": offers or [], "monthlySold": sold}


SLOW, IN = [(500, 800_000)], [(500, 3000)]


def slow(p, roi=0.6):
    return S.slow_reason(p, roi, T)


def steps(fba=True, drops=6, size=1, back=False):
    csv, s, t = [at(40), 30], 30, 40
    for _ in range(drops):
        t -= 3
        s -= size
        csv += [at(t), s]
        if back:
            csv += [at(t - 1), s + size]
            s += size
    return [{"isFBA": fba, "stockCSV": csv}]


def test_slow_all_year():
    assert slow(product(SLOW, IN))


def test_sales_estimate_keeps():
    assert slow(product(SLOW, IN, sold=50)) is None


def test_limit_depends_on_roi():
    p = product([(500, 350_000)], IN)
    assert slow(p, 0.99) and slow(p, 1.0) is None
    assert slow(product([(500, 450_000)], IN), 1.5)


def test_one_good_month_keeps_even_without_buy_box():
    rank = [(500, 800_000), (200, 150_000), (165, 800_000)]
    assert slow(product(rank, IN)) is None
    assert slow(product(rank, [(500, 3000), (201, -1), (160, 3000)])) is None


def test_recovered_lately_keeps():
    assert slow(product([(500, 800_000), (31, 90_000)], IN)) is None


def test_scattered_buy_box_days_keep():
    bb = [x for d in range(360, 20, -4) for x in ((d, 3000), (d - 2, -1))]   # 2 days on, 2 off: 170 days in all
    assert slow(product(SLOW, bb)) is None


def test_needs_44_days_in_a_row():
    assert slow(product(SLOW, [(200, 3000), (157, -1)])) is None   # 43 days
    assert slow(product(SLOW, [(200, 3000), (155, -1)]))           # 45 days


def test_no_buy_box_or_no_rank_keeps():
    assert slow(product(SLOW, [])) is None
    assert slow(product([], IN)) is None
    assert S.slow_reason({}, 0.6, T) is None


def test_stock_steps_keep():
    assert slow(product(SLOW, IN, steps())) is None


def test_stock_that_does_not_count():
    assert slow(product(SLOW, IN, steps(fba=False)))      # FBM sells on other channels
    assert slow(product(SLOW, IN, steps(size=8, drops=3)))  # sharp drops: FC transfer
    assert slow(product(SLOW, IN, steps(back=True)))      # given back
    assert slow(product(SLOW, IN, steps(drops=4)))        # too few


def test_worth_checking():
    assert S.worth_checking({"rank_avg30": 500_000})
    assert S.worth_checking({})
    assert not S.worth_checking({"rank_avg30": 20_000})
    assert not S.worth_checking({"rank_avg30": 500_000, "monthly_sold": 50})


def _new(rank, variations=0, bb_days=30, age=40):
    t0 = S._km(T) - age * S.DAY
    bb = [t0, 2000, 0] + ([t0 + bb_days * S.DAY, -1, -1] if bb_days < age else [])
    csv = [None] * 36
    csv[3], csv[18] = [t0, rank], bb
    return {"csv": csv, "trackingSince": t0, "variations": [{}] * variations}


def test_new_shared_rank():
    assert "5 variations" in S.new_reason(_new(94_000, 5), T)
    assert "nothing shows this one sells" in S.new_reason(_new(39_000, 5), T)   # shared rank, no own sales
    assert S.reason(_new(94_000, 5), 0.5, T).startswith(S.NEW_TAG)


def test_new_single():
    assert S.new_reason(_new(250_000), T)
    assert S.new_reason(_new(180_000), T) is None
    assert S.new_reason(_new(250_000, bb_days=3), T) is None
    assert S.new_reason(_new(250_000, age=500), T) is None
    assert S.new_reason({**_new(250_000), "monthlySold": 50}, T) is None


def test_new_recent_stock_keeps():
    p = _new(250_000)
    steps = [x for d, s in ((11, 9), (9, 7), (6, 5), (4, 4), (2, 2), (0, 1)) for x in (S._km(T) - d * S.DAY, s)]
    p["offers"] = [{"isFBA": True, "stockCSV": steps}]
    assert S.new_reason(p, T) is None


def test_new_recent_months_when_stocked():
    p = _new(50_000, 5, age=200)
    t0 = S._km(T) - 200 * S.DAY
    p["csv"][3] = [t0, 50_000, S._km(T) - 100 * S.DAY, 280_000]
    # no offer data: the strong launch month passes the rank check, so only the missing sales of its own flag it
    assert "nothing shows this one sells" in S.new_reason(p, T)
    p["csv"][11] = [t0, 3]
    assert "last 90 days" in S.new_reason(p, T)             # sellers all along: judged on the last 90 days


def test_new_shared_rank_with_own_sales_keeps():
    p = _new(39_000, 5)
    steps = [x for d, s in ((11, 9), (9, 7), (6, 5), (4, 4), (2, 2), (0, 1)) for x in (S._km(T) - d * S.DAY, s)]
    p["offers"] = [{"isFBA": True, "stockCSV": steps}]
    assert S.new_reason(p, T) is None


def test_recent_estimate_keeps():
    p = _new(94_000, 5)
    assert S.new_reason(p, T)
    p["monthlySoldHistory"] = [S._km(T) - 40 * S.DAY, 50, S._km(T) - 20 * S.DAY, 0]
    assert S.new_reason(p, T) is None                      # an estimate 40 days ago, gone now: still not slow
    p["monthlySoldHistory"] = [S._km(T) - 200 * S.DAY, 50, S._km(T) - 150 * S.DAY, 0]
    assert S.new_reason(p, T)                              # only long ago: doesn't count
