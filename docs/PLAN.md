# PMIMS – Project Plan

**Predictive Maintenance & Infrastructure Monitoring System**
Final-year project · Owner: Suman · Region: `ap-south-1` (Mumbai)

> **Note (2026-12-05):** this is the original plan, kept unchanged as a record. The simulated
> targets and PMIMS's own AWS environment it describes were built, evaluated (RESULTS.md
> sections 1-6) and then removed: PMIMS now watches the real CLIENS website (its live site and
> a production copy on this PC). Current design: [ARCHITECTURE.md](ARCHITECTURE.md),
> decisions: [CLIENS.md](CLIENS.md). The lab's code is kept at the git tag `lab-final`.

---

## 1. Problem and goal

| | |
|---|---|
| **Problem** | Server failures (disk full, memory leak, CPU saturation, crashed service) are usually noticed only *after* users are affected. Static-threshold alerts (`disk > 90%`) are noisy and they miss slow-building problems until it is too late. |
| **Goal** | Collect infrastructure metrics, use ML to **predict** failures before they happen, send an **early alert** with *reason + confidence + predicted time + suggested action*, and run **safe, allowlisted, dry-run-by-default** automated remediation. |
| **Success** | A live demo: chaos script → Grafana risk panel rises → predictive alert arrives **before** the failure → remediation action is logged → system recovers. Measured lead time, MTTD, MTTR and false-alarm rate are recorded in `docs/RESULTS.md`. |

---

## 2. Architecture (AWS deployment)

```mermaid
flowchart LR
    subgraph USER["Operator"]
        ME["Browser at my IP only"]
        CHAT["Slack / Telegram"]
    end

    subgraph GH["GitHub"]
        GHA["GitHub Actions<br/>CI, CD, weekly retrain"]
    end

    subgraph AWS["AWS ap-south-1"]
        subgraph VPC["VPC 10.20.0.0/16 · public subnet · no SSH, no NAT"]
            subgraph T1["Target EC2 #1 · t3.micro"]
                APP1["sample-app :8000"]
                NE1["node-exporter :9100"]
                CA1["cAdvisor :8080"]
                PT1["Promtail"]
            end
            subgraph T2["Target EC2 #2 · t3.micro"]
                APP2["sample-app :8000"]
                NE2["node-exporter :9100"]
                CA2["cAdvisor :8080"]
                PT2["Promtail"]
            end
            subgraph MON["Monitoring EC2 · t3.small · Docker Compose"]
                PROM["Prometheus"]
                AM["Alertmanager"]
                GRAF["Grafana :3000"]
                LOKI["Loki"]
                MLF["MLflow"]
                ML["ml-service FastAPI<br/>IsolationForest · Forecast · Classifier"]
                REM["remediation-service<br/>allowlist · DRY_RUN=true"]
            end
        end
        S3["S3: model artefacts and training data"]
        SSM["SSM Run Command"]
        ECR["ECR: container images"]
    end

    PROM -- "scrape 15s" --> NE1 & CA1 & APP1 & NE2 & CA2 & APP2
    PT1 & PT2 -- "push logs" --> LOKI
    ML -- "PromQL query_range" --> PROM
    PROM -- "scrape /metrics<br/>pmims_* predictions" --> ML
    ML <-- "log / load models" --> MLF
    MLF --- S3
    PROM -- "predictive alert rules" --> AM
    AM -- "notify" --> CHAT
    AM -- "webhook" --> REM
    REM -- "SendCommand<br/>allowlisted script" --> SSM
    SSM --> T1 & T2
    GRAF --> PROM & LOKI
    ME -- "HTTPS 3000" --> GRAF
    GHA -- "OIDC role, no keys" --> ECR
    GHA -- "deploy via SSM" --> SSM
    MON & T1 & T2 -- "pull images" --> ECR
```

### Prediction → alert → remediation flow

