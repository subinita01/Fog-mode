# Fog Mode: demo replay

Every row below was produced by the real rules engine and evaluator,
replayed from `scenarios/demo_timeline.json`. Times are minutes from the start of the demo.

Connection: Train A-101 arrives at SDL at 16:40. Train B-202 leaves at 16:55. Walk between platforms is 10 min.

| Minute | What happened | State | Spare minutes (slack) | Train A can still slip (before TIGHT) | Alert |
|---|---|---|---|---|---|
| 0 | Connection set up. All trains on time. | **OK** | 5 | 0 min |  |
| 2 | Train A-101 reports delay +4 min, platform 4 | **TIGHT** | 1 | 0 min | ALERT OK -> TIGHT |
| 3 | Train B-202 reports delay +3 min, platform 7 | **TIGHT** | 4 | 0 min |  |
| 6 | Train A-101 reports delay +12 min, platform 6 | **MISSED** | -8 | 0 min | ALERT TIGHT -> MISSED |
| 10 | Train B-202 reports delay +3 min, platform 7 | **MISSED** | -8 | 0 min |  |
| 20 | Train B-202 reports delay +3 min, platform 7 | **MISSED** | -8 | 0 min |  |
| 22 | No update. Sweeper checks silent trains. | **UNKNOWN** | -8 | 0 min | ALERT MISSED -> UNKNOWN |
| 24 | Train A-101 reports delay +12 min, platform 6 | **MISSED** | -8 | 0 min | ALERT UNKNOWN -> MISSED |
| 26 | Train B-202 reports delay +0 min, platform 7 | **MISSED** | -11 | 0 min |  |
| 26 | Train A-101 reports delay +0 min, platform 4 | **TIGHT** | 5 | 0 min | ALERT MISSED -> TIGHT |
| 28 | Train A-101 reports delay -2 min, platform 4 | **OK** | 7 | 2 min | ALERT TIGHT -> OK |

## Alerts and their receipts

### OK -> TIGHT

- Train A is projected to reach SDL at 16:44. Train B leaves at 16:55. The walk takes 10 min.
- Slack is 1 min, below the 5 min margin, so it is tight.
- Train A can still slip 0 min before TIGHT, and 1 min before MISSED.

### TIGHT -> MISSED

- Train A is projected to reach SDL at 16:52. Train B leaves at 16:58. The walk takes 14 min.
- Slack is -8 min, below 0, so the connection is missed.
- Suggested backup C-303 (departs 17:10) with 6 min slack.
- Train A can still slip 0 min before TIGHT, and 0 min before MISSED.
- Backups checked:
  - C-303 departs 17:10: slack 6 min, feasible (ok)

### MISSED -> UNKNOWN

- Train A is projected to reach SDL at 16:52. Train B leaves at 16:58. The walk takes 14 min.
- Leg A data is older than 15 min or missing, so the state is UNKNOWN.
- The last computed slack was -8 min, but it is not trusted while data is stale.
- Train A can still slip 0 min before TIGHT, and 0 min before MISSED.

### UNKNOWN -> MISSED

- Train A is projected to reach SDL at 16:52. Train B leaves at 16:58. The walk takes 14 min.
- Slack is -8 min, below 0, so the connection is missed.
- Suggested backup C-303 (departs 17:10) with 6 min slack. Its data is stale, so it is not verified.
- Train A can still slip 0 min before TIGHT, and 0 min before MISSED.
- Backups checked:
  - C-303 departs 17:10: slack 6 min, feasible (not verified)

### MISSED -> TIGHT

- Train A is projected to reach SDL at 16:40. Train B leaves at 16:55. The walk takes 10 min.
- Slack is 5 min. Returning to OK after a non-OK state needs 7 min, so it stays TIGHT.
- Train A can still slip 0 min before TIGHT, and 5 min before MISSED.

### TIGHT -> OK

- Train A is projected to reach SDL at 16:38. Train B leaves at 16:55. The walk takes 10 min.
- Slack is 7 min, at least the 5 min margin, so it is OK.
- Train A can still slip 2 min before TIGHT, and 7 min before MISSED.

