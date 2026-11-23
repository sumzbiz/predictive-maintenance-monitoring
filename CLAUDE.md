# MASTER PROMPT: Predictive Maintenance & Infrastructure Monitoring System (PMIMS)

## Your role
You are a senior DevOps/Cloud + MLOps engineer. Build this final-year project end to end in
this empty folder: code, infrastructure, ML, CI/CD, tests, and documentation. Work autonomously
through the phases below. I will only provide credentials. Explain decisions briefly in docs so
I can defend every part in my viva.

## Project summary
Problem: server failures (disk full, memory leak, CPU saturation, crashed services) are detected
only after users are affected; static-threshold alerts are noisy and miss slow-building issues.
Goal: collect infrastructure metrics, use ML to PREDICT failures before they happen, send early
alerts with reason + confidence + suggested action, and run SAFE automated remediation.

## Credentials and secrets rules (strict)
- AWS: use the CLI profile `pmims` (export AWS_PROFILE=pmims). Region: ap-south-1 unless I say otherwise.
- GitHub: use the authenticated `gh` CLI. Create a private repo named `predictive-maintenance-monitoring`.
- Slack/Telegram: read from `.env` (SLACK_WEBHOOK_URL or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID).
  Create `.env.example` with placeholders and ask me to fill `.env` when you need it.
- NEVER print, log, commit, or hard-code any secret. Add `.env`, `*.tfstate*`, `.terraform/`,
  keys and credentials to `.gitignore` BEFORE the first commit. Run gitleaks before every push.
- In GitHub Actions, use repository secrets (set via `gh secret set` reading from .env), or
  preferably AWS OIDC role assumption instead of long-lived keys.

## Cost and safety rules (strict)
- Prefer free-tier / smallest instances: t3.micro for monitored targets, t3.small for the
  monitoring server (explain if larger is needed). Max 3 EC2 instances total.
- Tag every AWS resource: Project=pmims, Owner=suman, Env=dev.
- STOP AND ASK ME before: the first `terraform apply`, any apply that adds paid resources,
  `terraform destroy`, deleting anything, or force-pushing.
- Provide `make destroy` that tears everything down, and remind me to run it after demos.
- Remediation must default to DRY-RUN mode and only run actions from an explicit allowlist.

## Architecture
1. Targets: 2 EC2 instances running a sample Python web app in Docker + Node Exporter + cAdvisor + Promtail.
2. Monitoring server: Prometheus, Alertmanager, Grafana, Loki, MLflow, ML service, remediation service
   (all via Docker Compose).
3. ML service (Python, FastAPI):
   - Pulls metrics from the Prometheus HTTP API on a schedule.
   - Feature engineering: rolling mean/std, rate of change, time-of-day.
   - Anomaly detection: Isolation Forest per host.
   - Forecasting: Prophet (or statsmodels fallback) for disk and memory exhaustion
     -> "time_to_exhaustion_hours".
   - Failure classifier: RandomForest/XGBoost trained on labelled windows from chaos experiments
     -> failure probability in the next 30-60 minutes.
   - Exposes results as Prometheus metrics on /metrics (pmims_anomaly_score,
     pmims_failure_probability, pmims_time_to_exhaustion_hours) so Prometheus scrapes them.
   - Experiments and model versions are tracked in MLflow; a new model is promoted only if it beats the current one.
4. Alerting: Prometheus rules on the predicted metrics (not just raw thresholds) -> Alertmanager
   -> Slack/Telegram with host, reason, confidence, predicted time, suggested action.
   Require the condition for 2+ evaluations to reduce false alarms.
5. Remediation service: receives Alertmanager webhooks; allowlisted actions only
   (clean old logs/temp files, restart a container, scale out the app container, notify only).
   Execute on targets via AWS SSM Run Command (no open SSH). Log every action. DRY_RUN=true by default.
6. Chaos toolkit: scripts using stress-ng and custom scripts to simulate disk fill, memory leak,
   CPU spike, and service crash, with start/stop timestamps saved as labels for training.

