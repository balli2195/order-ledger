"""Slow-seller rule for To review (Nick, Dec 8, 2026). A slow suggestion stays open (re-priced daily, can be approved or
rejected) but shows on the Lead DB's "Slow sellers" tab instead of To review. Data: the Keepa recorder's full pull, no tokens.

Slow = all of these are true:
  - no monthly sales estimate;
  - in the past year the listing held a Buy Box RUN_DAYS (44) days in a row, with a sales rank: 14 days for the rank to
    recover after a restock (149 restocks: most of the recovery is in the first two weeks) + 30 days. A listing without such
    a stretch is never called slow: it may only look slow because it was out of stock or had no Buy Box;
  - its BEST 30-day average rank of the past year, Buy Box or not, is over the limit: 300,000, or 400,000 at 100%+ ROI;
  - its last 30 days also average over 300,000;
  - sellers' stock doesn't show it selling. Stock only ever KEEPS a listing (Keepa doesn't record it all the time): FBA
    sellers only (FBM stock also sells on other channels), step-wise drops of 1-2 units only (a sharp drop is usually an FC
    transfer), a drop given back within 7 days doesn't count; 5+ units on 4+ days inside any 30 days keeps the listing.

Newer listings (new_reason; Nick, Dec 8, 2026: newer leads on To review still looked slow) get a tighter check and their own
reason starting "New listing" (same Slow sellers tab since Dec 9, 2026). Newer = Keepa has tracked it under a year. Slow = all of these are true:
  - no monthly sales estimate;
  - rank per variation over the limit: best 30-day average rank (of the last 90 days when sellers had offers up on 60+ of
    them, so a strong launch can't hide that it stopped selling while in stock: Nick, Dec 9, 2026, B0GXWZF7G4; else of the
    past year) x number of variations (they share one rank, so each sells
    only part of it) over 300,000; a listing without variations, over 200,000;
  - a variation whose shared rank passes needs its own sign of sales (the FBA stock rule below): the shared rank may be
    another shade's sales (Nick, Dec 9, 2026: B0HQFRTCXC's 39k rank is shared with an older shade; no Buy Box since
    Nov 14, no FBA sellers);
  - one without variations held a Buy Box 7 days in a row (a new listing has no old rank to recover from);
  - FBA stock doesn't show 10+ units sold in any 30 days, or 5+ units on 4+ days in the last 30 days (recent sales count
    more: Nick, Dec 9, 2026, B0HM9CWTTG sold 8 units on 5 days Nov 28-Dec 8). Same step-wise drops as above.
"""
from __future__ import annotations

import datetime as dt

EPOCH = dt.date(2011, 1, 1)   # Keepa time: minutes since then
DAY = 1440
YEAR, WIN, WARM, MIN_RANKED = 365, 30, 14, 24
RUN_DAYS = WIN + WARM
LIMIT, LIMIT_HIGH, HIGH_ROI = 300_000, 400_000, 1.0
NEW_DAYS, NEW_LIMIT, NEW_RUN, NEW_UNITS, NEW_RANKED = 365, 200_000, 7, 10, 14
RECENT, RECENT_STOCKED = 90, 60
NEW_TAG = "New listing"   # reasons from the newer-listing rule start with this
STEP_MAX, STEP_GAP, GIVE_BACK, STOCK_UNITS, STOCK_DAYS = 2, 30, 7, 5, 4


def _km(d: dt.date) -> int:
    return (d - EPOCH).days * DAY


def daily(arr, step: int, today: dt.date) -> list:
    """A Keepa series as one value a day (noon), the last YEAR days, oldest first. None = no value that day."""
    arr = arr or []
    pts = [(arr[i], arr[i + 1]) for i in range(0, len(arr) - step + 1, step)]
    out, j, base = [], -1, _km(today) - YEAR * DAY
    for k in range(YEAR):
        t = base + (k + 1) * DAY - DAY // 2
        while j + 1 < len(pts) and pts[j + 1][0] <= t:
            j += 1
        v = pts[j][1] if j >= 0 else None
        out.append(v if v and v > 0 else None)
    return out


def best_window(rank: list):
    """Lowest 30-day average rank (at least MIN_RANKED of the 30 days ranked), or None."""
    best = None
    for i in range(len(rank) - WIN + 1):
        w = [x for x in rank[i:i + WIN] if x]
        if len(w) >= MIN_RANKED:
            v = sum(w) / len(w)
            best = v if best is None else min(best, v)
    return best


def tested(rank: list, bb: list) -> bool:
    """Held a Buy Box RUN_DAYS days in a row, with a ranked 30-day window after the warm-up."""
    start = None
    for i in range(len(bb) + 1):
        if i < len(bb) and bb[i]:
            start = i if start is None else start
            continue
        if start is not None and i - start >= RUN_DAYS:
            first = start + WARM if start > 0 else 0   # a stretch already going a year ago is past its warm-up
            if best_window(rank[first:i]) is not None:
                return True
        start = None
    return False


