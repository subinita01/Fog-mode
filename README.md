# Fog Mode

Fog Mode tells a commuter, before they miss their connection, whether the second train is still reachable, and what to take instead if it isn't.

For a two-train journey with a change at one station, it watches both trains' live delays and platforms, works out the spare time at the change (the slack), and sends an alert only when the connection's state changes: **OK**, **TIGHT**, **MISSED** (with a backup train), or **UNKNOWN** (the data is too old to trust).

```
slack = (train B departs + B delay) - (train A arrives + A delay + walk between platforms)
```

The full rules are in [docs/RULES.md](docs/RULES.md). A plain-English walkthrough of the project is in [docs/LESSON_NOTES.md](docs/LESSON_NOTES.md).

## How it works

```
 train status update
        │
        ▼
  Ingest Lambda ──► TrainStatus table ──stream──► Evaluator Lambda ──► Connections table
  (newer seq wins)                                 (rules, one       + Alerts table (PENDING)
                                                    transaction)            │
  Sweeper Lambda (every minute) ──► re-evaluates trips whose data went quiet │
                                                                    stream │
                                                                           ▼
                                                    Publisher Lambda ──► SNS topic ──► email
                                                    (marks the alert SENT)
```

- **Ingest** stores each update with a sequence number. An older or repeated update can't overwrite a newer one.
- **Evaluator** reacts to every status change, finds the trips that use that train, applies the rules, and saves the new state and its alert together in one transaction. Replaying an update changes nothing.
- **Sweeper** runs every minute so that a train that stops reporting turns its trip UNKNOWN after 15 minutes, even with no new update.
- **Publisher** sends each new alert to an SNS topic with a readable summary of why, then marks it SENT.
- Every alert carries a receipt: the delays, platforms, walk time, slack, data age, and the backups checked, so anyone can check the decision.

Everything is described in [template.yaml](template.yaml) and deploys as one AWS stack.

## Layout

| Path | What it is |
|---|---|
| `docs/RULES.md` | The rules specification. The code must match it. |
| `docs/LESSON_NOTES.md` | Plain-English notes on what was built and why. |
| `scenarios/demo_timeline.json` | The demo timeline, with the expected state after each step. Also an acceptance test. |
| `config/thresholds.json` | Thresholds used by the tests and the offline replay (see [Limits](#limits)). |
| `data/` | A fictional timetable and platform walk times around the demo station SDL. |
| `src/fog_mode/rules.py` | The rules engine. Pure logic, no AWS. |
| `src/fog_mode/` (others) | Ingest, evaluator, sweeper, publisher, and network/trip planning. |
| `scripts/` | Load data, create trips, run the demo, smoke-test the stack. |
| `tests/` | 129 tests. |
| `template.yaml` | The AWS stack (SAM). |

## Run the tests

```
python3 -m pip install pytest
python3 -m pytest
```

The tests need no AWS account. They cover every boundary in the rules, the demo timeline end to end, replays, races, the sweeper, the publisher, and trip planning.

## Deploy

Needs an AWS account, the AWS CLI with credentials, the SAM CLI, Python 3.12, and `boto3` for the scripts.

```
sam build
sam deploy --stack-name fog-mode --resolve-s3 --capabilities CAPABILITY_IAM \
  --parameter-overrides AlertEmail=you@example.com
python3 scripts/load_network.py
```

`AlertEmail` is optional. If set, AWS emails a confirmation link to that address, and alerts arrive by email once it is clicked. Without it, alerts are still published to the SNS topic.

Idle cost is close to zero: the tables are pay-per-request, and the once-a-minute sweeper stays within the Lambda free tier. `sam delete --stack-name fog-mode` removes everything.

## Use it

**Create a trip:**

```
python3 scripts/create_trip.py --train-a A-101 --train-b B-202 --via SDL --to HLM
```

The trip is checked against the loaded timetable: both trains must call at the change station, train B must leave after train A arrives and go on to the destination, and the station must have walk times. Backup trains are found automatically: later trains from the change station that reach the destination. The date defaults to today (IST). An existing trip is never overwritten.

**Send status updates** by invoking the Ingest Lambda with:

```json
{"train_no": "A-101", "service_date": "2026-12-20", "station": "SDL", "seq": 2, "delay_min": 12, "platform": "6"}
```

**Change the network** by editing `data/timetable.json` and `data/transfers.json`, then running `python3 scripts/load_network.py` (`--dry-run` only validates). Loading again overwrites rows with the same key; rows removed from the files are not deleted.

## Demo

```
python3 scripts/simulate_feed.py --speed 10
```

Replays the demo timeline through the live stack in about 3 minutes. It creates the demo trip, sends each update through the Ingest Lambda at its moment, and prints the expected and actual state, slack and alert for every step. The trip goes OK → TIGHT → MISSED (backup C-303) → UNKNOWN → MISSED → TIGHT → OK, and all six alerts are published.

Without `--speed` it runs in real time (28 minutes). That is the only mode where the t=24 check applies, which marks the backup as "not verified" because its data is old. The simulator clears today's statuses for the demo trains first, so don't run it while a real trip uses A-101, B-202 or C-303 that day. `--keep` leaves the trip and alerts in place afterwards.

For an offline version without AWS, `python3 scripts/replay_demo.py` writes [demo/replay_report.md](demo/replay_report.md) with every step's state, slack, and alert receipt.

**Smoke test:** `python3 scripts/smoke.py` checks the deployed stack in about two minutes: the evaluator's states, the duplicate-update guard, alert publishing, and the sweeper. It uses its own made-up trains and station, and deletes its data afterwards.

## Limits

- **Simulated data.** The train feed is scripted. A real feed would call the Ingest Lambda with the same fields; nothing else changes.
- **Fictional network.** The timetable, stations, and walk times are made up for the demo.
- **Times are IST**, as service-day minutes (RULES.md section 1). The sweeper converts with `SERVICE_UTC_OFFSET_MIN` (330).
- **The sweeper watches a trip** from its first status update until 30 minutes after its last scheduled departure (`SWEEP_GRACE_MIN`). Finished trips don't raise UNKNOWN alerts, and a trip whose trains never report is never marked UNKNOWN.
- **A new trip is first evaluated once both trains have reported** (RULES.md section 6). Until then it has no state.
- **Thresholds live in two places.** The deployed Lambdas read MARGIN, RECOVERY_BUFFER, FRESH_LIMIT and STALE_LIMIT from `template.yaml`. `config/thresholds.json` is used by the tests and the offline replay. Change both together.
- **Alerts are sent at least once.** In rare failures an alert can arrive twice; it is never silently dropped.
- **The sweeper scans the whole Connections table** every minute. Fine for a demo; a large deployment would need an index on active trips.
- **One change per trip.** Journeys with two or more changes aren't modelled.
