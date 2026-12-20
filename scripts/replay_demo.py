"""Replay the demo timeline through the real evaluator and write a readable report.

Usage (from the project folder):
    python3 scripts/replay_demo.py

Writes demo/replay_report.md and prints the same report. The report is what you
show in the demo video: each step, the state, the spare minutes, how much more
Train A can slip, and a receipt for every alert.
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from fog_mode.evaluator import connection_item, evaluate_connection, process_change  # noqa: E402
from fog_mode.memory_store import InMemoryStore  # noqa: E402
from fog_mode.rules import Config, LegStatus, TransferTable, evaluate, _hhmm  # noqa: E402

DATE = "2026-12-20"
STATION = "SDL"
BASE_EPOCH = 1_800_000_000  # epoch seconds; the demo clock starts here


def epoch(t_min: int) -> int:
    return BASE_EPOCH + 60 * t_min


def now_min(t_min: int) -> float:
    return epoch(t_min) / 60.0


def describe(ev: dict) -> str:
    if "sweep" in ev:
        return "No update. Sweeper checks silent trains."
    return f"Train {ev['train']} reports delay {ev['delay']:+d} min, platform {ev['platform']}"


def main() -> None:
    scenario = json.loads((ROOT / "scenarios" / "demo_timeline.json").read_text())
    cfg = Config.from_mapping(json.loads((ROOT / "config" / "thresholds.json").read_text()))
    transfers = TransferTable.from_json(scenario["static"]["transfers"])
    s = scenario["static"]

    store = InMemoryStore(transfers)
    # Start from known data, so the first state is not a cold-start UNKNOWN.
    store.put_status("A-101", STATION, 0, "4", epoch(0), service_date=DATE)
    store.put_status("B-202", STATION, 0, "7", epoch(0), service_date=DATE)
    store.put_status("C-303", STATION, 0, "2", epoch(0), service_date=DATE)
    item = connection_item("001", 1, STATION, DATE, "A-101", "B-202",
                           s["leg_a"]["sched_arr"], s["leg_b"]["sched_dep"],
                           [(f["train"], f["sched_dep"]) for f in s["fallbacks"]])
    store.connections[(item["PK"], item["SK"])] = item
    pk, sk = item["PK"], item["SK"]
    evaluate_connection(store, pk, sk, now_min(0), cfg)

    rows = []
    rows.append(("0", "Connection set up. All trains on time.", dict(store.connections[(pk, sk)]), ""))
    seen_alerts = set()

    for ev in scenario["events"]:
        t = ev["t_min"]
        if t == 0:
            continue
        if "sweep" in ev:
            for p, q in store.query_connections(f"TRAIN#A-101#{DATE}"):
                evaluate_connection(store, p, q, now_min(t), cfg)
        else:
            store.put_status(ev["train"], STATION, ev["delay"], str(ev["platform"]), epoch(t),
                             service_date=DATE)
            process_change(store, ev["train"], DATE, STATION, now_min(t), cfg)

        conn = dict(store.connections[(pk, sk)])  # snapshot, so later steps do not change this row
        new_alerts = [a for a in store.alerts.values() if a["PK"] not in seen_alerts]
        seen_alerts.update(a["PK"] for a in new_alerts)
        note = "; ".join(f"ALERT {a['from_state']} -> {a['to_state']}" for a in new_alerts)
        rows.append((str(t), describe(ev), conn, note))

    lines = []
    lines.append("# Fog Mode: demo replay")
    lines.append("")
    lines.append("Every row below was produced by the real rules engine and evaluator,")
    lines.append("replayed from `scenarios/demo_timeline.json`. Times are minutes from the start of the demo.")
    lines.append("")
    lines.append("Connection: Train A-101 arrives at SDL at 16:40. Train B-202 leaves at 16:55. Walk between platforms is 10 min.")
    lines.append("")
    lines.append("| Minute | What happened | State | Spare minutes (slack) | Train A can still slip (before TIGHT) | Alert |")
    lines.append("|---|---|---|---|---|---|")
    for minute, what, conn, note in rows:
        slack = conn.get("slack")
        room = None
        if slack is not None:
            room = max(0, slack - cfg.margin)
        lines.append(
            f"| {minute} | {what} | **{conn.get('state', '-')}** | "
            f"{'-' if slack is None else slack} | {'-' if room is None else room} min | {note} |"
        )

    lines.append("")
    lines.append("## Alerts and their receipts")
    lines.append("")
    for alert in store.alerts.values():
        r = alert["receipt"]
        lines.append(f"### {alert['from_state']} -> {alert['to_state']}")
        lines.append("")
        lines.append(f"- {r['summary']}")
        for reason in r["reasons"]:
            lines.append(f"- {reason}")
        room = r["delay_room_min"]
        lines.append(
            f"- Train A can still slip {room['before_tight']} min before TIGHT, "
            f"and {room['before_missed']} min before MISSED."
        )
        if r["fallbacks_checked"]:
            lines.append("- Backups checked:")
            for f in r["fallbacks_checked"]:
                verdict = "feasible" if f["feasible"] else "not feasible"
                lines.append(
                    f"  - {f['train']} departs {f['departs']}: slack {f['slack_min']} min, "
                    f"{verdict} ({f['note']})"
                )
        lines.append("")

    report = "\n".join(lines) + "\n"
    out = ROOT / "demo" / "replay_report.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text(report)
    print(report)
    print(f"Written to {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
