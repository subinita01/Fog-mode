# Fog Mode

Checks whether a two-leg train connection at one station is still feasible, using each leg's delay and the platform-pair walk time, and alerts only on state changes.

## Layout

- `docs/RULES.md`: the rules specification. The code must match it exactly.
- `scenarios/demo_timeline.json`: the demo timeline, which doubles as an acceptance test.
- `config/thresholds.json`: tunable thresholds (MARGIN, RECOVERY_BUFFER, FRESH_LIMIT, STALE_LIMIT).
- `src/fog_mode/`: the pure rules engine. No AWS code here.

## Status

Specification, scenario, rules engine, and tests are done. All 25 tests pass, including the demo timeline as an acceptance test. Run with `python3 -m pytest`.

AWS side, in progress:
- Done: SAM template with all tables, ingest with the seq guard, and the stream evaluator with optimistic locking and the alert outbox write. 50 tests pass.
- Not yet deployed or tested against real DynamoDB.
- Not started: outbox publisher (PENDING to SNS), sweeper (time-driven UNKNOWN), trip creation, transfers and timetable loader.

## Demo

Run `python3 scripts/replay_demo.py` to replay the demo timeline through the real evaluator. It writes `demo/replay_report.md`: each step's state, spare minutes, how much more Train A can slip, and a receipt for every alert.

## Data

The only data source is a simulated feed. It sits behind an adapter boundary, so real data can replace it without changing the rules engine.
