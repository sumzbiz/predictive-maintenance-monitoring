# PMIMS – Results

Every number in this file comes from an actual run (reports under `data/eval/`, `data/e2e/`,
MLflow, or the Prometheus alert history). Nothing is estimated or invented. Sample sizes are
small; they are stated next to every result.

**What PMIMS watches today: the CLIENS website** (section 7 onwards): the live site on AWS and
its production copy on this PC, where every failure test runs.

> **Sections 1-6 were measured on the former lab** - two simulated servers (`target-1`,
> `target-2`: a sample web app + load generator, locally and on PMIMS's own EC2 instances).
> The lab was removed on 2026-12-05 when PMIMS became CLIENS-only; the exact code that produced
> these numbers is kept at the git tag `lab-final`. They stay here as history: the lab's data
> is still part of the training set (it holds most of the failure examples), and these sections
> show how the method was developed and first evaluated.

## 1. Local simulation – model evaluation (Phase 3) - former lab

**Dataset:** 10 chaos episodes on 2 simulated hosts, 8 reached the failure condition
(2 × disk_fill, 2 × memory_leak, 2 × cpu_spike, 2 × service_crash; fault ramps 12.7–18.5 min),
≈ 3.4 h of data per host, 1 614 rows of 15 s. Smoke-test episodes excluded.

**Method:** out-of-fold predictions from 5-fold **grouped + stratified** cross-validation (rows of
one episode / one 20-min normal block never split between train and test). Alerts simulated
exactly like the Prometheus rule: P(failure) ≥ 0.5 for 2 minutes. Baseline = the classic
reactive rules (disk/memory > 95 % for 1 min, CPU > 90 % for 5 min, app down for 1 min).
MLflow run `train-20261126-180529`, model `pmims-failure-predictor` v2 (production).

| Metric | Predictive (ML) | Classic thresholds |
|---|---|---|
| Precision / Recall / F1 (rows, 30-min horizon) | 0.94 / 0.96 / **0.95** | – |
| False-alarm rate (normal rows flagged) | 4.9 % | – |
| Failure type identified correctly (pre-failure rows) | 95.5 % | – |
| Failures alerted **before** they happened | **8 / 8** | 0 / 8 |
| Lead time, median (mean) | **+13.3 min** (+12.8) | −0.6 min (after the failure) |
| False alarms per hour of normal operation | 0.81 (2 in 2.46 h) | 0 |

**Time-to-exhaustion forecast** (disk_fill + memory_leak episodes, last 30 min before the
failure, 60 forecast points): median absolute error **Holt 0.45 min** vs linear fit 74 min
(mean 16.5 vs 67.7 min – the mean is dominated by the first 1–2 ramp minutes, when no trend
exists yet).

**Observations**
* Both remaining ML false alarms came 8–9 min after an experiment ended (P 0.50–0.68): the
  15-minute windows still contain the recovery. Not tuned away – 8 episodes are too few.
* The first model version (F1 0.76) had been trained with the smoke-test faults labelled as
  "normal" – a labelling bug, fixed by excluding test windows (PROGRESS.md, problem 7).

## 2. Local end-to-end test (Phase 4) - former lab

`scripts/e2e.py --scenario disk_fill --target target-1 --ramp-minutes 15`, model v2, DRY_RUN:

| Event | Time (UTC, 2026-11-26) |
|---|---|
| chaos started | 18:18:33 |
| predictive alerts (FailurePredicted + ResourceExhaustionPredicted) | 18:21:48 |
| remediation decided `clean_old_logs` (dry-run) | 18:22:12 |
| failure (disk ≥ 95 %) | 18:34:04 |
| reactive DiskFull | 18:35:24 (+1.3 min) |
| recovered | 18:37:36 |

**Lead time 12.3 min.** Slack delivery verified separately after the webhook fix (1 sent, 0 failed).

![Local end-to-end test](img/e2e_local_disk_fill.png)

*Exported panels (`scripts/export_panels.py`, data from Prometheus): utilisation, ML failure
risk, forecast time-to-95 %; orange = predictive alert firing, red = reactive alert firing,
grey line = fault start, red line = failure. The risk also stays above 0.5 for a few minutes
after recovery – the "after-effect" limitation noted in §1.*

## 3. AWS end-to-end test (Phase 5) - former lab

Same test on the EC2 deployment (2 × t3.micro targets, t3.small monitoring), disk_fill on
target-1 (1 GB `/data`), **forecast-only**: the locally trained classifier was disabled on AWS
because it does not transfer (risk 0.75–0.77 on healthy EC2 hosts – different baselines, e.g.
memory ≈ 55 % vs ≈ 15 % in the simulation). Timeline reconstructed from the Prometheus alert
history (`ALERTS`, 30 s resolution):

| Event | Time (UTC, 2026-11-26) |
|---|---|
| chaos started | 19:47:05 |
| ResourceExhaustionPredicted (disk) pending → firing | 19:49:00 → **19:51:00** |
| remediation decided `clean_old_logs` (dry-run, via SSM executor) | 19:51:08 |
| failure (disk ≥ 95 %) | 20:00:39 |
| reactive DiskFull firing | 20:02:30 (≈ +1.9 min) |
| recovered | 20:03:57 |

**Lead time 9.7 min** (forecast alone). The e2e script first reported 13.6 min because a stale
false alarm of the disabled local model was still firing at the start; the script now ignores
alerts that were already firing (commit `0c642bc`).

![AWS end-to-end test](img/e2e_aws_disk_fill.png)

*Same panels on AWS. Until 19:51 the risk line shows the LOCAL model on a healthy EC2 host
(0.73–0.85, a false alarm – the transfer problem); it ends when that model was removed. The
forecast falls below 60 min at ≈ 19:49 and ResourceExhaustionPredicted fires at 19:51, 9.7 min
before the failure; DiskFull (red) fires only after it.*

## 4. AWS evaluation (Phase 7) - former lab

**Run:** `deploy/aws-datagen.sh` on the monitoring server, 2026-11-26 20:05 → 23:17 UTC: 12 chaos
episodes on the two real EC2 targets (t3.micro), then export, training of an AWS-specific model
(MLflow on the server, run `train-20261126-231734`) and upload to
`s3://pmims-artifacts-…/datasets/aws/` (fetched with `make aws-results`).
**12 / 12 faults reached their failure condition** and recovered; 1 698 rows of 15 s
(3.54 h per host); 1 test episode (the Phase 5 e2e) excluded from training.

**Method:** identical to §1 – out-of-fold predictions from grouped + stratified 5-fold CV,
alerts simulated as P ≥ 0.5 for 2 min, classic rules as baseline. Reports:
`data/aws/eval/20261126-231727/` (`metrics.json`, `episodes.csv`, `forecast_errors.csv`).
The new model passed the promotion gate (F1 ≥ 0.5, no production model yet) and became
`pmims-failure-predictor` v1 @ `production` on the AWS MLflow; the ML service loaded it at
23:17:39 UTC.

| Metric | Predictive (ML) | Classic thresholds |
|---|---|---|
| Precision / Recall / F1 (rows, 30-min horizon) | 0.97 / 0.95 / **0.96** | – |
| False-alarm rate (normal rows flagged) | 5.0 % | – |
| Failure type identified correctly (pre-failure rows) | 96.9 % | – |
| Failures alerted **before** they happened | **12 / 12** | 0 / 12 |
| Lead time, median (mean) [min – max] | **+12.2 min** (+12.2) [+9.4 – +15.8] | −0.8 min (−2.0) |
| False alarms per hour of normal operation (CV) | 0.50 (1 in 2.0 h) | 0 |

**Per scenario** (lead time = alert before the failure; **MTTD** = fault start → first alert;
**recovery** = cause removed → healthy again, measured with a 15 s poll):

| Scenario | Runs | Lead time median (ML) | MTTD ML | MTTD classic | Recovery after fix |
|---|---|---|---|---|---|
| disk_fill | 4 | +10.8 min | 2.2 min | 13.8 min | 15–30 s |
| service_crash | 3 | +12.5 min | 2.7 min | 15.9 min | 15 s |
| cpu_spike | 3 | +12.9 min | 2.4 min | 19.9 min | 30 s |
| memory_leak | 2 (+1 live, below) | +11.8 min | 3.7 min | never fired¹ | 15 s |
| **all** | **12** | **+12.2 min** | **2.5 min** | 17.5 min (10 eps) | 15 s |

¹ The classic memory rule needs > 95 % for 1 min; the leak was removed 15 s after the failure
condition, so the reactive rule never fired at all – the predictive alert was the only alert.

| Episode (UTC, 2026-11-26) | Host | Ramp → failure | ML lead | Classic lead |
|---|---|---|---|---|
| service_crash 20:15:00 | target-1 | 13.7 min | +11.0 | −0.8 |
| memory_leak 20:18:30 | target-2 | 13.1 min | +9.6 | no alert |
| memory_leak 20:40:39 | target-1 | 17.8 min | +14.0 | no alert |
| service_crash 20:45:33 | target-2 | 15.2 min | +12.5 | −0.8 |
| cpu_spike 21:10:04 | target-1 | 15.1 min | +12.9 | −4.9 |
| disk_fill 21:12:26 | target-2 | 12.1 min | +9.7 | −0.8 |
| disk_fill 21:39:38 | target-1 | 11.6 min | +9.4 | −0.8 |
| cpu_spike 21:41:08 | target-2 | 15.3 min | +13.0 | −4.8 |
| service_crash 22:05:54 | target-1 | 18.2 min | +14.8 | −0.9 |
| disk_fill 22:14:12 | target-2 | 18.3 min | +15.8 | −0.7 |
| disk_fill 22:39:37 | target-1 | 14.1 min | +11.9 | −0.8 |
| cpu_spike 22:46:22 | target-2 | 14.3 min | +11.9 | −4.8 |

**Time-to-exhaustion forecast** (88 points): median absolute error **Holt 0.32 min** vs
linear 78.8 min (mean 17.8 vs 67.7 min).

**Live false-alarm check (out of sample).** After the run the AWS model served both healthy
hosts for 15.5 h (2026-11-26 23:20 → 2026-11-27 14:50 UTC; Prometheus had all 3 720 samples
per series). Result from the Prometheus alert history: **0 predictive alerts fired**,
0 remediation actions. FailurePredicted went *pending* for a single 30 s evaluation three
times (max risk 0.64 on target-1, 0.46 on target-2); the `for: 2m` rule stopped all three.
ResourceExhaustionPredicted never went pending.

**MTTR note.** Remediation stays in DRY-RUN, so in these runs the fault is removed by the
chaos runner (after a hold of 0–6 min to make the failure observable). The numbers above
show how fast the stack *recovers once the cause is removed* (≤ 30 s); a real MTTR with
automated remediation enabled was not measured.

**Limitations:** 12 episodes on 2 hosts, all from one 3-hour session; CV metrics come from
the same environment the model was trained on. memory_leak had 2 scheduled runs instead
of 3; the third run is the live test below.

### Live end-to-end test with the AWS model (3rd memory_leak run)

`scripts/e2e.py --env aws --scenario memory_leak --target target-2 --ramp-minutes 15`, run on
2026-11-27 with model v1 (trained the night before; this episode was **not** in its training
data), DRY_RUN, notifications on. Report: `data/aws/e2e/e2e_memory_leak_target-2_1795791136.json`.

| Event | Time (UTC, 2026-11-27) |
|---|---|
| chaos started | 14:52:17 |
| **FailurePredicted** (classifier, memory_leak, confidence 90.65 %) firing | **14:56:16** |
| remediation decided `restart_container` (dry-run: `docker restart -t 10 pmims-app` via SSM) | 14:56:38 |
| ResourceExhaustionPredicted (memory forecast < 60 min) firing | 14:57:16 |
| failure (memory ≥ 95 %) | 15:06:36 |
| recovered | 15:07:09 |
| reactive alert | none (fault removed before the 1-min `for:`) |

**Lead time 10.3 min, MTTD 4.0 min, max risk 0.94 – PASS** (predictive alert before failure,
remediation logged, host recovered).

![AWS live test, memory leak](img/e2e_aws_memory_leak.png)

*The classifier's risk was 0.27–0.37 on the healthy host, crossed 0.5 two minutes after the
fault started and fired at 14:56. After recovery the risk stayed at ≈ 0.62 and the
predictive alert was still firing at the end of the exported window (15:12) – the same
"after-effect" as locally (§1): the 15-min feature windows still contain the leak.*

### AWS environment removed
All results above were downloaded first (`data/aws/`, incl. the MLflow database, model files
and container logs in `data/aws/backup/`); then `make destroy` removed all 44 resources
(2026-11-27 ≈ 15:15 UTC).

## 5. Enhancements after the evaluation (2026-11-30) - former lab

Two weaknesses found in §1–§4 were fixed and measured **on the same real datasets** (local
simulation and the AWS run). Reproduce everything below with `make experiments`
(`scripts/experiments.py` → `data/eval/experiments.json`). Same grouped + stratified 5-fold CV,
same alert simulation (P ≥ 0.5 for 2 min).

### 5.1 The "after-effect": alerts that stay on after the host recovered

**Observed:** in the AWS live test (§4) the predictive alert was still firing 5 min after the
host had recovered. **Root cause:** `label_rows` dropped every row from the failure until 5 min
*after* the recovery – so the model never saw "just recovered, healthy again" (its 15-min
windows still contain the peak and look like a build-up), and the evaluation never scored
those minutes, so the problem was invisible in §1–§4.

**Fix:** (1) rows after the recorded recovery are labelled normal and scored (they stay in the
episode's CV group, so no leakage); (2) a new feature per signal, `drop_15m` = 15-min peak −
current value ("it already came down"). **New metrics** (the old ones could not see it):
alert minutes after a recovery, and alert minutes on a healthy host per hour of healthy time
(healthy = outside every experiment's fault-start → recovery window; this covers new false
alarms *and* lingering alerts).

| Dataset | Variant | Detected | Lead (median) | Alert min. after recovery (mean / max, episodes) | **Alert min. on healthy hosts per hour** | New false-alarm onsets |
|---|---|---|---|---|---|---|
| Local | before (old labels, old features) | 8/8 | 13.3 | 2.31 / 6.25 (7 of 8) | 5.35 | 2 |
| Local | **after (both changes)** | 8/8 | 13.3 | **0.69 / 4.75 (2 of 8)** | **1.59 (−70 %)** | 0 |
| AWS | before | 12/12 | 12.2 | 3.13 / 5.00 (12 of 12) | 12.11 | 1 |
| AWS | **after (both changes)** | 12/12 | 12.0 | **0.29 / 2.00 (4 of 12)** | **1.53 (−87 %)** | 2 |

Each change alone (same runs): new labels only → 1.66 / 3.47 min/h; new feature only → 5.42 /
10.74 min/h – the label fix does most of the work, the feature adds to it on AWS.

Honest notes:
* On AWS one **additional** short false-alarm onset appears (1 → 2), while total alert time on
  healthy hosts drops from 37.5 to 4.75 minutes.
* Row-level F1 is **not comparable** between the variants: the new labels add the hard
  post-recovery rows to the scored set. On it: local 0.950 → 0.960, AWS 0.958 → 0.925.
* The AWS "after recovery" numbers count only healthy time: on AWS the next experiment often
  started on the same host < 15 min after a recovery, and an alert there is a correct warning.

### 5.2 Drift guard: noticing that a model does not fit the environment

**Observed (§3):** the locally trained classifier gave 0.75 failure risk to healthy EC2 hosts –
a person noticed, the system did not. **Fix:** the model bundle now stores robust statistics
(median, IQR-based spread with floors) of its normal training data; every cycle the ML service
compares each host's live 35-min median with them (`pmims_ml_drift`, in "typical deviations").
`ModelDriftDetected` fires at > 4 for 30 min (longer than any fault ramp; promtool-tested) and
Alertmanager then **suppresses FailurePredicted** for that host – the trend forecast stays
active, it does not depend on training data.

Validation – the live computation replayed every 30 s over the real datasets:

| Model (training reference) | Data | Drift on healthy hosts (median) | Evaluations > 4 | **Time the drift alert fires** |
|---|---|---|---|---|
| local | local | 0.95 | 13.7 % (during experiments) | **0 %** |
| AWS | AWS | 1.06 | 21.0 % (during experiments) | **0 %** |
| **local** | **AWS** (the real §3 mistake) | **12.71** (worst signal: memory) | 100 % | **83.4 %** |
| AWS | local | 7.15 | 100 % | 22.2 % ¹ |

¹ The local recording consists of 4 continuous stretches (61, 31, 24, 86 min – the laptop
slept in between); the alert needs 35 + 30 = 65 continuous minutes, possible only in one.
With the guard, the §3 deployment mistake would have been flagged ~65 min after the deploy
and the misleading FailurePredicted alerts suppressed.

**Live (local stack, 2026-11-30):** `make train` produced model v3 with the new labels,
features and drift reference (F1 0.960, 8/8, lead 13.3 min, healthy-host alert time 1.59
min/h); the promotion gate promoted it over v2 (0.960 > 0.950 – note: the two F1 values are
measured on slightly different scored rows, see §5.1). The ML service loaded it from MLflow
and exported `pmims_ml_drift` for both healthy simulated hosts: worst signal memory, 0.24 and
0.45 – far below 4, as expected for a model in its own environment. The AWS model v1 predates
the guard (no reference); the next AWS retrain creates one.

## 6. Live remediation test – the fix really runs (local, 2026-12-01) - former lab

Until now every remediation was DRY-RUN (decision logged, nothing executed). With the owner's
OK the local stack ran once with `DRY_RUN=false`: `scripts/e2e.py --scenario disk_fill
--target target-1 --ramp-minutes 15`, model v3 (with the §5 changes), log
`data/logs/e2e-local-live-disk_fill.log`, audit trail in the remediation service.

| Time (UTC) | Event |
|---|---|
| 14:23:18 | fault started: a runaway writer fills target-1's disk over 15 min |
| 14:26:40 | **predictive alerts** FailurePredicted + ResourceExhaustionPredicted (3.4 min after the start) |
| 14:27:12 | **`clean_old_logs` executed – success**: disk 23 % → a few % |
| 14:27–14:38 | the writer keeps writing (it is a 15-min fault): disk back to 69 %, forecast "full in ~6 min" |
| 14:38:28 | **`clean_old_logs` executed again – success** (11.3 min after the first; cooldown 10 min): disk 69 % → 6 % |
| 14:45:50 | end of the fault window: **failure condition NOT reached** – the disk never got to 95 % |
| 14:45:52 | host healthy; no reactive alert fired |

**Result: PASS – failure prevented** (predictive alert before any failure, remediation
executed and audited, host recovered). The e2e script also prints a "lead time" of 19.2 min;
without a failure that number has no meaning and is not used.

![Local live remediation test](img/e2e_local_live_remediation.png)

*Disk (green): two drops = the two automatic clean-ups; it never reaches the red 95 % line.
Failure risk stays above 0.5 until 14:44, ~6 min after the second fix – the remaining
after-effect (§5.1).*

Honest notes:
* One run, one scenario (disk_fill – the action with the clearest effect). `restart_container`
  and `scale_out_app` are covered by unit tests and the dry-run path, not by a live run.
* During the test I rebuilt the stack and the remediation container was recreated at 14:34:54,
  which reset its in-memory cooldown. The second fix came after the 10-min cooldown would have
  expired anyway (14:37:12), so the result is unaffected – but it exposed a real gap: a restart
  forgot recent fixes. Fixed: the service now reloads its history and cooldown from the audit
  file on start (tested, including a power-loss-damaged file with NUL bytes, which this PC
  produced when it slept during the first attempt).
* Afterwards `DRY_RUN=true` was restored (default, and the setting for every other run).

## 7. PMIMS on a real website (CLIENS, 2026-12-02)

Full method and tables: [docs/CLIENS.md](CLIENS.md#results-measured-on-2026-12-0102-every-number-from-an-actual-run). Headline numbers, all measured:

| | Result |
| --- | --- |
| Live site watched through one SSM tunnel | 5/5 scrape jobs up, no port opened |
| Model trained on PMIMS only (v3) on the live site | false alert active 59.6 min of every hour - held back by the new "not trained for this host" gate |
| CLIENS-aware model (v4) on the live site | risk max 0.22 in 52 min, no alert |
| Failure tests on a local copy (9) | 9/9 reached failure; v4 predicted 6/6 predictable ones 10-15 min ahead |
| End to end, memory leak (v4, live fix on the copy) | warned after 3.9 min, API restarted 29 s later, failure prevented |
| End to end, sudden crash | detected in 2.0 min, restarted automatically, 2 min 50 s down |
| End to end, CPU overload | warned 10.3 min ahead; no automatic fix exists for CLIENS (logged) |
| Found while watching | a deploy bug (home page 404 for ~1-2 min), fixed and verified |

### 7.1 Model v4 on CLIENS, per failure type (shown on the Control Room's Results tab)

Timeline cross-validation (every row scored by a model that never saw it), data of 2026-12-01/02:
9 failure tests on the copy (3 memory leaks, 3 CPU overloads, 3 sudden crashes) and 4.7 h of the
live site's normal running. Source: `data/eval/20261202-020451-cliens/episodes.csv` (each test),
`metrics_by_group.json` (per host group) and docs/CLIENS.md (results section 5).

| | Memory leak | CPU overload | Sudden API crash |
| --- | --- | --- | --- |
| tests on the copy | 3 | 3 | 3 |
| predicted before the failure | 3/3 | 3/3 | - (no build-up: excluded from training) |
| AI warning lead time (each test) | 9.6 / 12.7 / 10.5 min | 14.9 / 11.4 / 10.0 min | - |
| median lead time | **10.5 min** | **11.4 min** | - |
| classic threshold alarm | never fired | never fired | the API-down alarm, 2.0 min after the crash (end to end) |

All 6 build-up failures predicted in advance: **6 / 6**, median **10.9 min** before the failure;
F1 on the copy **0.912**. On the live site (normal running only): **1 false alarm in 4.7 h**,
where the PMIMS-only model (v3) had an alert on for 59.6 min of every hour.

Medians: leaks 9.59 / 12.68 / 10.48 -> 10.5; CPU 14.92 / 11.38 / 10.04 -> 11.4; all six -> 10.9.

### 7.2 After PMIMS became CLIENS-only (2026-12-05)

End-to-end tests on the copy with the new setup (model v4, live fixes for the copy; reports in
`data/e2e/`, times UTC on 2026-12-04):

| Test | Fault | Detected / warned | Automatic fix | Outcome |
| --- | --- | --- | --- | --- |
| Website down (`make e2e SCENARIO=web_down RAMP=1`) | test started 19:28:47, web server stopped after its 1-min ramp | failure seen 19:30:04; `CliensSiteDown` 1.1 min after the failure (19:31:11) | `restart_web` 1.6 min after the failure (19:31:40, HTTP 204 in 0.43 s) | site back 19:31:53: **1.9 min down** (measured while the test ran); all 3 checks PASS |
| Memory leak (`make e2e SCENARIO=memory_leak RAMP=15`) | started 19:33:05, the API's memory grows for 15 min | `FailurePredicted` (memory_leak, 64 % sure) firing 19:37:00, **3.9 min after the start**; the memory forecast warning followed at 19:38 | `restart_container` 56 s after the warning (19:37:56, HTTP 204 in 5.3 s) | **failure prevented**: not reached in the 22.5-min test window, highest risk 67 %; all 3 checks PASS |

* **Memory:** 22 % of the API's 1.7 GB at the start, 39 % when the warning fired, 18 % right
  after the restart and flat until the end (the leak's agent runs inside the API container, so
  the restart ended it).
* **What the fix itself costs:** the API restart made the API unavailable for about 15-30 s
  (one failed readiness check at 19:38:04, OK again 19:38:19; Prometheus could not scrape it
  19:38:07-19:38:37, so `AppDown` stayed pending and never fired). The home page stayed up.
* **Two tests at once.** At 19:46:43, during the leak test's waiting phase, a *Website down* test
  was started from the Control Room on the same copy. The `CliensSiteDown` alarm in the leak
  test's report (19:49:18) belongs to that test, not to the leak. The leak's warning and fix
  came before 19:46, and the restart had already ended the leak (its agent runs inside the API
  container); stopping the web server does not touch the API's memory. Since then a test does
  not start while another one is running on the copy, whichever tool started it
  (`chaos/run.py`, PROGRESS 2026-12-05).
* **That second test was cut short, and PMIMS repaired the site on its own.** Its web server
  stopped at 19:47:46 and the outside check failed from 19:47:48; `CliensSiteDown` fired at
  19:49:04. At 19:49:35 the test's own process was killed (the Control Room container, in which
  it runs, was being rebuilt), so nothing was left to restart the web server. PMIMS's
  `restart_web` ran at 19:49:46, 1.7 min after the failure was seen (19:48:02), and the outside
  check was OK again at 19:49:58: **2.2 min down**. This is the unplanned case the automatic
  repair exists for: nothing else would have brought the site back.
* The `lead time` printed by the end-to-end script for a prevented failure measured the time to
  the end of the test, not to a failure; it is not used here, and the script now reports a lead
  time only when a failure happened.

**The live website since model v4 went live** (2026-12-02 02:07 to 2026-12-04 20:31 UTC,
Prometheus alert history; read-only):

| | |
| --- | --- |
| hours with the site's data | **4.1 h** of 66 h: 2 Dec 02:07-03:15, 08:59-10:08, 10:57-11:41; 4 Dec 19:28-20:31. PMIMS was not running most of the rest (PC off or asleep, or Docker stopped; Prometheus itself ran 5.9 h) |
| AI warnings (`FailurePredicted`) on the site's data | **none** |
| AI warnings in total | 3: 02:07 (1 min, the old model's warning still on at the switch to v4) and **10:13 and 10:23-10:25 on 2 Dec, both cpu_spike, both while no data arrived from the site** |
| site not reachable from this PC | 2 Dec 10:03, 10:11-10:56, 13:06-13:13: the tunnel and the outside check failed together (this PC's connection or the instance itself; one vantage point cannot tell which, or whether visitors were affected) |
| automatic fixes on the live site | none ran; the two cpu_spike warnings asked for `scale_out_app`, which failed ("not available on cliens") - that action has since been removed (CPU = notify only) |

**The two cpu_spike warnings were made without data.** From 10:08:30 to 10:56:45 no data arrived
from the site, yet the ML service kept publishing risks for it, up to 55 %. A replay of that
period with the stored data and model v4 gives a steady 24 % for the site's last row, so the 55 %
peaks cannot be reproduced afterwards; either way these were predictions for a host with no
current data. Fixed on 2026-12-05: a host whose newest data is older than 2 minutes gets no
predictions, and its old values are withdrawn so no alert can fire on them. Replayed with the
fix: no predictions for the site from 10:10 to 10:57, so neither warning would have been raised;
they returned at 10:57, when the data did.

### 7.3 New failure type, more data and the fair promotion test (2026-12-05/06)

Every number below comes from a run on these dates; reports in `data/e2e/`,
`data/eval/20261206-100111-cliens/` and `data/logs/` (times UTC).

**End-to-end tests of the new automatic fixes** (copy, model v4):

| Test | Warned | Automatic decision | Outcome |
| --- | --- | --- | --- |
| CPU overload, ramp 10 min (5 Dec 19:46) | `FailurePredicted` **3.9 min** after the start (max risk 85 %) | `restart_container` 35 s later: "runaway work: CPU overloaded while traffic is normal (0.11 req/s now, usually 0.09)" | **failure prevented**; all 3 checks PASS |
| Slow database, 1st calibration (6 Dec 04:06; database at 1 CPU, 8 heavy queries) | 4.8 min after the start (max 82 %) | notify only: no traffic data at that moment | failure NOT reached: API p95 peaked at **0.24 s** (from ~0.009 s) - too weak, recalibrated |
| Slow database, 2nd (04:23; half a CPU, up to 16 queries) | 5.0 min after the start (max 77 %), **1.4 min before the failure** | `restart_container` (the model called it cpu_spike, traffic was normal) - **useless**: the database was busy, not the API | failure after 6.4 min (p95 up to **2.4 s**), 1.2 min; recovered when the test ended. Led to the new rule: the API must use ≥ 50 % of the containers' CPU before a CPU restart |

**Data generation** (`make data-gen HOURS=6`, 6 Dec 04:50-09:57, the copy's fixes paused so
every test runs to its failure): **10 tests, 10/10 reached the failure** - 2 slow databases (9.9
and 13.1 min), 2 CPU overloads (14.0 and 11.7 min), 2 memory leaks (16.0 and 16.3 min), 2 API
crashes and 2 website outages (sudden: kept out of training). Export: 110 h of both hosts.

**The fair promotion test, first real decisions.** Both models scored on the data newer than
production's training (2 Dec 02:04), which neither has seen:

| Retrain | Unseen data | Production v4 | Challenger | Decision |
| --- | --- | --- | --- | --- |
| scheduled, 6 Dec 05:30 (during data generation) | 1 failure test, 19.3 h normal | F1 0.667 | F1 0.794 | **kept production**: too little unseen data (needs 3 tests) - model v5 stays a candidate |
| after data generation, 6 Dec 10:00 | **6 failure tests, 24.0 h normal** | F1 **0.900**, 6/6 warned before the failure, median lead **10.2 min**, 0.04 false alarms/h, 0.19 alert-min/h on healthy hosts | F1 0.819, 5/6, median lead 10.9 min, 0 false alarms, 0.04 alert-min/h | **kept production** (F1 0.819 ≤ 0.900) - model v6 stays a candidate |

So production model v4, on 6 failure tests it never saw - including **2 slow databases, a
failure type it was never trained on** (it calls them cpu_spike; type accuracy 0.695) - warned
before every one, 10.2 min ahead (median).

**Candidate v6** (all data, timeline cross-validation) on the copy: 12 build-up tests,
**11/12 predicted**, median lead **10.7 min**; F1 0.840 on the copy, 0.877 overall; live site
0 false alarms in 21.2 h.

| | Memory leak | CPU overload | Slow database |
| --- | --- | --- | --- |
| tests (copy, all dates) | 5 | 5 | 2 |
| predicted before the failure | 5/5 | 4/5 | 2/2 |
| median lead | 10.9 min | 11.0 min | 7.6 min (6.4 / 8.8) |

**What the decision shows about the test itself.** The challenger is trained only on data older
than production's cutoff, so it cannot learn a failure type that exists only in the newer data
(slow database): the test compares *recipes* fairly, but it gives no credit for new data. That
is why v6, which has seen both slow-database tests, was not even eligible to win on them.
Production stays v4 until a challenger beats it; promoting v6 anyway would be an owner decision.
