"""Create a trip (one connection) in the deployed fog-mode stack.

    python3 scripts/create_trip.py --train-a A-101 --train-b B-202 --via SDL --to HLM
    python3 scripts/create_trip.py ... --date 2026-12-21 --trip-id MY-TRIP

The trip is checked against the timetable loaded with scripts/load_network.py:
both trains must call at the transfer station, train B must leave after train A
arrives and go on to the destination, and the station must have transfer times.
Backup trains are found automatically: later trains from the transfer station
that call at the destination, earliest first.

The trip is watched from the first status update for train A or B. An existing
trip with the same id is never overwritten.
"""

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fog_mode.network import NetworkError, plan_connection, timetable_from_items  # noqa: E402
from fog_mode.rules import _hhmm  # noqa: E402
from fog_mode.sweeper import DEFAULT_UTC_OFFSET_MIN  # noqa: E402


def scan_all(table):
    items, kwargs = [], {}
    while True:
        r = table.scan(**kwargs)
        items += r["Items"]
        if "LastEvaluatedKey" not in r:
            return items
        kwargs["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def main() -> int:
    today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + DEFAULT_UTC_OFFSET_MIN * 60))
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--train-a", required=True, help="first train, arriving at the transfer station")
    p.add_argument("--train-b", required=True, help="second train, leaving the transfer station")
    p.add_argument("--via", required=True, help="transfer station code")
    p.add_argument("--to", required=True, dest="destination", help="destination station code")
    p.add_argument("--date", default=today, help=f"service date, YYYY-MM-DD (default: today in IST, {today})")
    p.add_argument("--trip-id", help="default: <date>-<train-a>-<train-b>")
    p.add_argument("--max-fallbacks", type=int, default=3)
    p.add_argument("--stack", default="fog-mode")
    p.add_argument("--region", default="eu-west-1")
    args = p.parse_args()
    trip_id = args.trip_id or f"{args.date}-{args.train_a}-{args.train_b}"

    import boto3
    from botocore.exceptions import ClientError

    res = {r["LogicalResourceId"]: r["PhysicalResourceId"]
           for r in boto3.client("cloudformation", region_name=args.region)
           .describe_stack_resources(StackName=args.stack)["StackResources"]}
    ddb = boto3.resource("dynamodb", region_name=args.region)

    trains = timetable_from_items(scan_all(ddb.Table(res["TimetableTable"])))
    transfers = {}
    for it in scan_all(ddb.Table(res["TransfersTable"])):
        transfers.setdefault(it["PK"][len("STN#"):], {})[it["SK"][len("PAIR#"):]] = int(it["minutes"])
    if not trains:
        print("The timetable is empty. Run scripts/load_network.py first.", file=sys.stderr)
        return 1

    try:
        item = plan_connection(trains, transfers, trip_id, args.date, args.train_a, args.train_b,
                               args.via, args.destination, args.max_fallbacks)
    except NetworkError as exc:
        print(f"Trip not created: {exc}", file=sys.stderr)
        return 1

    try:
        ddb.Table(res["ConnectionsTable"]).put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            print(f"Trip {trip_id} already exists. Use another --trip-id.", file=sys.stderr)
            return 1
        raise

    backups = ", ".join(f"{f['train']} ({_hhmm(f['sched_dep'])})" for f in item["fallbacks"]) or "none"
    print(f"Created trip {trip_id} on {args.date}:")
    print(f"  {args.train_a} arrives {args.via} {_hhmm(item['sched_arr_a'])}, "
          f"{args.train_b} leaves {_hhmm(item['sched_dep_b'])} for {args.destination}")
    print(f"  Backups: {backups}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
