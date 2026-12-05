# PMIMS – Predictive Maintenance & Infrastructure Monitoring System

PMIMS watches the **CLIENS website** and predicts its failures (memory leak, CPU overload,
full disk) **before** they happen. Its alerts carry a **reason, confidence, predicted time and
suggested action**, and it runs **safe**, allowlisted automatic fixes: dry-run by default,
live only on hosts the owner approved.

Two hosts, both CLIENS:

| Host | What | Failure tests? |
| --- | --- | --- |
| `cliens` | the live site on AWS EC2 (t3.small), watched through **one SSM tunnel**: no port opened | **never**: only watched |
| `cliens-local` | an always-on **production copy** of the same site on this PC, sized like the t3.small | yes: every test runs here |

```
CLIENS live site ──SSM tunnel──┐
CLIENS copy (this PC) ─────────┼─► Prometheus ─► ML service (IsolationForest · Holt forecast · RandomForest)
outside checks (blackbox) ─────┘        ▲              │ pmims_failure_probability / _anomaly_score / _time_to_exhaustion_hours
                                        └──────────────┘
                     predictive + classic rules (for: 1-2 min) ─► Alertmanager ─► Slack / Telegram
                                                                       └─► remediation service
                                         (allowlist · per-host dry-run · cooldown · audit log; SSM for the
                                          live site, Docker for the copy)
```

**Result (model v4, CLIENS test copy, cross-validated):** the AI warned before **6 / 6**
build-up failures, a median **10.9 min** early (memory leaks 10.5 min, CPU overloads 11.4 min);
the classic threshold alarms never went off in these tests. On the live site: 1 false alarm in
4.7 h. End to end on the copy, a memory leak was **prevented** by an automatic API restart.
Details: [docs/RESULTS.md](docs/RESULTS.md) section 7.

## Quick start (needs Docker, make, the `pmims` AWS profile, Linux/macOS/WSL)

```bash
make setup            # .venv, pre-commit hooks, .env from .env.example (fill it in)
make up               # 12 h AWS session, the CLIENS copy, the whole monitoring stack
make status           # scrape health, signals, predictions; every Grafana panel checked
make chaos SCENARIO=memory_leak     # a failure test on the copy (never on the live site)
make e2e SCENARIO=web_down RAMP=1   # test -> alert -> automatic fix -> recovery, with a report
```

Open **Mission Control** at <http://localhost:8090>. It fits on one screen and looks like a
hospital patient monitor: one screen for the live site and one for the test copy, each with its
chance of failure and live CPU, memory and disk waveforms of the last 30 minutes, an alarm bar
that lights amber for a warning and flashes red when the site is down, a countdown to full
memory or disk, and an **Open website** button for the site itself. Beside them: the mission log in plain English, the latest incident with T+
times (fault → AI warning → automatic fix → outcome) and a test console that runs failure tests
on the copy. Tabs for the measured results, incident history and "The AI". Day mode (ECG
paper, for projectors), large text and a guided tour.

The look is a **failure forecast**: PMIMS works like a weather service for websites. The live
view is a 3D map (three.js, kept in the repository so it works offline): each site is a lit city
on an island; a cloud builds over it as its chance of failure rises, a warning brings rain, and
an outage brings lightning and a blackout. The AI stands in the middle as a radar whose sweep
lights each site's radar echo in the risk colour. Forecast cards beside the map carry the
numbers and an **Open website** button. Behind every tab lies a living weather map (isobars and
wind) that pans to another region when you switch tab. Day mode shows the map in daylight. Drag to turn the map; the **3D view**
button in the bottom bar switches to the flat monitors (computers without 3D get those
automatically).

Engineers: Grafana at <http://localhost:3000> (user `admin`, password from `.env`) →
**CLIENS website**, **PMIMS - Predictions & Remediation**.

The session credentials last 12 hours: `make up` (or `make creds`) renews them.

## Deploying CLIENS on AWS (its own Terraform, ap-south-1)

```bash
make plan             # terraform plan for the site (Cliens-main/infra/aws)
make apply            # asks for confirmation - PAID resources
make deploy           # build + deploy the site via S3 + SSM (no SSH), then outside smoke test
make destroy          # asks for confirmation - the live site goes offline
```

## The AI keeps learning

`make retrain` exports the last week of both CLIENS hosts from Prometheus, retrains, logs the
run in MLflow and **promotes the new model only if it beats production**. `make retrain-task`
installs a weekly Windows task that runs it every Sunday (or as soon as the PC is awake
afterwards). Its log is in `data/logs/retrain.log`.

## CI (GitHub Actions)

`ci.yml` on every push / PR: pre-commit (ruff, hadolint, gitleaks + full-history scan),
pytest + coverage, promtool/amtool + alert-rule unit tests, docker build + Trivy (fails on
fixable CRITICAL/HIGH). The site's Terraform is checked in CLIENS's own repository. Deploying is a local, confirmed step
(`make deploy`): the site's credentials never leave this PC.

## Documentation

| Document | Content |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | components, data flow, the two hosts, security |
| [docs/CLIENS.md](docs/CLIENS.md) | how PMIMS watches CLIENS: SSM tunnel, safety model, decisions, measured results |
| [docs/RESULTS.md](docs/RESULTS.md) | measured results (only numbers from real runs) |
| [docs/VIVA_NOTES.md](docs/VIVA_NOTES.md) | why each tool, examiner questions + answers, limitations, future work |
| [docs/RUNBOOK.md](docs/RUNBOOK.md) | operating, troubleshooting, costs, secrets |
| [docs/DEMO.md](docs/DEMO.md) | 5-minute live demo script |
| [docs/PLAN.md](docs/PLAN.md) · [docs/PROGRESS.md](docs/PROGRESS.md) | original plan, phase log with problems and root causes |

History: PMIMS was first built and evaluated on a simulated lab (two sample servers, locally
and on its own EC2 instances). That lab was removed on 2026-12-05; its code is kept at the git tag
`lab-final`, and its results stay in RESULTS.md sections 1-6.

## Repository layout

```
chaos/          fault agent (runs inside the copy's API), test runner, dataset generator + exporter
services/       ml-service (features, models, training, FastAPI) · remediation-service ·
                control-room (Mission Control) · cliens-tunnel (SSM port forwarding)
monitoring/     Prometheus config + rules (+ promtool tests) · blackbox · Alertmanager templates ·
                Grafana dashboards-as-code · Loki · Promtail
infra/          iam (the deployer's least-privilege policy)
scripts/        status checks, e2e, training + weekly retrain, credentials, Alertmanager renderer
notebooks/      EDA + model evaluation (generated by notebooks/build_notebooks.py)
tests/          unit tests (pytest) for every service, the chaos toolkit, the ML pipeline and the configs
Cliens-main/    the CLIENS website itself (its own repository and Terraform)
```

`make help` lists every workflow. Safety: remediation is **dry-run by default**, live only on
the hosts listed in `.env` (`CLIENS_LIVE_HOSTS`), and only actions from the allowlist; secrets
live only in `.env` and `~/.config/pmims/`, and gitleaks runs on every commit and push.