```mermaid
sequenceDiagram
    participant C as Chaos script
    participant T as Target host
    participant P as Prometheus
    participant M as ml-service
    participant A as Alertmanager
    participant N as Slack/Telegram
    participant R as remediation-service
    participant S as AWS SSM

    C->>T: start fault (e.g. disk fill) + write label (start ts)
    loop every 15 s
        P->>T: scrape raw metrics
    end
    loop every 60 s
        M->>P: query_range (last N min, normalised pmims:* series)
        M->>M: features → anomaly score, time-to-exhaustion, P(failure in 30-60 min)
        P->>M: scrape /metrics (pmims_failure_probability ...)
    end
    P->>P: rule true for 2+ evaluations (for: 2m)
    P->>A: fire PredictedDiskExhaustion
    A->>N: host, reason, confidence, predicted time, suggested action
    A->>R: webhook (JSON)
    R->>R: map alert → allowlisted action, check cooldown
    alt DRY_RUN=true (default)
        R->>R: log "would run clean_old_logs on host X"
    else DRY_RUN=false
        R->>S: SendCommand(AWS-RunShellScript, fixed script)
        S->>T: execute, return status
    end
    R->>R: append JSON audit record
```

---

## 3. Key design decisions (short form, for the viva)

| Decision | Choice | Why (one line each) |
|---|---|---|
| Metrics store | **Prometheus** | Pull model, PromQL, native alert rules, de-facto standard; ML results re-enter it as normal metrics. |
| Logs | **Loki + Promtail** | Same label model as Prometheus, cheap (indexes labels not content), one Grafana for metrics + logs. |
| Dashboards | **Grafana** (provisioned as code) | Dashboards/data sources live in git as JSON/YAML → reproducible. |
| ML serving | **FastAPI** + background scheduler | Lightweight, typed, auto `/docs`; exposes `/metrics` for Prometheus and `/predict` for humans. |
| Anomaly model | **Isolation Forest per host** | Unsupervised (no labels needed), fast, works on multivariate features; each host has its own "normal". |
| Exhaustion forecast | **Holt linear trend (statsmodels) online; Prophet compared offline** | Disk/memory leaks are near-linear over short horizons; Holt is ~10x lighter than Prophet, which matters on a 2 GB t3.small. Prophet is evaluated in the notebook and can be switched on by config. Final choice confirmed by Phase 3 measurements. |
| Failure classifier | **RandomForest (XGBoost compared)** | Handles non-linear interactions, robust to scaling, gives feature importances to explain *why*. Trained on labelled chaos windows. |
| Experiment tracking | **MLflow** (sqlite backend + S3 artefacts) | Versioned models, metrics per run, "promote only if better" gate. |
| Alerting on predictions | Prometheus rules on `pmims_*` metrics with `for: 2m` | Alert on *predicted* risk; rules are evaluated every 30 s, so `for: 2m` means the condition must hold for 4 consecutive evaluations (the brief asks for ≥ 2), which cuts false alarms. |
| Remediation transport | **AWS SSM Run Command** | No SSH port open, IAM-audited, every command logged in AWS. |
| Remediation safety | **Allowlist + DRY_RUN=true + cooldown + audit log** | The service can only run 4 fixed actions; nothing real happens unless explicitly enabled. |
| IaC | **Terraform** modules + S3/DynamoDB remote state | Declarative, reviewable plan before apply, locking prevents concurrent applies. |
| Host bootstrap | **EC2 user_data** (cloud-init) | Zero extra tooling; Ansible would add a control node + SSH, which we deliberately avoid. |
| Image registry | **ECR** | EC2 instance role can pull without any stored token; GHCR would need a PAT on each host. |
| CI → AWS auth | **GitHub OIDC → IAM role** | No long-lived AWS keys stored in GitHub at all. |
| Networking | Public subnet, **no NAT gateway**, no VPC endpoints | NAT (~$33/month) and interface endpoints (~$7/month each) are the biggest hidden costs; SGs restrict all inbound instead. |

### 3.1 One ML pipeline for local *and* AWS (normalised metrics)

Locally the "hosts" are containers on one machine, so `node-exporter` would report the same
kernel for both. To keep **one** ML code path we define Prometheus **recording rules** that
produce normalised per-host series, and the ML service queries *only* those:

| Normalised series | AWS source | Local source |
|---|---|---|
| `pmims:cpu_utilisation:ratio` | node-exporter `node_cpu_seconds_total` | cAdvisor `container_cpu_usage_seconds_total` ÷ CPU quota |
| `pmims:memory_utilisation:ratio` | node-exporter `MemAvailable/MemTotal` | cAdvisor working set ÷ container memory limit |
| `pmims:disk_utilisation:ratio` | node-exporter filesystem `/` | node-exporter filesystem of a size-limited per-target volume |
| `pmims:app_up`, `pmims:http_error_ratio`, `pmims:http_latency_p95_seconds` | sample-app `/metrics` | same |

