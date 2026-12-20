"""Ingest one train-status update into TrainStatus.

Design points (docs/RULES.md section 9):
- observed_at is set here, from this Lambda's clock, never from the source.
- A write is applied only if its seq is greater than the stored seq for the same
  train, date and station. Older or duplicate updates are dropped, not applied.
- The item carries a TTL so old service days expire on their own.
"""

from __future__ import annotations

import os
import time
from decimal import Decimal
from typing import Any, Mapping, Optional

TTL_SECONDS = 2 * 24 * 3600  # keep two days of status
REQUIRED = ("train_no", "service_date", "station", "seq", "delay_min")
SEQ_GUARD = "attribute_not_exists(seq) OR seq < :new_seq"


class InvalidEvent(ValueError):
    pass


def build_item(event: Mapping[str, Any], now: float) -> dict:
    """Validate an update and shape it as a TrainStatus item.

    `now` is epoch seconds from the caller. It becomes observed_at.
    """
    missing = [k for k in REQUIRED if k not in event]
    if missing:
        raise InvalidEvent(f"missing fields: {missing}")

    seq = int(event["seq"])
    if seq < 0:
        raise InvalidEvent("seq must be non-negative")

    platform: Optional[str] = event.get("platform")
    if platform is not None:
        platform = str(platform)

    train = str(event["train_no"])
    date = str(event["service_date"])
    station = str(event["station"])

    return {
        "PK": f"TRAIN#{train}#{date}",
        "SK": f"STN#{station}",
        "delay_min": int(event["delay_min"]),
        "platform": platform,
        "cancelled": bool(event.get("cancelled", False)),
        "seq": seq,
        "observed_at": Decimal(str(now)),
        "ttl": int(now) + TTL_SECONDS,
    }


def apply_status(table, item: Mapping[str, Any]) -> bool:
    """Write the item only if its seq is newer. Returns True if applied."""
    try:
        table.put_item(
            Item=dict(item),
            ConditionExpression=SEQ_GUARD,
            ExpressionAttributeValues={":new_seq": item["seq"]},
        )
        return True
    except Exception as exc:  # botocore ClientError; checked by code, no import needed here
        response = getattr(exc, "response", None) or {}
        code = response.get("Error", {}).get("Code")
        if code == "ConditionalCheckFailedException":
            return False
        raise


_table = None


def handler(event: Mapping[str, Any], context: Any = None) -> dict:
    global _table
    if _table is None:
        import boto3  # imported lazily so the pure code can be tested without AWS libs

        _table = boto3.resource("dynamodb").Table(os.environ["TRAIN_STATUS_TABLE"])

    item = build_item(event, now=time.time())
    applied = apply_status(_table, item)
    return {"applied": applied, "PK": item["PK"], "SK": item["SK"], "seq": item["seq"]}
