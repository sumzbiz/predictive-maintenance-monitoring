# PMIMS – Architecture

## 1. The idea in one paragraph

Failures rarely appear out of nowhere: a disk fills over minutes, a leak grows, load climbs,
errors and latency rise before a crash. PMIMS collects the metrics of every host, turns them
into **normalised per-host series**, and an ML service learns what those series look like in
the minutes **before** each failure type. Its predictions are exported as ordinary Prometheus
metrics, so the alerting, dashboards and remediation work exactly like classic monitoring –
but they fire **before** the failure instead of after it.

## 2. Components

```mermaid
flowchart LR
    subgraph T["Target host (x2)"]
        APP["sample-app :8000<br/>/metrics, JSON logs, /data"]
        NE["node-exporter :9100"]
        CA["cAdvisor :8080"]
        PT["Promtail"]
    end
    subgraph M["Monitoring server"]
        P["Prometheus<br/>recording + alert rules"]
        AM["Alertmanager"]
        G["Grafana (dashboards as code)"]
        L["Loki"]
        MLF["MLflow (runs, model registry)"]
        ML["ml-service (FastAPI)<br/>features · IsolationForest ·<br/>Holt forecast · RandomForest · drift guard"]
        R["remediation-service<br/>policy · allowlist · DRY_RUN · audit"]
        LG["loadgen"]
    end
    SL["Slack"]
    P -- scrape 15 s --> APP & NE & CA
    PT -- logs --> L
    ML -- "query_range pmims:*" --> P
    P -- "scrape pmims_* predictions" --> ML
    ML -- "load production model" --> MLF
    P -- "predictive + reactive alerts" --> AM
    AM -- notify --> SL
    AM -- webhook --> R
    R -- "Docker API (local) / SSM Run Command (AWS)" --> T
    G --> P & L
    LG -- HTTP traffic --> APP
```

| Component | Role | Key files |
|---|---|---|
| sample-app | the "real" service: request metrics, JSON logs, a data disk, fault-file hook | `services/sample-app/` |
| node-exporter / cAdvisor | host and container metrics | `docker-compose.local.yml`, `deploy/target-up.sh` |
| Prometheus | scraping, **recording rules** (normalisation), **alert rules** | `monitoring/prometheus/` |
| ml-service | pulls 35 min of history every 30 s, builds features, runs 3 models, exports gauges | `services/ml-service/ml_service/` |
| Alertmanager | grouping, inhibition, Slack, remediation webhook | `scripts/render_alertmanager.py`, `monitoring/alertmanager/templates/` |
| remediation-service | decides and (optionally) executes one of 4 allowlisted actions | `services/remediation-service/` |
| control-room (local) | one plain-English page: server instruments, event feed, demo buttons, measured results; reads Prometheus / ml-service / remediation, writes nothing except fixed demo runs | `services/control-room/` |
| Loki + Promtail | logs (app logs, remediation audit) next to the metrics in Grafana | `monitoring/loki/`, `monitoring/promtail/` |
| MLflow | experiment runs, metrics, model registry with a `production` alias | `services/ml-service/train.py` |
| chaos toolkit | gradual faults + labels (ground truth) | `chaos/` |

## 3. One pipeline, two environments: normalised metrics

The ML code must not care whether a "host" is a container on a laptop or an EC2 instance.
Prometheus **recording rules** produce the same series in both environments:

| Series | Local (simulated host = container) | AWS (real EC2 host) |
|---|---|---|
| `pmims:cpu_utilisation:ratio` | cAdvisor CPU ÷ container CPU quota | node-exporter: 1 − idle |
| `pmims:memory_utilisation:ratio` | working set ÷ container memory limit | 1 − MemAvailable ÷ MemTotal |
| `pmims:disk_utilisation:ratio` | the host's 256 MB `/data` volume | the host's 1 GB `/data` filesystem |
| `pmims:oom_events:increase1m` | cAdvisor OOM events | `node_vmstat_oom_kill` |
| `pmims:app_up`, `…http_requests:rate1m`, `…http_error_ratio:rate1m`, `…http_latency_p95:seconds` | the app's `/metrics` (shared rule file) | same |

Same *names* does not mean same *distributions*: a 1 GB EC2 host idles at ~55 % memory, a
256 MB container at ~15 %. The model trained locally therefore gave a 0.75 risk on healthy EC2
hosts, so each environment gets **its own trained model** (`deploy/aws-datagen.sh`) – the
pipeline is shared, the model is not.

## 4. Prediction → alert → remediation

1. **Features** (per host, every 15 s row): value, 5/15-min rolling mean + std, 5/15-min slope
   of the smoothed signal, drop from the 15-min peak (marks a recovery), OOM kills,
   availability, missing-data flag (time-of-day computed, not used yet).
