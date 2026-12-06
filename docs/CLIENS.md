# PMIMS on a real website: CLIENS

PMIMS was built and evaluated on simulated targets and two throw-away EC2 instances. This
document describes how the same system watches a **real, deployed website**: CLIENS (the
Building Quality Score app - FastAPI + PostGIS + React behind Caddy), running on its own
EC2 instance in ap-south-1. **Since 2026-12-05 CLIENS is all PMIMS watches**: the simulated
lab was removed (decisions below; its code is at the git tag `lab-final`). The CLIENS side of the work is in `Cliens-main/` on its branch
`feat/predictive-monitoring` (`docs/PREDICTIVE_MONITORING.md` there).

## Decisions (owner, 2026-12-02)

| Question | Decision |
| --- | --- |
| Which deployment | CLIENS's AWS EC2 deployment (`Cliens-main/infra/aws`), redeployed from this PC |
| How deep | Full: backend instrumentation + real automatic fixes (live fixes only after approval) |
| Where monitoring runs | On this PC, inside the PMIMS local stack (free) |
| Failure tests (chaos) | Only on a local production copy of CLIENS - never on the live site |
| AWS access | The existing limited `pmims` profile; never the root keys |
| Alerts | The same Slack channel as PMIMS |
| Git | Local branches only (`feat/cliens-integration` here, `feat/predictive-monitoring` in CLIENS) |
| Promotion of the CLIENS-aware model | Per host group, like for like (2026-12-02, after the strict rule would have kept the site "learning") |
| Live automatic fixes on the real site | **Approved 2026-12-02** after the end-to-end tests on the copy: `CLIENS_LIVE_HOSTS=cliens` (PMIMS's own hosts stay in dry-run) |
| Monitoring outages (PC asleep) | Documented only; restore with `make up` |

## Decisions (owner, 2026-12-05): PMIMS becomes CLIENS-only

| Question | Decision |
| --- | --- |
| The two demos (simulated lab locally + on AWS) | **Deleted from the code**: sample app, load generator, target containers, their tests, PMIMS's own Terraform environment, its AWS compose/rules and the CD + AWS-retrain workflows |
| The CLIENS test copy | **Always on**: it starts with the system (`make up`), capped like the t3.small; the Control Room shows two boards, "CLIENS website (live)" and "CLIENS test copy" |
| The model | **Keep v4** (no retraining forced by the change) |
| `make deploy` / `make destroy` | Drive **CLIENS's own** Terraform and deploy script; apply and destroy still ask first. The old PMIMS state bucket, lock table and 2 SSM parameters were deleted afterwards (owner request, 2026-12-05) |
| The lab's results | **Kept as history** in RESULTS.md sections 1-6, marked "former lab", local git tag `lab-final`; the Control Room's Results tab shows CLIENS results |
| Retraining | A **weekly Windows task** runs `make retrain` (only when the PC is awake); same promotion rule; every run logged in MLflow |
| Live fixes on the copy | Enabled in `.env` (`CLIENS_LIVE_HOSTS=cliens,cliens-local`) so the test console shows real repairs; the copy is this PC's own test system |

## Architecture

```mermaid
flowchart LR
  subgraph AWS["AWS EC2 t3.small (CLIENS)"]
    caddy[Caddy :80/:443] --> api[FastAPI API<br/>/metrics internal]
    api --> db[(PostGIS)]
    ne[node-exporter] --- gw
    ca[cAdvisor] --- gw
    api --- gw[metrics gateway<br/>127.0.0.1:9180 only]
  end
  subgraph PC["This PC - PMIMS local stack + CLIENS overlay"]
    tun[cliens-tunnel<br/>SSM port forwarding] --> prom[Prometheus]
    bb[blackbox prober] --> prom
    prom --> ml[ML service<br/>anomaly / forecast / classifier / drift]
    ml --> prom
    prom --> am[Alertmanager] --> slack[Slack]
    am --> rem[Remediation<br/>allowlist, dry-run]
    prom --> cr[Control Room + Grafana]
  end
  gw <-. "SSM session (IAM, no open port)" .-> tun
  bb -. "HTTPS like a visitor" .-> caddy
  rem -. "SSM Run Command, fixed commands" .-> AWS
```

* **No new open port.** The exporters publish nothing; the gateway binds 127.0.0.1 on the
  instance; the PC reaches it through an AWS Systems Manager port-forwarding session (IAM
  authenticated, outbound from the instance). The security group is unchanged, and the public
  Caddy forwards only `/api/*`, so `/metrics` returns the web page from the internet.
* **One tunnel.** The gateway (a tiny Caddy) serves `/node`, `/containers` and `/api`, so one
  SSM session carries all three scrapes.
* **Short-lived credentials.** `make up` turns the `pmims` profile into 12-hour STS session
  credentials in `~/.config/pmims/cliens-aws.env` (mode 600, outside the repo, never printed).
  The containers never hold a permanent key.
* **Same pipeline for both hosts.** Recording rules (`monitoring/prometheus/rules/recording-*.yml`)
  produce the same normalised `pmims:*` series for `cliens` (the live instance) and
  `cliens-local` (the local copy used for failure tests). The ML service, alert rules,
  Alertmanager routing and Grafana use only those.

## What changed in CLIENS (`Cliens-main`, branch `feat/predictive-monitoring`)

| Change | Why it is safe |
| --- | --- |
| `GET /metrics` (Prometheus text) - requests by **route template**, latency, upstream calls by named service, rate-limit rejections, model-loaded gauge | Outside `/api` (never proxied publicly), not in the OpenAPI schema (frontend types unchanged), rate-limit exempt, no IPs/coordinates/bodies in labels. Full suite: 463 passed, 93 % coverage, mypy strict |
| node-exporter, cAdvisor, metrics gateway in `deploy/docker-compose.prod.yml` | Memory-limited (64/192/64 MB), no published port except the gateway on 127.0.0.1 |
| `iam_name_prefix` Terraform variable (default `bqs-` = unchanged) | Lets the `pmims` deployer (IAM rights limited to `pmims-*`) create the instance role |

## Where it lives in PMIMS (branch `feat/cliens-only`, 2026-12-05)

| File | Purpose |
| --- | --- |
| `docker-compose.yml` | The whole stack: tunnel, blackbox prober, Prometheus, Alertmanager, Loki/Promtail, Grafana, MLflow, ML service, remediation, Control Room |
| `services/cliens-tunnel/` | AWS CLI v1 + SSM plugin (pinned) + socat; finds the instance by its tag on every reconnect |
| `monitoring/prometheus/prometheus.yml` | Scrape jobs of both hosts (the live site's outside-check URL comes from `targets/live-probe.json`, written by `make up` from CLIENS's Terraform output) |
| `monitoring/prometheus/rules/` | `recording-live.yml`, `recording-copy.yml`, `recording-api.yml`, `cliens-alerts.yml`, `predictive.yml`, `classic.yml` |
| `services/remediation-service` | Per-host executors (`HOST_EXECUTORS`: SSM for the site, Docker for the copy), `restart_web`, per-host dry-run (`FORCE_DRY_RUN_HOSTS`, `LIVE_HOSTS`) |
| `chaos/run.py` | Failure tests against the copy only (memory leak, CPU overload, API crash, website down), capped like a t3.small first |
| `scripts/cliens_credentials.sh`, `cliens_status.py`, `cliens_train.py`, `retrain.sh`, `retrain_task.ps1` | Operation and learning |

## Safety model for automatic fixes on a real site

1. **Allowlist.** CLIENS fixes are fixed commands in `CliensSsmExecutor`:
   free disk (unused images/build cache older than a day, container logs over 100 MB emptied),
   `docker compose restart api`, `docker compose restart web`. Nothing touches the database,
   its volume, the data or the code. No scale-out (the API is one worker by design).
2. **Policy, not alert text.** The action comes from `failure_type` through a fixed table.
   Only `CliensSiteDown` (`web_down` -> `restart_web`), and the generic memory-leak/crash
   predictions (`restart_container`) and disk predictions (`clean_old_logs`) can change anything.
3. **Only CLIENS's instance.** The executor finds it by the tag `Project=building-quality-score`.
4. **Cooldown + hourly limit**, restored from the audit log after a restart.
5. **Per-host live switch.** By default `FORCE_DRY_RUN_HOSTS=cliens` keeps the live site in dry-run
   even if the global `DRY_RUN=false` is set for a demo. After the owner's approval `.env` sets
   `CLIENS_FORCE_DRY_RUN_HOSTS=` (empty) and `CLIENS_LIVE_HOSTS=cliens` (since 2026-12-05
   `cliens,cliens-local`): those hosts get real fixes, any other follows `DRY_RUN` (true).
   A forced dry-run always wins. The Control Room
   shows "Auto-fix: LIVE for CLIENS website". Verified 2026-12-02: per-host decisions (site live,
   all others dry-run) and the SSM path from the remediation service (read-only command: Success).
6. **Credentials expire.** The fixes use the same 12-hour session credentials as the tunnel; after
   they expire a fix is logged as failed (nothing happens) until `make up` (or `make creds`) renews them.

## Results (measured on 2026-12-01/02; every number from an actual run)

### 1. The live site is watched without opening anything
* All five CLIENS scrape jobs up through one SSM tunnel (`cliens-node`, `cliens-containers`,
  `cliens-api`, two outside probes). `/metrics` from the internet returns the web page.
* First normal values of the live t3.small: CPU 3 %, memory 46 %, disk 44 %, p95 latency 10 ms,
  0.1 requests/s (the outside probes; the site had no other visitors at night).

### 2. A model trained elsewhere does not transfer - and now it cannot raise false alarms
* Within minutes the PMIMS model (v3, trained only on PMIMS's servers) gave the live site a
  **69 % "disk_fill" risk**: a disk that is normally 44 % full looks like a filling disk to a
  model that only ever saw near-empty disks. Nothing was wrong with the site.
* Fix (general, not CLIENS-specific): the ML service publishes `pmims_ml_host_trained`; a host
  without its own training data raises the info alert `ModelNotTrainedForHost`, and Alertmanager
  inhibits `FailurePredicted`/`AnomalyDetected` for it. Measured live: `FailurePredicted{host="cliens"}`
  was firing in Prometheus and **suppressed** in Alertmanager (no Slack message, no remediation);
  PMIMS's own hosts kept `pmims_ml_host_trained = 1` (unchanged behaviour). The trend forecast and
  the outside checks stay active for the site, and the Control Room shows "still learning".

### 3. Watching found a real deployment bug
* The redeploy that added the exporters left the **home page answering 404 for about 1-2
  minutes** while the API stayed healthy: `deploy.sh` deleted and recreated the site folder,
  and the running web container kept serving the deleted folder. Restored with
  `docker compose restart web` over SSM; `deploy.sh` now empties the folder instead.
* The readiness check alone (`/api/health/ready`) stayed 200 during that outage, so the outside
  probe now checks the home page too, and `CliensSiteDown` fires if either fails.
* Verification: the next redeploy kept the home page at 200, and the outside probes recorded
  0 failed checks out of 48 (home page) and 54 (readiness) over the 25 minutes around it.

### 4. Measuring a container stack honestly (found during the failure tests)
* **OOM kills are invisible on Docker Desktop.** cAdvisor's `container_oom_events_total` stayed 0
  for 15 days of PMIMS's own memory-leak tests. Against a fixed 2 GiB budget the copy peaked at
  ~92 % when its API reached its cap, so a leak would never have counted as a failure. The local
  copy's memory is now measured against what the stack may use (other containers + the API's
  cap): 1.0 = the API is at its cap, exactly what "memory exhausted" means on the real host. The
  VM kernel's OOM counter backs up cAdvisor. Measured on the next leak: 0.86 -> 0.91 -> 0.956,
  failure detected just before the cap.
* **cAdvisor's CPU samples are irregular.** cAdvisor samples each container every 15-30 s
  (randomised), stamps samples with that past measurement time, and by default stretches the
  interval further for quiet containers. Under a constant 2-core load the recorded CPU ratio swung
  between 0.6 and 1.0. Fixes: a fixed housekeeping rhythm (`--allow_dynamic_housekeeping=false`,
  also on the live site), a 2-minute rate window and scrape-time stamps for the local copy.
  Afterwards the ratio rose smoothly under the ramp (0.04 -> 0.09 -> 0.14 -> 0.23 -> 0.32). A
  residual swing of 0.77-1.2 under full load is genuine (the load generator under the container's
  CPU quota), so the classic "CPU above 90 % for 5 minutes" alarm never fired in the local CPU
  tests; for CPU the classic comparison is "did not fire", not a lead time.
* **Sudden crashes cannot be predicted.** CLIENS has no fault switch: its crash test is minutes of
  normal data, then the API stops. Those episodes measure the reactive path and are excluded from
  classifier training, so the model is never taught that normal data means "a crash is coming".

### 5. Failure tests and the CLIENS-aware model (v4)
Nine tests on the local copy (`chaos/generate_dataset.py --env cliens-local`, 4.5 h, each scenario
three times). **All 9 reached their failure condition**: memory leaks after 12.0, 15.3 and 13.6 min,
CPU overloads after 17.3, 14.0 and 13.1 min, sudden crashes detected 35-45 s after the API stopped.
Recovery 0-75 s after each fault was removed.

Training (`scripts/cliens_train.py`: PMIMS's dataset + 4.86 h of CLIENS data, timeline
cross-validation, every host scored out-of-fold; the sudden crashes excluded from training):

| | PMIMS servers | CLIENS live site (normal only) | CLIENS test copy |
| --- | --- | --- | --- |
| F1 (v4) | 0.954 (PMIMS-only baseline: 0.960) | - | 0.912 |
| failures predicted in advance | 8/8 | - | 6/6 |
| median warning lead time | 13.3 min | - | 10.9 min (leaks 9.6/12.7/10.5, CPU 14.9/11.4/10.0) |
| false alarms | 0 | 1 in 4.7 h | 1 in 1.1 h |

The production model before (v3, trained on PMIMS only) on the same CLIENS rows - out-of-sample
for both models: on the live site a false alert was active **59.6 minutes of every hour** (its risk
never dropped below the threshold); on the copy it predicted **0 of 6** failures in advance
(F1 0.639), because its alert never switched off.

**Promotion.** The strict rule (overall F1 must beat production: 0.928 < 0.960) would have
rejected v4, although that 0.960 was measured on PMIMS's hosts only. The owner chose a rule that
compares like-for-like per host group (`train.should_promote_with_new_hosts`): on the known
hosts no lost detection and no new false alarm, on the new hosts better F1 and fewer false-alert
minutes. v4 was promoted with it (MLflow version 4); the strict rule stays the default for
ordinary retraining.

### 6. End to end on the local copy (v4; live fixes for the copy, the real site forced dry-run)

| Scenario | Fault started | First warning | Automatic fix | Outcome |
| --- | --- | --- | --- | --- |
| Memory leak (15 min ramp) | 02:09:46 | 02:13:40 trend forecast, 02:14:42 AI classifier | 02:14:09 `restart_container` (5.0 s, HTTP 204) | **failure prevented** (the same leak failed after 12-15 min in the three training runs) |
| Sudden crash | API stopped ~02:34:52 | - (not predictable: no build-up) | 02:37:29 `restart_container`, 21 s after the alarms (02:37:08) | API back at 02:38:00: **2 min 50 s** down, 2.0 min to detect |
| CPU overload (15 min ramp) | 02:39:00 | 02:42:15 AI classifier: **10.3 min** before the failure (02:52:35) | none: `scale_out_app` is not available for CLIENS (one worker by design) - logged, people warned | failure happened as expected |

Limitation seen in the CPU test: the classifier's warning cleared at 02:55 while the failure was
still held; during an ongoing failure the classic alarms are the right layer, and on the local
copy the classic CPU alarm cannot fire (section 4). On the live site CPU comes from node-exporter.

### 7. The live site under v4
52 minutes after v4 loaded: failure risk max 0.22 (mean 0.031; under v3 it sat at 0.75-0.85), never
at the 0.5 threshold, **no alert for the site**; drift score max 1.37 (the guard trips at 4).
Two short connectivity blips of this PC (01:25 for ~15 s, 02:00:30-02:02:00) failed the outside
checks and dropped the SSM tunnel at the same moment; both stayed below the alerts' `for:`
windows, so no false alarm was sent.

### 8. Operations: monitoring on a PC that sleeps (found 2026-12-02, 08:57 UTC)
At 04:14 UTC Docker Desktop restarted (the PC had been asleep). It restarted every container
before its WSL bind-mount bridge was ready, and each container that mounts a single *file* from
the project failed with "not a directory" (Prometheus's config, the prober's config, Loki's
config, the Docker socket of remediation and the Control Room) and stayed down. **For about 4 h
45 min nothing watched the live site** and no alert could fire; the 12-hour session credentials
had also expired at 08:02. Nothing happened to the site itself.
* Restored with `make local-up && make cliens-up` (today: `make up`; new credentials, services recreated); all
  five CLIENS scrape jobs up again within a minute.
* `make cliens-status` (today: `make status`) now says when Prometheus is not running and how to
  restore it (it crashed with a traceback before). Since 2026-12-05 every config file is mounted
  as a directory, which survives this restart; the Docker socket is still a file mount.
* The real lesson: a monitoring system has to be monitored. A laptop is fine for the project, a
  production site needs the monitoring on an always-on server (PMIMS's AWS mode) plus a
  "dead man's switch" - an external service that alarms when PMIMS stops reporting.
  **Done 2026-12-06:** the always-firing `Watchdog` alert pings an outside heartbeat check
  (`HEARTBEAT_URL` in `.env`, e.g. a free healthchecks.io check: period 5 min, grace 10 min).
  If the PC sleeps or any link from Prometheus to Alertmanager breaks, the pings stop and the
  outside service sends the alarm. An always-on server is still the real fix.

## How to run it

```bash
make up                    # 12 h credentials, the copy (started + capped), the whole stack
make status                # scrape health, normalised signals, predictions, Grafana panels
# failure tests - the copy only (also from the Control Room's test console):
make chaos SCENARIO=memory_leak RAMP=15        # cpu_spike, service_crash, web_down
make e2e SCENARIO=web_down RAMP=1              # with a timeline report in data/e2e/
make retrain                                   # last week's data, promote only if better
```

Cost: CLIENS on AWS (one t3.small, 20 GB gp3, Elastic IP) is about $18-22/month while it runs;
`make destroy` removes it (asks first). The monitoring on this PC is free.
