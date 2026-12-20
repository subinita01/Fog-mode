"""Outbox publisher tests, using fakes for the Alerts table and SNS."""

from decimal import Decimal

import pytest

from fog_mode.publisher import (
    SUBJECT_MAX,
    format_body,
    format_subject,
    new_alert_keys,
    publish_pending,
)

TOPIC = "arn:aws:sns:eu-west-1:000000000000:alerts"


class ConditionFailed(Exception):
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class FakeTable:
    def __init__(self, items=(), race=False):
        self.items = {i["PK"]: dict(i) for i in items}
        self.race = race  # another worker marks the item SENT between our read and write

    def get_item(self, Key, ConsistentRead=False):
        item = self.items.get(Key["PK"])
        return {"Item": dict(item)} if item else {}

    def update_item(self, Key, UpdateExpression, ConditionExpression,
                    ExpressionAttributeNames, ExpressionAttributeValues):
        item = self.items[Key["PK"]]
        if self.race:
            item["status"] = "SENT"
        if item["status"] != ExpressionAttributeValues[":pending"]:
            raise ConditionFailed()
        item["status"] = ExpressionAttributeValues[":sent"]
        item["sent_at"] = ExpressionAttributeValues[":at"]
        item["message_id"] = ExpressionAttributeValues[":mid"]


class FakeSNS:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    def publish(self, TopicArn, Subject, Message):
        if self.fail:
            raise RuntimeError("SNS unavailable")
        self.sent.append({"TopicArn": TopicArn, "Subject": Subject, "Message": Message})
        return {"MessageId": f"msg-{len(self.sent)}"}


def alert(to_state="MISSED", from_state="TIGHT", slack=-11, status="PENDING", fallback=None, pk="ALERT#TRIP#001#CONN#001#v3"):
    return {
        "PK": pk,
        "connection_pk": "TRIP#001",
        "connection_sk": "CONN#001",
        "from_state": from_state,
        "to_state": to_state,
        "slack": Decimal(slack) if slack is not None else None,
        "fallback": fallback,
        "status": status,
        "receipt": {
            "summary": "Train A is projected to reach SDL at 16:52. Train B leaves at 16:55. The walk takes 14 min.",
            "reasons": [
                "Slack is -11 min, below 0, so the connection is missed.",
                "Suggested backup C-303 (departs 17:10) with 6 min slack.",
            ],
            "schedule": {"A_arrives": "16:40", "B_departs": "16:55"},
            "delay_min": {"A": Decimal(12), "B": Decimal(0)},
            "platform": {"A": "6", "B": "7"},
            "data_age_min": {"A": Decimal(0), "B": None},
            "walk_min": Decimal(14),
            "walk_is_worst_case": False,
            "slack_min": Decimal(-11),
            "margin_min": Decimal(5),
        },
    }


# ---- formatting -----------------------------------------------------------------

@pytest.mark.parametrize(
    "to_state, slack, fallback, expected",
    [
        ("OK", 7, None, "Fog Mode: connection back to OK (7 min spare)"),
        ("TIGHT", 1, None, "Fog Mode: connection is TIGHT (1 min spare)"),
        ("MISSED", -11, {"train": "C-303"}, "Fog Mode: connection MISSED, backup C-303"),
        ("MISSED", -11, None, "Fog Mode: connection MISSED"),
        ("UNKNOWN", None, None, "Fog Mode: connection status UNKNOWN (train data is stale)"),
        ("TIGHT", None, None, "Fog Mode: connection is TIGHT (slack unknown)"),
    ],
)
def test_subject_per_state(to_state, slack, fallback, expected):
    assert format_subject(alert(to_state=to_state, slack=slack, fallback=fallback)) == expected


def test_subject_respects_sns_limit():
    long_train = "X" * 200
    subject = format_subject(alert(fallback={"train": long_train}))
    assert len(subject) <= SUBJECT_MAX
    assert "\n" not in subject


def test_body_carries_receipt():
    body = format_body(alert())
    assert "Fog Mode alert: TIGHT -> MISSED" in body
    assert "Train A is projected to reach SDL at 16:52." in body
    assert "- Suggested backup C-303 (departs 17:10) with 6 min slack." in body
    assert "Train A: scheduled arrives 16:40, delay 12 min, platform 6, data 0 min old" in body
    assert "Train B: scheduled departs 16:55, delay 0 min, platform 7, data missing" in body
    assert "Walk between platforms: 14 min" in body
    assert "Slack: -11 min (margin 5 min)" in body
    assert "Decimal" not in body


def test_body_survives_empty_receipt():
    a = alert()
    a["receipt"] = {}
    body = format_body(a)
    assert "TIGHT -> MISSED" in body
    assert "delay unknown" in body


# ---- publishing -----------------------------------------------------------------

def test_pending_alert_is_sent_and_marked():
    a = alert()
    table, sns = FakeTable([a]), FakeSNS()
    assert publish_pending(table, sns, TOPIC, a["PK"], now=1000) == "sent"
    assert len(sns.sent) == 1
    assert sns.sent[0]["TopicArn"] == TOPIC
    assert sns.sent[0]["Subject"] == "Fog Mode: connection MISSED"
    stored = table.items[a["PK"]]
    assert stored["status"] == "SENT"
    assert stored["message_id"] == "msg-1"
    assert stored["sent_at"] == 1000


def test_already_sent_alert_is_not_resent():
    a = alert(status="SENT")
    table, sns = FakeTable([a]), FakeSNS()
    assert publish_pending(table, sns, TOPIC, a["PK"]) == "skipped"
    assert sns.sent == []


def test_replay_sends_once():
    a = alert()
    table, sns = FakeTable([a]), FakeSNS()
    assert publish_pending(table, sns, TOPIC, a["PK"]) == "sent"
    assert publish_pending(table, sns, TOPIC, a["PK"]) == "skipped"
    assert len(sns.sent) == 1


def test_missing_alert_is_ignored():
    table, sns = FakeTable(), FakeSNS()
    assert publish_pending(table, sns, TOPIC, "ALERT#nope") == "missing"
    assert sns.sent == []


def test_failed_publish_leaves_alert_pending():
    a = alert()
    table = FakeTable([a])
    with pytest.raises(RuntimeError):
        publish_pending(table, FakeSNS(fail=True), TOPIC, a["PK"])
    assert table.items[a["PK"]]["status"] == "PENDING"


def test_lost_race_is_reported_not_raised():
    a = alert()
    table, sns = FakeTable([a], race=True), FakeSNS()
    assert publish_pending(table, sns, TOPIC, a["PK"]) == "raced"
    assert table.items[a["PK"]]["status"] == "SENT"


# ---- stream parsing -------------------------------------------------------------

def test_only_inserts_are_picked_up():
    records = [
        {"eventName": "INSERT", "dynamodb": {"Keys": {"PK": {"S": "ALERT#1"}}}},
        {"eventName": "MODIFY", "dynamodb": {"Keys": {"PK": {"S": "ALERT#2"}}}},
        {"eventName": "REMOVE", "dynamodb": {"Keys": {"PK": {"S": "ALERT#3"}}}},
        {"eventName": "INSERT", "dynamodb": {"Keys": {"PK": {"S": "ALERT#1"}}}},
        {"eventName": "INSERT", "dynamodb": {"Keys": {"PK": {"S": "ALERT#4"}}}},
    ]
    assert new_alert_keys(records) == ["ALERT#1", "ALERT#4"]
