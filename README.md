# Fog Mode

Checks whether a two-leg train connection at one station is still feasible, using each leg's delay and the platform-pair walk time, and alerts only on state changes.

## Layout

- `docs/RULES.md`: the rules specification. The code must match it exactly.
- `scenarios/demo_timeline.json`: the demo timeline, which doubles as an acceptance test.
- `config/thresholds.json`: tunable thresholds (MARGIN, RECOVERY_BUFFER, FRESH_LIMIT, STALE_LIMIT).
- `data/timetable.json`, `data/transfers.json`: the fictional network around the demo station SDL.
- `src/fog_mode/`: the rules engine (`rules.py`, pure) and the Lambda handlers that run it on AWS.

## Status

Specification, scenario, rules engine, and tests are done. All 129 tests pass, including the demo timeline as an acceptance test. Run with `python3 -m pytest`.

AWS side, deployed to eu-west-1 as the `fog-mode` stack:
- Done: SAM template with all tables, ingest with the seq guard, the stream evaluator with optimistic locking and the alert outbox write, the outbox publisher (PENDING alerts to SNS, then marked SENT), the sweeper (runs every minute so silent trains turn UNKNOWN), the timetable and transfer loader, trip creation, and a feed simulator that replays the demo timeline through the live stack.
- Tested against real DynamoDB with `scripts/smoke.py` and `scripts/simulate_feed.py`.

The sweeper checks a connection from its first status update until 30 minutes after its last scheduled departure (leg B or a backup), so new trips without data and finished trips do not raise UNKNOWN alerts. Schedule times are IST (docs/RULES.md); `SERVICE_UTC_OFFSET_MIN` on the sweeper is 330 to match, and `SWEEP_GRACE_MIN` changes the 30 minutes.

## Network data and trips

```
python3 scripts/load_network.py            # load data/timetable.json and data/transfers.json
python3 scripts/create_trip.py --train-a A-101 --train-b B-202 --via SDL --to HLM
```

The loader validates both files before writing anything (`--dry-run` only validates). Loading again overwrites rows with the same key; rows removed from the files are not deleted.

`create_trip.py` checks the trip against the loaded timetable: both trains call at the transfer station, train B leaves after train A arrives and goes on to the destination, and the station has transfer times. Backups are found automatically: later trains from the transfer station that call at the destination. The service date defaults to today in IST, and an existing trip is never overwritten.

## Deploy

Needs the AWS CLI with credentials, the SAM CLI, and Python 3.12.

```
sam build
sam deploy --stack-name fog-mode --resolve-s3 --capabilities CAPABILITY_IAM \
  --parameter-overrides AlertEmail=you@example.com
```

`AlertEmail` is optional. If set, AWS sends a confirmation email to that address, and alerts arrive by email once it is confirmed. `sam delete --stack-name fog-mode` removes everything.

## Smoke test

`python3 scripts/smoke.py` runs the first demo steps against the deployed stack: it seeds a connection, sends delay updates through the Ingest Lambda, and checks the evaluator's states, the seq guard, that each alert is published, and that the sweeper turns a silent connection UNKNOWN. It needs `boto3` and deletes its own test data.

## Demo

`python3 scripts/simulate_feed.py --speed 10` replays the demo timeline through the deployed stack in about 3 minutes: it creates the demo trip, sends each status update through the Ingest Lambda at its moment, and prints the expected and actual state, slack and alert for every step, ending with all six alerts published. Without `--speed` it runs in real time (28 minutes), the only mode where the "backup not verified" check at t=24 applies, because that depends on real data age. A new trip is first evaluated once both trains have reported (docs/RULES.md section 6), so the three opening updates are checked together.

For an offline version, `python3 scripts/replay_demo.py` to replay the demo timeline through the real evaluator. It writes `demo/replay_report.md`: each step's state, spare minutes, how much more Train A can slip, and a receipt for every alert.

## Data

The only data source is a simulated feed. It sits behind an adapter boundary, so real data can replace it without changing the rules engine.
