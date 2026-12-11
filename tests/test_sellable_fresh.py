"""A "can't list" answer is asked again after an hour when a lead is added; an OK answer is kept 14 days."""
from datetime import datetime, timedelta, timezone

from app import sellable

NOW = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)


def row(list_ok, age):
    recent = NOW - timedelta(minutes=5)
    return {"fba_checked_at": recent, "amz_brand_checked_at": recent, "list_ok": list_ok, "list_checked_at": NOW - age}


def test_old_block_is_asked_again():
    assert not sellable._fresh(row(False, timedelta(days=9)), NOW)
    assert not sellable._fresh(row(False, timedelta(hours=2)), NOW)


def test_recent_block_and_ok_answers_are_kept():
    assert sellable._fresh(row(False, timedelta(minutes=30)), NOW)
    assert sellable._fresh(row(True, timedelta(days=9)), NOW)
    assert not sellable._fresh(row(True, timedelta(days=15)), NOW)


def test_never_checked():
    assert not sellable._fresh(None, NOW)
