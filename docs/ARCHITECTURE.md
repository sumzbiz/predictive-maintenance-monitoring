# PMIMS – Architecture

## 1. The idea in one paragraph

Failures rarely appear out of nowhere: a leak grows, load climbs, a disk fills, latency rises
before a crash. PMIMS collects the metrics of the **CLIENS website** and turns them into
**normalised per-host series**. An ML service learns what those series look like in the minutes
**before** each failure type. Its predictions are exported as ordinary Prometheus metrics, so
the alerting, dashboards and automatic fixes work exactly like classic monitoring, but they fire
**before** the failure instead of after it.

## 2. The two hosts

| Host | What it is | Reached through | Failure tests |
| --- | --- | --- | --- |
| `cliens` | the live CLIENS site (FastAPI + PostGIS + React behind Caddy) on an EC2 t3.small in ap-south-1 | **one SSM port-forwarding session** to a metrics gateway that listens on 127.0.0.1 of the instance: no port opened | **never** |
| `cliens-local` | an always-on **production copy** of the same site on this PC (compose project `cliens-prod-local`), its API capped like the t3.small (2 vCPUs, 1.7 GB) | its gateway on 127.0.0.1:9180 of this PC | every test runs here |

The copy is why PMIMS can be tested honestly: the same code, images and limits as the real
site, broken on purpose without risking a real visitor. The live site gives the model its
"normal" data and is where its false alarms are measured.

## 3. Components

```mermaid
flowchart LR
  subgraph AWS["AWS EC2 t3.small - the live site (cliens)"]
    caddy[Caddy :80] --> api[FastAPI API]
    api --> db[(PostGIS)]
    gw[metrics gateway<br/>127.0.0.1:9180 only] --- ne[node-exporter] & ca[cAdvisor] & api
  end
  subgraph PC["This PC (Docker Desktop)"]
    subgraph COPY["CLIENS copy (cliens-local)"]
      caddy2[Caddy :80] --> api2[API, capped like a t3.small] --> db2[(PostGIS)]
      gw2[metrics gateway :9180] --- api2
    end
    tun[cliens-tunnel<br/>SSM port forwarding] --> prom[Prometheus<br/>recording + alert rules]
    bb[blackbox prober] --> prom
    gw2 --> prom
    prom --> ml[ml-service<br/>anomaly · forecast · classifier · drift]
    ml --> prom
    ml --> mlf[MLflow registry]
    prom --> am[Alertmanager] --> chat[Slack / Telegram]
    am --> rem[remediation-service<br/>allowlist · per-host dry-run · audit]
    prom --> cr[Control Room + Grafana]
    pt[Promtail] --> loki[Loki]
  end
  gw <-. "SSM session (IAM, outbound from the instance)" .-> tun
  bb -. "HTTP like a visitor" .-> caddy & caddy2
  rem -. "SSM Run Command, fixed commands" .-> AWS
  rem -. "Docker API, fixed containers" .-> COPY
```

