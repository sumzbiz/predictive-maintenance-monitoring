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
| Heartbeat URL (dead man's switch) | `.env` `HEARTBEAT_URL` → `monitoring/alertmanager/generated/secrets/heartbeat_url` (gitignored) |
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
| Everything on the live site's board is grey / "no data", its AI risk too; `cliens-tunnel` logs "no running CLIENS instance found" | the 12-hour session credentials expired (or the instance is stopped). Without fresh data (2 min) the ML service makes no predictions for the site, on purpose: warnings made without data were false (2 Dec, RESULTS §7.2) | `make creds` (or `make up`): it renews the credentials **and recreates** the tunnel and the remediation service, which read them only at creation (fixes waiting for approval are dropped; the alert asks again); predictions return with the data |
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
| The heartbeat service (healthchecks.io) says PMIMS is silent | the PC slept/is off, or Prometheus → Alertmanager → internet broke somewhere; the `Watchdog` pings stopped | `make up`; then `docker ps` and the Alertmanager page: `Watchdog` must be firing with receiver `heartbeat` |
| An approval card waits in Mission Control (Slack: "PMIMS needs your approval") | a real fix for the live site is ready and waits for a person (15 min) | read the reason; **Approve** runs it, **Reject** drops it; doing nothing lets it expire. All three are audited (`/actions`) |
| A CPU warning on a host, but no restart: "the load comes from visitors" | the request rate is more than double its usual level: a traffic surge, which a restart would not fix | watch it; scale the site by hand if it lasts (the API is one worker by design) |
| `ModelDriftPersistent` fires | the data has differed from the training data for 6 hours | nothing to do: `make retrain-when-due` (task, every 3 h) retrains; the result is promoted only if it wins the fair test |
| `ModelDriftDetected` fires | the host's normal data no longer looks like the model's training data (e.g. after a site update) | `FailurePredicted` is suppressed for that host; `make retrain` |
| The weekly retrain did nothing | the PC was off/asleep and Docker or the stack was not running when the task caught up | `data/logs/retrain.log` says so; `make up`, then `make retrain` |
| A retrain ran but kept production: "not enough unseen data since production was trained" | the fair test needs 3 new failure tests and 2 h of new normal data after production's training | `make copy-fixes-pause`, `make data-gen HOURS=6`, when it is done `make copy-fixes-resume`, then `make retrain` |
| Data generation finished but training ignores most of its tests | the copy's automatic fixes stopped the tests before their failure: those episodes are "ambiguous" and excluded | run data generation with `make copy-fixes-pause` first (and `make copy-fixes-resume` after) |
| A freshly built PMIMS service fails every request: `TypeError: get_logger() takes 1 positional argument` | `opentelemetry-api` 1.46 (pulled in by FastAPI, unpinned) breaks FastAPI 0.165's built-in telemetry (4 Dec) | pinned `opentelemetry-api==1.45.2` in the services' `requirements.txt`; rebuild the service |
| `ruff` fails on `notebooks/*.ipynb` | generated notebook code | excluded (`force-exclude`); regenerate with `make notebooks` |
| CI: Trivy fails with HIGH findings in `debian` packages | a CVE was fixed in Debian after the base image was built | the Dockerfiles run `apt-get upgrade` (`SECURITY_REFRESH` build arg); re-run CI |
| `gh` says the token is invalid | expired login | `gh auth login -h github.com` |

## 5. Retraining (weekly, or on persistent drift)

`make retrain-task` registers the Windows task **PMIMS-weekly-retrain** (for the logged-in
user, no stored password). Every 3 hours it runs `make retrain-when-due`, which retrains when a
week has passed since the last retrain, or when `ModelDriftPersistent` fires and the last
retrain is at least a day old; otherwise it only logs "not due". A missed run (PC asleep) runs
as soon as possible. `make retrain` itself: export the last 7 days of both CLIENS hosts, retrain
on all data, log the run in MLflow, then the **fair test**: production and a challenger trained
only on older data are both scored on the data newer than production's training; promote only
if the challenger wins. The ML service picks up a promoted model within 5 minutes. Check it in
Task Scheduler, in MLflow (experiment runs), in `data/logs/retrain.log` and in
`data/eval/<version>-cliens/holdout_comparison.json`. After changing the schedule, run
`make retrain-task` again to re-register the task.

## 5a. Dead man's switch (one-time setup)

1. Create a free check at an outside heartbeat service (e.g. healthchecks.io): period 5 min,
   grace 10 min; let it alert you by e-mail or Slack.
2. Put its ping URL into `.env` as `HEARTBEAT_URL=https://...` (it must start with `https://`;
   it is a secret: it stays out of git and out of the logs).
3. `make up`. Within a minute the check turns green. Test it: `docker stop pmims-alertmanager`;
   after the grace time the service alarms; `make up` again.

## 5b. Approve / Reject buttons in Slack (optional, one-time setup)

Without this, a live-site fix waits in Mission Control and Slack gets a plain message.
1. https://api.slack.com/apps → Create an App → *Paste a manifest* →
   `monitoring/slack/app-manifest.yml` (Socket Mode, scope `chat:write` only) → your workspace.
2. *Basic Information → App-Level Tokens*: generate one with `connections:write` → `SLACK_APP_TOKEN`.
3. *Install App* → install → copy the *Bot User OAuth Token* → `SLACK_BOT_TOKEN`.
4. In Slack, add the app to the approvals channel; channel details → Channel ID →
   `SLACK_CHANNEL_ID`. Your profile → *Copy member ID* → `SLACK_APPROVER_IDS` (comma list).
5. `make up`. `curl -s localhost:8020/health` shows `"slack_buttons": true`.
   From then on the alerts go through the same app and channel too (the bot token wins over
   `SLACK_WEBHOOK_URL`), so everything is in one place.
Only listed members can approve; a click by anyone else is refused (and logged). Socket Mode
means Slack never connects in: the service opens the connection, so no public URL is needed.

## 6. Cleaning up

* `make destroy`: the live CLIENS site and its AWS resources (asks you to type `destroy`).
* Nothing else of PMIMS is left in AWS: the old state bucket, lock table and `/pmims/*` SSM
  parameters were deleted on 2026-12-05; the Terraform that created them is in the git tag
  `lab-final`.
* IAM user `pmims-deployer` and policy `PMIMSDeployerScope` were created once with the root
  account; delete them in the IAM console when the project is over.
