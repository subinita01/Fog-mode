# Fog Mode: Lesson Notes

Plain-English notes on what we are building, why, how, and what is left.
Written so that someone who doesn't code can follow it.

---

## 1. The idea in one sentence

**Fog Mode tells a commuter, before they miss their connection, whether the second train is still reachable, and what to take instead if it isn't.**

---

## 2. The problem

Imagine you are going home by two trains:

- Train A takes you to a station called S.
- At S you walk to another platform and catch Train B.

If Train A is late, you might miss Train B. Right now most people find out too late, on the platform.

Train updates are also messy. They arrive late, sometimes not at all, and platforms change at the last minute. So a simple "your train is late" message is not enough. We need to say:

- Will you still make the connection?
- How sure are we?
- If not, what should you take?

---

## 3. Vision and goal

**Vision:** nobody should miss a connection because they didn't know early enough.

**Goal for this hackathon:** build a working system that watches a two-train journey, decides whether the connection is at risk, and sends a clear alert with a backup option. It must run on AWS and show clearly where AWS is used.

**What we are NOT claiming:** we are not connected to live railway data. We use a simulated feed. The system is built so that real data can be plugged in later.

---

## 4. Key words (glossary)

| Word | Plain meaning |
|---|---|
| Connection | Two train legs joined at one station |
| Leg | One train ride (A or B) |
| Transfer station | The station where you change trains (we call it S) |
| Walk time (MTT) | Minimum time needed to get from one platform to the other |
| Slack | Spare minutes. How much time you have, after the walk, to catch the second train |
| State | Our verdict for the connection: OK, TIGHT, MISSED, or UNKNOWN |
| Alert | A message sent to the user when the state changes |
| Fallback | A backup train to take if the connection is lost |
| Stale data | An update that is too old to trust |
| Confidence | How sure we are, based on how fresh the data is |

---

## 5. How the decision is made (with an example)

Everything comes down to one number: **slack**.

Example:
- Train A reaches S at **16:40**.
- Train B leaves S at **16:55**.
- Walking between platforms takes **10 minutes**.

Time you can actually make it = 16:40 + 10 min = 16:50
Spare time = 16:55 − 16:50 = **5 minutes of slack**

Now the rules:

| Slack | State | Meaning |
|---|---|---|
| 5 minutes or more | **OK** | You're fine |
| 0 to 4 minutes | **TIGHT** | Risky, hurry |
| Less than 0 | **MISSED** | You'll miss it. Here is a backup |
| Data too old | **UNKNOWN** | We can't tell. We say so, instead of guessing |

If a train is late, its delay is added to its time. A 12-minute delay on Train A pushes its arrival to 16:52, and the slack drops to −7. That's MISSED.

**Two safety rules:**
1. **We never guess.** If the data is too old (more than 15 minutes), we say UNKNOWN.
2. **We don't flicker.** To go back from TIGHT or MISSED to OK, the slack must be at least 7 minutes, not 5. Otherwise the message would bounce between OK and TIGHT every minute.

**Alerts:** we send one alert every time the state changes. No alert if nothing changed.

---

## 6. The stack (the tools), in plain words