| Component | Role | Key files |
|---|---|---|
| CLIENS (both hosts) | API `/metrics` (requests by route, latency, upstream calls, model loaded), node-exporter, cAdvisor, one metrics gateway | `Cliens-main/deploy/` |
| cliens-tunnel | AWS CLI + SSM plugin + socat: finds the instance by its tag on every reconnect | `services/cliens-tunnel/` |
| blackbox prober | checks the home page and `/api/health/ready` of both hosts from outside | `monitoring/blackbox/` |
| Prometheus | scraping, **recording rules** (normalisation), **alert rules** | `monitoring/prometheus/` |
| ml-service | pulls 35 min of history every 30 s, builds features, runs 3 models + the drift guard, exports gauges; a host without fresh data (newest row > 2 min old) gets no predictions and its gauges are withdrawn | `services/ml-service/ml_service/` |
| Alertmanager | grouping, inhibition, Slack/Telegram, remediation webhook | `scripts/render_alertmanager.py`, `monitoring/alertmanager/templates/` |
| remediation-service | decides and (if the host is approved) executes one of 4 allowlisted actions | `services/remediation-service/` |
| Control Room | one plain-English page, styled as a patient monitor: one screen per host (failure risk + CPU, memory, disk waveforms, alarm bar), shown as a 3D failure-forecast map (three.js, vendored, offline: cities under clouds that build with the risk, the AI as a radar) or as flat monitors, all panels as glass over a weather map, the mission log, the latest incident, failure tests on the copy, measured results | `services/control-room/` |
| Loki + Promtail | logs (the copy's containers, the PMIMS services, the remediation audit) next to the metrics | `monitoring/loki/`, `monitoring/promtail/` |
| MLflow | training runs, metrics, model registry with a `production` alias | `services/ml-service/train.py`, `scripts/cliens_train.py` |
| chaos toolkit | the failure tests (labelled, so they become training data) | `chaos/` |

## 4. Same series for both hosts: normalisation

The ML code must not care whether a host is an EC2 instance or a copy in Docker. Prometheus
**recording rules** produce the same series for both:

| Series | `cliens` (live, node-exporter) | `cliens-local` (copy, cAdvisor) |
|---|---|---|
| `pmims:cpu_utilisation:ratio` | 1 − idle | CPU of all the copy's containers ÷ 2 vCPUs |
| `pmims:memory_utilisation:ratio` | 1 − MemAvailable ÷ MemTotal | working set ÷ (other containers + the API's 1.7 GB cap): 1.0 = the API is OOM-killed |
| `pmims:disk_utilisation:ratio` | root filesystem | Docker Desktop's data disk |
| `pmims:oom_events:increase1m` | `node_vmstat_oom_kill` | cAdvisor OOM events or the VM kernel's counter |
| `pmims:app_up`, `…http_requests:rate1m`, `…http_error_ratio:rate1m`, `…http_latency_p95:seconds` | the API's own `/metrics` (`recording-api.yml`, shared) | same |

Same *names* does not mean same *distributions*: a model trained on other servers gave the
live site a 69 % "disk full" risk on its first day. Its disk is normally 44 % full, and the
model had only seen near-empty disks. The ML service therefore marks hosts without their own
training data (`pmims_ml_host_trained`), and Alertmanager holds back their AI alerts until they
are trained (docs/CLIENS.md, results section 2). Both CLIENS hosts are in model v4's training data.

## 5. Prediction → alert → automatic fix

1. **Features** (per host, every 15 s row): value, 5/15-min rolling mean + std, 5/15-min slope
   of the smoothed signal, drop from the 15-min peak (marks a recovery), OOM kills,
   availability, missing-data flag.
2. **Models**: `pmims_failure_probability{host, failure_type}` (RandomForest, horizon 30 min),
   `pmims_anomaly_score{host}` (IsolationForest per host, normal data only),
   `pmims_time_to_exhaustion_hours{host, resource}` (Holt linear trend, critical level 95 %),
   and the **drift guard** `pmims_ml_drift{host, signal}`: the live 35-min median vs the model's
   normal training data, in robust standard deviations. Drift guard v2 adds the *shape* of each
   signal over the last 6 hours: `pmims_ml_drift_psi` (population stability index) and
   `pmims_ml_drift_ks` (Kolmogorov-Smirnov statistic), on fixed bins of "typical deviations"
   (6 h, because 35 min of a slow signal does not sample its distribution: measured PSI ≈ 0.9
   on a host's own healthy data).
3. **Alert rules** (unit-tested with promtool, `monitoring/prometheus/tests/`):
   * predictive (`rules/predictive.yml`): `FailurePredicted` (P ≥ 0.5, most likely type as a
     label), `ResourceExhaustionPredicted` (< 1 h to 95 %), `AnomalyDetected` (info), plus
     `PredictionsStale`, `ModelDriftDetected`, `ModelDriftPersistent` (6 h → automatic retrain)
     and `ModelNotTrainedForHost` (meta). The
     predictive alerts need their condition for **2 minutes = 4 evaluations**.
   * classic (`rules/classic.yml`): `CpuSaturated`, `MemoryExhausted`, `DiskFull`, `ApiSlow`
     (p95 ≥ 1 s), `AppDown`, `TargetDown`. They are the baseline the AI is compared with, and the safety net for
     sudden failures.
   * CLIENS site (`rules/cliens-alerts.yml`): `CliensSiteDown` (the outside check fails while
     the API answers: the web server is down), `CliensSiteUnreachable` (both down), and
     notify-only alerts for failing upstream services, the scoring model not loaded and a
     surge of rate-limited requests.
4. **Alertmanager** sends every alert to the remediation webhook and warnings/criticals to
   Slack/Telegram (host, reason, confidence, predicted time, suggested action). A reactive alert
   for the same host + failure type **inhibits** the predictive one; drift and "not trained"
   inhibit the classifier's alerts on that host. The **dead man's switch** `Watchdog`
   (`rules/watchdog.yml`, always firing) goes only to an outside heartbeat check
   (`HEARTBEAT_URL`, every minute): when the pings stop, that service raises the alarm.
5. **Remediation** maps `failure_type` → action with a fixed table, checks the host list,
   cooldown and hourly limit, then logs (dry-run) or executes, and audits every decision:

| Failure type | Action | Live site (SSM Run Command) | Copy (Docker API) |
| --- | --- | --- | --- |
| memory_leak, service_crash | `restart_container` | `docker compose restart api` | restart `cliens-prod-local-api-1` |
| web_down (`CliensSiteDown`) | `restart_web` | `docker compose restart web` | restart `cliens-prod-local-web-1` |
| disk_fill | `clean_old_logs` | unused images/build cache > 1 day, container logs > 100 MB emptied | not offered (Docker Desktop's disk is shared with everything else) |
| cpu_spike, load NOT from visitors | `restart_container` (ends the runaway work) | `docker compose restart api` | restart `cliens-prod-local-api-1` |
| cpu_spike during a traffic surge, slow_database, anything else | `notify_only` | - (one API worker by design: nothing to scale out; a database restart would cut every session) | - |

**CPU overload: visitors or runaway work?** At decision time the remediation service asks
Prometheus for the host's requests per second now and their median over the 6 hours before
the episode. A surge (more than double the usual *and* at least 1 req/s more) means visitors
cause the load: a restart would not lower it, so people are notified. Normal traffic means a
runaway job inside the API, which a restart ends. No traffic data: notify only. And the API must
burn the CPU itself: the API container needs at least half of the CPU its host's containers use
(cAdvisor), or the restart is skipped; without that data the traffic check alone decides. This was added after a
slow-database test: model v4 (which had never seen one) called it a CPU overload, the API was
restarted, and the failure came a minute later anyway.

**Approval for the live site.** A *real* fix on a host in `APPROVAL_HOSTS` (default: the live
site `cliens`) is not run at once: it waits up to 15 minutes in Mission Control (an approval card
with the reason, the confidence and a countdown) and Slack is told through the incoming webhook.
Approve runs it (audited with who approved), Reject or expiry drops it (audited), and an alert
that resolves first cancels it. The cooldown applies while a fix waits, so a repeating alert
does not ask again. The Control Room only forwards a decision when the request comes from its
own page (Origin check), so another website open in the same browser cannot approve a fix.
Real Slack buttons would need a Slack app (bot token + Socket Mode); the incoming webhook can
only post.

Dry-run per host: `FORCE_DRY_RUN_HOSTS` (always wins) > `LIVE_HOSTS` > the global `DRY_RUN`
(default `true`). In `.env`: `CLIENS_LIVE_HOSTS=cliens,cliens-local` (the site since its owner's
approval on 2026-12-02, the copy since 2026-12-05).

## 6. Failure tests (only on the copy)

`chaos/run.py` (also behind the Control Room's test console) can only reach the copy's
containers: every container name is a constant and the target must be `cliens-local`.

| Test | How | Can it be predicted? |
| --- | --- | --- |
| `memory_leak` | a process inside the API allocates memory until the kernel OOM-kills it | yes: builds up over 10-15 min |
| `cpu_spike` | CPU load inside the API rising to 100 % of the 2 vCPUs | yes |
| `slow_database` | a rising number of CPU-heavy PL/pgSQL loops in the copy's PostgreSQL (capped at half a CPU during the test, up to 16 concurrent loops), until the API's p95 latency passes 1 s | yes: builds up with the ramp |
| `service_crash` | the API container stops | no: sudden. Tests detection + automatic restart |
| `web_down` | the web server (Caddy) stops, the API keeps running | no: sudden. Tests `CliensSiteDown` → `restart_web` |

Every test writes start / failure / stop / recovered / finished events to `data/labels/` (the
ground truth for training). Sudden tests are kept out of the classifier's training. **One test
at a time:** the start event records the latest time the test can still be running, so every
tool can see a running test in the shared label files; `chaos/run.py` refuses to start a second
one (the Control Room asks it first with `--check`; data generation waits).

## 7. Learning

`scripts/cliens_train.py`: features + labels from all CLIENS data (and the former lab's history
data), timeline cross-validation (every host scored by a model that never saw that part),
metrics per host group, final fit, MLflow run. **Promotion only if better, on a fair test**:
both production and a *challenger* (the new recipe trained only on data older than
production's training cutoff, minus the 30-min horizon so no label peeks ahead) are scored on
the data newer than that cutoff, which neither has seen. The full-data fit is promoted only if
the challenger's F1 is higher without more alert time on healthy hosts; with fewer than 3 new
failure tests or 2 h of new normal data, production stays. (Each bundle records
`trained_until`; for model v4 it is its version time.) A model that adds hosts production never
saw is compared like-for-like per host group (model v4). `make retrain` runs it on the last
week's data. A Windows task runs `make retrain-when-due` every 3 hours
(`scripts/retrain_task.ps1`): it retrains weekly, or sooner when `ModelDriftPersistent` fires
(at most once a day). The ML service reloads the `production` alias from
MLflow every 5 minutes.

## 8. Security design

* No SSH and no new port: the live site is reached through SSM (port forwarding for metrics,
  Run Command for fixes), authenticated by IAM; its security group is unchanged and Caddy
  forwards only `/api/*` publicly, so `/metrics` is not reachable from the internet.
* AWS access only through the limited `pmims` profile (IAM user, never root keys). The
  containers get **12-hour STS session credentials** (`scripts/cliens_credentials.sh`, file mode
  600 outside the repo, never printed); after they expire nothing can be changed on AWS.
* The fix executors can only reach CLIENS's own instance (tag `Project=building-quality-score`)
  and the copy's fixed container names; commands are constants, never built from alert text.
* Remediation: unknown hosts refused, dry-run by default, cooldown and hourly limit restored
  from the append-only audit log after a restart.
* Secrets: `.env` and `~/.config/pmims/` only; gitleaks on every commit and push; `*_file`
  secrets in Alertmanager.
* CI: hadolint, Trivy (blocks images with fixable CRITICAL/HIGH CVEs, action pinned to a SHA),
  promtool/amtool. (Terraform validate + Checkov ran on PMIMS's own Terraform until it was
  removed on 2026-12-05; the CLIENS site's Terraform lives in its own repository.)

## 9. Deploying

The live site is deployed with **CLIENS's own Terraform and deploy script**
(`Cliens-main/infra/aws`, `Cliens-main/deploy/deploy.sh`: build, upload to S3, install via SSM).
`make plan / apply / deploy / destroy` drive them; apply and destroy ask for a typed
confirmation. PMIMS's own AWS environment (two simulated targets + a monitoring server, CD via
GitHub OIDC) was removed on 2026-12-05 (git tag `lab-final`); its remote-state bucket, lock
table and two SSM parameters, the last PMIMS resources in AWS, were deleted the same day.
