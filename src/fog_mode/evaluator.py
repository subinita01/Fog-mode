"""Stream evaluator: recompute affected connections and commit with optimistic locking.

Flow for one TrainStatus change (train T at station S):
  1. Find connections whose leg A or leg B is T (GSI ByLegA / ByLegB).
  2. For each connection at S: read it, read its leg and fallback statuses,
     run the pure rules, and commit state + version in one transaction.
  3. If the state changed, the same transaction writes one PENDING alert to the outbox.

Replays are safe: the evaluator recomputes from current inputs (it never applies
deltas), and the version check stops two concurrent evaluations from overwriting
each other. An unchanged result writes nothing.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Mapping, Optional, Sequence, Tuple

from fog_mode.rules import (
    Config,
    Connection,
    Fallback,
    FallbackChoice,
    LegStatus,
    State,
    evaluate,
    explain,
    should_alert,
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

MAX_ATTEMPTS = 3
ALERT_TTL_SECONDS = 7 * 24 * 3600


def config_from_env(env: Mapping[str, str] = os.environ) -> Config:
    return Config(
        margin=int(env.get("MARGIN", 5)),
        recovery_buffer=int(env.get("RECOVERY_BUFFER", 2)),
        fresh_limit=float(env.get("FRESH_LIMIT", 5)),
        stale_limit=float(env.get("STALE_LIMIT", 15)),
    )


def train_key(train: str, service_date: str) -> str:
    return f"TRAIN#{train}#{service_date}"


def _leg(status: Optional[Mapping[str, Any]]) -> LegStatus:
    """Convert a stored TrainStatus item to a LegStatus. observed_at is epoch seconds in storage."""
    if status is None:
        return LegStatus(None, None, None)
    return LegStatus(
        delay=int(status["delay_min"]),
        platform=status.get("platform"),
        observed_at=float(status["observed_at"]) / 60.0,
        cancelled=bool(status.get("cancelled", False)),
    )


def _fallback_map(choice: Optional[FallbackChoice]) -> Optional[dict]:
    if choice is None:
        return None
    return {
        "train": choice.train,
        "sched_dep": choice.sched_dep,
        "verified": choice.verified,
        "slack": choice.slack,
    }


def connection_item(
    trip_id: str,
    n: int,
    station: str,
    service_date: str,
    leg_a_train: str,
    leg_b_train: str,
    sched_arr_a: int,
    sched_dep_b: int,
    fallbacks: Sequence[Tuple[str, int]],
) -> dict:
    """Build a new Connections item with state unset (the first evaluation sets it)."""
    pk = f"TRIP#{trip_id}"
    sk = f"CONN#{n:03d}"
    return {
        "PK": pk,
        "SK": sk,
        "GSI1PK": train_key(leg_a_train, service_date),
        "GSI1SK": f"{pk}#{sk}",
        "GSI2PK": train_key(leg_b_train, service_date),
        "GSI2SK": f"{pk}#{sk}",
        "station": station,
        "service_date": service_date,
        "leg_a_train": leg_a_train,
        "leg_b_train": leg_b_train,
        "sched_arr_a": sched_arr_a,
        "sched_dep_b": sched_dep_b,
        "fallbacks": [{"train": t, "sched_dep": d} for t, d in fallbacks],
        "version": 0,
    }


def evaluate_connection(store, pk: str, sk: str, now_min: float, cfg: Config, only_station: Optional[str] = None) -> str:
    """Re-evaluate one connection and commit if anything changed.

    Returns one of: "unchanged", "updated", "alerted", "skipped", "missing", "conflict",
    or "waiting" (never evaluated, and a leg has not reported yet).
    """
    for _ in range(MAX_ATTEMPTS):
        item = store.get_connection(pk, sk)
        if item is None:
            return "missing"
        station = item["station"]
        if only_station is not None and station != only_station:
            return "skipped"

        date = item["service_date"]
        prev_raw = item.get("state")
        prev_state = State(prev_raw) if prev_raw else None

        leg_a = _leg(store.get_status(train_key(item["leg_a_train"], date), station))
        leg_b = _leg(store.get_status(train_key(item["leg_b_train"], date), station))
        if prev_state is None and (leg_a.observed_at is None or leg_b.observed_at is None):
            # RULES.md section 6: no first evaluation until both legs have reported.
            return "waiting"
        fallbacks = tuple(
            Fallback(
                train=f["train"],
                sched_dep=int(f["sched_dep"]),
                status=_leg(store.get_status(train_key(f["train"], date), station)),
            )
            for f in item.get("fallbacks", [])
        )
        conn = Connection(
            station=station,
            sched_arr_a=int(item["sched_arr_a"]),
            sched_dep_b=int(item["sched_dep_b"]),
            leg_a=leg_a,
            leg_b=leg_b,
            fallbacks=fallbacks,
        )

        transfers = store.get_transfers(station)
        result = evaluate(conn, now_min, transfers, cfg, prev_state)
        fallback = _fallback_map(result.fallback)

        state_changed = prev_state is not result.state
        same_slack = item.get("slack") == result.slack
        same_fallback = item.get("fallback") == fallback
        if not state_changed and same_slack and same_fallback:
            return "unchanged"

        expected_version = int(item.get("version", 0))
        new_version = expected_version + 1
        fields = {
            "state": result.state.value,
            "slack": result.slack,
            "fallback": fallback,
            "state_since": int(now_min * 60) if state_changed else item.get("state_since", int(now_min * 60)),
        }

        alert = None
        if should_alert(prev_state, result):
            alert = {
                "PK": f"ALERT#{pk}#{sk}#v{new_version}",
                "connection_pk": pk,
                "connection_sk": sk,
                "from_state": prev_state.value,
                "to_state": result.state.value,
                "slack": result.slack,
                "fallback": fallback,
                "receipt": explain(conn, now_min, transfers, cfg, result, prev_state),
                "status": "PENDING",
                "created_at": int(time.time()),
                "ttl": int(time.time()) + ALERT_TTL_SECONDS,
            }

        if store.commit(pk, sk, expected_version, fields, alert):
            if alert is not None:
                return "alerted"
            return "updated"
        # Lost a race with another evaluation: re-read and recompute.
    return "conflict"


def process_change(store, train: str, service_date: str, station: str, now_min: float, cfg: Config) -> list:
    """Re-evaluate every connection that depends on this train at this station."""
    key = train_key(train, service_date)
    outcomes = []
    for pk, sk in store.query_connections(key):
        outcomes.append(evaluate_connection(store, pk, sk, now_min, cfg, only_station=station))
    return outcomes


def changed_statuses(records: Sequence[Mapping[str, Any]]) -> list:
    """Pull (PK, station) out of DynamoDB stream records. Removals are ignored."""
    seen = []
    for rec in records:
        if rec.get("eventName") == "REMOVE":
            continue
        new = rec.get("dynamodb", {}).get("NewImage")
        if not new:
            continue
        pk = new["PK"]["S"]
        sk = new["SK"]["S"]
        station = sk.split("#", 1)[1]
        key = (pk, station)
        if key not in seen:
            seen.append(key)
    return seen


# ---- Real DynamoDB implementation ------------------------------------------------

class DynamoStore:
    def __init__(self, names: Mapping[str, str]):
        import boto3  # lazy: the pure code and tests do not need AWS libraries

        self.dynamodb = boto3.resource("dynamodb")
        # Low-level client for transactions. resource.meta.client serializes Python
        # values itself, so passing it TypeSerializer output double-wraps every value.
        self._client = boto3.client("dynamodb")
        self.names = dict(names)
        self._transfers_cache: dict = {}
        self._status = self.dynamodb.Table(self.names["status"])
        self._conns = self.dynamodb.Table(self.names["connections"])
        self._transfers = self.dynamodb.Table(self.names["transfers"])

    def get_status(self, tk: str, station: str):
        r = self._status.get_item(Key={"PK": tk, "SK": f"STN#{station}"}, ConsistentRead=True)
        return r.get("Item")

    def get_connection(self, pk: str, sk: str):
        r = self._conns.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True)
        return r.get("Item")

    def query_connections(self, tk: str) -> list:
        found, seen = [], set()
        for index, attr in (("ByLegA", "GSI1PK"), ("ByLegB", "GSI2PK")):
            kwargs = {
                "IndexName": index,
                "KeyConditionExpression": f"{attr} = :pk",
                "ExpressionAttributeValues": {":pk": tk},
            }
            while True:
                r = self._conns.query(**kwargs)
                for it in r.get("Items", []):
                    k = (it["PK"], it["SK"])
                    if k not in seen:
                        seen.add(k)
                        found.append(k)
                if "LastEvaluatedKey" not in r:
                    break
                kwargs["ExclusiveStartKey"] = r["LastEvaluatedKey"]
        return found

    def list_connections(self):
        """Yield every connection with the fields the sweeper needs. A full scan: fine at demo scale."""
        kwargs = {
            "ProjectionExpression": "PK, SK, #st, service_date, sched_dep_b, fallbacks",
            "ExpressionAttributeNames": {"#st": "state"},
        }
        while True:
            r = self._conns.scan(**kwargs)
            yield from r.get("Items", [])
            if "LastEvaluatedKey" not in r:
                break
            kwargs["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    def get_transfers(self, station: str):
        if station not in self._transfers_cache:
            from fog_mode.rules import TransferTable

            entries = {}
            kwargs = {
                "KeyConditionExpression": "PK = :pk AND begins_with(SK, :p)",
                "ExpressionAttributeValues": {":pk": f"STN#{station}", ":p": "PAIR#"},
            }
            while True:
                r = self._transfers.query(**kwargs)
                for it in r.get("Items", []):
                    pair = it["SK"][len("PAIR#"):]
                    entries[pair] = int(it["minutes"])
                if "LastEvaluatedKey" not in r:
                    break
                kwargs["ExclusiveStartKey"] = r["LastEvaluatedKey"]
            self._transfers_cache[station] = TransferTable.from_json({station: entries})
        return self._transfers_cache[station]

    def commit(self, pk: str, sk: str, expected_version: int, fields: Mapping[str, Any], alert: Optional[Mapping[str, Any]]) -> bool:
        from botocore.exceptions import ClientError
        from boto3.dynamodb.types import TypeSerializer

        ser = TypeSerializer().serialize
        values = {
            ":state": fields["state"],
            ":slack": fields["slack"],
            ":fb": fields["fallback"],
            ":ss": fields["state_since"],
            ":nv": expected_version + 1,
            ":ev": expected_version,
        }
        items = [
            {
                "Update": {
                    "TableName": self.names["connections"],
                    "Key": {"PK": ser(pk), "SK": ser(sk)},
                    "UpdateExpression": "SET #state = :state, #slack = :slack, #fb = :fb, #ss = :ss, #ver = :nv",
                    "ConditionExpression": "#ver = :ev",
                    "ExpressionAttributeNames": {
                        "#state": "state",
                        "#slack": "slack",
                        "#fb": "fallback",
                        "#ss": "state_since",
                        "#ver": "version",
                    },
                    "ExpressionAttributeValues": {k: ser(v) for k, v in values.items()},
                }
            }
        ]
        if alert is not None:
            items.append(
                {
                    "Put": {
                        "TableName": self.names["alerts"],
                        "Item": {k: ser(v) for k, v in alert.items()},
                        "ConditionExpression": "attribute_not_exists(PK)",
                    }
                }
            )
        try:
            self._client.transact_write_items(TransactItems=items)
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException":
                return False
            raise


_store = None
_cfg = None


def handler(event: Mapping[str, Any], context: Any = None) -> dict:
    """DynamoDB Stream handler for TrainStatus. Reports per-record failures for bisect/retry."""
    global _store, _cfg
    if _store is None:
        _store = DynamoStore(
            {
                "status": os.environ["TRAIN_STATUS_TABLE"],
                "connections": os.environ["CONNECTIONS_TABLE"],
                "transfers": os.environ["TRANSFERS_TABLE"],
                "alerts": os.environ["ALERTS_TABLE"],
            }
        )
        _cfg = config_from_env()

    now_min = time.time() / 60.0
    failures = []
    for rec in event.get("Records", []):
        try:
            for pk, station in changed_statuses([rec]):
                service_date = pk.rsplit("#", 1)[1]
                train = pk[len("TRAIN#"):].rsplit("#", 1)[0]
                outcomes = process_change(_store, train, service_date, station, now_min, _cfg)
                logger.info("%s at %s: %s", pk, station, outcomes)
        except Exception:
            logger.exception("failed to process record %s", rec.get("eventID"))
            failures.append({"itemIdentifier": rec["dynamodb"]["SequenceNumber"]})
    return {"batchItemFailures": failures}
