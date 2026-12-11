"""Recovery: units Amazon paid for stay in "lost" (Nick, Dec 11, 2026)."""
from app.profit import lost_units
from app.recovery import paid_by_plan


def test_paid_units_are_added_back():
    assert lost_units(0, 80, 80) == 80        # FBA19NB0ZGFS: Seller Central shows 0 missing after paying for 80
    assert lost_units(35, 413, 453) == 448    # FBA196MLVS5R


def test_not_counted_twice_or_below_what_was_paid():
    assert lost_units(5, 5, 5) == 5           # still listed as missing: the same 5 units
    assert lost_units(0, 51, 34) == 51
    assert lost_units(7, 0, 20) == 7          # nothing paid: Seller Central's number, not the API's


def test_paid_by_plan_nets_clawbacks():
    rows = [{"reimbursement_id": "1", "sku": "A", "case_id": "c1", "reason": "Lost_Inbound", "qty_cash": 5, "orig_id": None},
            {"reimbursement_id": "2", "sku": "A", "case_id": None, "reason": "Reimbursement_Reversal", "qty_cash": -2, "orig_id": "1"},
            {"reimbursement_id": "3", "sku": "B", "case_id": "c9", "reason": "Lost_Inbound", "qty_cash": 4, "orig_id": None}]
    assert paid_by_plan(rows, {"c1": "P1"}) == {("P1", "A"): 3}
