"""Smoke test for the deployed fog-mode stack.

Seeds a uniquely named connection, pushes demo-timeline updates through the real
Ingest Lambda, waits for the stream-triggered Evaluator and Publisher, and checks
the result. Cleans up its own items at the end.

Run from the repo root, with AWS credentials configured and boto3 installed:
    python3 scripts/smoke.py
"""
import json
import sys
import time
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Attr

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fog_mode.evaluator import DynamoStore, config_from_env, connection_item  # noqa: E402
from fog_mode.sweeper import DEFAULT_UTC_OFFSET_MIN, service_minutes, sweep  # noqa: E402

REGION = "eu-west-1"
STACK = "fog-mode"
RUN = time.strftime("%H%M%S", time.gmtime())
DATE = time.strftime("%Y-%m-%d", time.gmtime(time.time() + DEFAULT_UTC_OFFSET_MIN * 60))  # IST date
STATION = f"SMK{RUN}"  # own station per run, so cleanup never touches loaded network data
# Schedule one hour from now (service-day minutes, IST, as the deployed sweeper assumes),
# so the sweep window is open whenever the test runs. Only the gaps matter to the rules.
BASE = int(service_minutes(time.time(), DATE)) + 60
SCHED_ARR_A, SCHED_DEP_B, SCHED_DEP_C = BASE, BASE + 15, BASE + 30
TRIP = f"SMOKE-{RUN}"
A, B, C = f"A-101-{RUN}", f"B-202-{RUN}", f"C-303-{RUN}"

cfn = boto3.client("cloudformation", region_name=REGION)
lam = boto3.client("lambda", region_name=REGION)
ddb = boto3.resource("dynamodb", region_name=REGION)

res = {r["LogicalResourceId"]: r["PhysicalResourceId"]
       for r in cfn.describe_stack_resources(StackName=STACK)["StackResources"]}
status_t = ddb.Table(res["TrainStatusTable"])
conn_t = ddb.Table(res["ConnectionsTable"])
transfers_t = ddb.Table(res["TransfersTable"])
alerts_t = ddb.Table(res["AlertsTable"])
ingest_fn = res["IngestFunction"]

failures = []


def check(label, ok, detail=""):
    print(f"  {'PASS' if ok else 'FAIL'}  {label}{'  ' + detail if detail else ''}")
    if not ok:
        failures.append(label)


def ingest(train, delay, platform, seq):
    payload = {"train_no": train, "service_date": DATE, "station": STATION,
               "seq": seq, "delay_min": delay, "platform": platform}
    r = lam.invoke(FunctionName=ingest_fn, Payload=json.dumps(payload).encode())
    body = json.loads(r["Payload"].read())
    if "FunctionError" in r:
        raise RuntimeError(f"Ingest error: {body}")
    return body


def conn():
    return conn_t.get_item(Key={"PK": f"TRIP#{TRIP}", "SK": "CONN#001"}, ConsistentRead=True).get("Item", {})


