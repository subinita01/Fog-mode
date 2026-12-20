"""Required test cases from docs/RULES.md section 10, plus the demo timeline acceptance test."""

import json
from pathlib import Path

import pytest

from fog_mode.rules import (
    Config,
    Confidence,
    Connection,
    Fallback,
    LegStatus,
    State,
    TransferTable,
    evaluate,
    should_alert,
)

ROOT = Path(__file__).resolve().parents[1]
SCENARIO = json.loads((ROOT / "scenarios" / "demo_timeline.json").read_text())
CFG = Config.from_mapping(json.loads((ROOT / "config" / "thresholds.json").read_text()))
TT = TransferTable.from_json(SCENARIO["static"]["transfers"])

# Schedule used throughout: A arrives SDL at 1000, B departs SDL at 1015, platform 4 -> 7 needs 10 min.
SCHED_ARR_A = 1000
SCHED_DEP_B = 1015


def make_conn(
    *,
    delay_a=0,
    plat_a="4",
    obs_a=0.0,
    delay_b=0,
    plat_b="7",
    obs_b=0.0,
    cancelled_a=False,
    cancelled_b=False,
    sched_arr_a=SCHED_ARR_A,
    sched_dep_b=SCHED_DEP_B,
    fallbacks=(),
):
    return Connection(
        station="SDL",
        sched_arr_a=sched_arr_a,
        sched_dep_b=sched_dep_b,
        leg_a=LegStatus(delay_a, plat_a, obs_a, cancelled_a),
        leg_b=LegStatus(delay_b, plat_b, obs_b, cancelled_b),
        fallbacks=tuple(fallbacks),
    )


def run(conn, now=0.0, prev=None):
    return evaluate(conn, now, TT, CFG, prev)


# Slack = (1015 + delay_b) - (1000 + 10) = 5 + delay_b, so delay_b sets the slack directly.


# 1. Slack at boundaries
@pytest.mark.parametrize(
    "delay_b, expected",
    [
        (-6, State.MISSED),  # slack -1
        (-5, State.TIGHT),   # slack 0
        (-1, State.TIGHT),   # slack 4
        (0, State.OK),       # slack 5
        (1, State.OK),       # slack 6
        (2, State.OK),       # slack 7
    ],
)
def test_slack_boundaries(delay_b, expected):
    assert run(make_conn(delay_b=delay_b)).state is expected


# 2. Leg age boundaries (now = 16; observed_at = now - age)
@pytest.mark.parametrize(
    "age, conf, state",
    [
        (5, Confidence.HIGH, State.OK),
        (6, Confidence.MEDIUM, State.OK),
        (15, Confidence.MEDIUM, State.OK),
        (16, Confidence.NONE, State.UNKNOWN),
    ],
)
def test_leg_age_boundaries(age, conf, state):
    now = 16.0
    conn = make_conn(obs_a=now - age, obs_b=now)
    result = run(conn, now=now)
    assert result.conf_a is conf
    assert result.state is state


# 3. Cancelled leg is MISSED even with fine slack
def test_cancelled_leg_is_missed_even_with_good_slack():
    conn = make_conn(delay_b=10, cancelled_a=True)
    assert run(conn).state is State.MISSED


# 4. Platform unknown on one side: worst-case MTT used (max over entries with platB=7 is 14)
def test_platform_unknown_on_one_side_uses_worst_case():
    assert TT.lookup("SDL", None, "7") == 14
    conn = make_conn(plat_a=None, delay_b=0)  # slack = 1015 - (1000 + 14) = 1
    result = run(conn)
    assert result.slack == 1
    assert result.state is State.TIGHT


# 5. Platforms unknown on both sides: max over all entries (14)
def test_platforms_unknown_on_both_sides_uses_global_max():
    assert TT.lookup("SDL", None, None) == 14
    conn = make_conn(plat_a=None, plat_b=None, delay_b=0)
    assert run(conn).slack == 1


# 6. Recovery from TIGHT: slack 6 stays TIGHT, slack 7 becomes OK
def test_recovery_from_tight_needs_seven():
    assert run(make_conn(delay_b=1), prev=State.TIGHT).state is State.TIGHT  # slack 6
    assert run(make_conn(delay_b=2), prev=State.TIGHT).state is State.OK     # slack 7


# 7. Recovery from MISSED to OK requires 7, not 5
def test_recovery_from_missed_needs_seven_not_five():
    assert run(make_conn(delay_b=0), prev=State.MISSED).state is State.TIGHT  # slack 5
    assert run(make_conn(delay_b=2), prev=State.MISSED).state is State.OK     # slack 7


# 8. UNKNOWN with last computed slack OK: state is UNKNOWN, not OK
def test_stale_leg_is_unknown_even_when_slack_looks_ok():
    now = 20.0
    conn = make_conn(delay_a=0, obs_a=0.0, delay_b=0, obs_b=now)  # A age 20, stale
    result = run(conn, now=now)
    assert result.slack == 5          # the slack is still reported...
    assert result.state is State.UNKNOWN  # ...but the state is UNKNOWN


# Fallback helpers
X_INFEASIBLE = Fallback("X-999", 1020, LegStatus(0, "4", 6.0))   # slack -6 from A at 1012 via 6->*
C_FEASIBLE = Fallback("C-303", 1030, LegStatus(0, "2", 0.0))     # slack 6 at now=6 (verified)