Viva point: *the model never knows whether it is running locally or in the cloud*; only the
recording rules change.

---

## 4. ML design

**Data.** Prometheus `query_range` at 15 s resolution, resampled to 1 min windows. Labels come
from chaos runs: each run writes `{scenario, target, start_ts, failure_ts, stop_ts}` to
`data/labels/*.jsonl`.

**Features** (per host, per minute): current value, rolling mean & std (5/15/30 min), rate of
change (1st difference and slope of a linear fit over 10 min), hour-of-day (sin/cos),
day-of-week, plus app error ratio / latency.

**Models**

| Model | Output metric | Label / target | Evaluation |
|---|---|---|---|
| Isolation Forest (per host) | `pmims_anomaly_score{host}` (0–1, higher = more anomalous) | unsupervised (trained on "normal" windows) | precision/recall vs. chaos windows, false-alarm rate on normal-only data |
| Holt trend forecaster | `pmims_time_to_exhaustion_hours{host,resource="disk|memory"}` | extrapolate to 95 % usage | MAE of predicted vs. actual exhaustion time |
| RandomForest classifier | `pmims_failure_probability{host,failure_type}` | `1` if a failure occurs within the next *H* minutes | precision, recall, F1, false-alarm rate, **lead time** (time between first alert and failure) |

**Horizon.** *H* = 30 min by default (configurable to 60). Chaos scenarios are built to take
20–60 min from start to failure so there is real lead time to measure.

**Validation.** Time-based split (train on earlier runs, test on later runs). No random shuffling:
that would leak future information into training.

**Promotion rule.** A new model is registered in MLflow; it is promoted to the `production`
alias only if its F1 on the hold-out set is ≥ the current production model's F1 **and** its
false-alarm rate is not worse by more than 1 point. Otherwise the run is kept for comparison
but not served.

---

## 5. Alerting design

* Rules live in `monitoring/prometheus/rules/predictive.yml`.
* Examples: `pmims_failure_probability > 0.7 for 2m`, `pmims_time_to_exhaustion_hours < 1 for 2m`,
  `pmims_anomaly_score > 0.8 for 3m`, plus a small set of classic "it already happened" rules
  (target down, disk > 95 %) as a safety net and to measure how much earlier the predictive ones fire.
* Every alert carries `host`, `reason`, `confidence`, `predicted_time`, `suggested_action` and
  `runbook_url` annotations, so both humans (Slack/Telegram) and the remediation service get the context.
* Alertmanager groups by `host, alertname`, waits 30 s, repeats every 1 h, and inhibits the
  predictive alert once the "already happened" alert for the same host is firing.

## 6. Remediation design

| Action (allowlist) | Triggered by | What it does on the target |
|---|---|---|
| `clean_old_logs` | Predicted disk exhaustion | Deletes `*.log` / temp files older than N days in **fixed** directories only |
| `restart_container` | Memory leak / service crash | `docker restart pmims-sample-app` (fixed container name) |
| `scale_out_app` | CPU saturation | Starts one extra replica of the app container (max 1 extra: fixed name; implemented that way to keep the 1 GB targets safe) |
| `notify_only` | Anything else / unknown | Logs and notifies; does nothing on the host |

Safety layers: `DRY_RUN=true` default · unknown alert → `notify_only` · per-host cooldown
(10 min) · max actions per hour · commands are fixed strings, never built from alert text
(prevents command injection) · every decision appended to a JSON audit log and shown in Grafana
via Loki. Locally the executor uses the Docker API instead of SSM; same allowlist.

## 7. Security

* No secrets in git: `.gitignore` written first, `gitleaks` on every commit (staged) and every
  push (full history), plus in CI.
* Secrets only in `.env` (local) and GitHub repository secrets; AWS access via the `pmims` CLI
  profile locally and OIDC in CI.
* Security groups: Grafana `3000` only from `MY_IP_CIDR`; exporters reachable only from the
  monitoring SG; Loki reachable only from target SG; **no port 22 anywhere**.
