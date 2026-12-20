"""Stream evaluator tests, using an in-memory store that mirrors DynamoStore's interface."""

import json
from pathlib import Path

from fog_mode.evaluator import (
    changed_statuses,
    connection_item,
    evaluate_connection,
    process_change,
    train_key,
)
from fog_mode.memory_store import InMemoryStore
from fog_mode.rules import Config, TransferTable

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = json.loads((ROOT / "scenarios" / "demo_timeline.json").read_text())
CFG = Config.from_mapping(json.loads((ROOT / "config" / "thresholds.json").read_text()))
TRANSFERS = TransferTable.from_json(SCENARIO["static"]["transfers"])


def new_store(**kwargs):
    return InMemoryStore(TRANSFERS, **kwargs)

DATE = "2026-12-20"
STATION = "SDL"
BASE_EPOCH = 1_800_000_000  # epoch seconds; /60 gives whole minutes


def add_connection(store, fallbacks=(("C-303", 1030),)):
    item = connection_item(
        trip_id="001",
        n=1,
        station=STATION,
        service_date=DATE,
        leg_a_train="A-101",
        leg_b_train="B-202",
        sched_arr_a=1000,
        sched_dep_b=1015,
        fallbacks=list(fallbacks),
    )
    store.connections[(item["PK"], item["SK"])] = item
    return item["PK"], item["SK"]


def epoch(t_min):
    return BASE_EPOCH + 60 * t_min


def now_min(t_min):
    return float(epoch(t_min)) / 60.0


# ---- pure helpers -----------------------------------------------------------------

def test_changed_statuses_extracts_train_and_station_and_skips_removals():
    records = [
        {"eventName": "INSERT", "dynamodb": {"NewImage": {"PK": {"S": "TRAIN#A-101#2026-12-20"}, "SK": {"S": "STN#SDL"}}}},
        {"eventName": "MODIFY", "dynamodb": {"NewImage": {"PK": {"S": "TRAIN#A-101#2026-12-20"}, "SK": {"S": "STN#SDL"}}}},
        {"eventName": "REMOVE", "dynamodb": {"OldImage": {"PK": {"S": "TRAIN#B-202#2026-12-20"}, "SK": {"S": "STN#SDL"}}}},
    ]
    assert changed_statuses(records) == [("TRAIN#A-101#2026-12-20", "SDL")]


def test_connection_item_indexes_both_legs():
    item = connection_item("001", 2, "SDL", DATE, "A-101", "B-202", 1000, 1015, [("C-303", 1030)])
    assert item["GSI1PK"] == "TRAIN#A-101#2026-12-20"
    assert item["GSI2PK"] == "TRAIN#B-202#2026-12-20"
    assert item["PK"] == "TRIP#001" and item["SK"] == "CONN#002"
    assert item["version"] == 0


# ---- evaluation and commit --------------------------------------------------------

def test_first_evaluation_sets_state_without_alert():
    store = new_store()
    pk, sk = add_connection(store)
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    store.put_status("B-202", STATION, 0, "7", epoch(0))
    outcome = evaluate_connection(store, pk, sk, now_min(0), CFG)
    assert outcome == "updated"
    assert store.connections[(pk, sk)]["state"] == "OK"
    assert store.connections[(pk, sk)]["version"] == 1
    assert store.alerts == {}


def test_state_change_writes_state_and_pending_alert_together():
    store = new_store()
    pk, sk = add_connection(store)
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    store.put_status("B-202", STATION, 0, "7", epoch(0))
    evaluate_connection(store, pk, sk, now_min(0), CFG)

    store.put_status("A-101", STATION, 4, "4", epoch(2))  # slack 1 -> TIGHT
    outcome = process_change(store, "A-101", DATE, STATION, now_min(2), CFG)
    assert outcome == ["alerted"]
    assert store.connections[(pk, sk)]["state"] == "TIGHT"
    (alert,) = store.alerts.values()
    assert alert["from_state"] == "OK" and alert["to_state"] == "TIGHT"
    assert alert["status"] == "PENDING"
    assert alert["PK"].endswith("#v2")


def test_unchanged_input_writes_nothing():
    store = new_store()
    pk, sk = add_connection(store)
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    store.put_status("B-202", STATION, 0, "7", epoch(0))
    evaluate_connection(store, pk, sk, now_min(0), CFG)
    calls_before = store.commit_calls
    assert evaluate_connection(store, pk, sk, now_min(0), CFG) == "unchanged"
    assert store.commit_calls == calls_before
    assert store.connections[(pk, sk)]["version"] == 1


def test_lost_race_is_retried_and_succeeds():
    store = new_store(conflicts=1)
    pk, sk = add_connection(store)
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    store.put_status("B-202", STATION, 0, "7", epoch(0))
    assert evaluate_connection(store, pk, sk, now_min(0), CFG) == "updated"
    assert store.commit_calls == 2


def test_persistent_conflict_gives_up_and_reports_conflict():
    store = new_store(conflicts=10)
    pk, sk = add_connection(store)
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    store.put_status("B-202", STATION, 0, "7", epoch(0))
    assert evaluate_connection(store, pk, sk, now_min(0), CFG) == "conflict"


