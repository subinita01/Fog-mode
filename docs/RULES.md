# Fog Mode: Rules Specification (v1)

This document is the single source of truth for the risk logic. The rules engine must implement exactly this. Any change here comes before any change in code.

## 1. Units and time

- All times are **service-day minutes**: minutes since midnight of the journey's service date. 00:35 the next day is `1475`.
- All times are IST. No wall-clock calls inside the rules engine. Every input carries its own `observed_at`, and "now" is passed in as a parameter.
- Delays are signed minutes. Negative means early.

## 2. Configuration (tunable, defaults shown)

| Name | Default | Meaning |
|---|---|---|
| `MARGIN` | 5 | Minimum slack for a connection to count as OK |
| `RECOVERY_BUFFER` | 2 | Extra slack required to move from a non-OK state back to OK |
| `FRESH_LIMIT` | 5 | Data age (min) up to which confidence is HIGH |
| `STALE_LIMIT` | 15 | Data age (min) above which a leg is stale, and the state becomes UNKNOWN |

Changing a value must not require a code change. The values live in one config file.

## 3. The core formula

For a connection with leg A arriving at transfer station S and leg B departing S:

```
projA = schedArr(A, S) + delayA
projB = schedDep(B, S) + delayB
MTT   = transferTime(S, platA, platB)
slack = projB - (projA + MTT)
```

### Minimum transfer time (MTT) lookup

- If both platforms are known, use `Transfers[S][platA -> platB]`.
- If one or both platforms are unknown, use the **maximum** entry among the known dimensions:
  - platA known, platB unknown: max over `Transfers[S][platA -> *]`
  - platA unknown, platB known: max over `Transfers[S][* -> platB]`
  - both unknown: max over all entries for S
- If the exact pair is missing from the table, use the maximum over all entries at S.
- If no entry exists for S at all, the trip is rejected at creation. It is never evaluated.

Unknown platforms make MTT conservative. The rule never assumes a shorter walk than the table supports.

## 4. Freshness and confidence

For each leg, `age = now - observed_at` of its most recent status.

| Age | Confidence | Effect |
|---|---|---|
| `age <= FRESH_LIMIT` | HIGH | Evaluated normally |
| `FRESH_LIMIT < age <= STALE_LIMIT` | MEDIUM | Evaluated, labelled "may be out of date" |
| `age > STALE_LIMIT` | NONE | Connection state is `UNKNOWN` |

A leg with no status at all is treated as stale (age = infinity).

A fallback is **verified** when its status is not stale (age <= STALE_LIMIT). The "fresh" label used elsewhere means the HIGH band; verified is deliberately looser.

Cancelled legs: a status flagged `CANCELLED` makes the connection `MISSED` immediately, regardless of slack or age.

## 5. States

| State | Condition |
|---|---|
| `UNKNOWN` | Either leg is stale (age > STALE_LIMIT) |
| `MISSED` | Either leg is cancelled, or slack < 0 |
| `TIGHT` | 0 <= slack < MARGIN |
| `OK` | slack >= MARGIN |

Evaluation order matters: check cancelled, then stale, then slack. A stale leg hides the slack, so the state is `UNKNOWN` even if the last computed slack looked fine.

## 6. Transition and hysteresis rules

- Moving **into** OK from TIGHT or MISSED requires `slack >= MARGIN + RECOVERY_BUFFER`.
- Moving into TIGHT, MISSED, or UNKNOWN requires only the normal condition from section 5.
- Moving from UNKNOWN to OK also requires `slack >= MARGIN + RECOVERY_BUFFER`. An UNKNOWN connection is not trusted to be OK until its slack clears the buffer.
- Moving from UNKNOWN to TIGHT or MISSED uses the normal condition.
- The first evaluation of a connection (no previous state) has no hysteresis.
- A connection is first evaluated only once both legs have reported at least once. Until then it has no state and is not alerted on. A leg that has never reported is missing, not stale: treating it as UNKNOWN would make the other leg's first report look like a recovery from UNKNOWN and raise a false alert at the start of every trip.

Without the recovery buffer, a slack hovering at 5 flaps between OK and TIGHT and floods the user.

## 7. Alerting

- **Every state change produces exactly one alert.** No alert when the state is unchanged.
- Each alert includes: the connection ID, the old and new state, the slack value (when computable), the data confidence of both legs, and the fallback (for MISSED only).
- The initial state on trip creation is not an alert.

> Refinement vs. the earlier design note: the earlier note limited alerts to some transitions. This spec alerts on every state change, which is simpler to implement, simpler to test, and easier to explain in the demo. Dedupe is by state change, not by alert content.

## 8. Fallback selection (MISSED only)

Fallbacks are precomputed at trip creation: the other departures from S after B that reach the same destination, sorted by scheduled departure.

```
for f in fallbacks (sorted by schedDep):
    delayF = live delay of f if its status is fresh, else 0 with verified = false
    projF  = schedDep(f) + delayF
    mttF   = transferTime(S, platA, platF)   # platF from f's status if known, else worst-case rule
    slackF = projF - (projA + mttF)
    if slackF >= MARGIN: return (f, verified)
return NONE
```

- A fallback whose status is stale is still eligible, but is marked `verified = false`. The alert must say so.
- Cancelled fallbacks are skipped.
- If leg A is cancelled, no fallback is computed, because there is no projected arrival to measure from. The alert must say so.
- If there is no feasible fallback, the alert says NONE and gives the next scheduled departure to the destination.

## 9. Ordering and idempotency

- Status writes are guarded by `seq`: a write is applied only if its `seq` is greater than the stored `seq` for the same train and station. Older writes are dropped.
- The evaluator recomputes state from current inputs. It never applies deltas. Replaying the same input gives the same output.
- A state write uses the connection's `version` as an optimistic lock. On conflict: re-read and retry, at most 3 times.

## 10. Required test cases

Each of these must have a pytest case:

1. Slack exactly 0, 4, 5, 6, 7 at each boundary.
2. Leg age exactly 5, 6, 15, 16 minutes.
3. Cancelled leg, with slack otherwise fine: MISSED.
4. Platform unknown on one side: worst-case MTT used.
5. Platforms unknown on both sides: max over all entries used.
6. Recovery from TIGHT to OK at slack 6 (stays TIGHT) and slack 7 (becomes OK).
7. Recovery from MISSED to OK requires 7, not 5.
8. UNKNOWN with last slack OK: state is UNKNOWN, not OK.
9. Fallback: first feasible verified fallback selected.
10. Fallback: stale fallback selected and marked unverified.
11. Fallback: none feasible returns NONE.
12. Midnight crossing: all arithmetic correct across 1440.
13. Replayed identical input produces identical output.
