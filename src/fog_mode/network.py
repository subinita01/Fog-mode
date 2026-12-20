"""Static network data: the timetable, transfer times, and planning a trip from them.

Pure code, no AWS. The scripts in scripts/ move this data in and out of DynamoDB.

Storage shapes (see template.yaml):
- Timetable: PK TRAIN#<no>, SK STOP#<nn>, with station, arr and/or dep, platform.
- Transfers: PK STN#<code>, SK PAIR#<from>-><to>, with minutes.

Times are service-day minutes (docs/RULES.md section 1).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from fog_mode.evaluator import connection_item

DEFAULT_MAX_FALLBACKS = 3


class NetworkError(ValueError):
    """Bad timetable or transfer data, or a trip the timetable cannot support."""


@dataclass(frozen=True)
class Stop:
    station: str
    arr: Optional[int]
    dep: Optional[int]
    platform: Optional[str] = None


@dataclass(frozen=True)
class Train:
    train: str
    stops: tuple

    def stop_index(self, station: str) -> Optional[int]:
        for i, s in enumerate(self.stops):
            if s.station == station:
                return i
        return None


# ---- timetable -------------------------------------------------------------------

def _opt_int(value: Any) -> Optional[int]:
    return None if value is None else int(value)


def parse_train(data: Mapping[str, Any]) -> Train:
    name = str(data.get("train") or "").strip()
    if not name:
        raise NetworkError("a train has no name")
    raw = data.get("stops") or []
    if len(raw) < 2:
        raise NetworkError(f"{name}: needs at least two stops")

    stops = []
    for i, s in enumerate(raw):
        station = str(s.get("station") or "").strip()
        if not station:
            raise NetworkError(f"{name}: stop {i + 1} has no station")
        arr, dep = _opt_int(s.get("arr")), _opt_int(s.get("dep"))
        first, last = i == 0, i == len(raw) - 1
        if not first and arr is None:
            raise NetworkError(f"{name}: stop {station} needs an arrival time")
        if not last and dep is None:
            raise NetworkError(f"{name}: stop {station} needs a departure time")
        if arr is not None and dep is not None and dep < arr:
            raise NetworkError(f"{name}: at {station} it departs before it arrives")
        platform = s.get("platform")
        stops.append(Stop(station, arr, dep, None if platform is None else str(platform)))

    seen = set()
    for s in stops:
        if s.station in seen:
            raise NetworkError(f"{name}: calls at {s.station} twice")
        seen.add(s.station)
    for prev, cur in zip(stops, stops[1:]):
        if cur.arr < prev.dep:
            raise NetworkError(f"{name}: arrives at {cur.station} before leaving {prev.station}")
    return Train(name, tuple(stops))


def parse_timetable(data: Mapping[str, Any]) -> Dict[str, Train]:
    trains: Dict[str, Train] = {}
    for raw in data.get("trains") or []:
        t = parse_train(raw)
        if t.train in trains:
            raise NetworkError(f"train {t.train} is listed twice")
        trains[t.train] = t
    if not trains:
        raise NetworkError("the timetable has no trains")
    return trains


def timetable_items(trains: Mapping[str, Train]) -> List[dict]:
    items = []
    for t in trains.values():
        for i, s in enumerate(t.stops, start=1):
            item = {"PK": f"TRAIN#{t.train}", "SK": f"STOP#{i:02d}", "station": s.station}
            if s.arr is not None:
                item["arr"] = s.arr
            if s.dep is not None:
                item["dep"] = s.dep
            if s.platform is not None:
                item["platform"] = s.platform
            items.append(item)
    return items


def timetable_from_items(items: Iterable[Mapping[str, Any]]) -> Dict[str, Train]:
    """Rebuild trains from Timetable rows (any order)."""
    by_train: Dict[str, list] = {}
    for it in items:
        name = it["PK"][len("TRAIN#"):]
        by_train.setdefault(name, []).append(it)
    trains = {}
    for name, rows in by_train.items():
        rows.sort(key=lambda r: r["SK"])
        trains[name] = parse_train({
            "train": name,
            "stops": [
                {"station": r["station"], "arr": r.get("arr"), "dep": r.get("dep"), "platform": r.get("platform")}
                for r in rows
            ],
        })
    return trains


# ---- transfers -------------------------------------------------------------------

def parse_transfers(data: Mapping[str, Any]) -> Dict[str, Dict[str, int]]:
    """Validate {"SDL": {"4->7": 10, ...}}. Keys starting with '_' are comments."""
    out: Dict[str, Dict[str, int]] = {}
    for station, pairs in data.items():
        if station.startswith("_"):
            continue
        if not isinstance(pairs, Mapping) or not pairs:
            raise NetworkError(f"{station}: needs at least one platform pair")
        out[station] = {}
        for key, minutes in pairs.items():
            a, sep, b = key.partition("->")
            if not sep or not a or not b:
                raise NetworkError(f"{station}: '{key}' is not a 'from->to' platform pair")
            m = int(minutes)
            if m <= 0:
                raise NetworkError(f"{station}: walk time for {key} must be positive")
            out[station][f"{a}->{b}"] = m
    if not out:
        raise NetworkError("no transfer times given")
    return out


def transfer_items(transfers: Mapping[str, Mapping[str, int]]) -> List[dict]:
    return [
        {"PK": f"STN#{station}", "SK": f"PAIR#{pair}", "minutes": minutes}
        for station, pairs in transfers.items()
        for pair, minutes in pairs.items()
    ]


# ---- trip planning ---------------------------------------------------------------

def find_fallbacks(trains: Mapping[str, Train], via: str, destination: str, after: int,
                   exclude: Sequence[str] = (), limit: int = DEFAULT_MAX_FALLBACKS) -> List[tuple]:
    """Trains leaving `via` after minute `after` that later call at `destination`, earliest first."""
    found = []
    for t in trains.values():
        if t.train in exclude:
            continue
        i, j = t.stop_index(via), t.stop_index(destination)
        if i is None or j is None or j <= i:
            continue
        dep = t.stops[i].dep
        if dep is not None and dep > after:
            found.append((t.train, dep))
    found.sort(key=lambda x: (x[1], x[0]))
    return found[:limit]


def plan_connection(trains: Mapping[str, Train], transfers: Mapping[str, Mapping[str, int]],
                    trip_id: str, service_date: str, train_a: str, train_b: str,
                    via: str, destination: str, max_fallbacks: int = DEFAULT_MAX_FALLBACKS) -> dict:
    """Check the trip against the timetable and build its Connections item."""
    if via == destination:
        raise NetworkError(f"the transfer station and the destination are both {via}")
    for name in (train_a, train_b):
        if name not in trains:
            raise NetworkError(f"train {name} is not in the timetable")
    a, b = trains[train_a], trains[train_b]

    ia = a.stop_index(via)
    if ia is None:
        raise NetworkError(f"{train_a} does not call at {via}")
    if ia == 0:
        raise NetworkError(f"{train_a} starts at {via}, so there is no arrival to connect from")
    ib = b.stop_index(via)
    if ib is None:
        raise NetworkError(f"{train_b} does not call at {via}")
    jb = b.stop_index(destination)
    if jb is None or jb <= ib:
        raise NetworkError(f"{train_b} does not go from {via} to {destination}")
    if ib == len(b.stops) - 1:
        raise NetworkError(f"{train_b} ends at {via}")

    arr_a, dep_b = a.stops[ia].arr, b.stops[ib].dep
    if dep_b <= arr_a:
        raise NetworkError(f"{train_b} leaves {via} at minute {dep_b}, not after {train_a} arrives at {arr_a}")
    if via not in transfers:
        raise NetworkError(f"no transfer times for {via}; load them before creating trips there")

    fallbacks = find_fallbacks(trains, via, destination, after=dep_b, exclude=(train_a, train_b), limit=max_fallbacks)
    return connection_item(trip_id, 1, via, service_date, train_a, train_b, arr_a, dep_b, fallbacks)
