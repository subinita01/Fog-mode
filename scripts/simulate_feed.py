"""Replay the demo timeline through the deployed fog-mode stack, in real time.

    python3 scripts/simulate_feed.py              # real time: 28 minutes, every check applies
    python3 scripts/simulate_feed.py --speed 10   # about 3 minutes, good for recording a demo
    python3 scripts/simulate_feed.py --keep       # leave the trip and its alerts in place

Creates the demo trip (A-101 then B-202 at SDL, backup C-303), then sends each
status update in scenarios/demo_timeline.json through the real Ingest Lambda at
its scheduled moment. The stream Evaluator and the Publisher react as they would
to a live feed. After each step it prints what the scenario expects next to what
the stack actually did, including whether each alert was published.

The sweep step runs the sweeper's evaluation for this trip at scenario time, so
silent data turns UNKNOWN even when the run is sped up or outside the deployed
sweeper's window. One check depends on real elapsed time: whether a backup's
data is stale (fallback "verified"). It only applies at --speed 1.

It first clears today's statuses for the demo trains (A-101, B-202, C-303) at the
demo station, so an earlier run cannot leak in. Do not run it while a real trip
uses those trains today.

Needs boto3, AWS credentials, and the network loaded (scripts/load_network.py).
"""

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fog_mode.evaluator import DynamoStore, config_from_env, connection_item, evaluate_connection  # noqa: E402
from fog_mode.sweeper import DEFAULT_UTC_OFFSET_MIN  # noqa: E402