* IAM least privilege: targets get `AmazonSSMManagedInstanceCore` + ECR read; monitoring server
  additionally gets `ssm:SendCommand` restricted to instances tagged `Project=pmims` and the
  `AWS-RunShellScript` document, plus S3 access to the artefact bucket only.
* Checkov (IaC), hadolint (Dockerfiles) and Trivy (images) in CI.
* EC2: IMDSv2 required, encrypted EBS, S3 bucket private + encrypted + versioned.

## 8. Cost estimate (approximate; exact figures with the Phase 5 `terraform plan`)

On-demand Linux prices, ap-south-1:

| Item | Unit price | 24 × 7 month | Typical demo month (~40 h up) |
|---|---|---|---|
| 2 × t3.micro (targets) | $0.0112/h each | ~$16.4 | ~$0.9 |
| 1 × t3.small (monitoring) | $0.0224/h | ~$16.4 | ~$0.9 |
| 3 × public IPv4 | $0.005/h each | ~$11.0 | ~$0.6 |
| EBS gp3: 2 × 8 GB + 1 × 30 GB | ~$0.09/GB-month | ~$4.2 | ~$0.3 (only while it exists) |
| S3 + DynamoDB + ECR (<1 GB) | — | < $1 | < $0.5 |
| **Total** | | **≈ $49/month** | **≈ $3–4** |

Free-tier credits may cover part of this. The point is that **you only pay while it is up**:
`make destroy` after every demo. No NAT gateway and no interface endpoints by design.

**Confirmed by the Phase 5 `terraform plan` (2026-11-27, 44 resources):** 2 × t3.micro +
1 × t3.small, 3 public IPv4, 8 + 8 + 30 GB gp3 → **≈ $0.066/hour ≈ $48/month 24×7**, i.e.
≈ $0.40–0.55 per 6–8 h working session. Approved by the owner before the first apply.

**t3.small sizing note:** estimated steady-state memory on the monitoring server is
~1.3–1.6 GB (Prometheus ~300 MB, Grafana ~150, Loki ~150, MLflow ~200, ml-service ~400,
Alertmanager + remediation ~100). That fits in 2 GB but tightly, so we add a 2 GB swap file,
container memory limits and short retention (7 days). If we still see OOM kills in Phase 5, the
fix is a t3.medium (+$0.0224/h), and I will ask before changing it.

---

## 9. Phases

| # | Phase | Deliverables | Exit criteria |
|---|---|---|---|
| 0 | Plan | This plan, git repo, `.gitignore`, pre-commit (gitleaks, ruff, terraform fmt, hadolint, hygiene), Makefile, `.env.example`, PROGRESS.md | `pre-commit run --all-files` passes; first commit has no secrets |
| 1 | Local stack | `docker-compose.local.yml`: 2 simulated targets + full monitoring stack, recording rules, provisioned Grafana dashboards | `make local-up`; all Prometheus targets `UP`; dashboards load (checked via API) |
| 2 | Chaos + data | `chaos/` scripts (disk fill, memory leak, CPU spike, service crash) with label files; `make data-gen` | ≥ 2–3 h labelled data in `data/` covering normal + each failure type |
| 3 | ML | EDA + evaluation notebooks, training pipeline, MLflow tracking, ml-service serving `pmims_*` | Precision, recall, F1, false-alarm rate, lead time reported from real runs |
| 4 | Alerting + remediation | Predictive rules, Alertmanager → Slack/Telegram, remediation-service (dry-run) | End-to-end locally: chaos → prediction → alert → remediation log, captured in docs |
| 5 | AWS | Terraform bootstrap + modules + `envs/dev`; `make deploy` | **Plan + cost shown and approved before apply**; E2E repeated on AWS |
| 6 | CI/CD | GitHub repo, PR / main / weekly-retrain workflows, OIDC, secrets | All workflows green |
| 7 | Evaluation | 3 runs × 4 scenarios on AWS | `docs/RESULTS.md` with real lead time, MTTD, MTTR, false alarms + Grafana exports |
| 8 | Documentation | README (< 10 commands), ARCHITECTURE, VIVA_NOTES, RUNBOOK, DEMO | Docs complete; `make destroy` reminder everywhere |

