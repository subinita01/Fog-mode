# Fog Mode

Checks whether a two-leg train connection at one station is still feasible, using each leg's delay and the platform-pair walk time, and alerts only on state changes.

## Layout

- `docs/RULES.md`: the rules specification. The code must match it exactly.
- `scenarios/demo_timeline.json`: the demo timeline, which doubles as an acceptance test.
- `config/thresholds.json`: tunable thresholds (MARGIN, RECOVERY_BUFFER, FRESH_LIMIT, STALE_LIMIT).
- `src/fog_mode/`: the pure rules engine. No AWS code here.

## Status

Specification, scenario, rules engine, and tests are done. All 94 tests pass, including the demo timeline as an acceptance test. Run with `python3 -m pytest`.

AWS side, deployed to eu-west-1 as the `fog-mode` stack:
- Done: SAM template with all tables, ingest with the seq guard, the stream evaluator with optimistic locking and the alert outbox write, the outbox publisher (PENDING alerts to SNS, then marked SENT), and the sweeper (runs every minute so silent trains turn UNKNOWN).
- Tested against real DynamoDB with `scripts/smoke.py`.
- Not started: trip creation, transfers and timetable loader.

The sweeper only checks a connection until 30 minutes after its last scheduled departure (leg B or a backup), so finished trips do not raise UNKNOWN alerts. Schedule times are local; set `SERVICE_UTC_OFFSET_MIN` on the sweeper (default 0, meaning UTC) to match the railway's time zone, and `SWEEP_GRACE_MIN` to change the 30 minutes.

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

Run `python3 scripts/replay_demo.py` to replay the demo timeline through the real evaluator. It writes `demo/replay_report.md`: each step's state, spare minutes, how much more Train A can slip, and a receipt for every alert.

## Data

The only data source is a simulated feed. It sits behind an adapter boundary, so real data can replace it without changing the rules engine.
