"""Risk rules for a two-leg connection at one transfer station.

Pure module: no I/O, no clock reads, no AWS. Implements docs/RULES.md.

Units: schedule times and delays are service-day minutes. `now` and every
`observed_at` must be on the same minute scale (the caller converts).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from math import inf
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple


RULES_VERSION = "1"


class State(str, Enum):
    OK = "OK"
    TIGHT = "TIGHT"
    MISSED = "MISSED"
    UNKNOWN = "UNKNOWN"


class Confidence(str, Enum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    NONE = "NONE"


@dataclass(frozen=True)
class Config:
    margin: int = 5
    recovery_buffer: int = 2
    fresh_limit: float = 5
    stale_limit: float = 15

    @classmethod
    def from_mapping(cls, m: Mapping[str, float]) -> "Config":
        return cls(
            margin=int(m["MARGIN"]),
            recovery_buffer=int(m["RECOVERY_BUFFER"]),
            fresh_limit=float(m["FRESH_LIMIT"]),
            stale_limit=float(m["STALE_LIMIT"]),
        )


@dataclass(frozen=True)
class LegStatus:
    """Latest known status of one train at the transfer station.

    delay and observed_at are both None (no status) or both set.
    """

    delay: Optional[int]
    platform: Optional[str]
    observed_at: Optional[float]
    cancelled: bool = False

    def __post_init__(self) -> None:
        if (self.delay is None) != (self.observed_at is None):
            raise ValueError("delay and observed_at must both be set or both be None")

    def age(self, now: float) -> float:
        if self.observed_at is None:
            return inf
        # Clock skew can put observed_at slightly in the future; treat that as age 0.
        return max(0.0, now - self.observed_at)

    def confidence(self, now: float, cfg: Config) -> Confidence:
        age = self.age(now)
        if age <= cfg.fresh_limit:
            return Confidence.HIGH
        if age <= cfg.stale_limit:
            return Confidence.MEDIUM
        return Confidence.NONE


class TransferTable:
    """Minimum transfer time (minutes) per station and platform pair."""

    def __init__(self, entries: Mapping[str, Mapping[Tuple[str, str], int]]) -> None:
        self._by_station = {station: dict(pairs) for station, pairs in entries.items()}

    @classmethod
    def from_json(cls, data: Mapping[str, Mapping[str, int]]) -> "TransferTable":
        """Parse {"SDL": {"4->7": 10, ...}} as stored in the scenario file."""
        parsed = {}
        for station, pairs in data.items():
            parsed[station] = {}
            for key, minutes in pairs.items():
                if "->" not in key:
                    continue  # ignore non-pair keys
                a, b = key.split("->", 1)
                parsed[station][(a, b)] = int(minutes)
        return cls(parsed)

    def lookup(self, station: str, plat_a: Optional[str], plat_b: Optional[str]) -> int:
        pairs = self._by_station.get(station)
        if not pairs:
            raise KeyError(f"no transfer table for station {station!r}")

        # Exact pair known: use it.
        if plat_a is not None and plat_b is not None and (plat_a, plat_b) in pairs:
            return pairs[(plat_a, plat_b)]

        # Otherwise be conservative: max over entries matching the known platforms.
        candidates = [
            minutes
            for (a, b), minutes in pairs.items()
            if (plat_a is None or a == plat_a) and (plat_b is None or b == plat_b)
        ]
        if not candidates:
            candidates = list(pairs.values())
        return max(candidates)


@dataclass(frozen=True)
class Fallback:
    train: str
    sched_dep: int
    status: LegStatus


@dataclass(frozen=True)
class Connection:
    station: str
    sched_arr_a: int
    sched_dep_b: int
    leg_a: LegStatus
    leg_b: LegStatus
    fallbacks: Tuple[Fallback, ...] = ()


@dataclass(frozen=True)
class FallbackChoice:
    train: str
    sched_dep: int
    verified: bool
    slack: int


@dataclass(frozen=True)
class Result:
    state: State
    slack: Optional[int]
    conf_a: Confidence
    conf_b: Confidence
    fallback: Optional[FallbackChoice]
    # Break-even room: how many more minutes Train A can slip before the
    # connection reaches TIGHT / MISSED. None when slack cannot be computed.
    delay_room_to_tight: Optional[int] = None
    delay_room_to_missed: Optional[int] = None


def _fallback_candidates(
    conn: Connection,
    proj_a: int,
    now: float,
    transfers: TransferTable,
    cfg: Config,
) -> Iterator[Dict[str, Any]]:
    """Every fallback in departure order, with its verdict. Used by selection and by receipts."""
    for f in sorted(conn.fallbacks, key=lambda x: x.sched_dep):
        if f.status.cancelled:
            yield {
                "train": f.train,
                "sched_dep": f.sched_dep,
                "verified": False,
                "slack": None,
                "feasible": False,
                "note": "cancelled",
            }
            continue
        verified = f.status.confidence(now, cfg) is not Confidence.NONE
        delay = f.status.delay if verified and f.status.delay is not None else 0
        proj_f = f.sched_dep + delay
        mtt = transfers.lookup(conn.station, conn.leg_a.platform, f.status.platform)
        slack = proj_f - (proj_a + mtt)
        yield {
            "train": f.train,
            "sched_dep": f.sched_dep,
            "verified": verified,
            "slack": slack,
            "feasible": slack >= cfg.margin,
            "note": "ok" if verified else "not verified",
        }


def select_fallback(
    conn: Connection,
    proj_a: int,
    now: float,
    transfers: TransferTable,
    cfg: Config,
) -> Optional[FallbackChoice]:
    """First feasible fallback, in scheduled-departure order (spec section 8).

    A fallback is 'verified' when its status is not stale (age <= STALE_LIMIT).
    Cancelled fallbacks are skipped.
    """
    for c in _fallback_candidates(conn, proj_a, now, transfers, cfg):
        if c["feasible"]:
            return FallbackChoice(c["train"], c["sched_dep"], c["verified"], c["slack"])
    return None


def evaluate(
    conn: Connection,
    now: float,
    transfers: TransferTable,
    cfg: Config,
    prev_state: Optional[State] = None,
) -> Result:
    """Compute the connection state (spec sections 3-6, 8).

    Evaluation order: cancelled, then stale, then slack.
    Recovery to OK needs slack >= MARGIN + RECOVERY_BUFFER when coming from a non-OK state.
    """
    conf_a = conn.leg_a.confidence(now, cfg)
    conf_b = conn.leg_b.confidence(now, cfg)

    proj_a = None if conn.leg_a.delay is None else conn.sched_arr_a + conn.leg_a.delay
    proj_b = None if conn.leg_b.delay is None else conn.sched_dep_b + conn.leg_b.delay

    slack: Optional[int] = None
    if proj_a is not None and proj_b is not None:
        mtt = transfers.lookup(conn.station, conn.leg_a.platform, conn.leg_b.platform)
        slack = proj_b - (proj_a + mtt)

    if conn.leg_a.cancelled or conn.leg_b.cancelled:
        state = State.MISSED
    elif conf_a is Confidence.NONE or conf_b is Confidence.NONE:
        state = State.UNKNOWN
    elif slack < 0:
        state = State.MISSED
    elif slack < cfg.margin:
        state = State.TIGHT
    else:
        state = State.OK

    # Hysteresis: only the move back into OK needs the extra buffer.
    if (
        state is State.OK
        and prev_state is not None
        and prev_state is not State.OK
        and slack < cfg.margin + cfg.recovery_buffer
    ):
        state = State.TIGHT

    fallback = None
    if state is State.MISSED and proj_a is not None and not conn.leg_a.cancelled:
        fallback = select_fallback(conn, proj_a, now, transfers, cfg)

    room_tight = None if slack is None else max(0, slack - cfg.margin)
    room_missed = None if slack is None else max(0, slack)

    return Result(
        state=state,
        slack=slack,
        conf_a=conf_a,
        conf_b=conf_b,
        fallback=fallback,
        delay_room_to_tight=room_tight,
        delay_room_to_missed=room_missed,
    )


def should_alert(prev_state: Optional[State], result: Result) -> bool:
    """Every state change alerts once; the initial state does not (spec section 7)."""
    return prev_state is not None and result.state is not prev_state


# ---- Decision receipts ----------------------------------------------------------

def _hhmm(minutes: int) -> str:
    """Service-day minutes to HH:MM. Values past midnight get a +1d suffix."""
    days, rem = divmod(int(minutes), 1440)
    text = f"{rem // 60:02d}:{rem % 60:02d}"
    return f"{text} (+{days}d)" if days else text


def _age_min(leg: LegStatus, now: float) -> Optional[int]:
    if leg.observed_at is None:
        return None
    age = leg.age(now)
    return int(age) if age != inf else None


def explain(
    conn: Connection,
    now: float,
    transfers: TransferTable,
    cfg: Config,
    result: Result,
    prev_state: Optional[State],
) -> Dict[str, Any]:
    """A plain record of why this state was reached, built only from the inputs.

    Every number a reader needs to check the decision is here. Values are ints,
    bools, strings or None, so the record can be stored as-is.
    """
    a, b = conn.leg_a, conn.leg_b
    proj_a = None if a.delay is None else conn.sched_arr_a + a.delay
    proj_b = None if b.delay is None else conn.sched_dep_b + b.delay
    mtt = None
    if proj_a is not None and proj_b is not None:
        mtt = transfers.lookup(conn.station, a.platform, b.platform)
    worst_case = a.platform is None or b.platform is None

    if proj_a is not None and proj_b is not None:
        summary = (
            f"Train A is projected to reach {conn.station} at {_hhmm(proj_a)}. "
            f"Train B leaves at {_hhmm(proj_b)}. "
            f"The walk takes {mtt} min"
            + (" (worst case: a platform is unknown)." if worst_case else ".")
        )
    else:
        summary = "Not enough live data to project both trains."

    reasons = []
    slack = result.slack
    if a.cancelled or b.cancelled:
        who = "A" if a.cancelled else "B"
        reasons.append(f"Leg {who} is cancelled, so the state is MISSED.")
    elif result.conf_a is Confidence.NONE or result.conf_b is Confidence.NONE:
        stale = [
            name
            for name, conf in (("A", result.conf_a), ("B", result.conf_b))
            if conf is Confidence.NONE
        ]
        reasons.append(
            f"Leg {' and '.join(stale)} data is older than {cfg.stale_limit:g} min or missing, "
            "so the state is UNKNOWN."
        )
        if slack is not None:
            reasons.append(f"The last computed slack was {slack} min, but it is not trusted while data is stale.")
    elif result.state is State.MISSED:
        reasons.append(f"Slack is {slack} min, below 0, so the connection is missed.")
    elif result.state is State.TIGHT and slack is not None and slack >= cfg.margin:
        reasons.append(
            f"Slack is {slack} min. Returning to OK after a non-OK state needs "
            f"{cfg.margin + cfg.recovery_buffer} min, so it stays TIGHT."
        )
    elif result.state is State.TIGHT:
        reasons.append(f"Slack is {slack} min, below the {cfg.margin} min margin, so it is tight.")
    elif result.state is State.OK:
        reasons.append(f"Slack is {slack} min, at least the {cfg.margin} min margin, so it is OK.")

    fallbacks_checked: List[Dict[str, Any]] = []
    if result.state is State.MISSED and proj_a is not None and not a.cancelled:
        for c in _fallback_candidates(conn, proj_a, now, transfers, cfg):
            fallbacks_checked.append(
                {
                    "train": c["train"],
                    "departs": _hhmm(c["sched_dep"]),
                    "slack_min": c["slack"],
                    "feasible": c["feasible"],
                    "note": c["note"],
                }
            )
    if result.fallback is not None:
        fb = result.fallback
        tail = "" if fb.verified else " Its data is stale, so it is not verified."
        reasons.append(
            f"Suggested backup {fb.train} (departs {_hhmm(fb.sched_dep)}) with {fb.slack} min slack.{tail}"
        )
    elif result.state is State.MISSED and not a.cancelled:
        reasons.append("No feasible backup train in the precomputed list.")

    return {
        "rules_version": RULES_VERSION,
        "summary": summary,
        "reasons": reasons,
        "schedule": {"A_arrives": _hhmm(conn.sched_arr_a), "B_departs": _hhmm(conn.sched_dep_b)},
        "delay_min": {"A": a.delay, "B": b.delay},
        "platform": {"A": a.platform or "unknown", "B": b.platform or "unknown"},
        "walk_min": mtt,
        "walk_is_worst_case": worst_case,
        "slack_min": slack,
        "margin_min": cfg.margin,
        "data_age_min": {"A": _age_min(a, now), "B": _age_min(b, now)},
        "confidence": {"A": result.conf_a.value, "B": result.conf_b.value},
        "delay_room_min": {
            "before_tight": result.delay_room_to_tight,
            "before_missed": result.delay_room_to_missed,
        },
        "fallbacks_checked": fallbacks_checked,
        "previous_state": prev_state.value if prev_state else None,
    }
