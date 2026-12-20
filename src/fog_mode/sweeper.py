"""Sweeper: re-evaluate connections on a timer so silent trains turn UNKNOWN.

The evaluator only runs when a status changes. If a train's feed goes quiet, no
change arrives and the last state would stand forever. The sweeper runs every
minute and re-evaluates each active connection at the current time. The rules
then see the stale data and move the connection to UNKNOWN, with one alert.

A connection is swept only while its journey can still matter:
- Not when it is already UNKNOWN. Only fresh data can move it out of UNKNOWN,
  and fresh data reaches the evaluator through the stream.
- Not after its journey is over: SWEEP_GRACE_MIN minutes after the latest
  scheduled departure (leg B or any backup train). Without this cut-off, every
  finished trip would raise an UNKNOWN alert once its trains stop reporting.

Schedule times are local service-day minutes (docs/RULES.md). The local time is
UTC plus SERVICE_UTC_OFFSET_MIN.
"""

from __future__ import annotations

import logging
import os
import time
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any, Mapping

from fog_mode.evaluator import config_from_env, evaluate_connection
from fog_mode.rules import Config

logger = logging.getLogger(__name__)

DEFAULT_GRACE_MIN = 30


def service_minutes(now_epoch: float, service_date: str, utc_offset_min: int = 0) -> float:
    """Minutes since local midnight of service_date. Goes past 1440 the next day."""
    utc_midnight = datetime.combine(date.fromisoformat(service_date), datetime.min.time(), tzinfo=timezone.utc)
    return (now_epoch - utc_midnight.timestamp()) / 60.0 + utc_offset_min


def journey_end(item: Mapping[str, Any], grace_min: int = DEFAULT_GRACE_MIN) -> int:
    """Service-day minute after which this connection is no longer swept."""
    departures = [int(item["sched_dep_b"])] + [int(f["sched_dep"]) for f in item.get("fallbacks") or []]
    return max(departures) + grace_min


def due_for_sweep(item: Mapping[str, Any], now_epoch: float, utc_offset_min: int = 0,
                  grace_min: int = DEFAULT_GRACE_MIN) -> bool:
    if item.get("state") == "UNKNOWN":
        return False
    return service_minutes(now_epoch, item["service_date"], utc_offset_min) <= journey_end(item, grace_min)


def sweep(store, now_epoch: float, cfg: Config, utc_offset_min: int = 0,
          grace_min: int = DEFAULT_GRACE_MIN) -> dict:
    """Re-evaluate every due connection. Returns a count per outcome."""
    counts: Counter = Counter()
    now_min = now_epoch / 60.0
    for item in store.list_connections():
        if not due_for_sweep(item, now_epoch, utc_offset_min, grace_min):
            counts["not_due"] += 1
            continue
        counts[evaluate_connection(store, item["PK"], item["SK"], now_min, cfg)] += 1
    return dict(counts)


_store = None


def handler(event: Mapping[str, Any], context: Any = None) -> dict:
    """Runs on a schedule. The event content is ignored."""
    global _store
    if _store is None:
        from fog_mode.evaluator import DynamoStore

        _store = DynamoStore(
            {
                "status": os.environ["TRAIN_STATUS_TABLE"],
                "connections": os.environ["CONNECTIONS_TABLE"],
                "transfers": os.environ["TRANSFERS_TABLE"],
                "alerts": os.environ["ALERTS_TABLE"],
            }
        )
    counts = sweep(
        _store,
        time.time(),
        config_from_env(),
        utc_offset_min=int(os.environ.get("SERVICE_UTC_OFFSET_MIN", 0)),
        grace_min=int(os.environ.get("SWEEP_GRACE_MIN", DEFAULT_GRACE_MIN)),
    )
    logger.info("sweep: %s", counts)
    return counts