## Infrastructure as Code
- Terraform modules: network (VPC, public subnet, security groups with least privilege; Grafana
  only from my IP), compute (EC2 + IAM instance profile with SSM), monitoring server, S3 bucket
  for model artifacts.
- Remote state: S3 bucket + DynamoDB lock (bootstrap folder).
- Use EC2 user_data or Ansible to install Docker and the agents.
- Run terraform fmt, validate and Checkov in CI.

## CI/CD (GitHub Actions)
- On PR: ruff/flake8, pytest (with coverage), docker build, hadolint, terraform fmt/validate,
  Checkov, gitleaks, Trivy image scan.
- On merge to main: build and push images to GHCR or ECR, deploy to the monitoring server
  (via SSM), and run smoke tests.
- Weekly scheduled workflow: retrain the models, compare against production in MLflow, promote if better.

## Repository structure (adapt if needed, document changes)
infra/ (terraform: bootstrap/, modules/, envs/dev/)
monitoring/ (prometheus/, alertmanager/, grafana/ provisioning + dashboards JSON, loki/)
services/ml-service/  services/remediation-service/  services/sample-app/
chaos/  notebooks/ (EDA + model evaluation)  tests/  .github/workflows/
docs/  Makefile  docker-compose.yml  docker-compose.local.yml  README.md

## Phases (finish, verify and commit each phase before starting the next)
Phase 0 - Plan: write docs/PLAN.md with the architecture diagram (Mermaid), phases, and risks.
  Init git, .gitignore, pre-commit hooks, Makefile.
Phase 1 - Local stack: everything runs locally with docker-compose.local.yml (targets simulated
  as containers). Verify Prometheus targets are UP and the Grafana dashboards load.
Phase 2 - Chaos + data: implement the chaos scripts; generate at least 2-3 hours of labelled
  data locally (normal + each failure type). Save it to data/ (gitignored) and an S3 path later.
Phase 3 - ML: EDA notebook, train and evaluate all three models, log them to MLflow, and serve
  through the ML service. Report precision, recall, F1, false-alarm rate and prediction lead time.
Phase 4 - Alerting + remediation: wire the predicted-metric alerts, the Slack/Telegram
  notifications and the dry-run remediation. Prove it end to end locally:
  chaos -> prediction -> alert -> remediation log.
Phase 5 - AWS: terraform plan -> SHOW ME THE PLAN AND COST ESTIMATE -> wait for approval -> apply.
  Deploy and repeat the end-to-end test on AWS.
Phase 6 - CI/CD: create the GitHub repo, push, set secrets, and make all workflows green.
Phase 7 - Evaluation: run each chaos scenario 3 times on AWS; record detection lead time, MTTD,
  MTTR, and false alarms in docs/RESULTS.md with Grafana screenshots or exported panels.
Phase 8 - Documentation: README (setup in under 10 commands), docs/ARCHITECTURE.md,
  docs/VIVA_NOTES.md (why each tool was chosen, likely examiner questions with answers,
  limitations, future work), docs/RUNBOOK.md, and a demo script docs/DEMO.md (5-minute live demo flow).

## Working rules
- After each phase: run the tests and checks, fix failures, commit with a clear message, and update
  docs/PROGRESS.md (done / next / blockers).
- If something fails twice, step back, find the root cause, and note it in PROGRESS.md; do not hack around it.
- Do not invent results; every number in RESULTS.md must come from an actual run.
- Keep the code readable and commented enough for a student to explain line by line.
- Ask me only when blocked by a missing credential or an approval gate. Otherwise keep going.

## Definition of done
- `make local-up` runs the whole system locally; `make deploy` runs it on AWS; `make destroy` removes it.
- A live demo works: run a chaos script -> a Grafana risk panel rises -> a predictive alert arrives
  before the failure -> the remediation action is logged -> the system recovers.
- CI is green, there are no secrets in git history, and all docs are complete.

Start with Phase 0 now.