SCENARIO = json.loads((ROOT / "scenarios" / "demo_timeline.json").read_text())
WAIT_S = 60  # how long to wait for the stack to react to one step
NO_ALERT_WAIT_S = 15  # how long a step that keeps its state waits for a slack update


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--speed", type=float, default=1.0, help="replay speed; 10 runs the 28 min timeline in about 3 min")
    p.add_argument("--keep", action="store_true", help="keep the trip and its alerts afterwards")
    p.add_argument("--stack", default="fog-mode")
    p.add_argument("--region", default="eu-west-1")
    args = p.parse_args()
    if args.speed <= 0:
        p.error("--speed must be positive")

    import boto3

    res = {r["LogicalResourceId"]: r["PhysicalResourceId"]
           for r in boto3.client("cloudformation", region_name=args.region)
           .describe_stack_resources(StackName=args.stack)["StackResources"]}
    lam = boto3.client("lambda", region_name=args.region)
    ddb = boto3.resource("dynamodb", region_name=args.region)
    conn_t, alerts_t = ddb.Table(res["ConnectionsTable"]), ddb.Table(res["AlertsTable"])
    store = DynamoStore({"status": res["TrainStatusTable"], "connections": res["ConnectionsTable"],
                         "transfers": res["TransfersTable"], "alerts": res["AlertsTable"]})
    cfg = config_from_env({})

    static = SCENARIO["static"]
    station = static["station"]
    if not ddb.Table(res["TransfersTable"]).query(
            KeyConditionExpression="PK = :pk", ExpressionAttributeValues={":pk": f"STN#{station}"}, Limit=1)["Items"]:
        print(f"No transfer times for {station}. Run scripts/load_network.py first.", file=sys.stderr)
        return 1

    start = time.time()
    run = time.strftime("%H%M%S", time.gmtime(start))
    date = time.strftime("%Y-%m-%d", time.gmtime(start + DEFAULT_UTC_OFFSET_MIN * 60))
    seq_base = int(start)  # later runs always send higher seq numbers than earlier ones
    trip = f"SIM-{date}-{run}"
    pk, sk = f"TRIP#{trip}", "CONN#001"

    # The simulator owns the demo trains. Clear their statuses for today first, so data
    # left by an earlier run cannot feed into this run's first evaluation.
    demo_trains = sorted({ev["train"] for ev in SCENARIO["events"] if "train" in ev})
    status_t = ddb.Table(res["TrainStatusTable"])
    for t in demo_trains:
        status_t.delete_item(Key={"PK": f"TRAIN#{t}#{date}", "SK": f"STN#{station}"})

    item = connection_item(trip, 1, station, date, static["leg_a"]["train"], static["leg_b"]["train"],
                           static["leg_a"]["sched_arr"], static["leg_b"]["sched_dep"],
                           [(f["train"], f["sched_dep"]) for f in static["fallbacks"]])
    conn_t.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")

    def conn():
        return conn_t.get_item(Key={"PK": pk, "SK": sk}, ConsistentRead=True)["Item"]

    def alerts():
        out, kw = [], {}
        while True:
            r = alerts_t.scan(**kw)
            out += [a for a in r["Items"] if a.get("connection_pk") == pk]
            if "LastEvaluatedKey" not in r:
                return sorted(out, key=lambda a: int(a["PK"].rsplit("#v", 1)[1]))
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    total_min = SCENARIO["events"][-1]["t_min"]
    print(f"Trip {trip}: {item['leg_a_train']} arrives {station} 16:40, {item['leg_b_train']} leaves 16:55, "
          f"backup {', '.join(f['train'] for f in item['fallbacks'])}.")
    print(f"Replaying {len(SCENARIO['events'])} events over {total_min} scenario minutes at {args.speed:g}x "
          f"(about {total_min / args.speed:.1f} min).\n")

    diffs, seen_alerts = 0, 0
    try:
        for ev in SCENARIO["events"]:
            t = ev["t_min"]
            at = start + t * 60 / args.speed
            if at > time.time():
                time.sleep(at - time.time())
            before = conn()

            if "sweep" in ev:
                label = "no update for a while: sweeper checks silent trains"
                evaluate_connection(store, pk, sk, (start + t * 60) / 60.0, cfg)
            else:
                label = f"{ev['train']} delay {ev['delay']:+d} min, platform {ev['platform']}"
                payload = {"train_no": ev["train"], "service_date": date, "station": station,
                           "seq": seq_base + ev["seq"], "delay_min": ev["delay"], "platform": str(ev["platform"])}
                r = lam.invoke(FunctionName=res["IngestFunction"], Payload=json.dumps(payload).encode())
                if not json.loads(r["Payload"].read()).get("applied"):
                    label += "  (update not applied)"

            exp = ev["expect"]
            exp_alert = exp.get("alert")
            # The t=0 updates open the trip. Its first evaluation waits until both legs
            # have reported (RULES.md section 6), so check them together after the last one.
            nxt = SCENARIO["events"].index(ev) + 1
            if t == 0 and nxt < len(SCENARIO["events"]) and SCENARIO["events"][nxt]["t_min"] == 0:
                print(f"t={t:>2}  {label}\n      (opening update: checked after all t=0 updates)")
                continue
            # Wait for the expected state and, if one is due, its published alert.
            end = time.time() + WAIT_S
            while True:
                c = conn()
                new = alerts()[seen_alerts:]
                state_ok = c.get("state") == exp["state"]
                if not exp_alert and state_ok:
                    # Same state expected, so the state alone does not show the update was
                    # processed. Wait for the evaluator to record it (a new version), or
                    # for a quiet period that shows nothing changes.
                    quiet_end = time.time() + NO_ALERT_WAIT_S
                    while time.time() < quiet_end and conn().get("version") == before.get("version"):
                        time.sleep(0.5)
                    c, new = conn(), alerts()[seen_alerts:]
                    break
                alert_ok = (not exp_alert) or any(a["status"] == "SENT" for a in new)
                if (state_ok and alert_ok) or time.time() > end:
                    break
                time.sleep(1)

            got_alerts = [f"{a['from_state']}->{a['to_state']}" for a in new]
            sent = all(a["status"] == "SENT" for a in new)
            seen_alerts += len(new)

            ok = c.get("state") == exp["state"] and got_alerts == ([exp_alert] if exp_alert else []) and sent
            notes = []
            if "fallback" in exp:
                fb = c.get("fallback") or {}
                if fb.get("train") != exp["fallback"]["train"]:
                    ok = False
                    notes.append(f"backup {fb.get('train')}, expected {exp['fallback']['train']}")
                elif args.speed == 1 and fb.get("verified") != exp["fallback"]["verified"]:
                    ok = False
                    notes.append(f"backup verified={fb.get('verified')}, expected {exp['fallback']['verified']}")
                else:
                    v = "verified" if fb.get("verified") else "not verified"
                    notes.append(f"backup {fb.get('train')} ({v})"
                                 + ("" if args.speed == 1 else "; verified flag only checked at --speed 1"))
            diffs += 0 if ok else 1

            alert_txt = ", ".join(got_alerts) + (" (published)" if sent else " (NOT published)") if got_alerts else "no alert"
            print(f"t={t:>2}  {label}")
            print(f"      {'OK  ' if ok else 'DIFF'} state {c.get('state')} (expected {exp['state']}), slack {c.get('slack')}, "
                  f"{alert_txt}" + (f" (expected {exp_alert})" if exp_alert and got_alerts != [exp_alert] else "")
                  + "".join(f"; {n}" for n in notes))

        final = alerts()
        expected_n = SCENARIO["summary"]["alerts_expected"]
        print(f"\n{len(final)} alerts written, {sum(a['status'] == 'SENT' for a in final)} published "
              f"(expected {expected_n}): " + ", ".join(f"{a['from_state']}->{a['to_state']}" for a in final))
        print("Matches the scenario." if diffs == 0 and len(final) == expected_n else f"{diffs} step(s) differ from the scenario.")
    finally:
        if args.keep:
            print(f"Kept trip {trip} and its alerts.")
        else:
            for a in alerts():
                alerts_t.delete_item(Key={"PK": a["PK"]})
            conn_t.delete_item(Key={"PK": pk, "SK": sk})
            print(f"Removed trip {trip} and its alerts. Train statuses expire on their own in two days.")
    return 0 if diffs == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
