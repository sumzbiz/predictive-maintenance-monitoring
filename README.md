# PMIMS – Predictive Maintenance & Infrastructure Monitoring System

Predict server failures (disk full, memory leak, CPU saturation, crashed service) **before**
they happen, alert early with **reason + confidence + predicted time + suggested action**, and
run **safe**, allowlisted, dry-run-by-default remediation.

```
metrics (Prometheus) ─► ML service (features → IsolationForest · Holt forecast · RandomForest)
        ▲                     │  pmims_failure_probability / _anomaly_score / _time_to_exhaustion_hours
        │                     ▼
  targets (app,          Prometheus predictive rules (for: 2m) ─► Alertmanager ─► Slack
  node-exporter,                                                        └─► remediation service
  cAdvisor, Promtail)                                     (allowlist · DRY_RUN · cooldown · audit log)
```

**Result (local simulation, 8 failure episodes, grouped cross-validation):** the model warned
before **8 / 8** failures with a median **13.3 min** lead time; the classic threshold alerts
fired **after** every failure (median −0.6 min).
**On AWS (2 × EC2, 12 failure episodes, model retrained on AWS data):** **12 / 12** failures
warned before they happened, median **12.2 min** lead (classic: −0.8 min), F1 0.96; on 15.5 h of
healthy operation afterwards, 0 predictive alerts fired. Details: [docs/RESULTS.md](docs/RESULTS.md).

## Quick start – local (≈ 10 minutes, needs Docker + make, Linux/macOS/WSL)

```bash
git clone <this repo> pmims && cd pmims
make setup            # .venv, pre-commit hooks, .env from .env.example
make local-up         # whole system: 2 simulated hosts + monitoring + ML + remediation
make local-status     # verify: targets UP, series present, dashboards load
make e2e-local        # chaos -> prediction -> alert -> remediation log -> recovery
```

Open **Mission Control** at <http://localhost:8090>: a launch-control style page that fits on
one screen - each server's chance of failure on a status board (NOMINAL / CAUTION / FAILURE),
a live "disk full in 09:12" countdown, the mission log in plain English, the latest incident
with T+ times (fault start → AI warning → auto-fix → outcome, compared with the old-style
alarm) and a test console to cause a failure on purpose. Tabs for the measured results,
incident history and "The AI". No login. Day / Night mode, large text for projectors and a
guided tour ("Show me around").

Engineers: Grafana at <http://localhost:3000> (user `admin`, password from `.env`) →
**PMIMS - Predictions & Remediation**.

A model is needed for the ML predictions: `make data-gen HOURS=3` (labelled chaos data, runs in
the background) then `make train`. Notifications: put `SLACK_WEBHOOK_URL` in `.env`.

## Quick start – AWS (ap-south-1)

```bash
aws configure --profile pmims     # an IAM user, never root keys (see docs/RUNBOOK.md)
make tf-bootstrap                 # remote state bucket + lock table (asks for confirmation)
make plan && make apply           # 3 EC2 instances etc. (~$0.066/h) – asks for confirmation
make deploy && make smoke         # images -> ECR, stack via SSM, health check
make destroy                      # ⚠️ ALWAYS after a demo – billing runs while it is up
```

## CI/CD (GitHub Actions)

| Workflow | When | What |
|---|---|---|
| `ci.yml` | every push / PR | pre-commit (ruff, hadolint, terraform fmt, gitleaks + full-history scan), pytest + coverage, promtool/amtool + alert-rule unit tests, docker build + Trivy (fails on fixable CRITICAL/HIGH), terraform validate + Checkov |
| `cd.yml` | after green CI on `main` | OIDC → IAM role (no AWS keys in GitHub) → images to ECR → deploy via SSM → smoke test |
| `retrain.yml` | Mondays 08:00 IST | retrain on the server, promote only if better than production (MLflow) |

CD and retrain run only while AWS is up: `make cd-enable` after `make deploy`; `make destroy`
switches them off again (`AWS_DEPLOY=false`).

## Watching a real website (CLIENS)

PMIMS also watches the deployed CLIENS website on AWS through one SSM tunnel - no open port,
12-hour session credentials, the live site always in dry-run until its owner approves fixes.
Failure tests run only on a local copy of the site. Details and measured results:
[docs/CLIENS.md](docs/CLIENS.md).

```bash
make cliens-up        # needs the local stack (make local-up) and the CLIENS deployment
make cliens-status    # scrape health, signals and predictions for the site
make cliens-down      # back to plain PMIMS
```

## Documentation

| Document | Content |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | components, data flow, local vs AWS, security |
| [docs/RESULTS.md](docs/RESULTS.md) | measured results (only numbers from real runs) |
| [docs/VIVA_NOTES.md](docs/VIVA_NOTES.md) | why each tool, examiner questions + answers, limitations, future work |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | operating, troubleshooting, costs, secrets |
| [docs/DEMO.md](docs/DEMO.md) | 5-minute live demo script |
| [docs/PLAN.md](docs/PLAN.md) · [docs/PROGRESS.md](docs/PROGRESS.md) | original plan, phase log with problems and root causes |
| [docs/CLIENS.md](docs/CLIENS.md) | PMIMS on a real website (CLIENS on AWS): SSM tunnel, safety model, measured results |

## Repository layout

```
chaos/          fault agent (runs on a target), episode runner, dataset generator + exporter
services/       sample-app · ml-service (features, models, training, FastAPI) · remediation-service · loadgen
monitoring/     Prometheus config + rules (+ promtool tests) · Alertmanager templates · Grafana dashboards-as-code · Loki · Promtail
infra/          Terraform: bootstrap (state) · modules (network, compute, monitoring, artifacts) · envs/dev · iam
deploy/         scripts that run ON the EC2 hosts (via SSM)
scripts/        deploy, smoke, e2e, health check, Alertmanager config renderer, keep-awake
notebooks/      EDA + model evaluation (generated by notebooks/build_notebooks.py)
tests/          unit tests (pytest) for every service, the chaos toolkit, the ML pipeline and the configs
```

`make help` lists every workflow. Safety: remediation is **DRY_RUN by default**, secrets live only
in `.env` / SSM Parameter Store, gitleaks runs on every commit and push.
