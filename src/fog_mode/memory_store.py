"""In-memory store with the same interface as evaluator.DynamoStore.

Used by the tests and by the demo replay. Not for production.
"""

from __future__ import annotations

from typing import Optional

from fog_mode.evaluator import train_key
from fog_mode.rules import TransferTable


class InMemoryStore:
    def __init__(self, transfers: TransferTable, conflicts: int = 0) -> None:
        self.statuses = {}          # (train_key, station) -> item
        self.connections = {}       # (pk, sk) -> item
        self.alerts = {}            # PK -> item, insertion ordered
        self.transfers = transfers
        self.conflicts = conflicts  # force this many lost races before a commit succeeds
        self.commit_calls = 0

    # reads
    def get_status(self, tk: str, station: str) -> Optional[dict]:
        item = self.statuses.get((tk, station))
        return dict(item) if item else None

    def get_connection(self, pk: str, sk: str) -> Optional[dict]:
        item = self.connections.get((pk, sk))
        return dict(item) if item else None

    def query_connections(self, tk: str) -> list:
        return [
            (c["PK"], c["SK"])
            for c in self.connections.values()
            if c["GSI1PK"] == tk or c["GSI2PK"] == tk
        ]

    def list_connections(self):
        return [dict(c) for c in self.connections.values()]

    def get_transfers(self, station: str) -> TransferTable:
        return self.transfers

    # writes
    def put_status(self, train: str, station: str, delay: int, platform: Optional[str],
                   observed_epoch_s: int, cancelled: bool = False,
                   service_date: str = "2026-12-20") -> None:
        self.statuses[(train_key(train, service_date), station)] = {
            "PK": train_key(train, service_date),
            "SK": f"STN#{station}",
            "delay_min": delay,
            "platform": platform,
            "observed_at": observed_epoch_s,
            "cancelled": cancelled,
        }

    def commit(self, pk, sk, expected_version, fields, alert) -> bool:
        self.commit_calls += 1
        if self.conflicts > 0:
            self.conflicts -= 1
            # Simulate another writer committing first.
            self.connections[(pk, sk)]["version"] += 1
            return False
        c = self.connections[(pk, sk)]
        if c["version"] != expected_version:
            return False
        if alert is not None:
            if alert["PK"] in self.alerts:
                return False
            self.alerts[alert["PK"]] = dict(alert)
        c.update(fields)
        c["version"] = expected_version + 1
        return True