# 9. First feasible verified fallback selected (infeasible X is skipped)
def test_first_feasible_verified_fallback_selected():
    conn = make_conn(
        plat_a="6", delay_a=12, obs_a=6.0,
        delay_b=3, obs_b=6.0,
        fallbacks=[X_INFEASIBLE, C_FEASIBLE],
    )
    result = run(conn, now=6.0)
    assert result.state is State.MISSED
    assert result.fallback is not None
    assert result.fallback.train == "C-303"
    assert result.fallback.verified is True
    assert result.fallback.slack == 6


# 10. Stale fallback is still selected, marked unverified
def test_stale_fallback_selected_but_unverified():
    now = 24.0
    conn = make_conn(
        plat_a="6", delay_a=12, obs_a=now,
        delay_b=3, obs_b=now,
        fallbacks=[C_FEASIBLE],  # observed at 0, age 24 -> stale
    )
    result = run(conn, now=now)
    assert result.state is State.MISSED
    assert result.fallback.train == "C-303"
    assert result.fallback.verified is False


# 11. No feasible fallback returns NONE
def test_no_feasible_fallback_returns_none():
    conn = make_conn(
        plat_a="6", delay_a=12, obs_a=6.0,
        delay_b=3, obs_b=6.0,
        fallbacks=[X_INFEASIBLE],
    )
    result = run(conn, now=6.0)
    assert result.state is State.MISSED
    assert result.fallback is None


def test_cancelled_fallbacks_are_skipped():
    cancelled = Fallback("C-000", 1025, LegStatus(None, None, None, cancelled=True))
    conn = make_conn(
        plat_a="6", delay_a=12, obs_a=6.0,
        delay_b=3, obs_b=6.0,
        fallbacks=[cancelled, C_FEASIBLE],
    )
    assert run(conn, now=6.0).fallback.train == "C-303"


def test_no_fallback_when_leg_a_cancelled():
    conn = make_conn(
        plat_a="6", delay_a=12, obs_a=6.0, cancelled_a=True,
        delay_b=3, obs_b=6.0,
        fallbacks=[C_FEASIBLE],
    )
    result = run(conn, now=6.0)
    assert result.state is State.MISSED
    assert result.fallback is None


# 12. Midnight crossing: A arrives 23:55 (1435), B departs 00:10 next day (1450)
def test_midnight_crossing_arithmetic():
    conn = make_conn(sched_arr_a=1435, sched_dep_b=1450, delay_a=0, delay_b=0)
    assert run(conn).slack == 5    # 1450 - (1435 + 10)
    assert run(conn).state is State.OK

    late = make_conn(sched_arr_a=1435, sched_dep_b=1450, delay_a=5, delay_b=0)
    assert run(late).slack == 0    # crosses 1440 cleanly
    assert run(late).state is State.TIGHT


# 13. Replay of identical input gives identical output
def test_replay_is_deterministic():
    conn = make_conn(plat_a="6", delay_a=12, obs_a=6.0, delay_b=3, obs_b=6.0,
                     fallbacks=[X_INFEASIBLE, C_FEASIBLE])
    assert run(conn, now=6.0, prev=State.TIGHT) == run(conn, now=6.0, prev=State.TIGHT)


# Alert rule
def test_alert_on_every_state_change_only():
    assert should_alert(None, run(make_conn(delay_b=0))) is False   # initial state, no alert
    assert should_alert(State.OK, run(make_conn(delay_b=-5))) is True      # OK -> TIGHT (slack 0)
    assert should_alert(State.TIGHT, run(make_conn(delay_b=-5))) is False  # TIGHT -> TIGHT, no change


# Acceptance: the full demo timeline must produce the expected states and alerts
def _build_timeline_connection(status, fallback_c):
    s = SCENARIO["static"]
    fb = (Fallback(s["fallbacks"][0]["train"], s["fallbacks"][0]["sched_dep"], fallback_c),)
    return Connection(
        station=s["station"],
        sched_arr_a=s["leg_a"]["sched_arr"],
        sched_dep_b=s["leg_b"]["sched_dep"],
        leg_a=status["A"],
        leg_b=status["B"],
        fallbacks=fb,
    )


def test_demo_timeline_acceptance():
    status = {"A": None, "B": None}
    fallback_c = LegStatus(delay=0, platform="2", observed_at=0.0)
    prev = None
    checked = 0

    for ev in SCENARIO["events"]:
        now = float(ev["t_min"])
        if "train" in ev:
            key = {"A-101": "A", "B-202": "B"}.get(ev["train"])
            if key:
                status[key] = LegStatus(ev["delay"], str(ev["platform"]), now)
        if status["A"] is None or status["B"] is None:
            continue  # the first legs have not both reported yet

        result = evaluate(_build_timeline_connection(status, fallback_c), now, TT, CFG, prev)
        exp = ev["expect"]
        assert result.state.value == exp["state"], ev

        alert = f"{prev.value}->{result.state.value}" if should_alert(prev, result) else None
        assert alert == exp["alert"], ev

        if "fallback" in exp:
            got = {"train": result.fallback.train, "verified": result.fallback.verified}
            assert got == exp["fallback"], ev

        prev = result.state
        checked += 1

    assert checked == 12