| Tool | What it does for us |
|---|---|
| **AWS** (Amazon's cloud) | Runs our system on the internet, so it's not just on one laptop |
| **Lambda** | A small piece of code that runs when something happens. We pay only when it runs |
| **DynamoDB** | The database. It stores trips, train statuses, and alerts |
| **DynamoDB Streams** | "Tell me whenever a row changes." This triggers the decision |
| **EventBridge** | A timer. It can run code every minute |
| **SNS** | Sends the email alerts |
| **SAM** | A file (`template.yaml`) that describes all the AWS parts, so they can be built in one go |
| **Python** | The programming language for the decision logic |
| **pytest** | Runs the automatic tests that check the rules are right |

---

## 7. How the system flows

1. **A train update arrives** (from the simulated feed). It's stored with a sequence number, so an old update can't overwrite a newer one.
2. **The database change triggers the evaluator.** It finds every trip that uses that train.
3. **The evaluator works out the state** using the rules in section 5.
4. **If the state changed,** it saves the new state and writes an alert in the same step, so they can't get out of sync.
5. **The alert gets sent** by email, through SNS. Then it's marked as sent.
6. **A sweeper checks silent trips.** If a train goes quiet for 15 minutes, the trip moves to UNKNOWN even though no update arrived. It runs every minute, and stops watching a trip 30 minutes after its last train leaves.

---

## 8. Our process (how we work)

We worked in this order. Each step had to pass before the next one started.

1. **Write the rules down in plain words** (`docs/RULES.md`). The code must match this document.
2. **Write the demo as a script** (`scenarios/demo_timeline.json`). It's a timeline of train updates with the expected result at each step.
3. **Build the rules as pure logic** (no AWS yet) and test every edge case. 
4. **Build the data plumbing** (tables, the update path, the evaluator).
5. **Deploy to AWS and test end to end.** *(Done.)*
6. **Record the demo video and write the README.** *(README done; video next.)*

The main idea: **the rules are tested before anything touches AWS.** If the logic is wrong, we find out on a laptop, not during the demo.

---

## 9. Where we are now

**Done**
- The rules, written down and agreed (`docs/RULES.md`).
- The demo timeline (`scenarios/demo_timeline.json`).
- The decision logic and everything around it, with 129 automatic tests passing.
- Everything running on AWS: the update path, the evaluator, the alert emails (SNS), and the sweeper.
- A loader for the timetable and walk times, and a script to create a trip.
- A simulator that plays the demo timeline through the live system and checks every step. It matches all 13 steps and sends all 6 alerts.
- The README.

**Fixed along the way** (found by testing on AWS, not on the laptop)
- The evaluator couldn't save to the real database, because of how values were packaged for it. The laptop tests used a stand-in database, so they didn't catch it.
- The sweeper first assumed UTC, but our times are IST.
- Every new trip would have started with a false alert: the first train's update arrived before the second train had reported, and the missing train counted as "data too old". The rules now say a trip is first checked once both trains have reported (`docs/RULES.md`, section 6).

**Not done yet**
- The demo video.

---

## 10. What is left

1. **Record the three-minute demo.** Run `python3 scripts/simulate_feed.py --speed 10` and narrate each step as it appears.
2. **Optional:** subscribe an email address, so the alerts arrive in an inbox during the recording.

---

## 11. Honest limits (say these out loud in the demo)

- **Simulated data.** The train feed is scripted, not live. Real data plugs into the same place later.
- **Platform walk times are estimates** for the demo.
- **Backup trains are checked only when their own status is recent.** If a backup's data is old, we still suggest it, but we label it "not verified."
- **Our thresholds (5 minutes of margin, 15 minutes before data is too old) are our choice,** not measured from real data. The live system reads them from `template.yaml`; the tests read them from `config/thresholds.json`. Change both together.
- **Times are Indian Standard Time.** The made-up stations and timetable use IST.
- **One change per journey.** Trips with two or more changes aren't handled.
- **An alert can, rarely, arrive twice.** It is never lost.

---

## 12. Who does what

- **Developer (builds and tests the code and AWS parts):** data plane, evaluator, deployment.
- **Non-developer (explains the story, checks the demo makes sense, owns the video and the write-up):** demo script, README story, the three-minute video.

If we are two people, the developer takes the deployment as well.

---

## 13. Questions your teammate might ask

**"Why not just send a 'your train is late' message?"**
Because a late train doesn't always mean a missed connection. The walk time and the second train matter too.

**"Is this real train data?"**
No. It's simulated, and we say so. The system is built so real data can be added later.

**"What happens if the data stops coming?"**
After 15 minutes of silence, the system says "we don't know" instead of guessing.

**"Why does it sometimes not give an OK after a delay?"**
To stop alerts bouncing back and forth. The slack has to clearly recover before we say OK.

**"Why is AWS needed?"**
The hackathon asks for it, and it's the right fit: the system reacts to events (a train update) and runs without a server we have to manage.

**"What's the one thing that makes this different?"**
It's honest about what it knows. It works out the exact spare time, shows how sure it is, and says when it doesn't know.
