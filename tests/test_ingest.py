"""Ingest validation and the seq guard. Uses an in-memory fake table, so no AWS needed."""

import pytest

from fog_mode.ingest import InvalidEvent, apply_status, build_item


class ConditionalFailed(Exception):
    def __init__(self):
        self.response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeTable:
    """Mimics put_item with the seq guard: write only if new seq > stored seq."""

    def __init__(self):
        self.rows = {}

    def put_item(self, Item, ConditionExpression, ExpressionAttributeValues):
        assert ConditionExpression == "attribute_not_exists(seq) OR seq < :new_seq"
        key = (Item["PK"], Item["SK"])
        current = self.rows.get(key)
        new_seq = ExpressionAttributeValues[":new_seq"]
        if current is not None and not (current["seq"] < new_seq):
            raise ConditionalFailed()
        self.rows[key] = dict(Item)


def event(**overrides):
    base = {
        "train_no": "A-101",
        "service_date": "2026-12-20",
        "station": "SDL",
        "seq": 1,
        "delay_min": 0,
        "platform": "4",
    }
    base.update(overrides)
    return base


def test_item_keys_and_fields():
    item = build_item(event(), now=1000.0)
    assert item["PK"] == "TRAIN#A-101#2026-12-20"
    assert item["SK"] == "STN#SDL"
    assert item["delay_min"] == 0
    assert item["platform"] == "4"
    assert item["cancelled"] is False
    assert item["ttl"] == 1000 + 2 * 24 * 3600


def test_observed_at_comes_from_ingest_clock_not_source():
    item = build_item(event(observed_at=1.0), now=5000.0)
    assert float(item["observed_at"]) == 5000.0


def test_missing_platform_is_stored_as_none():
    item = build_item(event(platform=None), now=1.0)
    assert item["platform"] is None


@pytest.mark.parametrize("missing", ["train_no", "service_date", "station", "seq", "delay_min"])
def test_missing_required_field_rejected(missing):
    bad = event()
    del bad[missing]
    with pytest.raises(InvalidEvent):
        build_item(bad, now=1.0)


def test_negative_seq_rejected():
    with pytest.raises(InvalidEvent):
        build_item(event(seq=-1), now=1.0)


def test_newer_seq_applied():
    table = FakeTable()
    assert apply_status(table, build_item(event(seq=1, delay_min=0), now=1.0)) is True
    assert apply_status(table, build_item(event(seq=2, delay_min=4), now=2.0)) is True
    assert table.rows[("TRAIN#A-101#2026-12-20", "STN#SDL")]["delay_min"] == 4


def test_older_seq_dropped():
    table = FakeTable()
    apply_status(table, build_item(event(seq=5, delay_min=12), now=1.0))
    applied = apply_status(table, build_item(event(seq=3, delay_min=0), now=2.0))
    assert applied is False
    assert table.rows[("TRAIN#A-101#2026-12-20", "STN#SDL")]["delay_min"] == 12


def test_duplicate_seq_dropped():
    table = FakeTable()
    apply_status(table, build_item(event(seq=2, delay_min=4), now=1.0))
    assert apply_status(table, build_item(event(seq=2, delay_min=9), now=2.0)) is False
    assert table.rows[("TRAIN#A-101#2026-12-20", "STN#SDL")]["delay_min"] == 4


def test_different_service_dates_do_not_share_seq():
    table = FakeTable()
    apply_status(table, build_item(event(seq=9), now=1.0))
    other_day = build_item(event(seq=1, service_date="2026-12-21"), now=2.0)
    assert apply_status(table, other_day) is True


def test_other_errors_are_raised_not_swallowed():
    class Boom(Exception):
        response = {"Error": {"Code": "ProvisionedThroughputExceededException"}}

    class BrokenTable:
        def put_item(self, **kwargs):
            raise Boom()

    with pytest.raises(Boom):
        apply_status(BrokenTable(), build_item(event(), now=1.0))
