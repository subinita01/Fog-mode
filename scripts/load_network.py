"""Load the timetable and transfer times into the deployed fog-mode stack.

    python3 scripts/load_network.py                      # data/timetable.json + data/transfers.json
    python3 scripts/load_network.py --timetable my.json --transfers my_transfers.json
    python3 scripts/load_network.py --dry-run            # validate only, write nothing

Both files are validated in full before anything is written. Rows are upserted:
loading again overwrites rows with the same key. Rows for trains, stops or
platform pairs you removed from the files are not deleted.
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from fog_mode.network import (  # noqa: E402
    NetworkError,
    parse_timetable,
    parse_transfers,
    timetable_items,
    transfer_items,
)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--timetable", default=ROOT / "data" / "timetable.json", type=Path)
    p.add_argument("--transfers", default=ROOT / "data" / "transfers.json", type=Path)
    p.add_argument("--stack", default="fog-mode")
    p.add_argument("--region", default="eu-west-1")
    p.add_argument("--dry-run", action="store_true", help="validate the files without writing")
    args = p.parse_args()

    try:
        trains = parse_timetable(json.loads(args.timetable.read_text()))
        transfers = parse_transfers(json.loads(args.transfers.read_text()))
    except (NetworkError, ValueError, OSError) as exc:
        print(f"Not loaded: {exc}", file=sys.stderr)
        return 1

    t_items, x_items = timetable_items(trains), transfer_items(transfers)
    print(f"Valid: {len(trains)} trains ({len(t_items)} stops), "
          f"{len(transfers)} stations ({len(x_items)} platform pairs).")
    if args.dry_run:
        return 0

    import boto3

    res = {r["LogicalResourceId"]: r["PhysicalResourceId"]
           for r in boto3.client("cloudformation", region_name=args.region)
           .describe_stack_resources(StackName=args.stack)["StackResources"]}
    ddb = boto3.resource("dynamodb", region_name=args.region)
    for table_name, items in ((res["TimetableTable"], t_items), (res["TransfersTable"], x_items)):
        with ddb.Table(table_name).batch_writer(overwrite_by_pkeys=["PK", "SK"]) as batch:
            for item in items:
                batch.put_item(Item=item)
    print("Loaded.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
