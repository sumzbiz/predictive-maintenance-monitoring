# PMIMS – Runbook

Operating PMIMS (which watches the CLIENS website) and what to do when something goes wrong.
Every problem listed here actually happened during the project (details in PROGRESS.md and
CLIENS.md).

## 1. Everyday commands

| Goal | Command |
|---|---|
| Start everything (12 h AWS session, the CLIENS copy, the monitoring stack) | `make up` |
| Renew the 12-hour AWS session only | `make creds` |
| Stop the monitoring (data kept) / stop the copy | `make down` / `make copy-down` |
| Health check (scrape targets, signals, predictions, every Grafana panel) | `make status` |
| One failure test on the copy | `make chaos SCENARIO=memory_leak RAMP=10` (`cpu_spike`, `service_crash`, `web_down`) |
| End-to-end test with a report | `make e2e SCENARIO=memory_leak RAMP=15` · sudden ones: `make e2e SCENARIO=web_down RAMP=1` |
| Labelled tests in the background | `make data-gen HOURS=3` · stop cleanly: `make data-gen-stop` |
| Export all labelled CLIENS data | `make export-data` |
| Train a candidate (no promotion) | `make train` (MLflow at <http://localhost:5000>) |
| Retrain on the last week, promote only if better | `make retrain` (log: `data/logs/retrain.log`) |
| Weekly retrain task on / off | `make retrain-task` / `make retrain-task-remove` |
| All checks CI runs | `make check` |
| The live site on AWS | `make plan` → `make apply` → `make deploy` (`make smoke` checks it) · remove: `make destroy` |

Pages: Control Room <http://localhost:8090> · Grafana <http://localhost:3000> · Prometheus
<http://localhost:9090> · Alertmanager <http://localhost:9093> · MLflow <http://localhost:5000>.

## 2. Secrets – where they live (never in git)

| Secret | Where |
|---|---|
| Slack webhook / Telegram bot token | `.env` → rendered into `monitoring/alertmanager/generated/secrets/` (gitignored) by `make up` |
| Grafana admin password | `.env` (re-applied at every Grafana start) |
| AWS | `~/.aws/credentials` profile `pmims` (IAM user `pmims-deployer`, never root keys) → 12-hour session credentials in `~/.config/pmims/cliens-aws.env` (mode 600) for the tunnel and the fixes |
| CLIENS's own secrets (database password, API keys) | `Cliens-main/.env` and its `credentials/` - PMIMS never reads them |

⚠️ `.env.example` is committed: put real values only in `.env`. gitleaks (pre-commit + pre-push)
blocks commits that contain secrets.

## 3. The live site (AWS)

* **Cost:** one t3.small, 20 GB gp3 and an Elastic IP, about $18-22/month while it runs.
  `make destroy` removes it (asks you to type `destroy`). The monitoring on this PC is free.
* **No SSH.** A shell on the instance: AWS console → EC2 → *Connect* → *Session Manager*.
  The fixes use SSM Run Command with fixed commands (`services/remediation-service/.../executors.py`).
* **Automatic fixes are live** for the site since its owner's approval (2026-12-02) and for the
  copy (2026-12-05): `.env` `CLIENS_LIVE_HOSTS=cliens,cliens-local`. Back to dry-run: remove a
  host there (or put it in `CLIENS_FORCE_DRY_RUN_HOSTS`, which always wins) and `make up`.
  Allowlisted actions only: `restart_container` (the API), `restart_web` (Caddy),
  `clean_old_logs` (unused images, build cache, oversized container logs; live site only),
  `notify_only`. 10-minute cooldown per host and action, at most 6 actions per hour.
* **Never test on the live site.** The chaos tools refuse every target except `cliens-local`.

## 4. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Everything on the live site's board is grey / "no data", its AI risk too; `cliens-tunnel` logs "no running CLIENS instance found" | the 12-hour session credentials expired (or the instance is stopped). Without fresh data (2 min) the ML service makes no predictions for the site, on purpose: warnings made without data were false (2 Dec, RESULTS §7.2) | `make creds` (or `make up`); predictions return with the data |
| After the PC slept, Prometheus/Loki/remediation/Control Room are "Exited (127/128)": nothing watches the site | Docker Desktop restarted the containers before its WSL bind-mount bridge was ready; single-file mounts fail with "not a directory" (happened 2026-12-02: 4 h 45 min unwatched) | `make up`. Config is now mounted as directories, which survive this; the Docker socket is still a file mount (remediation, Control Room) |
| The test copy's board shows the API down | the copy is stopped (e.g. after a reboot) | `make up` (or `make copy-up`): starts the stopped containers and re-applies the t3.small cap |
| A failure test never reaches its failure | the copy's API is not capped (it can then use the whole PC) | `make copy-up` re-applies the cap; `chaos/run.py` applies it before every test too |
| A test does not start: "another test is still running" | one test at a time on the copy, whichever tool started the other one (`make e2e`, data generation, the Control Room). A test whose process was killed counts only until its planned end | wait; `.venv/bin/python chaos/run.py --scenario web_down --check` names the running test (from `data/labels/*.jsonl`) |
| The Control Room was restarted or rebuilt during one of its tests | the test's process runs inside the Control Room container and dies with it: its fault stays. Leak and CPU agents stop themselves after their time limit; a stopped web server or API stays down until the automatic fix (happened 4 Dec: `restart_web` repaired it) | `make copy-up` starts stopped copy containers. Before restarting the Control Room: `chaos/run.py --check` |
| `make` (or Python) fails with `getcwd: No such file or directory` | Docker Desktop re-mounts `/mnt/d` inside WSL the first time it bind-mounts a new path; running processes lose their directory | fixed in the Makefile (`IN_REPO`); in a shell, `cd /mnt/d/predict` again |
| `docker compose: unknown flag --env-file` in WSL | Docker Desktop's CLI plugin links are broken when Desktop is not running | start Docker Desktop, or install Ubuntu's `docker-compose-v2` |
| Slack: `500 messages_tab_disabled` | the webhook posts into the Slack app's Messages tab, which is disabled | enable it (App Home) or create the webhook for a channel; then `make up` |
| Alertmanager: `lookup hooks.slack.com: no such host` | intermittent DNS inside Docker | transient; Alertmanager retries automatically |
| Grafana login fails with the password from `.env` | Grafana keeps the password from its first start | fixed: it is re-applied at every start |
| A host shows "still learning" and no AI risk | the loaded model has no training data for that host (`ModelNotTrainedForHost`) | `make retrain` once there is data for it (both CLIENS hosts are in model v4) |
| `ModelDriftDetected` fires | the host's normal data no longer looks like the model's training data (e.g. after a site update) | `FailurePredicted` is suppressed for that host; `make retrain` |
| The weekly retrain did nothing | the PC was off/asleep and Docker or the stack was not running when the task caught up | `data/logs/retrain.log` says so; `make up`, then `make retrain` |
| A freshly built PMIMS service fails every request: `TypeError: get_logger() takes 1 positional argument` | `opentelemetry-api` 1.46 (pulled in by FastAPI, unpinned) breaks FastAPI 0.165's built-in telemetry (4 Dec) | pinned `opentelemetry-api==1.45.2` in the services' `requirements.txt`; rebuild the service |
| `ruff` fails on `notebooks/*.ipynb` | generated notebook code | excluded (`force-exclude`); regenerate with `make notebooks` |
| CI: Trivy fails with HIGH findings in `debian` packages | a CVE was fixed in Debian after the base image was built | the Dockerfiles run `apt-get upgrade` (`SECURITY_REFRESH` build arg); re-run CI |
| `gh` says the token is invalid | expired login | `gh auth login -h github.com` |

## 5. Weekly retraining

`make retrain-task` registers the Windows task **PMIMS-weekly-retrain** (Sundays 11:00, for the
logged-in user, no stored password). If the PC is asleep or off then, it runs as soon as possible
afterwards. It calls `make retrain` in WSL: export the last 7 days of both CLIENS hosts,
retrain on all data, log the run in MLflow, promote **only if it beats production** (overall
F1). The ML service picks up a promoted model within 5 minutes. Check it in Task Scheduler,
in MLflow (experiment runs) and in `data/logs/retrain.log`.

## 6. Cleaning up

* `make destroy`: the live CLIENS site and its AWS resources (asks you to type `destroy`).
* `make destroy-bootstrap`: the old PMIMS Terraform state bucket and lock table (left from the
  removed PMIMS AWS environment; free-tier sized).
* SSM parameters `/pmims/*` (two, from the removed PMIMS environment) are not managed by
  Terraform: delete them in the console (Systems Manager → Parameter Store) when the project
  is over.
* IAM user `pmims-deployer` and policy `PMIMSDeployerScope` were created once with the root
  account; delete them in the IAM console when the project is over.