Each phase ends with: tests and checks pass → commit → `docs/PROGRESS.md` updated.

---

## 10. Risks and mitigations

| # | Risk | Impact | Mitigation |
|---|---|---|---|
| R1 | Little labelled data (only a few hours of chaos runs) → overfitting | Inflated metrics | Time-based split, simple models, report confidence honestly, many shorter randomised chaos runs on 2 targets in parallel |
| R2 | Local (container) metrics differ from real EC2 host metrics | Model trained locally under-performs on AWS | Normalised recording rules (§3.1); retrain on AWS data in Phase 7 and in the weekly workflow |
| R3 | Service crashes are sudden → little to predict | Near-zero lead time for that scenario | Crash scenario includes realistic precursors (rising error rate/latency); results report lead time per scenario honestly; anomaly score + fast "target down" rule cover the rest |
| R4 | t3.small runs out of memory | Monitoring stack unstable | Swap, memory limits, retention limits, statsmodels instead of Prophet online; ask before upsizing |
| R5 | Remediation does damage | Data loss / outage | Allowlist, DRY_RUN default, fixed commands, cooldown, audit log, SSM limited by tag |
| R6 | Secret leak | Account compromise | gitleaks pre-commit + pre-push + CI, `.env` only, OIDC instead of keys |
| R7 | AWS bill keeps running after demo | Unexpected cost | `make destroy`, everything tagged `Project=pmims`, no NAT/endpoints, optional AWS Budget alarm |
| R8 | Windows host ↔ Linux tooling friction (CRLF, paths) | Broken scripts | `.gitattributes` forces LF; all tooling runs in WSL Ubuntu / containers / CI |
| R9 | Alert noise (false positives) | Alert fatigue — the very problem we solve | `for: 2m` (2+ evaluations), probability thresholds tuned on validation data, inhibition rules, false-alarm rate measured |
| R10 | Prophet/cmdstan heavy to build in images | Slow CI, big images | Prophet only in notebook/training extra; service image uses statsmodels |

---

## 11. Repository structure (adapted from the brief)

```
infra/                  Terraform: bootstrap/ (state bucket + lock table), modules/, envs/dev/
monitoring/             prometheus/ (config + rules), alertmanager/, grafana/ (provisioning + dashboards), loki/, promtail/
services/ml-service/    FastAPI app, feature engineering, models, training pipeline
services/remediation-service/
services/sample-app/    Python web app with Prometheus metrics + fault hooks
deploy/target/          Compose file + configs that run on each target EC2   ← added (not in the brief)
chaos/                  Fault-injection scripts + label writer
notebooks/              EDA and model evaluation
tests/                  Unit + integration tests
.github/workflows/      PR checks, CD, weekly retrain
docs/                   PLAN, PROGRESS, ARCHITECTURE, RESULTS, VIVA_NOTES, RUNBOOK, DEMO
docker-compose.yml        Monitoring server stack (AWS)
docker-compose.local.yml  Everything on one machine (simulated targets)
Makefile                  Single entry point for every workflow
```

`deploy/target/` is added because the targets run a different, much smaller compose stack than the
monitoring server, and keeping it separate makes the EC2 `user_data` simple.

## 12. Development environment

All commands run from **WSL Ubuntu** (`cd /mnt/d/predict`), which has `make`, Docker,
Terraform, the AWS CLI and `gh`. `make setup` creates `.venv` and installs the
pre-commit hooks (both `pre-commit` and `pre-push` stages).

Docker note: this machine has two Docker engines — Ubuntu's `docker.io` inside WSL and Docker
Desktop. When Docker Desktop is running, its WSL integration takes over `/var/run/docker.sock`,
so the stack runs on Docker Desktop's engine; otherwise on Ubuntu's. Either works, but keep
using the same one, because each engine has its own containers and volumes (Prometheus data).
The Compose/buildx CLI plugins are Ubuntu's packages, linked into `~/.docker/cli-plugins`
so that `docker compose` works in both cases.
cAdvisor runs with `pid: host` and reads Docker's containerd socket through `/proc/1/root/...`,
the engine host's real root. Plain bind mounts would point at the WSL distro instead of the
Docker Desktop VM, so this keeps it working on both engines and on EC2.
