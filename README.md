# PMIMS: Predictive Maintenance & Infrastructure Monitoring

**A weather forecast for websites.** PMIMS watches a real website, predicts its failures
(memory leaks, CPU overloads, a filling disk) a median of **11 minutes before they happen**,
warns with the reason and confidence, and fixes the problem automatically and safely, before a visitor notices.

[![CI](https://github.com/sumzbiz/predictive-maintenance-monitoring/actions/workflows/ci.yml/badge.svg)](https://github.com/sumzbiz/predictive-maintenance-monitoring/actions/workflows/ci.yml)

![Mission Control: the live forecast map. Each website is a city on an island; clouds build over it as its chance of failure rises, and the AI stands in the middle as a radar.](docs/img/control-room-night.jpg)

<sub>Mission Control at night: each website is a city, its cloud grows with the AI's chance of
failure, and the AI is the radar in the middle. Day mode shows the same map in daylight
([screenshot](docs/img/control-room-day.jpg)).</sub>

## The problem

Servers rarely fail out of nowhere. A memory leak grows, load climbs and a disk fills for
minutes before the crash. Classic monitoring uses fixed thresholds ("alert at 90 % memory"),
so it is noisy and usually fires **after** users are already affected.

PMIMS learns what the minutes **before** each kind of failure look like and raises the alarm
while there is still time to act.

## Results

These are measured on the [CLIENS](docs/CLIENS.md) website, a real FastAPI + PostGIS + React
site on AWS. Every number comes from an actual run ([docs/RESULTS.md](docs/RESULTS.md), section 7).

| | PMIMS (AI) | Classic threshold alarms |
| --- | --- | --- |
| Build-up failures predicted in advance | **6 / 6** | 0 / 6 |
| Median warning before the failure | **10.9 min** (memory leaks 10.5, CPU overloads 11.4) | never fired before the failure |
| Accuracy (F1, unseen data, cross-validated) | **0.912** | – |
| False alarms on the live site | **1 in 4.7 hours** | – |
| Memory leak, end to end | warned after 3.9 min, API restarted 29 s later: **failure prevented** | – |
| CPU overload (runaway job), end to end | warned after 3.9 min, API restarted 35 s later: **failure prevented** | – |
| Fair test on 6 failure tests the model never saw (incl. 2 slow databases, a new type) | **6 / 6** warned, median **10.2 min** ahead, F1 0.900 | – |
| Sudden API crash, end to end | detected in 2.0 min, restarted automatically, 2 min 50 s down | the API-down alarm, 2.0 min after the crash |

Failures are only ever caused on purpose on a **production copy** of the site, never on the
live one. The live site supplies the "normal" data and is where false alarms are counted.

## Architecture

![PMIMS architecture: the CLIENS live site (AWS) and its production copy are scraped by Prometheus; the ML service predicts failures and exports them as metrics; Alertmanager warns on Slack or Telegram and calls the remediation service, which fixes the sites through SSM or the Docker API.](docs/img/architecture.svg)

1. **Watch.** Two hosts run the same CLIENS site: the live one on an AWS EC2 t3.small, and a
   production copy on a PC, capped to the same size. The live site is reached through **one
   AWS SSM tunnel**, so no inbound port is opened.
2. **Collect.** Prometheus scrapes both hosts every 15 s. Recording rules turn an EC2 server
   and a Docker copy into the **same normalised series**, so one model serves both.
3. **Predict.** Every 30 s the ML service reads 35 minutes of history, builds features
   (rolling means, slopes, drop from peak) and runs:
   - a **RandomForest** classifier: the chance of each failure type in the next 30 minutes;
   - an **IsolationForest** per host: an anomaly score;
   - a **Holt linear trend**: the time until memory or disk runs out;
   - a **drift guard** that holds back the AI's alerts when a host no longer looks like the
     data the model was trained on.

   The predictions go back into Prometheus as ordinary metrics (`pmims_failure_probability`,
   `pmims_anomaly_score`, `pmims_time_to_exhaustion_hours`). MLflow tracks every model, and a
   weekly retrain promotes a new model **only if it beats the one in production**.
4. **Warn and fix.**
   - Alert rules on the *predicted* metrics must hold for 2 minutes before they fire, which
     cuts false alarms.
   - Alertmanager sends the host, reason, confidence, predicted time and suggested action to
     Slack or Telegram, and calls the remediation service.
   - The remediation service runs one action from a fixed allowlist, through SSM Run Command
     on the live site or the Docker API on the copy.
5. **See and audit.** Mission Control shows the whole story in plain English. Grafana is there
   for engineers, and Loki keeps the logs and the audit trail of every automatic action.

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Safety by design

- **Dry-run by default.** The remediation service only logs what it would do. It acts for
  real only on hosts the owner lists in `.env`.
- **A person approves live fixes.** A real fix for the live site waits in Mission Control
  (reason, confidence, 15-minute countdown) and Slack is told. Approve runs it; reject or
  silence drops it. The test copy repairs itself.
- **Allowlist only.** It has four fixed actions (restart the API, restart the web server, clean
  old logs, notify) with a cooldown and an hourly limit. It never runs arbitrary commands. A CPU
  overload is restarted only when visitors are not causing it.
- **The monitoring is monitored.** An always-firing heartbeat goes to an outside check, which
  alarms when PMIMS falls silent (a dead man's switch).
- **No open ports, no SSH.** The live site is watched and fixed through AWS SSM only, with a
  least-privilege IAM policy (`infra/iam/`).
- **Failure tests never touch the live site.** The chaos toolkit runs on the copy only.
- **No secrets in git.** Secrets live in `.env` and are gitignored. gitleaks scans every
  commit, every push and the full history in CI.

## Mission Control

A single page at <http://localhost:8090>, designed so that someone who is not an engineer can
follow a live demo.

- **Forecast map (three.js, works offline).**
  - Each site is a city, and its cloud grows and darkens with the chance of failure.
  - A warning brings rain; an outage brings lightning and a blackout.
  - The AI is a radar whose sweep lights each site in the risk colour.
- **Forecast cards** show each site's chance of failure, the last 30 minutes of risk, CPU,
  memory and disk, and a countdown to a full memory or disk.
- **Around the map:**
  - a mission log in plain English;
  - the latest incident as a timeline (fault → AI warning → automatic fix → outcome);
  - a test console that runs failure tests on the copy.
- **Tabs** for the measured results, the incident history and how the AI works.
- **Display options:** day and night modes, a flat-monitor view (used automatically when the
  browser has no 3D), large text, a guided tour and reduced-motion support.

## Tech stack

| Layer | Tools |
| --- | --- |
| Monitored site | CLIENS: FastAPI, PostGIS, React, Caddy on AWS EC2 (Terraform, ap-south-1) |
| Metrics and logs | Prometheus, node-exporter, cAdvisor, blackbox exporter, Loki, Promtail, Grafana (dashboards as code) |
| Machine learning | Python 3.12, scikit-learn (RandomForest, IsolationForest), statsmodels (Holt), MLflow |
| Alerting and remediation | Alertmanager, Slack / Telegram, FastAPI, AWS SSM Run Command, Docker API |
| Front end | Plain HTML, CSS and JavaScript, three.js (vendored), no build step |
| Quality | pytest (150 tests), ruff, hadolint, promtool rule tests, Trivy, gitleaks, GitHub Actions |

## Quick start

You need Docker, `make`, Linux, macOS or WSL, an AWS CLI profile named `pmims` with SSM
access, and the CLIENS site checked out in `Cliens-main/` (it is a separate repository).

```bash
make setup                          # virtualenv, git hooks, .env from .env.example (fill it in)
make up                             # AWS session, the CLIENS copy, the whole monitoring stack
make status                         # scrape health, signals and predictions for both hosts
make chaos SCENARIO=memory_leak     # one failure test on the copy (never the live site)
make e2e SCENARIO=web_down RAMP=1   # test → alert → automatic fix → recovery, with a report
```

Then open:
- **Mission Control** at <http://localhost:8090>;
- **Grafana** at <http://localhost:3000> (user `admin`, password from `.env`);
- **MLflow** at <http://localhost:5000>.

The AWS session lasts 12 hours, and `make up` or `make creds` renews it.

<details>
<summary>All commands</summary>

| Command | What it does |
| --- | --- |
| `make check` | everything CI runs: lint, tests, config validation, full-history secret scan |
| `make retrain` | export the last week of data, retrain, promote only if it wins on data neither model has seen |
| `make retrain-task` | install a Windows task that retrains weekly, or sooner when drift persists |
| `make data-gen HOURS=3` | hours of labelled failure tests on the copy, in the background |
| `make plan` / `make apply` | Terraform for the CLIENS site (`apply` asks first: paid resources) |
| `make deploy` | build and deploy CLIENS through S3 + SSM (no SSH), then a smoke test |
| `make destroy` | tear the CLIENS site down on AWS (asks first) |
| `make help` | every workflow |

</details>

## CI

GitHub Actions (`.github/workflows/ci.yml`) runs on every push and pull request:
- pre-commit (ruff, hadolint, gitleaks, including a full-history scan);
- pytest with coverage;
- promtool and amtool checks, plus alert-rule unit tests;
- a Docker build of every service, with a Trivy scan that fails on fixable critical or high
  vulnerabilities.

Deploying is a local, confirmed step, so the site's credentials never leave the owner's machine.

## Repository layout

```
services/      ml-service (features, models, training, API) · remediation-service ·
               control-room (Mission Control) · cliens-tunnel (SSM port forwarding)
monitoring/    Prometheus config, rules and rule tests · Alertmanager templates · blackbox ·
               Grafana dashboards as code · Loki · Promtail
chaos/         failure-test agent and runner, dataset generator and exporter
scripts/       status checks, end-to-end test, training and weekly retrain, credentials
notebooks/     exploratory analysis and model evaluation
infra/         least-privilege IAM policy for the deployer
tests/         unit tests for every service, the chaos toolkit, the ML pipeline and the configs
docs/          architecture, results, runbook, demo script, design notes
```

## Documentation

| Document | Contents |
| --- | --- |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | components, data flow, normalisation, alert rules, security |
| [RESULTS.md](docs/RESULTS.md) | every measured result, with its source data |
| [CLIENS.md](docs/CLIENS.md) | how PMIMS watches a real website safely |
| [RUNBOOK.md](docs/RUNBOOK.md) | operating, troubleshooting, costs, secrets |
| [DEMO.md](docs/DEMO.md) | a 5-minute live demo script |
| [VIVA_NOTES.md](docs/VIVA_NOTES.md) | why each tool was chosen, limitations, future work |
| [PLAN.md](docs/PLAN.md) · [PROGRESS.md](docs/PROGRESS.md) | the original plan, and a log of each phase with problems and root causes |

PMIMS was first built and evaluated on a simulated lab of two sample servers, locally and on
its own EC2 instances. That lab is kept at the git tag `lab-final`, and its results are in
RESULTS.md sections 1–6.

## Author

**Suman N**: [LinkedIn](https://in.linkedin.com/in/sumannagaraj) · [AWS Builder Center](https://builder.aws.com/community/@suman66)
