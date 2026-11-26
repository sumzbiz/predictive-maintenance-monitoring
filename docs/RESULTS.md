# PMIMS – Results

Every number in this file comes from an actual run (reports under `data/eval/`, `data/e2e/`,
MLflow, or the Prometheus alert history). Nothing is estimated or invented. Sample sizes are
small; they are stated next to every result.

## 1. Local simulation – model evaluation (Phase 3)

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

## 2. Local end-to-end test (Phase 4)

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

## 3. AWS end-to-end test (Phase 5)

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

## 4. AWS evaluation (Phase 7) – in progress

`deploy/aws-datagen.sh` started 2026-11-26 20:05 UTC on the monitoring server: 12 episodes on
the real EC2 targets (scheduled: 4 × disk_fill, 3 × service_crash, 3 × cpu_spike,
2 × memory_leak), then export, training of an AWS model (MLflow on the server) and upload of
dataset + reports to `s3://pmims-artifacts-…/datasets/aws/` (`make aws-results`).

**Observed so far** (run log, 2026-11-26, UTC) – every fault reached its failure condition on
real hosts and recovered:

| Scenario | Host | Fault start | Failure | Ramp → failure |
|---|---|---|---|---|
| service_crash | target-1 | 20:15:00 | 20:28:42 | 13.7 min |
| memory_leak | target-2 | 20:18:30 | 20:31:33 | 13.1 min |
| memory_leak | target-1 | 20:40:39 | 20:58:28 | 17.8 min |
| service_crash | target-2 | 20:45:33 | 21:00:43 | 15.2 min |
| disk_fill | target-2 | 21:12:26 | 21:24:29 | 12.1 min |
| cpu_spike | target-1 | 21:10:04 | 21:25:08 | 15.1 min |
| disk_fill | target-1 | 21:39:38 | 21:51:11 | 11.6 min |
| cpu_spike | target-2 | 21:41:08 | 21:56:27 | 15.3 min |

The memory leak on a real 1 GB host reached ≥ 95 % and was removed without the host, its
containers or the SSM agent being affected. Model metrics (precision/recall/F1, lead time vs
classic rules, false alarms/hour) for the AWS model will be added from the run's
`data/eval/*/metrics.json` once its training step has finished – not before.