def wait_for(pred, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        c = conn()
        if pred(c):
            return c, True
        time.sleep(2)
    return conn(), False


def alerts():
    items, kw = [], {"FilterExpression": Attr("connection_pk").eq(f"TRIP#{TRIP}")}
    while True:
        r = alerts_t.scan(**kw)
        items += r["Items"]
        if "LastEvaluatedKey" not in r:
            return sorted(items, key=lambda a: int(a["PK"].rsplit("#v", 1)[1]))
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def show(c):
    return f"state={c.get('state')} slack={c.get('slack')} version={c.get('version')} fallback={c.get('fallback')}"


print(f"Run {RUN}: trip {TRIP}, date {DATE}, station {STATION}")
print("Seeding transfers and connection...")
for pair, mins in {"4->7": 10, "6->7": 14, "6->2": 12, "4->2": 9}.items():
    transfers_t.put_item(Item={"PK": f"STN#{STATION}", "SK": f"PAIR#{pair}", "minutes": mins})
conn_t.put_item(Item=connection_item(TRIP, 1, STATION, DATE, A, B, SCHED_ARR_A, SCHED_DEP_B, [(C, SCHED_DEP_C)]))

try:
    print("\n1. All three trains on time (A p4, B p7, C p2)")
    for t, p in ((A, "4"), (B, "7"), (C, "2")):
        check(f"ingest {t[:5]} seq1 applied", ingest(t, 0, p, 1)["applied"])
    c, ok = wait_for(lambda c: c.get("state") == "OK")
    check("evaluator reaches OK", ok, show(c))

    print("\n2. A delayed 4 min (expect TIGHT, slack 1)")
    check("ingest A seq2 applied", ingest(A, 4, "4", 2)["applied"])
    c, ok = wait_for(lambda c: c.get("state") == "TIGHT")
    check("evaluator reaches TIGHT", ok, show(c))
    check("slack is 1", c.get("slack") == 1)

    print("\n3. A delayed 12 min, moved to platform 6 (expect MISSED, fallback C verified)")
    check("ingest A seq3 applied", ingest(A, 12, "6", 3)["applied"])
    c, ok = wait_for(lambda c: c.get("state") == "MISSED")
    check("evaluator reaches MISSED", ok, show(c))
    fb = c.get("fallback") or {}
    check("fallback is C-303, verified", fb.get("train") == C and fb.get("verified") is True, str(fb))

    print("\n4. Seq guard: duplicate and older updates are dropped")
    v_before = conn().get("version")
    check("duplicate seq3 rejected", ingest(A, 0, "4", 3)["applied"] is False)
    check("older seq2 rejected", ingest(A, 0, "4", 2)["applied"] is False)
    time.sleep(10)
    c = conn()
    check("connection untouched by rejected updates", c.get("version") == v_before and c.get("state") == "MISSED", show(c))

    print("\n5. A back to 2 min early on platform 4 (recovery)")
    check("ingest A seq4 applied", ingest(A, -2, "4", 4)["applied"])
    c, ok = wait_for(lambda c: c.get("state") in ("OK", "TIGHT"))
    check("evaluator leaves MISSED", ok, show(c))

    print("\n6. Alert outbox and publisher")
    end = time.time() + 90
    while time.time() < end and any(a["status"] != "SENT" for a in alerts()):
        time.sleep(2)
    al = alerts()
    for a in al:
        print(f"     {a['from_state']:>7} -> {a['to_state']:<7} slack={a['slack']} status={a['status']}")
    trans = [(a["from_state"], a["to_state"]) for a in al]
    check("OK->TIGHT alert written", ("OK", "TIGHT") in trans)
    check("TIGHT->MISSED alert written", ("TIGHT", "MISSED") in trans)
    check("every alert has a receipt", all(a.get("receipt") for a in al))
    check("publisher marked every alert SENT with an SNS message id",
          bool(al) and all(a["status"] == "SENT" and a.get("message_id") for a in al))
    if al:
        print("\n   Receipt for TIGHT->MISSED:")
        r = next((a["receipt"] for a in al if a["to_state"] == "MISSED"), None)
        print("   " + json.dumps(r, default=str, indent=2).replace("\n", "\n   "))

    print("\n7. Sweeper")
    r = lam.invoke(FunctionName=res["SweeperFunction"], Payload=b"{}")
    body = json.loads(r["Payload"].read())
    check("deployed sweeper runs without error", "FunctionError" not in r, str(body))
    c = conn()
    check("sweeper leaves fresh data alone", c.get("state") == "OK", show(c))

    # Data goes stale after 15 min. Rather than wait, run the same sweep code against the
    # live tables with the clock 16 min ahead, limited to this test's connection.
    class OnlyThisTrip(DynamoStore):
        def list_connections(self):
            return [i for i in super().list_connections() if i["PK"] == f"TRIP#{TRIP}"]

    store = OnlyThisTrip({"status": res["TrainStatusTable"], "connections": res["ConnectionsTable"],
                          "transfers": res["TransfersTable"], "alerts": res["AlertsTable"]})
    counts = sweep(store, time.time() + 16 * 60, config_from_env({}))
    check("sweep 16 min later alerts once", counts == {"alerted": 1}, str(counts))
    c = conn()
    check("silent connection is UNKNOWN", c.get("state") == "UNKNOWN", show(c))
    end = time.time() + 90
    while time.time() < end and not any(a["to_state"] == "UNKNOWN" and a["status"] == "SENT" for a in alerts()):
        time.sleep(2)
    check("OK->UNKNOWN alert published",
          any((a["from_state"], a["to_state"], a["status"]) == ("OK", "UNKNOWN", "SENT") for a in alerts()))
finally:
    print("\nCleaning up test items...")
    for a in alerts():
        alerts_t.delete_item(Key={"PK": a["PK"]})
    conn_t.delete_item(Key={"PK": f"TRIP#{TRIP}", "SK": "CONN#001"})
    for t in (A, B, C):
        status_t.delete_item(Key={"PK": f"TRAIN#{t}#{DATE}", "SK": f"STN#{STATION}"})
    for pair in ("4->7", "6->7", "6->2", "4->2"):
        transfers_t.delete_item(Key={"PK": f"STN#{STATION}", "SK": f"PAIR#{pair}"})

print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED: ' + ', '.join(failures)}")
sys.exit(1 if failures else 0)
