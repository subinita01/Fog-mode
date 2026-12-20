"""Tests for break-even delay room, decision receipts, and receipts stored on alerts."""

import json
from pathlib import Path

from fog_mode.memory_store import InMemoryStore
from fog_mode.evaluator import connection_item, evaluate_connection, process_change
from fog_mode.rules import (
    Config,
    Connection,
    Fallback,
    LegStatus,
    State,
    TransferTable,
    _hhmm,
    evaluate,
    explain,
)

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = json.loads((ROOT / "scenarios" / "demo_timeline.json").read_text())
CFG = Config.from_mapping(json.loads((ROOT / "config" / "thresholds.json").read_text()))
TT = TransferTable.from_json(SCENARIO["static"]["transfers"])
DATE = "2026-12-20"


def conn(delay_b=0, delay_a=0, plat_a="4", plat_b="7", obs=0.0, now_obs_b=None,
         cancelled_a=False, cancelled_b=False, fallbacks=()):
    return Connection(
        station="SDL",
        sched_arr_a=1000,
        sched_dep_b=1015,
        leg_a=LegStatus(delay_a, plat_a, obs, cancelled_a),
        leg_b=LegStatus(delay_b, plat_b, obs if now_obs_b is None else now_obs_b, cancelled_b),
        fallbacks=tuple(fallbacks),
    )


def run(c, now=0.0, prev=None):
    return evaluate(c, now, TT, CFG, prev)


def has_only_storable_types(value):
    """DynamoDB-friendly check: no floats anywhere in the receipt."""
    if isinstance(value, float):
        return False
    if isinstance(value, dict):
        return all(has_only_storable_types(v) for v in value.values())
    if isinstance(value, list):
        return all(has_only_storable_types(v) for v in value)
    return True


# ---- break-even delay room -------------------------------------------------------

def test_room_at_ok_boundary_slack_seven():
    r = run(conn(delay_b=2))  # slack 7
    assert r.slack == 7
    assert r.delay_room_to_tight == 2
    assert r.delay_room_to_missed == 7


def test_room_is_exact_at_the_tight_boundary():
    """Slipping A by exactly the room keeps the state; one more minute changes it."""
    base = run(conn(delay_b=2))  # slack 7, room to tight = 2
    room = base.delay_room_to_tight
    still_ok = run(conn(delay_a=room, delay_b=2))
    assert still_ok.state is State.OK
    tipped = run(conn(delay_a=room + 1, delay_b=2))
    assert tipped.state is State.TIGHT


def test_room_when_tight():
    r = run(conn(delay_b=-1))  # slack 4
    assert r.delay_room_to_tight == 0
    assert r.delay_room_to_missed == 4


def test_room_when_missed_is_zero():
    r = run(conn(delay_a=12, delay_b=3))  # slack -8
    assert r.state is State.MISSED
    assert r.delay_room_to_missed == 0
    assert r.delay_room_to_tight == 0


def test_room_is_none_when_slack_unknown():
    c = Connection("SDL", 1000, 1015, LegStatus(None, None, None), LegStatus(0, "7", 0.0))
    r = run(c)
    assert r.slack is None
    assert r.delay_room_to_tight is None and r.delay_room_to_missed is None


# ---- receipts --------------------------------------------------------------------

def test_receipt_ok_explains_the_margin():
    c = conn(delay_b=0)
    rec = explain(c, 0.0, TT, CFG, run(c), None)
    assert rec["slack_min"] == 5
    assert rec["schedule"] == {"A_arrives": "16:40", "B_departs": "16:55"}
    assert rec["walk_min"] == 10
    assert rec["walk_is_worst_case"] is False
    assert any("so it is OK" in r for r in rec["reasons"])
    assert "16:40" in rec["summary"] and "16:55" in rec["summary"]


def test_receipt_flags_worst_case_walk_when_platform_unknown():
    c = conn(delay_b=0, plat_a=None)
    rec = explain(c, 0.0, TT, CFG, run(c), None)
    assert rec["walk_is_worst_case"] is True
    assert rec["walk_min"] == 14
    assert "worst case" in rec["summary"]


