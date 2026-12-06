# PMIMS – Viva Notes

Short answers you can give in the viva, each backed by something in the repository.

**What PMIMS is now (since 2026-12-05):** it watches the **CLIENS website**: the live site on
AWS (`cliens`, only watched) and an always-on production copy on this PC (`cliens-local`,
where every failure test runs). It was first built on a **simulated lab** (two sample
servers, locally and on its own EC2 instances). Answers marked *(lab)* refer to that history
(RESULTS.md sections 1-6, code at git tag `lab-final`).

## 1. Why each tool

| Tool | Why this one | Alternatives considered |
|---|---|---|
| **Prometheus** | pull model, PromQL, recording + alert rules in one place; ML outputs re-enter it as normal metrics, so alerting/dashboards need nothing special | InfluxDB/Telegraf (no native alert rules), CloudWatch (cost, lock-in, 1-min resolution) |
| **Recording rules** (`pmims:*`) | one ML pipeline for the live site (node-exporter) and the copy (cAdvisor): the model sees the same series names for both | separate feature code per host type |
| **Grafana** (dashboards as code) | dashboards are generated JSON in git → reproducible, reviewed, tested (`tests/test_monitoring_config.py`) | hand-built dashboards (drift, not reviewable) |
| **Loki + Promtail** | same label model as Prometheus (`host`), cheap (indexes labels only); the copy's container logs and the remediation audit next to the metrics | ELK (heavy for a laptop) |
| **Alertmanager** | grouping, inhibition (reactive silences predictive; "not trained"/drift silence the classifier), routing to Slack/Telegram + webhook, silences | sending notifications from the ML service (no dedup/silence) |
| **IsolationForest per host** | unsupervised (normal data only), fast, multivariate; each host has its own "normal" | One-class SVM (scaling, slower), autoencoder (needs much more data) |
| **Holt linear trend** (statsmodels) | adaptive level + trend, tiny, exact on ramps (median error 0.45 min vs 74 for a straight line) | Prophet: built for seasonality over days–years, heavy Stan dependency; brief allowed the statsmodels fallback |
| **RandomForest** | robust with ~1 600 rows, no scaling, class probabilities (confidence), feature importances (explainability) | XGBoost (similar accuracy at this size, extra dependency, more tuning) |
| **MLflow** | run history, metrics, model registry with a `production` alias; the service reloads a newly promoted model by itself | pickles in a folder (no history, no gate) |
| **FastAPI** | small, typed, `/metrics` + `/predictions` + `/health` | Flask (no typing/validation) |
| **Terraform** (CLIENS's own) | declarative, plan before apply (cost + review gate); `make apply`/`destroy` ask first | CloudFormation (AWS-only), click-ops (not reproducible) |
| **SSM** (port forwarding + Run Command) | metrics and fixes without SSH or any open port; IAM-authenticated, every command recorded by AWS | SSH tunnel + Ansible (needs port 22, keys), a public metrics endpoint |
| **Docker / Compose** | the copy runs the same Dockerfiles and compose file as the live site | a hand-built test server (would drift from production) |
| **Blackbox exporter** | checks the site like a visitor (home page + readiness); found a real deploy bug | only internal health checks (missed that bug) |

## 2. Likely examiner questions

**Q: How is this "predictive" and not just a lower threshold?**
A lower threshold fires on *level*; our models use *trend and shape* (5/15-min slopes, rolling
std, error/latency drift) and the forecast computes *when* the level will be crossed. On the
CLIENS copy (model v4, cross-validated) the AI warned before 6/6 build-up failures, a median
10.9 min early (memory leaks 10.5, CPU overloads 11.4), while the classic threshold alarms never
went off in these tests (RESULTS §7.1). *(Lab: 12/12 on EC2, median 12.2 min ahead; classic
rules fired after the failure.)*

**Q: How did you get labels?**
From our own failure tests on the copy: `chaos/run.py` records the fault start, the exact
failure moment (first time Prometheus shows the hard condition: memory ≥ 95 % or an OOM kill,
CPU ≥ 90 %, API down, site down) and the recovery. A row is "pre-failure" if a failure follows within 30 min **and** the fault had
already started (before the fault there is nothing to see).

**Q: Isn't the evaluation optimistic? Neighbouring rows are almost identical.**
Yes, a random split would leak. We use **timeline** cross-validation: whole stretches of time
(a test with its build-up and recovery, or a block of normal running) are in one fold, so every
row is scored by a model that never saw that stretch. *(Lab: we found and fixed a real bug here:
plain GroupKFold put both disk_fill episodes into one test fold, so the model was tested on a
type it had never seen.)*

**Q: How do you avoid false alarms?**
(1) `for: 2m` = 4 rule evaluations; a promtool unit test shows a 1.5-minute spike does not fire;
(2) inhibition: no "will be full" after "is full"; no classifier alerts for a host the model
was not trained on or whose data drifted; (3) the promotion gate rejects worse models;
(4) we measure false alarms per hour of normal running, on the live site itself: 1 in 4.7 h
cross-validated for v4 (the old model's alert was on 59.6 min of every hour there).

**Q: Can a model trained on one server be used on another?** *(lab, and again on CLIENS)*
Distribution shift: the same `pmims:memory_utilisation:ratio` idles at ~55 % on a 1 GB EC2 host
but ~15 % in a 256 MB container. The local model gave 0.75 risk on healthy EC2 hosts, so we
disabled it there and train an AWS model from AWS episodes (`deploy/aws-datagen.sh`). The
pipeline transfers; a model must be trained where it runs. The AWS model reached F1 0.96
(12/12 failures predicted) and raised 0 alerts in 15.5 h of healthy operation. (The forecast transfers, because it
only extrapolates the host's own trend: 9.7 min lead on AWS.) The same thing happened with
CLIENS (below), which is why PMIMS now refuses to trust its classifier on an untrained host.

**Q: After a failure is fixed, does your alert go away?** *(lab)*
Not immediately at first – we saw it live on AWS (still firing 5 min after recovery). Root
cause was in our labelling: rows from the failure until 5 min after recovery were dropped, so
the model never learnt what "just recovered" looks like, and our metrics never measured it. We
now label post-recovery rows as normal (same CV group as the episode – no leakage), added a
"drop from the 15-min peak" feature, and measure alert minutes on healthy hosts: 12.1 → 1.5
min/h on AWS, 5.4 → 1.6 locally, lead time unchanged (RESULTS §5.1). Trade-off stated openly:
one extra short false-alarm onset on AWS.

**Q: How would the system notice a model that does not fit the environment?**
Drift guard: the model stores the median and spread of its normal training data; the ML service
compares every host's live 35-min median with it (robust z-score with floors). Above 4 for 30
minutes → ModelDriftDetected, and Alertmanager suppresses FailurePredicted for that host (the
trend forecast stays). Replaying our real data: 0 % alert time for a model in its own
environment, 83 % for the local model on AWS data – exactly the mistake we made by hand
(RESULTS §5.2). Why medians and 30 minutes: a real incident also moves the data, but our fault
ramps last 12–20 minutes; a different normal lasts forever.

**Q: Did the automatic fix ever really run, or only on paper?**
Yes, on the CLIENS copy: a memory leak was warned about 3.9 min after it started and the API was
restarted 29 s later, so the failure never happened (the same leak crashed the API after 12-15
min without the fix); a sudden API crash was restarted automatically (2 min 50 s down); a stopped
web server was restarted by `restart_web` 1.6 min after the site went down (1.9 min down,
RESULTS §7.2). On the live site fixes are approved, and the SSM path was verified with a
read-only command; no failure has needed one there yet. *(Lab: `clean_old_logs` prevented a
full disk; that test also showed a restarted service forgot its cooldown. It now reloads
history and cooldown from its audit file.)*

**Q: What stops the remediation from doing damage?**
Dry-run by default, live only for hosts the owner listed (`CLIENS_LIVE_HOSTS`); only 4
allowlisted actions with fixed commands (restart the API, restart the web server, free disk
space, notify), none touching the database, its volume or the code; action chosen by a table
from `failure_type`, never from alert text; unknown hosts refused (a test sends
`host="evil; rm -rf /"`); the live instance found only by CLIENS's own tag; 10-min cooldown per
host+action; max 6 actions/hour; every decision audited. No automatic fix exists for CPU: the
API runs one worker by design, so a person is warned instead.

**Q: How are secrets handled?**
Only in `.env` (gitignored). Alertmanager reads them via `*_file`. gitleaks on every commit and
push. The AWS deployer is an IAM user with a scoped policy – we refused to use the account's
root keys – and the containers only ever get 12-hour STS session credentials (mode 600, outside
the repo, never printed). A webhook pasted into the tracked `.env.example` by mistake was moved
out before any commit.

**Q: How did GitHub deploy to AWS without AWS keys?** *(lab; the CLIENS site is deployed
from this PC with `make deploy`, so its credentials never leave it)*
OIDC: each workflow run gets a short-lived token signed by GitHub; AWS trusts it only if its
subject is exactly this repository's `main` branch or `dev` environment, and then hands out
1-hour credentials for a role that can only push our ECR images, read our state bucket and run
SSM commands on our tagged hosts. Our first CD run was refused – the repository uses GitHub's
newer *immutable* subject, which contains the numeric owner and repo ids. We pinned those ids
instead of using a wildcard, so even a deleted and re-created repo with the same name cannot
deploy. CI also blocks images with fixable HIGH/CRITICAL CVEs (Trivy caught one in the Debian
base image) and the Trivy action is pinned to a commit SHA, because its tags were hijacked in
a 2026 supply-chain attack.

**Q: What does it cost?**
The live CLIENS site: one t3.small, 20 GB gp3 and an Elastic IP, about $18-22/month while it
runs. The monitoring runs on this PC for free; no NAT gateway, no managed monitoring service.
*(Lab: ≈ $0.066/hour for three instances, destroyed after every session.)*

**Q: Why Holt and not Prophet?**
Prophet models seasonality (daily/weekly/yearly) and needs days of history; our question is
"where does this minute-scale trend cross 95 %?". Holt answers it exactly once a trend exists
and adds no heavy dependency to a 2 GB server.

**Q: Why not alert directly on the anomaly score?**
Anomaly ≠ failure: unusual but harmless behaviour is common. It is an `info` alert
(notify-only); actions are driven by the supervised classifier and the forecast.

### Questions about the real website (CLIENS, docs/CLIENS.md)

**Q: How does a monitoring system on your PC reach a production server without opening ports?**
AWS Systems Manager port forwarding. The SSM agent on the instance keeps an outbound
connection to AWS; the tunnel container asks SSM (IAM-authenticated) to forward to
127.0.0.1:9180 on the instance, where a small gateway serves the three metric endpoints. The
security group is unchanged, nothing listens on a public port, and `/metrics` from the
internet just returns the web page because the public proxy forwards only `/api/*`.

**Q: Your model reported an 85 % failure risk for a healthy site. Is the model broken?**
No - it was used outside its training data. It learnt "normal" from PMIMS's servers, whose disks
were nearly empty; CLIENS's disk is normally 44 % full and looks like a filling disk to it.
That is exactly why a model must never be trusted on a host it has not seen: the ML service
publishes `pmims_ml_host_trained`, and until it is 1, Alertmanager inhibits the classifier and
anomaly alerts for that host. The trend forecast and the outside checks need no training data
and stay active. The fix is retraining with the site's own normal data.

**Q: How do you make sure an automatic fix can never damage the live site?**
Six layers: a fixed allowlist of commands that never touch the database, its volume or the code;
the action chosen from `failure_type` by a table, never from alert text; the instance found
only by CLIENS's own tag; a cooldown and an hourly limit restored from the audit log after a
restart; every decision audited; and `FORCE_DRY_RUN_HOSTS`, which keeps the live site in
dry-run even if someone sets PMIMS's global `DRY_RUN=false` for a demo.

**Q: Why did you not run chaos experiments on the real site?**
It is a real website, and its owner decided that failures are only caused on a local
production copy. The copy is built from the same Dockerfile and compose file and runs all the
time; its API container is capped like the t3.small (2 vCPU, 1.7 GB) when it starts and before
each test, so the failure shapes are comparable. The test tools refuse every target except the
copy. Disk fill is not run there because the copy's disk is Docker Desktop's own, shared with
other projects.

**Q: Why did you remove the simulated lab?**
It had done its job (developing and evaluating the method), and keeping two systems meant two
sets of hosts, dashboards and failure tests that no longer answered the real question: does it
work on a real website? Everything is now about CLIENS: the live site for normal data and false
alarms, the copy for failures. The lab's data stays in training (it holds most of the failure
examples), its results stay in RESULTS.md as history, and its exact code is at the git tag
`lab-final`.

**Q: Does the model keep learning?**
Yes. Every Sunday a Windows task runs `make retrain`: it exports the last week of both CLIENS
hosts from Prometheus, retrains, logs the run in MLflow and promotes the new model **only if it
beats production** (overall F1); otherwise production stays. The ML service loads a promoted
model by itself within 5 minutes. The limitation: it only runs when the PC is awake.

**Q: Why are CLIENS's crash and website-down tests excluded from training?**
They are sudden: normal data, then a part stops. Nothing in the data announces it, so labelling
those minutes "a failure is coming" would teach the model that normal data predicts a failure -
a false-alarm generator. Those tests measure the reactive path instead (detection time and the
automatic repair), and the test runner ends them as soon as the repair has worked, so the
measured downtime is the real one.

**Q: Did watching the real site find anything real?**
Yes. A redeploy left the home page returning 404 for about 1-2 minutes while the API was fine:
the deploy script deleted and recreated the folder that the running web container
bind-mounts. It was fixed and the fix verified on the next redeploy. It also showed a gap in
our own checks - the readiness endpoint stayed 200 - so the outside probe now checks the home
page too.

**Q: What happens if the monitoring itself goes down?**
It happened: the PC slept, Docker Desktop restarted, and the containers that mount single files
did not come back, so for 4 h 45 min nothing watched the CLIENS site and no alert could fire.
Silence looked like health. Now there is a dead man's switch: the `Watchdog` rule
(`vector(1)`) always fires, Alertmanager sends it every minute to an outside heartbeat check
(`HEARTBEAT_URL`), and that service alarms when the pings stop - whatever broke (PC asleep,
Prometheus down, Alertmanager down, no internet). The alarm comes from outside because a broken
system cannot report its own silence. Production still needs an always-on monitoring server.

**Q: Why does a CPU overload sometimes restart the API and sometimes not?**
Because a restart only helps if the load is runaway work inside the API (a stuck job). If
visitors cause it, the restart drops their requests and the load comes straight back, and the
API runs one worker by design, so it cannot be scaled out. At decision time the remediation
service compares requests per second now with their median over the 6 hours before the
episode: more than double and at least 1 req/s more is a surge → notify only; otherwise
restart. Verified on the copy: warning after 3.9 min, restart 35 s later, failure prevented.
A second condition came from a test that went wrong: in a slow-database test the model (never
trained on one) said "CPU overload", traffic was normal, so the API was restarted - pointlessly,
the database was the busy one. Now the API container must use at least half of the CPU
(cAdvisor); otherwise the team is only notified.

**Q: Can the system change the live website on its own?**
Not any more without a person: real fixes on the live site wait in Mission Control as an
approval card (reason, confidence, 15-minute countdown) and Slack is told. Approve runs the fix,
Reject or expiry drops it; every outcome is in the audit log. The copy still repairs itself
automatically so the tests stay end to end. With the Slack app set up (RUNBOOK §5b) the
Slack message carries Approve / Reject buttons too: Socket Mode, so the service opens the
connection outward and no public URL is needed; only members in `SLACK_APPROVER_IDS` can
approve; Mission Control and Slack run the same code, and an approval works only once.

**Q: How do you know a new model is really better before promoting it?**
Both models are scored on the same data that neither has seen: everything newer than the
production model's training. The challenger is the new recipe trained only on data before that
point (minus the 30-min label horizon, so no label peeks into the test period). If the
challenger wins on F1 without more alert time on healthy hosts, the full-data model is
promoted. Before, the new model's cross-validated F1 was compared with the F1 production had
reported on its own, older data: two numbers from different data.

**Q: What is PSI and why a 6-hour window?**
The population stability index compares the share of values in each bin: Σ (live% − train%) ·
ln(live% / train%). The bins are in "typical deviations from the training median", so a nearly
constant signal like disk does not look shifted after a 0.1-point change. On a host's own
healthy data PSI was about 0.9 on 35-minute windows (35 minutes of a slow signal do not sample
its distribution), up to 1.2 on 2 h, and 0.05–0.25 on 6 h. So the shape is measured over 6 h,
and the alarm threshold is 0.5: twice the worst healthy value, not the textbook 0.25.
Drift for 6 hours (`ModelDriftPersistent`) starts a retrain automatically, at most once a day,
and the result still has to win the fair promotion test.

**Q: What does PMIMS predict when the live site's data stops arriving?**
Nothing - on purpose. A host whose newest data is older than 2 minutes gets no predictions, and
its old values are withdrawn from `/metrics`, so no alert can fire on them. The outage itself is
still reported by the classic checks (site unreachable, scrape target down). We learnt this from
the live site: its only two AI warnings since model v4 (2 Dec) came during a 48-minute gap with
no data at all - the service had kept scoring the site's last known data. Replayed with the
fix, neither warning would have been raised (RESULTS §7.2).

**Q: Can two failure tests run on the copy at the same time?**
No. Every tool (the Control Room, `make chaos`, `make e2e`, data generation) writes its test
events to the shared label files, and each test's start event records the latest time it can
still be running; a `finished` event marks its real end. The test runner refuses to start while
another test is open, the Control Room asks it first, and data generation waits. It happened
once before the guard existed: a Control Room test during an end-to-end test (4 Dec), which
mixed their alerts. A killed test blocks the copy only until its planned end.

**Q: Why does the Control Room look like a hospital patient monitor?**
Because the idea is the same. Hospitals use an *early warning score* to spot a patient getting
worse hours before a cardiac arrest; PMIMS does that for a website. So each site gets a monitor
screen: one fixed colour per channel (risk green, CPU yellow, memory blue, disk violet), the
last 30 minutes as waveforms with the current value as a big number, and an alarm bar that stays
quiet until there is a warning (amber, pulsing) or a failure (red, flashing). Anyone in the room
reads it at a glance without knowing Prometheus. It runs offline (Windows' own Bahnschrift font,
no web fonts), has a day mode in the style of printed ECG paper for projectors, follows the
reduced-motion setting, and every value is still in text for screen readers.

**Q: Why does the Control Room look like a weather forecast, and does it cost anything?**
Because that is what PMIMS does: it forecasts failures the way a weather service forecasts
storms, *before* they arrive. So the live view is a 3D map: each site is a city; its cloud grows
and darkens with the AI's chance of failure; a warning (risk above 50 % for 2 minutes) brings
rain; a site that is down gets lightning and its windows go dark. The AI is the radar in the
middle: its sweep lights each site's radar echo in a weather radar's colours (green, yellow,
orange, red). Anyone in the room reads "storm coming over COPY" at a glance; the exact numbers
are on the forecast cards. Behind every tab lies a weather map (isobars around highs and lows,
wind streaming along them) that pans when the tab changes. It is not a second source of data:
the map gets exactly the same snapshot as the flat monitors, every 5 seconds. Built with three.js
(MIT), copied into `static/vendor/three/` and checked against npm's checksum, so it needs no
internet; the island, cities, clouds, rain, lightning and radar are all drawn in code (the
weather map is a plain canvas). Paid generators (Higgsfield, Open-Higgsfield-AI through Muapi)
and local ones (ComfyUI, freefield: freefield needs a 24 GB GPU, this laptop has 6 GB) were
considered and not needed. Both layers draw at most 30 frames a second and only while visible;
without WebGL, or with the 3D view button off, the flat monitors are shown, and the tour and
Open website buttons work in both. Day mode shows the same map in daylight (switching plays a
short sunset or sunrise), so it also reads well on a projector. Earlier versions were a patient monitor and a 3D server
room; the forecast was chosen because it explains *prediction* without words.

## 3. Limitations (be honest)

* Small datasets: 9 failure tests on the CLIENS copy (3 per type) and a few hours of the live
  site's normal running; numbers have wide uncertainty. Most failure examples in training still
  come from the former lab.
* The faults are injected: a leak or a CPU load ramps roughly linearly over 12–20 min, so lead
  time is bounded by the ramp. A crash with no precursor cannot be predicted from metrics.
* The live site has very little real traffic: most of its requests are PMIMS's own outside
  checks, so "normal" is a quiet site.
* The monitoring runs on a PC: when it sleeps, nothing watches the site (it happened: 4 h 45 min
  once, and the PC was off for most of 2-4 Dec), and retraining only runs when it is awake. The
  dead man's switch now makes this loud (an outside check alarms), but it does not fix it:
  production needs an always-on monitoring server.
* Time-of-day features exist but are unused: a few days of data would only teach the model when
  tests ran.
* After-effects: 15-min windows "remember" a recovered test. Reduced, not gone *(lab: 0.7 min
  local / 0.3 min AWS of alert per recovery on average, RESULTS §5.1)*.
* Every new host needs its own data before its classifier is trusted (see above).
* CPU overload is fixed automatically only for runaway work; a real traffic surge cannot be
  fixed (one API worker by design). The surge test uses request rate only: on a site this quiet
  a few health checks dominate it. No disk test on the copy.
* The slow-database test is a CPU-starved database; real slow databases also come from locks,
  missing indexes and I/O, which it does not reproduce. No automatic fix for it.
* The fair promotion test needs new failure tests to decide: with fewer than 3 since
  production's training, production simply stays. And it compares recipes, not data: the
  challenger trains only on data older than production's cutoff, so it can never learn a
  failure type that appears only in the newer data. On 6 Dec that kept model v4 (F1 0.900 on
  the unseen tests) over a challenger (0.819) although the full-data candidate had seen the
  new slow-database tests (RESULTS §7.3). A fix: score per failure type, or let new types count
  separately.
* Drift v2's thresholds come from a few days of one site's data (6 six-hour windows).

## 4. Future work

* Move the monitoring to an always-on server (or next to the site).
* Collect weeks of normal data → time-of-day/seasonality, then compare Prophet properly.
* More CLIENS failure types: a failing upstream service, a filling disk on a copy with its own
  disk, file-descriptor leaks, lock contention in the database.
* Cost-aware remediation policies.
* High availability: Prometheus pair or remote write; Alertmanager cluster.
