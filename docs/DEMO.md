# PMIMS – 5-minute live demo

The demo watches the **real CLIENS website** and breaks only its **copy on this PC**. Nothing
the audience sees is simulated, and no real visitor is ever affected. Prepare 15 minutes before.

## Before the audience arrives (T − 15 min)

```bash
make up                      # renews the 12 h AWS session, starts the copy and the stack
make status                  # RESULT: ALL CHECKS PASSED
curl -s localhost:8010/health   # models_loaded: true, model 20261202-020451 (v4)
```

* Both monitors should say **Normal**, risk below 30 %. If the copy was just started, give it ~10
  minutes: its first minutes after a restart look unusual to the AI.
* Open <http://localhost:8090> (Mission Control). On a projector: **Day mode** and **Large
  text** (bottom right; remembered in that browser). **Show me around** is a 7-step tour.
* Open Slack (the alerts channel). Optional: Grafana <http://localhost:3000> → **CLIENS website**.

## The script (Mission Control, no terminal)

| Time | Do | Say |
|---|---|---|
| 0:00 | Point at the forecast map: **LIVE** (CLIENS website) and **COPY** (CLIENS test copy) are the two cities, the AI is the radar in the middle; drag to turn the map once; **Open website** shows either site in a new tab (on a slow projector PC, use **3D view** in the bottom bar to switch to the flat monitors) | "PMIMS is a weather forecast for websites: a failure is a storm, and the AI is the radar that sees it coming. This is a real website on AWS, and an exact copy of it on this laptop, sized like the real server. The big number is the AI's chance that the site fails in the next 30 minutes; the lines are CPU, memory and disk over the last half hour." |
| 0:30 | **Test console** → **Memory leak** → Start | "I make the copy's API leak memory, the way real services do. Tests only ever run on the copy: the live site cannot be selected." |
| 2:00 | The copy's blue memory line climbs; the countdown "Memory full in …" appears at the bottom of its monitor | "The trend forecast already says when the memory will run out." |
| 4:00 | A storm cloud with rain builds over COPY, its radar echo turns orange and its card says **Storm warning** (in the flat view: the amber alarm bar); the log says **AI predicts a memory leak … (NN % sure)** | "That is the early warning, minutes before the crash. The same message goes to Slack with the reason, confidence and a suggested action." |
| 4:30 | **Auto-fix: restarted the API**; the incident shows T+ times and **Failure prevented** | "The system restarted the API, one of four pre-approved actions. The leak never reached the crash. When this exact leak ran without the fix, it crashed the API after 12 to 15 minutes." |
| 5:00 | **Results** tab | "Over the tests, the AI warned before 6 of 6 build-up failures, about 11 minutes early. The classic threshold alarms never went off, and on the live site it raised one false alarm in 4.7 hours." |

**Short on time?** Use **Website down** instead: the copy's web server stops after 1 minute,
the "site down" alarm follows a minute later, and the automatic `restart_web` brings it back
(about 3-4 minutes in all). Nothing can be predicted there (it is sudden); it shows detection
and the automatic repair. **Stop test** removes any fault at once. Test runs are kept out of
the training data.

## Engineer version (Grafana + terminal)

| Time | Do | Say |
|---|---|---|
| 0:00 | Grafana **CLIENS website**, host = all | "The live site and its copy: outside checks, API, requests by route, latency, memory per container - all from the site's own metrics, through one SSM tunnel, no port opened." |
| 0:30 | `make e2e SCENARIO=memory_leak RAMP=10` | "A labelled failure test on the copy; the script watches every step and writes a report." |
| 3:00 | **PMIMS - Predictions & Remediation**: risk, time to exhaustion, anomaly score | "The ML service reads the last 35 minutes every 30 s: a trend forecast, an anomaly score and a classifier trained on earlier tests." |
| 4:00 | `FailurePredicted` in Alertmanager <http://localhost:9093>, the Slack message, `curl -s localhost:8020/actions` | "Two minutes above the threshold, so one spike cannot trigger it. The fix comes from a fixed table; every decision is audited." |
| 5:00 | The e2e report: lead time, fix, outcome | "Every number in RESULTS.md comes from runs like this one." |

## If something goes wrong

* **The LIVE board is grey** → the 12-hour session expired: `make creds`.
* **Start is refused: "another test is still running"** → a `make e2e` or data generation is
  using the copy; wait for it (one test at a time). Do not restart the Control Room during a
  test: the test runs inside it.
* **Nothing has data after the laptop slept** → `make up` (Docker Desktop restarted the containers
  too early; RUNBOOK §4).
* **No AI risk** → `curl localhost:8010/health`; `models_loaded: false` right after a start is
  normal for a minute (it loads lazily).
* **Slack silent** → venue network; show Alertmanager <http://localhost:9093> and the remediation
  log instead: the decision path is the same.
* **Fallback**: the recorded end-to-end reports `data/e2e/e2e_*_cliens-local_*.json` and
  docs/CLIENS.md results section 6 (real runs with times).

## After the demo

Nothing to tear down for the demo itself. The live CLIENS site costs about $18-22/month while it
runs; `make destroy` removes it (asks first).