def test_receipt_unknown_explains_staleness_and_keeps_slack_visible():
    now = 20.0
    c = conn(delay_b=0, obs=0.0, now_obs_b=now)  # A is 20 min old
    rec = explain(c, now, TT, CFG, run(c, now=now), None)
    assert rec["data_age_min"] == {"A": 20, "B": 0}
    assert any("UNKNOWN" in r for r in rec["reasons"])
    assert any("not trusted while data is stale" in r for r in rec["reasons"])


def test_receipt_tight_hysteresis_is_explained():
    c = conn(delay_b=2)  # slack 7, but coming from MISSED
    res = run(c, prev=State.MISSED)
    rec = explain(c, 0.0, TT, CFG, res, State.MISSED)
    assert res.state is State.OK  # slack 7 clears the buffer
    c5 = conn(delay_b=0)  # slack 5, from MISSED
    res5 = run(c5, prev=State.MISSED)
    rec5 = explain(c5, 0.0, TT, CFG, res5, State.MISSED)
    assert res5.state is State.TIGHT
    assert any("stays TIGHT" in r for r in rec5["reasons"])
    assert rec5["previous_state"] == "MISSED"


def test_receipt_missed_lists_every_fallback_with_its_verdict():
    now = 6.0
    c = conn(delay_a=12, delay_b=3, plat_a="6", obs=6.0, fallbacks=[
        Fallback("X-999", 1020, LegStatus(0, "4", 6.0)),          # infeasible
        Fallback("C-303", 1030, LegStatus(0, "2", 0.0)),          # feasible, verified
    ])
    res = run(c, now=now)
    rec = explain(c, now, TT, CFG, res, State.TIGHT)
    checked = {f["train"]: f for f in rec["fallbacks_checked"]}
    assert checked["X-999"]["feasible"] is False
    assert checked["C-303"]["feasible"] is True
    assert checked["C-303"]["slack_min"] == 6
    assert res.fallback.train == "C-303"
    assert any("Suggested backup C-303" in r for r in rec["reasons"])


def test_receipt_missed_with_no_backup_says_so():
    now = 6.0
    c = conn(delay_a=12, delay_b=3, plat_a="6", obs=6.0, fallbacks=[
        Fallback("X-999", 1020, LegStatus(0, "4", 6.0)),
    ])
    res = run(c, now=now)
    rec = explain(c, now, TT, CFG, res, None)
    assert res.fallback is None
    assert any("No feasible backup" in r for r in rec["reasons"])


def test_receipt_cancelled_leg_is_explained():
    c = conn(delay_b=0, cancelled_b=True)
    rec = explain(c, 0.0, TT, CFG, run(c), None)
    assert any("Leg B is cancelled" in r for r in rec["reasons"])


def test_receipts_contain_no_floats():
    now = 6.0
    c = conn(delay_a=12, delay_b=3, plat_a="6", obs=6.0, fallbacks=[
        Fallback("C-303", 1030, LegStatus(0, "2", 0.0)),
    ])
    rec = explain(c, now, TT, CFG, run(c, now=now), State.TIGHT)
    assert has_only_storable_types(rec)


def test_time_formatting_crosses_midnight():
    assert _hhmm(1000) == "16:40"
    assert _hhmm(1475) == "00:35 (+1d)"


# ---- receipts stored on alerts --------------------------------------------------

def test_alert_in_store_carries_receipt():
    store = InMemoryStore(TT)
    item = connection_item("001", 1, "SDL", DATE, "A-101", "B-202", 1000, 1015,
                           [("C-303", 1030)])
    store.connections[(item["PK"], item["SK"])] = item
    store.put_status("A-101", "SDL", 0, "4", 0)
    store.put_status("B-202", "SDL", 0, "7", 0)
    evaluate_connection(store, item["PK"], item["SK"], 0.0, CFG)

    store.put_status("A-101", "SDL", 4, "4", 120)  # observed at minute 2 (epoch seconds 120)
    process_change(store, "A-101", DATE, "SDL", 2.0, CFG)

    (alert,) = store.alerts.values()
    assert alert["to_state"] == "TIGHT"
    receipt = alert["receipt"]
    assert receipt["slack_min"] == 1
    assert receipt["delay_min"] == {"A": 4, "B": 0}
    assert has_only_storable_types(receipt)