def step_drops(stock: list) -> list:
    """[(time, units)] of step-wise drops in one seller's stock history, less units given back within a week."""
    pts = [(stock[i], stock[i + 1]) for i in range(0, len(stock) - 1, 2)]
    moves = [(t2, s1 - s2) for (t1, s1), (t2, s2) in zip(pts, pts[1:])
             if 0 < abs(s1 - s2) <= STEP_MAX and t2 - t1 <= STEP_GAP * DAY]
    ups = [[t, -d] for t, d in moves if d < 0]
    out = []
    for t, d in moves:
        if d <= 0:
            continue
        for u in ups:
            if u[1] > 0 and t < u[0] <= t + GIVE_BACK * DAY:
                k = min(d, u[1])
                d -= k
                u[1] -= k
                if not d:
                    break
        if d:
            out.append((t, d))
    return out


def stock_sells(offers: list, today: dt.date, units: int = STOCK_UNITS, days: int = YEAR) -> bool:
    since = _km(today) - days * DAY
    ev = sorted(x for o in offers or [] if o.get("isFBA") and o.get("stockCSV")
                for x in step_drops(o["stockCSV"]) if x[0] > since)
    for i, (t, _) in enumerate(ev):
        w = [x for x in ev[i:] if x[0] < t + WIN * DAY]
        if sum(d for _, d in w) >= units and len({x // DAY for x, _ in w}) >= STOCK_DAYS:
            return True
    return False


def has_estimate(p: dict, today: dt.date) -> bool:
    """Amazon showed a monthly sales estimate now or at any time in the last 90 days. Such a listing is never slow
    (Nick, Dec 9, 2026: B0HQ4N29VZ got its first estimate, 50/mo, after he bought it; estimates come and go)."""
    if (p.get("monthlySold") or 0) > 0:
        return True
    h, since = p.get("monthlySoldHistory") or [], _km(today) - 90 * DAY
    return any(h[i] >= since and (h[i + 1] or 0) > 0 for i in range(0, len(h) - 1, 2)) or \
        any(h[i] < since and (h[i + 1] or 0) > 0 and (i + 2 >= len(h) or h[i + 2] >= since) for i in range(0, len(h) - 1, 2))


def worth_checking(m: dict) -> bool:
    """Cheap test on the daily run's numbers, so only possible slow sellers need the full history. rank_avg30 is Keepa's
    own average, a little off from ours, hence the margin. 30,000: a new listing's rank is split over its variations."""
    return not (m.get("monthly_sold") or 0) > 0 and (m.get("rank_avg30") or 10 ** 9) > 30_000


def new_reason(p: dict, today: dt.date):
    """Why a newer listing looks slow, or None."""
    since = p.get("trackingSince") or 0
    age = (_km(today) - since) // DAY
    if has_estimate(p, today) or since <= 0 or age > NEW_DAYS:
        return None
    cs = p.get("csv") or []
    rank = daily(cs[3] if len(cs) > 3 else None, 2, today)
    offers = daily(cs[11] if len(cs) > 11 else None, 2, today)   # new offer count
    stocked = sum(1 for x in offers[-RECENT:] if x) >= RECENT_STOCKED
    best = best_window(rank[-RECENT:] if stocked else rank)
    if best is None:
        last = [x for x in rank[-WIN:] if x]
        if len(last) < NEW_RANKED:
            return None
        best = sum(last) / len(last)
    n = max(len(p.get("variations") or []), 1)
    limit = LIMIT if n > 1 else NEW_LIMIT
    sells = stock_sells(p.get("offers"), today, NEW_UNITS) or stock_sells(p.get("offers"), today, STOCK_UNITS, WIN)
    if best * n <= limit:
        if n > 1 and not sells:
            return (f"{NEW_TAG} ({age} days): rank {best:,.0f} is shared by {n} variations, and nothing shows this one "
                    f"sells (no sales estimate, no FBA stock drops)")
        return None
    if n == 1:
        run = top = 0
        for x in daily(cs[18] if len(cs) > 18 else None, 3, today):
            run = run + 1 if x else 0
            top = max(top, run)
        if top < NEW_RUN:
            return None
    if sells:
        return None
    if n > 1:
        return (f"{NEW_TAG} ({age} days): best 30-day average rank {best:,.0f}, shared by {n} variations "
                f"= about {best * n:,.0f} each (slow over {limit:,})" + (" in the last 90 days, with sellers" if stocked else ""))
    return f"{NEW_TAG} ({age} days): best 30-day average rank {best:,.0f} (slow over {limit:,})"


def reason(p: dict, roi, today: dt.date):
    """The tab a suggestion belongs on: the main rule's reason, else the newer-listing one, else None (To review)."""
    return slow_reason(p, roi, today) or new_reason(p, today)


def slow_reason(p: dict, roi, today: dt.date):
    """Why the listing is a slow seller, or None. p = the full Keepa product."""
    if has_estimate(p, today) or roi is None:
        return None
    cs = p.get("csv") or []
    rank = daily(cs[3] if len(cs) > 3 else None, 2, today)
    bb = daily(cs[18] if len(cs) > 18 else None, 3, today)   # Buy Box series: time, price, shipping
    limit = LIMIT_HIGH if roi >= HIGH_ROI else LIMIT
    last = [x for x in rank[-WIN:] if x]
    if last and sum(last) / len(last) <= LIMIT:
        return None
    best = best_window(rank)
    if best is None or best <= limit or not tested(rank, bb) or stock_sells(p.get("offers"), today):
        return None
    return (f"Best 30-day average rank in the past year: {best:,.0f} (slow over {limit:,} at {roi * 100:.0f}% ROI)"
            + (f"; last 30 days {sum(last) / len(last):,.0f}" if last else ""))
