"""Timetable, transfer and trip-planning tests."""

import copy
import json
from pathlib import Path

import pytest

from fog_mode.network import (
    NetworkError,
    find_fallbacks,
    parse_timetable,
    parse_train,
    parse_transfers,
    plan_connection,
    timetable_from_items,
    timetable_items,
    transfer_items,
)
from fog_mode.rules import TransferTable

ROOT = Path(__file__).resolve().parents[1]
TIMETABLE_JSON = json.loads((ROOT / "data" / "timetable.json").read_text())
TRANSFERS_JSON = json.loads((ROOT / "data" / "transfers.json").read_text())
SCENARIO = json.loads((ROOT / "scenarios" / "demo_timeline.json").read_text())

TRAINS = parse_timetable(TIMETABLE_JSON)
TRANSFERS = parse_transfers(TRANSFERS_JSON)


# ---- shipped data ----------------------------------------------------------------

def test_shipped_data_is_valid():
    assert set(TRAINS) == {"A-101", "B-202", "C-303", "D-404", "E-505", "F-606"}
    assert TRANSFERS == {"SDL": {"4->7": 10, "6->7": 14, "6->2": 12, "4->2": 9}}


def test_shipped_data_matches_demo_scenario():
    s = SCENARIO["static"]
    a = TRAINS[s["leg_a"]["train"]]
    b = TRAINS[s["leg_b"]["train"]]
    assert a.stops[a.stop_index(s["station"])].arr == s["leg_a"]["sched_arr"]
    assert b.stops[b.stop_index(s["station"])].dep == s["leg_b"]["sched_dep"]
    pairs = {k: v for k, v in s["transfers"]["SDL"].items() if "->" in k}
    assert TRANSFERS["SDL"] == pairs


# ---- timetable validation --------------------------------------------------------

def train(*stops, name="T-1"):
    return {"train": name, "stops": list(stops)}


@pytest.mark.parametrize("data, message", [
    (train({"station": "X", "dep": 10}), "at least two stops"),
    (train({"station": "X", "dep": 10}, {"station": "Y"}), "needs an arrival time"),
    (train({"station": "X"}, {"station": "Y", "arr": 20}), "needs a departure time"),
    (train({"station": "X", "dep": 10}, {"station": "Y", "arr": 20, "dep": 15}, {"station": "Z", "arr": 30}),
     "departs before it arrives"),
    (train({"station": "X", "dep": 30}, {"station": "Y", "arr": 20}), "before leaving X"),
    (train({"station": "X", "dep": 10}, {"station": "X", "arr": 20}), "twice"),
    ({"stops": [{"station": "X", "dep": 1}, {"station": "Y", "arr": 2}]}, "no name"),
])
def test_bad_train_is_rejected(data, message):
    with pytest.raises(NetworkError, match=message):
        parse_train(data)


def test_duplicate_train_is_rejected():
    data = copy.deepcopy(TIMETABLE_JSON)
    data["trains"].append(data["trains"][0])
    with pytest.raises(NetworkError, match="listed twice"):
        parse_timetable(data)


def test_empty_timetable_is_rejected():
    with pytest.raises(NetworkError, match="no trains"):
        parse_timetable({"trains": []})


def test_times_past_midnight_are_allowed():
    t = parse_train(train({"station": "X", "dep": 1430}, {"station": "Y", "arr": 1475}))
    assert t.stops[1].arr == 1475


# ---- storage round trip ----------------------------------------------------------

def test_timetable_round_trips_through_items():
    items = timetable_items(TRAINS)
    assert {"PK": "TRAIN#A-101", "SK": "STOP#03", "station": "SDL", "arr": 1000, "platform": "4"} in items
    assert {"PK": "TRAIN#A-101", "SK": "STOP#01", "station": "NRT", "dep": 940} in items
    assert timetable_from_items(reversed(items)) == TRAINS


def test_transfer_items_are_what_the_evaluator_reads():
    items = transfer_items(TRANSFERS)
    assert {"PK": "STN#SDL", "SK": "PAIR#6->7", "minutes": 14} in items
    # Same parsing DynamoStore.get_transfers does.
    entries = {it["SK"][len("PAIR#"):]: it["minutes"] for it in items}
    table = TransferTable.from_json({"SDL": entries})
    assert table.lookup("SDL", "6", "7") == 14


@pytest.mark.parametrize("data, message", [
    ({"SDL": {"4-7": 10}}, "not a 'from->to'"),
    ({"SDL": {"4->7": 0}}, "must be positive"),
    ({"SDL": {}}, "at least one platform pair"),
    ({"_comment": "only a comment"}, "no transfer times"),
])
def test_bad_transfers_are_rejected(data, message):
    with pytest.raises(NetworkError, match=message):
        parse_transfers(data)


# ---- fallbacks -------------------------------------------------------------------

def test_fallbacks_are_later_trains_to_the_destination_earliest_first():
    # E-505 goes to KTW, not HLM. F-606 calls at SDL after HLM, the wrong direction.
    assert find_fallbacks(TRAINS, "SDL", "HLM", after=1015, exclude=("A-101", "B-202")) == [
        ("C-303", 1030),
        ("D-404", 1045),
    ]


def test_fallbacks_respect_limit_and_time():
    assert find_fallbacks(TRAINS, "SDL", "HLM", after=1015, limit=1) == [("C-303", 1030)]
    assert find_fallbacks(TRAINS, "SDL", "HLM", after=1045) == []


# ---- planning a trip -------------------------------------------------------------

def plan(**overrides):
    args = dict(trip_id="T1", service_date="2026-12-21", train_a="A-101", train_b="B-202",
                via="SDL", destination="HLM")
    args.update(overrides)
    return plan_connection(TRAINS, TRANSFERS, **args)


def test_demo_trip_is_planned_from_the_timetable():
    item = plan()
    assert item["PK"] == "TRIP#T1" and item["SK"] == "CONN#001"
    assert item["station"] == "SDL" and item["service_date"] == "2026-12-21"
    assert (item["sched_arr_a"], item["sched_dep_b"]) == (1000, 1015)
    assert item["fallbacks"] == [{"train": "C-303", "sched_dep": 1030}, {"train": "D-404", "sched_dep": 1045}]
    assert item["GSI1PK"] == "TRAIN#A-101#2026-12-21"
    assert item["GSI2PK"] == "TRAIN#B-202#2026-12-21"
    assert "state" not in item and item["version"] == 0


def test_backup_as_main_train_is_not_its_own_fallback():
    item = plan(train_b="C-303")
    assert item["fallbacks"] == [{"train": "D-404", "sched_dep": 1045}]


@pytest.mark.parametrize("overrides, message", [
    ({"train_a": "Z-999"}, "not in the timetable"),
    ({"train_a": "C-303"}, "starts at SDL"),
    ({"via": "MDV"}, "B-202 does not call at MDV"),
    ({"train_a": "D-404", "via": "PRK"}, "B-202 does not call at PRK"),
    ({"via": "HLM"}, "both HLM"),
    ({"destination": "KTW"}, "does not go from SDL to KTW"),
    ({"train_b": "F-606"}, "does not go from SDL to HLM"),
    ({"train_a": "F-606", "train_b": "B-202"}, "not after F-606 arrives"),
])
def test_impossible_trip_is_rejected(overrides, message):
    with pytest.raises(NetworkError, match=message):
        plan(**overrides)


def test_station_without_transfer_times_is_rejected():
    with pytest.raises(NetworkError, match="no transfer times for SDL"):
        plan_connection(TRAINS, {}, "T1", "2026-12-21", "A-101", "B-202", "SDL", "HLM")