2. **Models** – `pmims_failure_probability{host, failure_type}` (RandomForest, horizon 30 min),
   `pmims_anomaly_score{host}` (IsolationForest per host, trained on normal data only),
   `pmims_time_to_exhaustion_hours{host, resource}` (Holt linear trend, critical level 95 %),
   and the **drift guard** `pmims_ml_drift{host, signal}`: live 35-min median vs the model's
   normal training data, in robust standard deviations (`ml_service/drift.py`).
3. **Alert rules** (`monitoring/prometheus/rules/common/predictive.yml`, unit-tested with
   promtool): `FailurePredicted` (P ≥ 0.5, most likely type as label), `ResourceExhaustionPredicted`
   (< 1 h to 95 %), `AnomalyDetected` (info), `PredictionsStale` (meta). All need their
   condition for **2 minutes = 4 evaluations** (protection against one-off spikes).
   `ModelDriftDetected` (meta): drift > 4 for **30 minutes** (longer than a fault ramp).
4. **Alertmanager** sends every alert to the remediation webhook and warnings/criticals to Slack
   (message: host, reason, confidence, predicted time, suggested action). A reactive alert
   for the same host + failure type **inhibits** the predictive one; `ModelDriftDetected`
   inhibits `FailurePredicted` on that host (the classifier is not trusted where its training
   data does not fit; the trend forecast stays active).
5. **Remediation** maps `failure_type` → action with a fixed table, checks host allowlist,
   cooldown and rate limit, then logs (DRY_RUN) or executes, and audits every decision.

## 5. Deployment views

| | Local | AWS (ap-south-1) |
|---|---|---|
| Hosts | 2 app containers + 2 node-exporters + 1 cAdvisor | 2 × t3.micro (app, node-exporter, cAdvisor, Promtail) |
| Monitoring | same Docker Compose project | 1 × t3.small + 2 GB swap, `docker-compose.yml`, memory limits |
| Target discovery | static | Prometheus EC2 service discovery (tags `Project=pmims`, `Role=target`) |
| Remediation transport | Docker Engine API (socket) | SSM Run Command (`AWS-RunShellScript`, tag-restricted IAM) |
| Chaos transport | `docker exec` / helper container | SSM Run Command → transient systemd unit on the host |
| Images | built locally | ECR, immutable git-SHA tags, scan on push |
| Secrets | `.env` (gitignored) | SSM Parameter Store SecureStrings |
| Provisioning | `make local-up` | Terraform (`infra/`) + `make deploy` (S3 bundle + SSM) |

## 6. Security design

* No SSH anywhere (no key pairs, no port 22); administration through SSM.
* Security groups: Grafana 3000 only from the operator's /32; exporters and the app only from
  the monitoring server's security group; Loki 3100 only from the targets.
* IAM least privilege: targets = SSM core + ECR read + read the deploy bundle; monitoring =
  S3 bucket objects, EC2 describe, `ssm:SendCommand` only with `AWS-RunShellScript` **and** only
  on instances tagged `Project=pmims` + `Role=target`, read `/pmims/*` parameters.
  The human deployer is an IAM user with a policy that limits IAM changes to `pmims-*` names
  (`infra/iam/deployer-scope-policy.json`) – never root keys.
* IMDSv2 only, encrypted EBS, private + encrypted + versioned S3, immutable ECR tags.
* Remediation: fixed commands, never built from alert text; unknown hosts refused; DRY_RUN
  default; cooldown and rate limit; append-only audit log.
* Secrets: gitleaks on every commit and push; `*_file` secrets in Alertmanager; nothing printed.
* Checkov on Terraform (186 passed, 17 skips each with a written reason), hadolint on
  Dockerfiles, promtool/amtool on the monitoring configuration.
* Supply chain: Trivy blocks images with fixable CRITICAL/HIGH CVEs (it caught linux-pam
  CVE-2025-6020 in the base image on the first GitHub run); the Trivy action is pinned to a
  commit SHA, not a tag.

## 7. CI/CD

```mermaid
flowchart LR
  push[push / PR] --> ci[ci.yml: lint · gitleaks · pytest · promtool · build+Trivy · Checkov]
  ci -- green on main + AWS_DEPLOY=true --> cd[cd.yml]
  cd -- OIDC token --> role[IAM role pmims-github-actions<br/>only this repo, main / env dev]
  role --> ecr[ECR: images tagged by git SHA]
  role --> ssm[SSM Run Command: deploy on the hosts]
  ssm --> smoke[smoke test]
  cron[Mondays 02:30 UTC] --> rt[retrain.yml: train on the server → promote only if better]
```

GitHub never holds AWS keys: the workflow exchanges its OIDC token for short-lived credentials
of a role whose trust policy accepts only this repository's `main` branch / `dev` environment
(`infra/modules/github_oidc`). The role exists only while the environment is up; `make cd-enable`
and `make cd-disable` flip the repository variable `AWS_DEPLOY` that gates CD and retraining.