def test_other_station_connection_is_skipped():
    store = new_store()
    pk, sk = add_connection(store)
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    store.put_status("B-202", STATION, 0, "7", epoch(0))
    assert evaluate_connection(store, pk, sk, now_min(0), CFG, only_station="OTHER") == "skipped"
    assert store.commit_calls == 0


def test_new_connection_waits_until_both_legs_report():
    """RULES.md section 6: a leg that has never reported is missing, not stale."""
    store = new_store()
    pk, sk = add_connection(store)
    store.put_status("B-202", STATION, 0, "7", epoch(0))  # A has never reported
    assert evaluate_connection(store, pk, sk, now_min(0), CFG) == "waiting"
    assert "state" not in store.connections[(pk, sk)]
    assert store.commit_calls == 0


def test_legs_reporting_one_at_a_time_give_no_false_alert():
    """Slack 5 on the first full evaluation is OK with no alert, not UNKNOWN -> TIGHT."""
    store = new_store()
    pk, sk = add_connection(store)
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    assert process_change(store, "A-101", DATE, STATION, now_min(0), CFG) == ["waiting"]
    store.put_status("B-202", STATION, 0, "7", epoch(1))
    assert process_change(store, "B-202", DATE, STATION, now_min(1), CFG) == ["updated"]
    assert store.connections[(pk, sk)]["state"] == "OK"
    assert store.alerts == {}


def test_leg_missing_after_first_evaluation_is_unknown():
    """Once a connection has a state, a leg whose status disappears is UNKNOWN, with an alert."""
    store = new_store()
    pk, sk = add_connection(store)
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    store.put_status("B-202", STATION, 0, "7", epoch(0))
    evaluate_connection(store, pk, sk, now_min(0), CFG)
    del store.statuses[(train_key("B-202", DATE), STATION)]
    assert evaluate_connection(store, pk, sk, now_min(1), CFG) == "alerted"
    assert store.connections[(pk, sk)]["state"] == "UNKNOWN"


# ---- acceptance: the demo timeline through the evaluator --------------------------

def test_demo_timeline_through_evaluator_produces_expected_alerts():
    store = new_store()
    # Seed the t=0 statuses and create the connection before the first evaluation,
    # so the cold start begins from known data (see notes on cold start).
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    store.put_status("B-202", STATION, 0, "7", epoch(0))
    store.put_status("C-303", STATION, 0, "2", epoch(0))
    pk, sk = add_connection(store)
    assert evaluate_connection(store, pk, sk, now_min(0), CFG) == "updated"
    assert store.connections[(pk, sk)]["state"] == "OK"

    for ev in SCENARIO["events"]:
        if ev["t_min"] == 0:
            continue
        t = ev["t_min"]
        if "sweep" in ev:
            for p, s in store.query_connections(train_key("A-101", DATE)):
                evaluate_connection(store, p, s, now_min(t), CFG)
        else:
            store.put_status(
                {"A-101": "A-101", "B-202": "B-202", "C-303": "C-303"}[ev["train"]],
                STATION,
                ev["delay"],
                str(ev["platform"]),
                epoch(t),
            )
            process_change(store, ev["train"], DATE, STATION, now_min(t), CFG)

        expected = ev["expect"]
        conn = store.connections[(pk, sk)]
        assert conn["state"] == expected["state"], ev

    transitions = [f"{a['from_state']}->{a['to_state']}" for a in store.alerts.values()]
    assert transitions == [
        "OK->TIGHT",
        "TIGHT->MISSED",
        "MISSED->UNKNOWN",
        "UNKNOWN->MISSED",
        "MISSED->TIGHT",
        "TIGHT->OK",
    ]
    assert all(a["status"] == "PENDING" for a in store.alerts.values())


def test_replaying_the_whole_timeline_adds_no_alerts():
    store = new_store()
    store.put_status("A-101", STATION, 0, "4", epoch(0))
    store.put_status("B-202", STATION, 0, "7", epoch(0))
    store.put_status("C-303", STATION, 0, "2", epoch(0))
    pk, sk = add_connection(store)
    evaluate_connection(store, pk, sk, now_min(0), CFG)
    for ev in SCENARIO["events"][3:]:
        if "train" in ev:
            store.put_status(ev["train"], STATION, ev["delay"], str(ev["platform"]), epoch(ev["t_min"]))
            process_change(store, ev["train"], DATE, STATION, now_min(ev["t_min"]), CFG)
    alerts_after_first_pass = len(store.alerts)

    # Stream redelivery: the same change notifications arrive again. The evaluator
    # reads the current status, so nothing changes and nothing re-alerts.
    last_t = SCENARIO["events"][-1]["t_min"]
    for ev in SCENARIO["events"][3:]:
        if "train" in ev:
            outcomes = process_change(store, ev["train"], DATE, STATION, now_min(last_t), CFG)
            assert all(o in ("unchanged", "skipped") for o in outcomes), outcomes
    assert len(store.alerts) == alerts_after_first_pass
