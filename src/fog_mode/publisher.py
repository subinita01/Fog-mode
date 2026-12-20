"""Outbox publisher: send PENDING alerts to SNS, then mark them SENT.

Flow for one new Alerts item (from the Alerts table stream, INSERT events only):
  1. Re-read the alert. If it is gone or no longer PENDING, do nothing.
  2. Publish a readable message to the SNS topic.
  3. Mark it SENT with a condition that it is still PENDING, recording the SNS
     message id and the send time.

Delivery is at least once. If step 3 fails after step 2 succeeded, the record is
retried and the alert may be sent twice. It is never silently dropped: a failed
publish leaves the alert PENDING.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

SUBJECT_MAX = 100  # SNS limit for email subjects


def _num(value: Any) -> Optional[int]:
    """DynamoDB returns numbers as Decimal. Show them as plain ints."""
    if value is None:
        return None
    return int(value)


def _spare(slack: Optional[int]) -> str:
    return "slack unknown" if slack is None else f"{slack} min spare"


def format_subject(alert: Mapping[str, Any]) -> str:
    to_state = alert.get("to_state")
    slack = _num(alert.get("slack"))
    fallback = alert.get("fallback") or {}

    if to_state == "OK":
        text = f"Fog Mode: connection back to OK ({_spare(slack)})"
    elif to_state == "TIGHT":
        text = f"Fog Mode: connection is TIGHT ({_spare(slack)})"
    elif to_state == "MISSED":
        text = "Fog Mode: connection MISSED"
        if fallback.get("train"):
            text += f", backup {fallback['train']}"
    elif to_state == "UNKNOWN":
        text = "Fog Mode: connection status UNKNOWN (train data is stale)"
    else:
        text = f"Fog Mode: connection is now {to_state}"
    return text[:SUBJECT_MAX]


def format_body(alert: Mapping[str, Any]) -> str:
    receipt = alert.get("receipt") or {}
    lines = [
        f"Fog Mode alert: {alert.get('from_state')} -> {alert.get('to_state')}",
        f"Connection: {alert.get('connection_pk')} {alert.get('connection_sk')}",
        "",
    ]
    if receipt.get("summary"):
        lines += [receipt["summary"], ""]

    reasons = receipt.get("reasons") or []
    if reasons:
        lines.append("Why:")
        lines += [f"- {r}" for r in reasons]
        lines.append("")

    schedule = receipt.get("schedule") or {}
    delay = receipt.get("delay_min") or {}
    platform = receipt.get("platform") or {}
    age = receipt.get("data_age_min") or {}
    for leg, when in (("A", f"arrives {schedule.get('A_arrives')}"), ("B", f"departs {schedule.get('B_departs')}")):
        d, a = _num(delay.get(leg)), _num(age.get(leg))
        lines.append(
            f"Train {leg}: scheduled {when}, "
            f"delay {'unknown' if d is None else f'{d} min'}, "
            f"platform {platform.get(leg, 'unknown')}, "
            f"data {'missing' if a is None else f'{a} min old'}"
        )
    walk = _num(receipt.get("walk_min"))
    if walk is not None:
        worst = " (worst case, a platform is unknown)" if receipt.get("walk_is_worst_case") else ""
        lines.append(f"Walk between platforms: {walk} min{worst}")
    slack = _num(receipt.get("slack_min"))
    if slack is not None:
        lines.append(f"Slack: {slack} min (margin {_num(receipt.get('margin_min'))} min)")

    return "\n".join(lines) + "\n"


def format_message(alert: Mapping[str, Any]) -> Tuple[str, str]:
    return format_subject(alert), format_body(alert)


def publish_pending(alerts_table, sns, topic_arn: str, pk: str, now: Optional[float] = None) -> str:
    """Publish one alert if it is still PENDING.

    Returns "sent", "skipped" (already sent or not pending), "missing", or
    "raced" (published, but another worker marked it SENT first).
    """
    item = alerts_table.get_item(Key={"PK": pk}, ConsistentRead=True).get("Item")
    if item is None:
        return "missing"
    if item.get("status") != "PENDING":
        return "skipped"

    subject, body = format_message(item)
    response = sns.publish(TopicArn=topic_arn, Subject=subject, Message=body)

    try:
        alerts_table.update_item(
            Key={"PK": pk},
            UpdateExpression="SET #st = :sent, sent_at = :at, message_id = :mid",
            ConditionExpression="#st = :pending",
            ExpressionAttributeNames={"#st": "status"},
            ExpressionAttributeValues={
                ":sent": "SENT",
                ":pending": "PENDING",
                ":at": int(now if now is not None else time.time()),
                ":mid": response["MessageId"],
            },
        )
    except Exception as exc:  # botocore ClientError, checked by code
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            return "raced"
        raise
    return "sent"


def new_alert_keys(records) -> list:
    """PKs of inserted alerts in a DynamoDB stream batch, in order, without repeats."""
    keys = []
    for rec in records:
        if rec.get("eventName") != "INSERT":
            continue
        pk = rec.get("dynamodb", {}).get("Keys", {}).get("PK", {}).get("S")
        if pk and pk not in keys:
            keys.append(pk)
    return keys


_table = None
_sns = None


def handler(event: Mapping[str, Any], context: Any = None) -> dict:
    """Alerts table stream handler. Reports per-record failures so only those are retried."""
    global _table, _sns
    if _table is None:
        import boto3  # lazy: the pure code and tests do not need AWS libraries

        _table = boto3.resource("dynamodb").Table(os.environ["ALERTS_TABLE"])
        _sns = boto3.client("sns")
    topic_arn = os.environ["ALERTS_TOPIC_ARN"]

    failures = []
    for rec in event.get("Records", []):
        try:
            for pk in new_alert_keys([rec]):
                outcome = publish_pending(_table, _sns, topic_arn, pk)
                logger.info("alert %s: %s", pk, outcome)
        except Exception:
            logger.exception("failed to publish record %s", rec.get("eventID"))
            failures.append({"itemIdentifier": rec["dynamodb"]["SequenceNumber"]})
    return {"batchItemFailures": failures}
