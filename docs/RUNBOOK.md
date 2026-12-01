# PMIMS – Runbook

Operating the system locally and on AWS, and what to do when something goes wrong. Every
problem listed here actually happened during the project (details in PROGRESS.md).

## 1. Everyday commands

| Goal | Command |
|---|---|
| Start / stop locally | `make local-up` / `make local-down` (volumes are kept) |
| Health check | `make local-status` (local) · `make smoke` (AWS) |
| One chaos experiment | `make chaos SCENARIO=disk_fill TARGET=target-1 RAMP=10` |
| Labelled dataset (background) | `make data-gen HOURS=3 FIRST=disk_fill` · stop: `make data-gen-stop` |
| Train / promote | `make train` (MLflow at <http://localhost:5000>) |
| Notebooks | `make notebooks` |
| Enhancement experiments (after-effect, drift guard; RESULTS §5) | `make experiments` |
| End-to-end test | `make e2e-local E2E_SCENARIO=disk_fill TARGET=target-1` |
| Visual demo page (no login) | Control Room <http://localhost:8090> (part of `make local-up`) |
| All checks CI runs | `make check` |
| AWS: create / update | `make plan` → review → `make apply` → `make deploy` → `make smoke` |
| AWS: remove everything | `make destroy` (then optionally `make destroy-bootstrap`) |
| GitHub CD on / off | `make cd-enable` (after `make plan && make apply && make deploy`, gh logged in) / `make cd-disable` |
| CI status | `gh run list` · details of a failure: `gh run view <id> --log-failed` |

## 2. Secrets – where they live (never in git)

| Secret | Local | AWS |
|---|---|---|
| Slack webhook | `.env` (`SLACK_WEBHOOK_URL`) → rendered into `monitoring/alertmanager/generated/secrets/` (gitignored) | SSM Parameter Store `/pmims/slack_webhook_url` (SecureString), copied there by `make deploy` |
| Grafana admin password | `.env` | `/pmims/grafana_admin_password` (generated once by the deploy) |
| AWS credentials | `~/.aws/credentials` profile `pmims` (IAM user `pmims-deployer`) | instance roles – no keys on any server |

Read the AWS Grafana password:
`aws ssm get-parameter --name /pmims/grafana_admin_password --with-decryption --query Parameter.Value --output text`

⚠️ `.env.example` is committed – put real values only in `.env`. gitleaks (pre-commit + pre-push)
blocks commits that contain secrets.

## 3. AWS operations

* **Costs:** ≈ $0.066/hour while up (2 × t3.micro, 1 × t3.small, 3 public IPv4, 46 GB gp3).
  **Run `make destroy` after every session.**
* **No SSH.** Shell on a host: AWS console → EC2 → instance → *Connect* → *Session Manager*,
  or `aws ssm send-command --document-name AWS-RunShellScript ...` (as the deploy does).
* **Grafana** is open only to your IP (`operator_cidr`). If your IP changes (mobile networks
  do), run `make plan && make apply` – it picks up the new IP – or set `MY_IP_CIDR` in `.env`.
* **Where things are on a host:** release `/opt/pmims/current` (symlink), bootstrap log
  `/var/log/pmims-bootstrap.log`, data disk `/data`, chaos units `systemctl status pmims-chaos-*`.
  On the monitoring server, labels / datasets / reports live in `/opt/pmims/data` and every
  release's `data/` links there (survives deploys); MLflow in the Docker volume `pmims_mlflow-data`.
* **Deploy model:** images are tagged by git SHA (immutable ECR tags); a dirty working tree gets
  `<sha>-dirty-<timestamp>`. Every deploy uploads a release bundle to
  `s3://pmims-artifacts-<account>-ap-south-1/deploy/<tag>/`.

## 4. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| After a Docker Desktop restart, prometheus/loki/promtail/remediation exit with 127 "not a directory" | WSL bind mounts are not ready when the containers auto-restart | `docker compose --env-file .env -f docker-compose.local.yml up -d --force-recreate prometheus loki promtail alertmanager remediation-service` |
| `docker compose: unknown flag --env-file` in WSL | Docker Desktop's CLI plugin links are broken when Desktop is not running | install Ubuntu's `docker-compose-v2`, link into `~/.docker/cli-plugins` |
| cAdvisor exports no container CPU/memory | containerd image store needs cAdvisor ≥ 0.54; under Desktop+WSL bind mounts point at the WSL distro | use the pinned `v0.60.6` with `pid: host` and `--containerd=/proc/1/root/run/containerd/containerd.sock` |
| `make` (or Python) fails with `getcwd: No such file or directory` / `FileNotFoundError` in `_path_abspath` | Docker Desktop re-mounts `/mnt/d` inside WSL the first time it bind-mounts a new path (also after the PC sleeps); processes already running there lose their working directory (reproduced 2026-12-01) | fixed in the Makefile (`IN_REPO`: every command re-enters the repo by absolute path); in a shell, `cd /mnt/d/predict` again |
| A long run stopped half way | the PC slept, or the terminal/session that started it ended | `make data-gen` runs in a container now; `scripts/keep_awake.ps1` prevents idle sleep |
| Slack: `500 messages_tab_disabled` | the webhook posts into the Slack app's Messages tab, which is disabled | enable it (App Home) or create the webhook for a channel; then `make alertmanager-config` + restart Alertmanager |
| Alertmanager: `lookup hooks.slack.com: no such host` | intermittent DNS (IPv6/NAT64 network) inside Docker | transient; Alertmanager retries automatically |
| AWS: Grafana does not open | your public IP changed | `make plan && make apply` |
| AWS: `terraform apply` 400 on a security-group rule | AWS rejects some characters (e.g. `'`) in rule descriptions | keep descriptions ASCII letters/digits/punctuation without quotes |
| Grafana login fails with the password from `.env` | Grafana keeps the admin password from its FIRST start in its database | fixed: the local Grafana re-applies the `.env` password at every start (`docker-compose.local.yml`) |
| ML risk is high on every healthy AWS host | the classifier was trained on the local simulation (different baselines) | use an AWS-trained model (`deploy/aws-datagen.sh`) – never ship a model to an environment it was not trained on |
| `ruff` fails on `notebooks/*.ipynb` | generated notebook code | they are excluded (`force-exclude`); regenerate with `make notebooks` |
| CI: Trivy job fails with HIGH findings in `debian` packages | a CVE was fixed in Debian after the python base image was built | the Dockerfiles run `apt-get upgrade`; just re-run CI (if a fix is not released yet, it is ignored: `ignore-unfixed`) |
| CI: "Unable to resolve action … unable to find version" | wrong action ref | pin actions to an existing tag or, for security-critical ones (Trivy), a full commit SHA |
| CD job is skipped | `AWS_DEPLOY` is not `true` (AWS is down) | intended; `make cd-enable` while the environment is up |
| CI Trivy fails although the Dockerfiles run `apt-get upgrade` | the build cache replayed an old upgrade layer | fixed: `SECURITY_REFRESH=<date>` build arg rebuilds it daily; re-run the job the next day if a fix was released today |
| `ModelDriftDetected` fires | the host's normal data is unlike the model's training data (e.g. a model trained elsewhere) | `FailurePredicted` is suppressed for that host; retrain on data from this environment (`make train` / `deploy/aws-datagen.sh`) |
| Drift panel empty | the loaded model was trained before the drift guard existed | next `make train` / retrain creates a bundle with a reference |
| `gh` says the token is invalid | expired login | `gh auth login -h github.com` (device code; GitHub may ask for an e-mailed confirmation code) |

## 5. Remediation in LIVE mode (careful)

Default is `DRY_RUN=true`: every decision is logged (`/actions`, Loki, audit file) and nothing is
executed. To execute: set `DRY_RUN=false` in `.env`, then `make local-up` (local) or
`make deploy` (AWS). Only the four allowlisted actions exist (`clean_old_logs`,
`restart_container`, `scale_out_app`, `notify_only`), with a 10-minute cooldown per host and
action and at most 6 actions per hour. `make local-scale-in` stops a scaled-out replica.

## 6. Cleaning up

* `make destroy` – every AWS resource of envs/dev (asks you to type `destroy`).
* `make destroy-bootstrap` – the state bucket and lock table (only when the project is over).
* SSM parameters `/pmims/*` are not managed by Terraform: delete them in the console
  (Systems Manager → Parameter Store) when the project is over.
* IAM user `pmims-deployer` and policy `PMIMSDeployerScope` were created once with the root
  account; delete them in the IAM console when the project is over.
