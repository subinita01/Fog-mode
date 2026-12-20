"""Sweeper tests: silent trains turn UNKNOWN, finished and UNKNOWN trips are left alone."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fog_mode.evaluator import connection_item, evaluate_connection
from fog_mode.memory_store import InMemoryStore
from fog_mode.rules import Config, TransferTable
from fog_mode.sweeper import DEFAULT_UTC_OFFSET_MIN, due_for_sweep, journey_end, service_minutes, sweep

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = json.loads((ROOT / "scenarios" / "demo_timeline.json").read_text())
CFG = Config.from_mapping(json.loads((ROOT / "config" / "thresholds.json").read_text()))
TRANSFERS = TransferTable.from_json(SCENARIO["static"]["transfers"])

DATE = "2026-12-20"
STATION = "SDL"
MIDNIGHT = int(datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp())


def at(service_min):
    """Epoch seconds for a service-day minute on DATE in IST (the default offset)."""
    return MIDNIGHT + 60 * (service_min - DEFAULT_UTC_OFFSET_MIN)


def setup(sched_arr=1000, sched_dep=1015, fallbacks=(("C-303", 1030),), t0=990):
    store = InMemoryStore(TRANSFERS)
    item = connection_item("001", 1, STATION, DATE, "A-101", "B-202", sched_arr, sched_dep, list(fallbacks))
    store.connections[(item["PK"], item["SK"])] = item
    store.put_status("A-101", STATION, 0, "4", at(t0), service_date=DATE)
    store.put_status("B-202", STATION, 0, "7", at(t0), service_date=DATE)
    assert evaluate_connection(store, item["PK"], item["SK"], at(t0) / 60.0, CFG) == "updated"
    return store, store.connections[(item["PK"], item["SK"])]


# ---- time helpers ---------------------------------------------------------------

def test_default_offset_is_ist():
    assert DEFAULT_UTC_OFFSET_MIN == 330


def test_service_minutes_counts_from_local_midnight():
    assert service_minutes(at(1000), DATE) == 1000
    # The same instant is 05:30 earlier in UTC and 01:00 later than UTC in UTC+1.
    assert service_minutes(at(1000), DATE, utc_offset_min=0) == 670
    assert service_minutes(at(1000), DATE, utc_offset_min=60) == 730
    # 00:00 UTC on DATE is 05:30 IST.
    assert service_minutes(MIDNIGHT, DATE) == 330


def test_service_minutes_runs_past_midnight():
    assert service_minutes(at(1475), DATE) == 1475


def test_journey_end_uses_latest_departure_plus_grace():
    item = {"sched_dep_b": 1015, "fallbacks": [{"sched_dep": 1030}, {"sched_dep": 1045}]}
    assert journey_end(item, grace_min=30) == 1075
    assert journey_end({"sched_dep_b": 1015, "fallbacks": []}, grace_min=30) == 1045


@pytest.mark.parametrize("state, minute, due", [
    ("OK", 1000, True),
    ("MISSED", 1060, True),     # exactly at journey end (1030 + 30)
    ("MISSED", 1061, False),    # one minute after
    ("UNKNOWN", 1000, False),   # only fresh data moves a connection out of UNKNOWN
    (None, 1000, False),        # never evaluated: waits for its first status update
])
def test_due_for_sweep(state, minute, due):
    item = {"state": state, "service_date": DATE, "sched_dep_b": 1015, "fallbacks": [{"sched_dep": 1030}]}
    assert due_for_sweep(item, at(minute), grace_min=30) is due


# ---- sweeping -------------------------------------------------------------------

def test_silent_train_turns_unknown_with_one_alert():
    store, conn = setup(t0=990)
    # 15 min later the data is at the stale limit: still trusted.
    assert sweep(store, at(1005), CFG) == {"unchanged": 1}
    assert conn["state"] == "OK" and store.alerts == {}
    # 16 min later it is stale.
    assert sweep(store, at(1006), CFG) == {"alerted": 1}
    conn = store.connections[(conn["PK"], conn["SK"])]
    assert conn["state"] == "UNKNOWN"
    (alert,) = store.alerts.values()
    assert (alert["from_state"], alert["to_state"]) == ("OK", "UNKNOWN")


def test_repeated_sweeps_do_not_realert():
    store, conn = setup(t0=990)
    sweep(store, at(1006), CFG)
    assert sweep(store, at(1007), CFG) == {"not_due": 1}
    assert sweep(store, at(1010), CFG) == {"not_due": 1}
    assert len(store.alerts) == 1


def test_finished_journey_is_not_swept():
    store, conn = setup(t0=990)
    # Past 1030 + 30: the trip is over, so its silent trains must not raise UNKNOWN.
    assert sweep(store, at(1061), CFG) == {"not_due": 1}
    assert store.connections[(conn["PK"], conn["SK"])]["state"] == "OK"
    assert store.alerts == {}


def test_fresh_data_is_left_unchanged():
    store, conn = setup(t0=990)
    assert sweep(store, at(992), CFG) == {"unchanged": 1}
    assert store.connections[(conn["PK"], conn["SK"])]["version"] == 1


def test_demo_sweep_step_moves_missed_to_unknown():
    """Demo timeline t=22: A last reported at t=6 (age 16), B at t=20. Expect MISSED -> UNKNOWN."""
    base = 984  # service minute for demo t=0, so t=6 is 990
    store, conn = setup(t0=base)
    store.put_status("A-101", STATION, 12, "6", at(base + 6), service_date=DATE)
    store.put_status("B-202", STATION, 3, "7", at(base + 20), service_date=DATE)
    evaluate_connection(store, conn["PK"], conn["SK"], at(base + 20) / 60.0, CFG)
    assert store.connections[(conn["PK"], conn["SK"])]["state"] == "MISSED"

    assert sweep(store, at(base + 22), CFG) == {"alerted": 1}
    assert store.connections[(conn["PK"], conn["SK"])]["state"] == "UNKNOWN"
    transitions = [(a["from_state"], a["to_state"]) for a in store.alerts.values()]
    assert transitions[-1] == ("MISSED", "UNKNOWN")


def test_new_trip_is_not_swept_before_its_first_update():
    """A trip created before any data arrives must not go UNKNOWN, or its first
    update (slack 5) would need the recovery buffer and alert UNKNOWN -> TIGHT."""
    store = InMemoryStore(TRANSFERS)
    item = connection_item("002", 1, STATION, DATE, "A-101", "B-202", 1000, 1015, [("C-303", 1030)])
    store.connections[(item["PK"], item["SK"])] = item
    assert sweep(store, at(980), CFG) == {"not_due": 1}

    store.put_status("A-101", STATION, 0, "4", at(985), service_date=DATE)
    store.put_status("B-202", STATION, 0, "7", at(985), service_date=DATE)
    evaluate_connection(store, item["PK"], item["SK"], at(985) / 60.0, CFG)
    assert store.connections[(item["PK"], item["SK"])]["state"] == "OK"
    assert store.alerts == {}
