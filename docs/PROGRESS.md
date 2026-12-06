# PMIMS – Progress Log

Updated at the end of every phase: **done / next / blockers**.

| Phase | Status |
|---|---|
| 0 – Plan | ✅ done |
| 1 – Local stack | ✅ done |
| 2 – Chaos + data | ✅ done (8 failure episodes, 2 per type, ~3.4 h per host) |
| 3 – ML | ✅ done (model v2 in production: F1 0.95, 8/8 failures predicted, median lead 13.3 min) |
| 4 – Alerting + remediation | ✅ done locally (end-to-end PASS, 12.3 min lead; Slack delivery verified) |
| 5 – AWS | ✅ deployed + smoke test PASS; e2e PASS (9.7 min forecast-only; 10.3 min with AWS model); destroyed 2026-11-27 |
| 6 – CI/CD | ✅ private repo; CI green (7/7 jobs); CD (push → CI → deploy → smoke) and weekly retrain proven green on AWS, then destroyed |
| 7 – Evaluation | ✅ 12/12 AWS failures predicted (median lead 12.2 min, F1 0.96); 0 alerts in 15.5 h idle |
| 8 – Documentation | ✅ README (setup in < 10 commands, CI/CD), ARCHITECTURE (+ CI/CD), RESULTS, VIVA_NOTES, RUNBOOK, DEMO |
| + Enhancements | ✅ after-effect fixed (healthy-host alert time −70 % local / −87 % AWS), drift guard (catches the local-model-on-AWS mistake) – RESULTS §5 |
| + Real website | ✅ CLIENS watched live through SSM (2026-12-02); **since 2026-12-05 PMIMS is CLIENS-only**: lab removed (tag `lab-final`), always-on test copy, weekly retraining – see the last entry |

---

## Phase 0 – Plan (2026-11-24)

### Done
- `docs/PLAN.md`: architecture (Mermaid), design decisions, ML/alerting/remediation design,
  security, cost estimate, phases with exit criteria, risks.
- Git repository initialised (`main`), `.gitignore` written **before** the first commit,
  `.gitattributes` forces LF line endings.
- Pre-commit hooks: hygiene, private-key / AWS-credential detection, gitleaks (staged, every
  commit), gitleaks full-history (every push), ruff, terraform fmt, hadolint.
- `Makefile` with targets for every phase (later-phase targets print which phase delivers them;
  `apply`, `destroy` and `tf-bootstrap` require a typed confirmation).
- `.env.example`, `pyproject.toml` (ruff + pytest config), `requirements-dev.txt`.

### Environment findings
- Development environment = **WSL Ubuntu** (`/mnt/d/predict`): it has make, Docker Engine 29,
  Terraform, AWS CLI, gh. Windows lacks make/gh, so the Makefile targets WSL/Linux.
- Git commits are made with WSL git using a repo-local identity copied from the Windows git config.

### Next
- Phase 1: `docker-compose.local.yml` with 2 simulated targets + full monitoring stack, recording
  rules, provisioned Grafana dashboards, target-health check.

### Blockers (not blocking Phase 1–4)
- **GitHub (Phase 6):** the `gh` token in WSL is invalid → run `gh auth login -h github.com` in WSL.
- **AWS (Phase 5):** no `pmims` profile exists (WSL or Windows) → run
  `aws configure --profile pmims` (region `ap-south-1`) in WSL.
- **Notifications (Phase 4):** fill `SLACK_WEBHOOK_URL` or `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` in `.env`.

---

## Phase 1 – Local stack (2026-11-24)

### Done
- Services: `sample-app` (FastAPI + Prometheus metrics + JSON logs), `loadgen` (Poisson traffic
  with a sine "daily" cycle), skeletons of `ml-service` and `remediation-service`.
- `docker-compose.local.yml`: 2 simulated targets (app limited to 0.5 CPU / 256 MB, own 256 MB
  tmpfs "disk" + node-exporter), cAdvisor, Prometheus, Alertmanager, Loki, Promtail, Grafana,
  MLflow, ml-service, remediation-service. All ports bound to 127.0.0.1.
- Recording rules `pmims:*` (normalised per-host series), classic reactive alert rules,
  Grafana provisioning + generated overview dashboard, `scripts/check_targets.py`.

### Verification
- `make local-up` → 15 containers running. `make local-status` → **ALL CHECKS PASSED**:
  10/10 Prometheus targets UP; all 7 `pmims:*` series present for target-1 and target-2
  (idle: CPU ≈ 0.08–0.09, memory ≈ 0.15, ≈ 6 req/s, error ratio ≈ 1–2 %, p95 ≈ 45 ms);
  Grafana healthy, both datasources OK, overview dashboard loads and all 10 metric panels return data.
- `make lint` (all pre-commit hooks), `make test` (15 passed, 86 % coverage), `make validate-config`
  (promtool + amtool): pass.

### Problems met and their root causes
1. **`docker compose`: `unknown flag: --env-file`.** The compose/buildx plugins in
   `/usr/local/lib/docker/cli-plugins/` are symlinks into Docker Desktop's WSL integration and are
   broken whenever Desktop is not running. Fix: installed Ubuntu's `docker-compose-v2` and
   `docker-buildx` and linked them into `~/.docker/cli-plugins` (user-level, takes precedence).
2. **cAdvisor exported no per-container CPU/memory.**
   - v0.52.1 logged `failed to identify the read-write layer ID`: Docker 29 / Docker Desktop use the
     **containerd image store**, which cAdvisor only supports from v0.54 (image moved to
     `ghcr.io/google/cadvisor`). Upgraded to v0.60.6.
   - v0.60.6 then logged `container ... NotFound in namespace "moby"`: bind mounts such as
     `/var/run` are resolved where `docker compose` runs. With Docker Desktop that is the Ubuntu
     WSL distro, whose own (unused) containerd does not know Desktop's containers. Fix:
     `pid: host` + `--containerd=/proc/1/root/run/containerd/containerd.sock`. `/proc/1/root`
     is the engine host's real root (Docker Desktop VM, or the host itself on native Linux /
     EC2), so the same setting is portable.
   - cAdvisor's debug port is published on 8081 because 8080 was already taken on this machine.
3. **C: drive full (0 MB free) during the image pull.** Docker Desktop's 26.7 GB data disk lived on
   C:. Moved it to `D:\DockerDesktop\DockerDesktopWSL` (with the owner's approval; the old copy
   was deleted only after Docker was verified to run from the new one with all images/volumes).
4. After any Docker Desktop restart, containers that bind-mount files from `/mnt/d/predict`
   exit with code 127 (`not a directory`) because the WSL bind-mount bridge is not ready yet.
   Fix: `make local-up` (or `docker compose ... up -d --force-recreate <service>`) from WSL.

### Next
- Phase 2: chaos scripts (disk fill, memory leak, CPU spike, service crash) with start/stop label
  files; generate ≥ 2–3 h of labelled data into `data/`.

### Blockers (later phases)
- Same as Phase 0: `gh auth login` (Phase 6), `aws configure --profile pmims` (Phase 5),
  Slack/Telegram values in `.env` (Phase 4).

---

## Phases 2–3 – Chaos, data, ML (2026-11-26) + Phase 4 implementation

### Dataset (Phase 2)
- Two runs (2026-11-24 and 2026-11-26), both cut short by outside events (see problems 1, 2
  and 6): **10 episodes, 8 reached failure — 2 each of disk_fill, memory_leak, cpu_spike,
  service_crash** (fault ramps 12.7–18.5 min); 1 614 feature rows (15 s) over both hosts,
  ~3.4 h per host. Files: `data/raw/metrics_local_20261124T0433.csv`,
  `data/labels/chaos_events.jsonl` (gitignored). The smoke-test episodes
  (`smoke_events.jsonl`) are excluded from the dataset (problem 7).

### Model results (Phase 3) — out-of-fold, grouped + stratified 5-fold CV, `make train`
MLflow run `train-20261126-180529`, model `pmims-failure-predictor` **version 2 → production**
(version 1 was trained before problem 7 was fixed).

| Metric | ML (predictive) | Classic threshold rules |
|---|---|---|
| Precision / recall / F1 (rows, horizon 30 min) | 0.94 / 0.96 / **0.95** | – |
| False-alarm rate (normal rows flagged) | 4.9 % | – |
| Failure type correct (pre-failure rows) | 95.5 % | – |
| Failures alerted BEFORE they happened | **8 / 8** | 0 / 8 |
| Median lead time (alert → failure) | **+13.3 min** | −0.6 min (after) |
| False alarms per hour of normal operation | 0.81 (2 in 2.46 h) | 0 |
| Time-to-exhaustion median abs. error (last 30 min) | Holt **0.45 min** | linear fit 74 min |

Both remaining ML false alarms occurred 8–9 min after an experiment ended, with P just above
the threshold (0.50–0.68): the 15-min rolling features still contain the recovery. With only 8
episodes there are few such examples to learn from; recorded as a limitation, threshold not
tuned on so small a sample. All numbers are small-sample estimates (8 episodes); Phase 7 repeats
every scenario on AWS. Reports: `data/eval/20261126-180529/`, notebooks `notebooks/*.ipynb`.

### Done (code + unit tests)
- **Phase 2 – chaos toolkit:** `chaos/agent.py` (runs on the target, ramps a fault up gradually:
  disk fill, memory leak, CPU via stress-ng, service degradation → crash), `chaos/run.py`
  (one labelled episode: start / failure / stop / recovered, failure detected from Prometheus
  with the same thresholds as the classic alerts), `chaos/generate_dataset.py` (multi-hour
  schedule on both targets), `chaos/export_dataset.py` (pmims:* series → CSV). Smoke test of
  all four scenarios passed (failure reached, clean recovery, Grafana annotations).
- **Phase 3 – ML:** features (rolling mean/std, 5/15-min slopes, time-of-day), labels (30-min
  horizon), RandomForest classifier, per-host IsolationForest, Holt time-to-exhaustion forecast,
  grouped + stratified cross-validation, alert-level evaluation (lead time, false alarms/hour,
  classic-rule baseline), MLflow logging + promotion gate, online ML service, notebooks generator.
- **Phase 4 – alerting/remediation:** predictive rules (FailurePredicted,
  ResourceExhaustionPredicted, AnomalyDetected, PredictionsStale) with `promtool` unit tests;
  Alertmanager config rendered from `.env` (Slack configured; secrets via `*_file`, gitignored);
  remediation service (allowlist, fixed policy, known hosts, cooldown, rate limit, DRY_RUN
  default, audit log); "Predictions & Remediation" dashboard; `scripts/e2e.py`.

### Problems met and their root causes
1. **The PC went to sleep for ~8.5 h during the dataset run** (Docker Desktop suspended):
   Prometheus has a gap. Root-cause fix in the features: rows without `pmims:app_up` (= no
   monitoring at all) are dropped instead of becoming fake all-zero "normal" rows.
   Prevention: `scripts/keep_awake.ps1` (SetThreadExecutionState while the run is active).
2. **The dataset run died when the developer session ended** (it was a child process of the
   terminal): only 4 episodes (2× cpu_spike, 2× memory_leak) were recorded. Fix: `make data-gen`
   now runs the generator in its own container (`pmims-datagen`, compose profile `tools`) on
   the Docker engine, independent of any terminal; `--first` schedules the missing scenarios
   first; the final export covers every labelled episode (earlier runs included).
3. **GroupKFold put all episodes of one failure type into the same test fold** → the model was
   tested on a type it never saw (F1 = 0 on synthetic data). Fix: StratifiedGroupKFold.
4. **A restarted container kept a stale fault file** → the app would stay degraded forever
   after a remediation restart. Fix: the app ignores a fault file not refreshed for 30 s, and
   the agent's `stop` cleans up after a dead fault (and never kills a reused PID).
5. **A Slack webhook URL was written into the tracked `.env.example`** (not committed): moved
   into the gitignored `.env`, `.env.example` restored to placeholders.
6. **Run 2 was stopped early** (17:57 IST: Docker Desktop received a stop, then the machine had an
   unexpected shutdown later): 4 of its 6 episodes reached failure; the 2 interrupted ones are
   excluded automatically (no failure reached). The owner needed the PC for an exam.
7. **Smoke-test faults were labelled as "normal" data** (they are in a separate label file but
   inside the exported time range): 6 "false alarms" were in fact real smoke-test failures, and
   their rows were training negatives. Fix: `train.py --exclude-labels` drops the windows of
   smoke / end-to-end tests. F1 rose from 0.76 to 0.95 and classic false alarms from 0.63/h to 0.

---

## Phase 4 – Alerting + remediation, end-to-end verification (2026-11-27)

`scripts/e2e.py --scenario disk_fill --target target-1 --ramp-minutes 15` (run in the
chaos-runner container; model v2; remediation DRY_RUN). Times UTC, 2026-11-26:

| Time | Event |
|---|---|
| 18:18:33 | chaos disk_fill started on target-1 |
| 18:21:48 | **PREDICTIVE alerts** FailurePredicted + ResourceExhaustionPredicted |
| 18:22:12 | remediation: `clean_old_logs` decided (dry-run; exact `docker exec` logged) |
| 18:34:04 | FAILURE (disk ≥ 95 %) |
| 18:35:24 | reactive alert DiskFull (+1.3 min after the failure) |
| 18:37:36 | recovered |

**Lead time 12.3 min**, max failure risk 97 %. A second remediation for the same host/action
inside the 10-min cooldown was correctly skipped. Checks: predictive alert before failure ✅,
remediation logged ✅, host recovered ✅. Report: `data/e2e/e2e_disk_fill_target-1_1795717113.json`.

### Problems met
- **Slack delivery failed** (Alertmanager counters: 14 of 15 attempts failed):
  1. Slack answers `500 messages_tab_disabled`: the webhook belongs to a Slack app whose
     "Messages Tab" is disabled (webhook posting into the app's DM). Owner action: enable it in
     the app's *App Home* settings, or create the webhook for a channel.
  2. Intermittent `lookup hooks.slack.com: no such host` inside Docker after the machine's
     restart (network/DNS); Alertmanager retries automatically.
  The webhook path itself (Alertmanager → remediation service) delivered 4/4.

- **Resolved 2026-11-27:** the owner re-created the webhook; a test alert through Alertmanager
  was delivered to Slack (1 sent, 0 failed). The network is IPv6/NAT64 (`64:ff9b::` addresses),
  the likely cause of the earlier intermittent DNS failures inside Docker.

### Next
- Phase 5 (AWS) – done, see below.

---

## Phase 5 – AWS (2026-11-27)

### Done
- **Credentials:** the account's `default` profile held ROOT access keys; with the owner's
  approval they were used once to create the IAM user `pmims-deployer` with a scoped policy
  (`infra/iam/deployer-scope-policy.json`: IAM changes only on `pmims-*` roles/profiles/policies
  + GitHub OIDC; attachable managed policies limited) + EC2/S3/DynamoDB/SSM/ECR policies. Its
  key was written straight into the `pmims` profile, never printed. Root keys are not used.
- **Terraform:** bootstrap (state bucket + lock table) and envs/dev (44 resources: VPC, public
  subnet, 2 SGs, 2 × t3.micro targets, 1 × t3.small monitoring, 3 instance roles, S3 artifacts
  bucket, 3 ECR repos). Plan + cost (≈ $0.066/h, ≈ $48/month 24×7) shown and **approved by the
  owner** before the first apply. Checkov: 215 passed, 0 failed, 17 skips with written reasons.
- **Deploy** (`make deploy`): images → ECR (immutable git-SHA tags), secrets → SSM Parameter
  Store, release bundle → S3, stacks started via SSM Run Command (no SSH anywhere).
- **Smoke test** (`make smoke`, on the server via SSM): ALL CHECKS PASSED (12 targets UP via EC2
  service discovery, all 7 series for both hosts, both dashboards with data).
- **Security check from outside:** Grafana answers from the operator IP (HTTP 200); the
  Prometheus port is unreachable from the internet (connection blocked by the security group).
- **End-to-end on AWS** (disk_fill, target-1): ResourceExhaustionPredicted **9.7 min before** the
  failure, remediation `clean_old_logs` decided (dry-run, SSM executor), DiskFull 1.9 min after
  the failure, recovered. Details in RESULTS.md §3.

### Problems met and their root causes
1. **`terraform apply`: 400 on a security-group rule** – AWS rejects `'` in rule descriptions
   ("operator's"). Fixed the text; the re-apply created only the missing rule.
2. **`count` depended on a value known only after apply** (the IAM policy JSON) – replaced by an
   explicit boolean input (`attach_extra_policy`).
3. **The locally trained classifier does not transfer to EC2** – risk 0.75–0.77 on healthy hosts
   (same series names, different distributions: memory ≈ 55 % on a 1 GB host vs ≈ 15 % in a
   256 MB container). Disabled on AWS; the deploy no longer ships it; an AWS model is trained
   from AWS episodes on the server (`deploy/aws-datagen.sh`). The forecast transfers.
4. **The e2e test counted a stale alert as a prediction** (13.6 min reported): the disabled
   model's false alarm was still firing at the start. The verified lead time from the alert
   history is 9.7 min; e2e.py now ignores alerts already firing at the start.
5. **AWS hosts run Python 3.9** (Amazon Linux 2023) – `datetime.UTC` (3.11+) replaced; all
   scripts that run on hosts are compiled and imported under 3.9 in a check.

## Phase 6 – CI/CD (2026-11-27)
- `.github/workflows/ci.yml` (pre-commit incl. gitleaks + history scan, pytest + coverage,
  promtool/amtool + rule tests, docker build + Trivy, terraform validate + Checkov),
  `cd.yml` (OIDC → ECR → SSM deploy → smoke, only if `AWS_DEPLOY=true`), `retrain.yml` (weekly,
  on the server). actionlint clean.
- `infra/modules/github_oidc`: OIDC provider + CD role limited to this repo's main branch /
  `dev` environment; created when `github_repository` is set (no infra change until then).
- 2026-11-27: owner logged in `gh` (device flow); private repo
  `predictive-maintenance-monitoring` created, gitleaks full-history scan passed, `main` pushed.
- First CI run: tests, promtool, terraform/Checkov green; 2 problems, both root-caused:
  1. `aquasecurity/trivy-action@0.33.1` does not exist (its tags are `v`-prefixed). Pinned to
     the **commit SHA** of v0.36.0 instead of a tag – this action's tags were re-pointed to
     malicious commits in a 2026 supply-chain attack, so a tag is not a safe pin.
  2. pre-commit's `terraform_fmt` hook exited 127 – the lint job had no Terraform binary
     (only the terraform job installed it). Added `hashicorp/setup-terraform` to the lint job.
  3. Trivy then failed for a real reason: 4 fixable HIGH (linux-pam CVE-2025-6020, fixed in
     1.5.2-6+deb12u3) in all images, because the `python:3.12-slim-bookworm` base had not been
     rebuilt yet; Python packages had 0 findings. Fix: `apt-get upgrade` layer in each
     Dockerfile. CI run 46023945241: **all 7 jobs green**.
- **CD + retrain proven on a temporary environment** (owner-approved redeploy, 2026-11-27
  16:00–16:35 UTC, then `make destroy` again – 47 resources, verified nothing left):
  `make plan && make apply` (now incl. the OIDC role), AWS MLflow registry restored from the
  Phase 7 backup (model v1 @ production), `make cd-enable`.
  * cd run 46030374609 **failed**: `Not authorized to perform sts:AssumeRoleWithWebIdentity`.
    Root cause: this (new) repository uses GitHub's **immutable OIDC subject**
    `repo:<owner>@<owner-id>/<name>@<repo-id>:…`, the trust policy expected
    `repo:<owner>/<name>:…`. Fix: the module takes the subject prefix (read with
    `gh api …/actions/oidc/customization/sub` by the Makefile), ids pinned – no wildcard, so a
    deleted and re-created repo with the same name cannot deploy.
  * cd run 46031045005 (manual): OIDC → build + push 3 images to ECR → deploy via SSM →
    smoke test **ALL CHECKS PASSED** (incl. every ML panel).
  * push of 079ce0e → ci 46032275510 green → cd 46032501163 **started automatically** and
    passed: the full push → CI → CD chain works.
  * Found + fixed on the way: every release had its own empty `data/`, so the weekly retrain
    would have had no labels after any deploy → `/opt/pmims/data` persistent, releases link
    to it (migration verified). The exporter could overwrite a dataset with an empty or
    smaller re-export → never does now (+ test).
  * retrain run 46033240877 **failed** – first real run of that workflow: newlines inside the
    single-quoted remote script split commands (`syntax error near ||`). It failed visibly
    only because the job now polls the SSM command and fails unless it succeeded (before:
    `aws ssm wait … || true` → would have been green). Fixed (script checked with `bash -n`).
  * retrain run 46034470816 **green**: export found nothing new (fresh Prometheus) → trained on
    the stored AWS dataset → F1 0.958, 12/12, median lead 12.2 min (= the Phase 7 numbers,
    reproducible) → **promotion gate kept v2 as candidate (0.958 ≤ production 0.958)**.
- After the destroy: `AWS_DEPLOY=false` (set by `make destroy`), so CD/retrain skip until the
  next `make apply && make deploy && make cd-enable`.

## Phase 7 – AWS evaluation (2026-11-27)
### Done
- `deploy/aws-datagen.sh` ran 2026-11-26 20:05 → 23:17 UTC on the monitoring server (systemd unit
  `pmims-aws-datagen`, independent of the laptop): 12 episodes (4 disk_fill, 3 service_crash,
  3 cpu_spike, 2 memory_leak), **12/12 reached failure**, 1 698 rows exported, AWS model trained
  in the ml-service container and promoted (MLflow v1 @ production on the server); results in
  S3 and `data/aws/` (`make aws-results`). Notifications were silenced for the run.
- Out-of-fold results: F1 0.96, **12/12 failures alerted before they happened** (classic rules
  0/12), median lead **12.2 min** (classic −0.8 min), MTTD 2.5 min vs 17.5 min, 0.50 false
  alarms/h in CV. Holt TTE median error 0.32 min. Full tables: RESULTS.md §4.
- **Live out-of-sample false-alarm check:** the promoted model served both healthy hosts for
  15.5 h → 0 predictive alerts fired, 0 remediation actions (3 single-evaluation `pending`
  blips stopped by `for: 2m`).
- memory_leak got only 2 scheduled runs (schedule balancing), so a 3rd run was done as a
  **live** end-to-end test with the new model (RESULTS.md §4, "Live end-to-end").

### Limitations recorded
- MTTR with automated remediation not measured (remediation stays DRY-RUN by design); measured
  instead: recovery after the cause is removed (≤ 30 s, 15 s poll).
- Small sample: 12 episodes, 2 hosts, one session.

- Live e2e with the AWS model (memory_leak, target-2): predictive alert 10.3 min before the
  failure, remediation `restart_container` logged (dry-run), recovered – PASS.
- Results + MLflow DB + models + container logs downloaded to `data/aws/`; then, on the
  owner's instruction, `make destroy` (44 resources destroyed; verified 0 instances, volumes,
  EIPs). Kept: remote-state bucket + lock table (`make destroy-bootstrap`), two free Standard
  SSM parameters `/pmims/*` (created by `scripts/deploy.sh`, reused on the next deploy).

## Enhancements (2026-11-30)
Goal: fix the two weaknesses the evaluation exposed, measured on the real datasets
(`make experiments`; details RESULTS.md §5).

### Done
- **After-effect.** Root cause found in the labels, not the model: rows from the failure until
  5 min after recovery were dropped, so (a) the model never learnt "just recovered" and (b) the
  metrics could not see alerts that stay on after a recovery. Fix: post-recovery rows are
  normal + scored (same CV group), new `drop_15m` features, CV predictions on the full
  timeline, new metrics (alert minutes after recovery / on healthy hosts). Result: healthy-host
  alert time 5.35 → 1.59 min/h (local), 12.11 → 1.53 min/h (AWS), detection and lead time
  unchanged.
- **Drift guard.** `ml_service/drift.py`, reference stats in the bundle (old bundles still load),
  `pmims_ml_drift`, `ModelDriftDetected` (> 4 for 30 m, promtool test incl. a 20-min ramp that
  must NOT fire), Alertmanager inhibits FailurePredicted on that host, Grafana panel, smoke
  check tolerates an empty drift panel for old models. Replay: 0 % alert time in the model's
  own environment, 83 % for the local model on AWS data.
- Telegram: already supported by `scripts/render_alertmanager.py` (token via file) – no change.

### Problems met
1. First comparison showed AWS "normal hours" 2.0 → 0.8 h: the change had widened
   `episode_id` together with the CV group. Fixed: only the CV group grows.
2. "Alert minutes after recovery" was inflated on AWS: the next experiment often started on the
   same host < 15 min after a recovery – a correct warning. The metric now counts healthy time
   only (debugged per episode before trusting the numbers).

### Honest trade-offs
- AWS: one extra short false-alarm onset (1 → 2) while total noise drops 37.5 → 4.75 min.
- Row-level F1 not comparable across label definitions (harder rows now scored).
- The deployed models predate the guard; it becomes active with the next training.

- CI turned red on 2026-11-30 without a code change to the images: Trivy found libzstd1
  CVE-2026-124851 and zlib1g CVE-2026-85091 (fixed in deb12u1). Root cause: the GitHub
  Actions build cache replayed the `apt-get upgrade` layer from the first build (same
  instruction text), so fixes released later never reached the image. Fix: a daily
  `SECURITY_REFRESH=<date>` build arg (CI + deploy.sh) – run 46482558454 green again.
- Local stack rebuilt with the new code (owner's OK to start Docker Desktop); `make train` →
  model v3 promoted; live `pmims_ml_drift` 0.24 / 0.45 on the healthy hosts.

- **Live remediation test** (DRY_RUN=false, local, disk_fill): AI warning 3.4 min after the
  fault start, `clean_old_logs` executed twice (cooldown respected), failure prevented – PASS
  (RESULTS §6). First attempt (2026-11-30) was cut off when the PC slept; the restart left NUL
  bytes in the audit file and showed the remediation service forgot its cooldown on restart →
  it now restores history + cooldown from the audit file (NUL-tolerant, tested).
  `DRY_RUN=true` restored afterwards.
- **Control Room** (`services/control-room`, <http://localhost:8090>): one plain-English page for
  non-specialists – server instruments (risk dial, "disk full in N min"), live event feed,
  "Try it" demo buttons (local only, fixed scenarios, demo labels excluded from training),
  measured results from RESULTS.md (a test checks every number is in the document). Part of
  `make local-up`; tests, hadolint, Trivy (clean after removing pip from the runtime venv).
- Mistake noted: `docker compose up --build control-room` also rebuilt and recreated its
  dependencies mid-test; use `--no-deps` when adding a service to a running stack.

## Control Room enhancements + full test round (2026-12-01)
### Added
- Latest-incident timeline (fault start -> AI warning -> auto-fix -> outcome, gaps between the
  steps, old-style alarm comparison) built from records that survive restarts: chaos label
  files, Prometheus alert history, remediation audit. Earlier-incidents table, "Inside the AI"
  panel (the running model's own evaluation report in plain English), demo banner, "auto-fix
  applied N min ago" badge on the server cards.
### Tested
- `make check` (92 tests, lint, configs, alert-rule tests, gitleaks history) - green, also with a
  forced mid-run remount (see problem 1).
- `make local-status` - ALL CHECKS PASSED (incl. Grafana login and the drift panel).
- "Try it" buttons through the real page: Server 2 / Fill the disk -> AI warning 3.2 min after
  the start (85.55 %), test-mode fix logged, "How it works" reached step 5, banner shown, buttons
  locked; Stop -> fault removed, no helper containers left, incident closed as "Ended without
  a failure" (not "prevented": the fix was test mode only).
- Not verified visually: the phone-width layout (the browser window did not resize); the CSS
  breakpoints exist but were only checked in code.
### Problems met and their root causes
1. `make check` failed twice at the same step with `FileNotFoundError` (I first called it a
   random WSL glitch - wrong). Root cause, reproduced: Docker Desktop re-mounts /mnt/d inside WSL
   the first time it bind-mounts a new path, and running processes lose their working directory.
   Fix: `IN_REPO` prefix in the Makefile; proven by forcing a remount during `make check`.
2. Grafana rejected the `.env` password (HTTP 401; also broke chaos annotations): Grafana stores
   the admin password at first start and ignores later changes. Fix: re-apply at every start
   (output discarded; checked that the value is not in the logs).
3. An empty "auto-fix" badge on a card: a component `display` overrode the `hidden` attribute.
   Fix: global `[hidden] { display: none !important }`.
4. Feed noise: "healthy again" lines after short risk blips that never became an alert. Fix: only
   a real warning or failure opens an incident in the feed (+ test).
5. Running-incident text contradicted itself after the warning ("should warn..."). Fixed + test.

## Control Room UI/UX + theme (2026-12-01)
- Day theme (projector-friendly, high contrast) next to the Night cockpit theme; all colours are
  tokens, the choice follows the OS setting until changed and is remembered per browser. Large
  text mode. Guided 6-step tour with spotlight (keyboard: arrows, Esc, focus kept in the card).
  "?" explanations, sticky section navigation with the current section highlighted, live
  indicator, toasts for demo start/stop, Stop button in the demo banner, dial scale 0/50/100.
- Found while testing: the browser served the old stylesheet with the new page (no cache
  headers) - the page looked broken after an update. Fix: `Cache-Control: no-cache` for the page
  and its files (+ test). Tour card covered the section it explained - now placed beside it.
- Checked in Chrome: both themes, large text, tour steps 1-4 by keyboard, tips, no console errors.

## Mission Control redesign (2026-12-01)
Owner chose "Mission control" + "one screen, no scrolling" from three proposed looks.
- New theme: deep navy with a faint grid, mission-orange chrome, monospace instrument numbers,
  status boards NOMINAL / CAUTION / FAILURE with a plain-English line, a live mm:ss countdown,
  incident timeline in T+ times, UTC + local clocks; Day mode, large text, tour, "?" kept.
- Layout: Live tab fits one screen (pipeline, SRV-1/SRV-2, mission log, latest incident, test
  console); tabs for Results, Incident history, The AI (deep links #results etc., back button).
- Found while testing at the owner's screen size (1536 x 695 visible): the header was squeezed
  to 21 px - a CSS class collision (`.bar` used by the header AND the results chart bars) -
  renamed to `.topbar`; the live view needed ~870 px - boards made compact (telemetry side by
  side, a risk trace that shrinks first, footnote only when it warns); verified with measured
  element sizes (no panel overflows, page exactly one screen). Tabs ignored address changes -
  fixed. Wording unified: "test" everywhere in the console and the log.

## PMIMS on a real website: CLIENS (2026-12-01/02) - branch feat/cliens-integration
Owner decisions: CLIENS's AWS deployment, full scope, monitoring on this PC, chaos only on a local
copy, the limited `pmims` profile (never root), same Slack, local branches only. Details and
measured results: docs/CLIENS.md.
### Done
- CLIENS deployed to AWS from this PC (20 resources, after the plan was shown and approved);
  backend `/metrics` (463 CLIENS tests green); exporters + localhost-only metrics gateway.
- PMIMS overlay (`make cliens-up`): SSM tunnel, blackbox probes, CLIENS rules/alerts, per-host
  remediation executors with a forced dry-run for the live site, Control Room board, Grafana
  dashboard, `cliens_train.py`, failure tests on the local copy (`--env cliens-local`).
### Problems met and their root causes
- The PMIMS model gave the healthy live site a 69 % (later 85 %) failure risk: a model trained
  on other servers does not transfer. Added `pmims_ml_host_trained` + `ModelNotTrainedForHost`
  (Alertmanager inhibits the classifier/anomaly alerts for untrained hosts); verified live.
- A redeploy left the home page 404 for ~1-2 min: `deploy.sh` replaced the folder the running
  web container bind-mounts. Fixed (empty instead of delete) and verified on the next redeploy;
  the outside probe now checks the home page too (the readiness check alone stayed 200).
- `make cliens-up` recreated the remediation service without rebuilding it, so its new code was
  not live (harmless: global dry-run). The target now always rebuilds; verified afterwards.
- `terraform fmt -diff` printed the generated tfvars (API keys) into the session: the owner was
  told and chose to rotate the keys later; `deploy/refresh-api-keys.sh` is ready for that.
- CLIENS has no fault switch, so its crash is sudden (no build-up): those episodes measure the
  reactive path and are excluded from classifier training instead of teaching false alarms.
### Completed (2026-12-02)
- 9 failure tests on the local copy (all reached failure); model v4 trained on PMIMS + CLIENS and
  promoted by the owner-approved per-host-group rule; end-to-end on the copy: memory leak
  prevented, crash repaired automatically (2 min 50 s down), CPU overload warned 10.3 min ahead.
- Found and fixed while testing: cAdvisor does not report OOM kills on Docker Desktop (local memory
  now measured against the API's cap); cAdvisor's irregular, back-dated CPU samples (fixed rhythm,
  2-minute window, scrape-time stamps); drift warnings for untrained hosts were redundant
  (now inhibited). Live-site check failures at 01:25 and 02:00 were this PC's connection
  (the tunnel dropped at the same moment); no false alarm was sent.

---

## PMIMS becomes CLIENS-only (2026-12-05, branch `feat/cliens-only`)

Owner decisions (docs/CLIENS.md): delete both demos from the code, keep the CLIENS test copy
always on, keep model v4, `make deploy`/`destroy` = CLIENS's own Terraform, keep the lab's
results as history (git tag `lab-final`), retrain weekly through a Windows task.
### Done
- Removed: sample app, load generator, target containers, cAdvisor of the lab, their tests,
  PMIMS's AWS Terraform (envs/dev + modules), `deploy/` scripts, AWS compose/rules/promtail,
  `cd.yml` + `retrain.yml`, the CLIENS overlay (now merged into the one `docker-compose.yml`).
- One Prometheus config with both CLIENS hosts inline; rules flattened into
  `monitoring/prometheus/rules/`; the live site's outside-check URL comes from CLIENS's
  Terraform output (`make up` writes `targets/live-probe.json`).
- Failure tests: memory leak, CPU overload, API crash and the new **website down** (stops the
  copy's web server → `CliensSiteDown` → `restart_web`); only the copy can be targeted. A sudden
  test now ends as soon as something repairs it, so the measured downtime is the real one.
- Remediation: allowlist `clean_old_logs`, `restart_container`, `restart_web`, `notify_only`
  (`scale_out_app` removed: the CLIENS API runs one worker by design); `.env`
  `CLIENS_LIVE_HOSTS=cliens,cliens-local`.
- Control Room: two boards (LIVE / COPY), CLIENS test console, sudden-test texts, "Sudden failure,
  repaired automatically" outcome, CLIENS results tab (every number checked against RESULTS §7 by
  a test).
- Learning: `make retrain` (last 7 days → train → promote only if better, at low CPU priority),
  Windows task **PMIMS-weekly-retrain** installed (Sundays 11:00, catches up after sleep).
- **One test at a time on the copy**, whichever tool starts it: every test's start event now
  carries its latest possible end (`latest_end`) and a `finished` event marks its end;
  `chaos/run.py` refuses to start while another test is running (exit 3), the Control Room asks
  `chaos/run.py --check` before it starts one, `make e2e` refuses, data generation waits.
- **No predictions without fresh data**: the ML service skips a host whose newest observed row is
  older than 2 minutes and withdraws its series from `/metrics` (no alert can fire on old values).
- Results: RESULTS §7.2 (website-down and memory-leak end-to-end tests with live fixes on the
  copy, an unplanned automatic repair, the live site's alert history since model v4).
- Makefile rewritten (`up`, `status`, `copy-up`, `chaos`, `e2e`, `retrain`, `plan/apply/deploy/
  smoke/destroy` for CLIENS); README, ARCHITECTURE, RUNBOOK, DEMO, VIVA_NOTES, CLIENS, RESULTS
  updated; PLAN kept with a note.
- Checks: ruff clean, 118 tests pass (coverage 80 %), promtool/amtool + alert-rule unit tests
  pass, `make status`: all 14 scrape targets up, both hosts' series present, every Grafana panel
  has data. The two steps of `make retrain` run by hand, without `--promote`: the 7-day export
  and the training work (candidate F1 0.941 overall, 0.927 on CLIENS; production v4 recorded
  0.928, so the first weekly run will probably promote), production untouched.
### Problems met and their root causes
- `docker compose up --build control-room` also rebuilt and recreated the ML and fix services:
  with `--build` compose rebuilds a service's dependencies too, and their build context had
  changed because the services had no `.dockerignore` (the test run's `__pycache__` went into
  the context). Added `.dockerignore` files.
- The recreated fix service failed every request (`get_logger() takes 1 positional argument`):
  a one-line comment edit in its `requirements.txt` invalidated the cached `pip install` layer;
  the fresh install pulled `opentelemetry-api` 1.46.0 (unpinned, via FastAPI), whose changed
  `get_logger()` breaks FastAPI 0.165's built-in telemetry. The ML service still had 1.45.2
  (via MLflow's pins). Pinned `opentelemetry-api==1.45.2` in all three FastAPI services; the fix
  service was unavailable for about 2.5 minutes (19:42:47-19:45:13 UTC, 4 Dec); no alert arrived
  in that time.
  Lesson: a fresh build (CI's too) is only reproducible with pinned transitive dependencies; a
  lock file is future work.
- The Control Room's "recent auto-fix" chip collapsed to a thin bar in short windows (flex item
  with `overflow: hidden`); it now keeps its height.
- **Two tests ran on the copy at once** (4 Dec 19:46): a *Website down* test was started from
  the Control Room while `make e2e` ran a memory leak. Root cause: the Control Room only knew
  about its own test process; nothing shared "a test is running" between tools. The label files
  were already shared by all tools, so they now carry it (`latest_end`, `finished`); a killed
  test blocks the copy only until its planned end.
- **My rebuild of the Control Room killed that test** (19:49:35): its test process runs inside
  the Control Room container, so it could neither restart the web server nor record its end.
  PMIMS's own `restart_web` repaired the site 11 s later (2.2 min down in all, RESULTS §7.2).
  Lesson: check `chaos/run.py --check` before restarting the Control Room.
- **The live site's two AI warnings since model v4 (2 Dec 10:13 and 10:23, cpu_spike) were made
  without data**: from 10:08:30 to 10:56:45 no data arrived from the site (tunnel and outside check
  down), yet the ML service kept publishing risks for it, up to 55 %. Root cause: it predicted
  for every host in its 35-min history, however old that host's newest row was. A replay with
  the stored data gives a steady 24 % instead of the 55 % peaks, so the peaks themselves stay
  unexplained; the fix removes the whole case (replayed: no predictions 10:10-10:57).
- The end-to-end script printed a "lead time" for a prevented failure (time to the end of the
  test); it now reports a lead time only when a failure happened, otherwise the warning time.
- The mission log showed "unknown: no automatic fix..." for alerts about PMIMS's own services
  (`TargetDown` has no host label); it now names the service.
### AWS clean-up (owner request, later on 2026-12-05)
- Deleted the last PMIMS resources in AWS: state bucket `pmims-tfstate-765332580593-ap-south-1`
  (12 versions of the destroyed environment's state, the newest empty), lock table
  `pmims-tflock`, SSM parameters `/pmims/grafana_admin_password` and `/pmims/slack_webhook_url`.
  Checked first that nothing used them (CLIENS keeps its Terraform state locally). Kept: the
  live site and its `pmims-cliens-*` IAM role, the `pmims-deployer` user and its policy.
- Then removed from the repository (owner request): `infra/bootstrap` (the Terraform that
  created them; kept in the tag `lab-final`), `make destroy-bootstrap`, the CI Terraform job and
  the Terraform format hook. No Terraform is left in this repository; the CLIENS site's lives in
  its own repository.

### Control Room redesign (owner request, 2026-12-05)
- New look: a bedside patient monitor per site (failure risk, CPU, memory and disk waveforms of
  the last 30 minutes, big numbers, an alarm bar on top), the test buttons drawn as the
  waveform each failure causes, plain status words (Normal / Warning / Down), a system bar at
  the bottom (model, auto-fix mode, engineer links, display settings), day mode as ECG paper.
  Same data, API, tour and tests. System fonts only (works offline).
- Bug found while checking it: "The AI" tab had shown "No report found" since model v4,
  because CLIENS models keep their report in `data/eval/<version>-cliens/`. Fixed + tested.
- Checked in the browser: night and day mode, every tab, the tour, large text on a 640 px high
  screen (it now scrolls instead of cutting), a phone-width layout, warning and failure looks.
- Then (owner request): an **Open website** button on each monitor. The live site's address is
  read from `monitoring/prometheus/targets/live-probe.json` (written by `make targets` from
  CLIENS's Terraform output, so it follows the site; hidden after `make destroy`); the copy's is
  `COPY_SITE_URL` (default `http://localhost/`). Only http(s) addresses become links (tested).

### 3D Control Room (owner request, 2026-12-05)
- The live view opens as a 3D server room (`static/scene3d.js`, three.js 0.187.0 vendored in
  `static/vendor/three/`, MIT, sha512 checked against npm). Each site is a rack: its screen is
  the site's monitor drawn on a canvas (risk, CPU, memory, disk, forecast, API), the LEDs blink
  faster with more CPU, the edges, beacon and floor light take the status colour (amber pulse for
  a warning, red flash when down). Labels under the racks: code, status, **Open website**.
- Drag to turn (limited angles, no going under the floor), scroll to zoom, **Reset view**; a 2 s
  camera glide on load (none with reduced motion); at most 30 frames a second, only when visible.
- **3D view** on/off button in the bottom bar (remembered); without WebGL the flat monitors
  are shown automatically. The tour points at the 3D room when it is on.
- Owner asked for free AI art: the backdrop is from Pollinations.ai (free, no account; watermark
  cropped; credits in `static/art/CREDITS.md`). The second image (floor) was refused by its free
  rate limit, so the floor is drawn in code. Higgsfield (0 credits), Open-Higgsfield-AI (paid
  Muapi key) and freefield (24 GB GPU; this laptop has 6 GB) were not used.
- Pre-commit: `static/vendor/` is excluded from the whitespace fixers and the 1 MB file check
  (`three.core.js` is 1.4 MB and must stay unchanged).
- New test: the page maps `three` to the vendored copy and every 3D file is served locally.
- Checked in the browser: load, drag, reset, flat/3D switch, warning and down looks (fake state
  in the page only), day mode, 700/400/360 px widths, the tour, no console errors.
- Then (owner: "enhance the whole website, not only those"): the whole page is now set in a 3D
  server room (`static/room3d.js`): a corridor of racks with blinking LEDs, ceiling light
  strips, a grid floor and drifting dust behind every tab. Each tab is a different camera spot
  (Live down the corridor, Results left wall, History further in, The AI right wall) and the
  camera glides between them; it leans a little with the mouse while the panels lean the other
  way. All panels, the top and bottom bars and the tour card are glass over the room; tabs,
  buttons and failure tests are keys that press in; the steps and timeline marks are lit orbs
  with data packets running along the finished steps; result bars and the AI's signal bars
  are extruded; big numbers are raised; incident history rows are slabs. Day mode gets a light
  room. Reduced motion: still room, no lean, no swing. Without WebGL: solid panels as before.
- Checked in the browser: every tab in night and day mode, text stays sharp on the leaning
  panels, no console errors.
- Then (owner: "more attractive"): the 3D view got bloom (every light glows; the screens are
  kept under the glow threshold so their text stays sharp), a mirror floor, the **AI core**
  between the racks (worst site's colour, pulse quickens with the highest risk) and **data
  cables** with light packets from each rack to it (none from a site that is down). Page:
  the overall status is a glowing capsule, light catches the top edge of every panel, the
  newest mission-log line stands out. Add-ons vendored from the same three.js package
  (`vendor/three/addons/`, import map `three/addons/`). Checked: normal and warning looks
  (fake state in the page only), drag, reset, the 3D view button, no console errors.

### Failure-forecast redesign (owner: "more unique and different", 2026-12-05)
- Owner chose "Storm forecast" out of four directions (storm forecast, orbital control, ICU
  ward, engineering blueprint). Reason: the dark-glass-and-neon-green look was the generic
  "tech dashboard"; a weather forecast is specific to what PMIMS does (predicting failures).
- Live view: a 3D island map (`scene3d.js` rewritten): a lit city per site; clouds build and
  darken with the risk; rain on a warning; lightning and a city blackout when down; the AI as a
  radar mast whose sweep lights each site's radar echo (green/yellow/orange/red by risk);
  reflecting sea, bloom; forecast cards at the sides as map callouts (condition icon, chance of
  failure, last 30 min of risk, CPU/memory/disk, outlook, Open website).
- Whole page: `skymap.js` (was `room3d.js`) draws a living weather map behind every tab:
  isobars by marching squares around drifting highs and lows, wind particles streaming along
  them; it pans to another region per tab. Plain canvas, 30 fps cap, still with reduced motion.
- Palette: ocean-night blue, clear-sky cyan, storm amber, storm red; day mode is a printed
  forecast map. Big numbers light and large like a weather app. Brand mark: a radar.
- Words: status Clear / Storm warning / Down; "Chance of failure"; tour rewritten.
- Checked in the browser: normal, warning and down looks (fake state in the page only), every
  tab, no console errors. The Pollinations backdrop
  (`static/art/server-room.jpg` + its credits) was no longer used and was removed (owner's decision);
  every picture on the page is now drawn in code.

### Forecast polish: the map by day (owner: "enhance the UI/UX more", 2026-12-06)
- The 3D map was always a night scene, so in day mode it sat on the light page as a dark box.
  Now it follows the theme: by day a sunlit island (sand coast, green hills, white buildings,
  light sea), white clouds that darken into storm grey, and the radar drawn as navy ink instead
  of glowing light; at night it stays as before. Switching the theme blends the two in 1.6 s
  through a warm dusk (a sunset or sunrise); with reduced motion, or when the map is not on
  screen, it switches at once. Forecast cards, leader lines and labels have day styles too.
- A site that is down now says **Down** / "the failure is happening now" on its card instead
  of showing a chance of failure next to "Storm: site down".
- Incident history: a weather symbol before each outcome (sun behind a cloud = failure
  prevented, rain = failed but warned, lightning = sudden failure). The AI tab's attention
  bars use the forecast colour; the day/night button no longer mentions the old ECG paper.
- Checked in the browser: day and night, the sunset in between, warning and down looks (fake
  state in the page only), every tab, no console errors.

---

## 2026-12-05/06 – Reliability and models (items 1-7 of "what else can we do")

### Done
- **Dead man's switch:** `Watchdog` (always firing) → Alertmanager → outside heartbeat check
  (`HEARTBEAT_URL`, secret file); never reaches remediation or the Control Room.
- **CPU overload auto-fix:** `restart_container` only for runaway work: normal traffic (not a
  surge: > 2× the 6-h median and +1 req/s) *and* the API container using ≥ 50 % of the CPU.
  E2E on the copy: warned 3.9 min, restarted 35 s later, failure prevented.
- **Approval for live fixes:** real fixes on `APPROVAL_HOSTS` (the live site) wait 15 min for a
  person in Mission Control; Slack is told; expired / rejected / cancelled are audited; the
  Control Room checks the request's Origin.
- **Drift guard v2:** PSI + KS per signal over 6 h (measured: 35-min windows give PSI ≈ 0.9 on
  healthy data), threshold 0.5; `ModelDriftPersistent` (6 h) → `make retrain-when-due` (task
  every 3 h: weekly, or on persistent drift at most daily).
- **Fair promotion test:** production and a challenger scored on data newer than production's
  training (`trained_until`). First decisions: kept v4 twice (RESULTS §7.3).
- **Slow database test** (`slow_database`, `chaos/slow_db.sh`), `ApiSlow` alert, notify only.
- **More data:** 10 tests in 5.1 h, 10/10 reached failure; retrained; RESULTS §7.3.

### Root causes found (fixed, not worked around)
- `docker update --cpus 0` does not remove a CPU cap (0 = "unchanged"): the database stayed at
  1 CPU after the first slow-database test. Uncap = the Docker host's CPU count.
- The CPU auto-fix restarted the API during a slow-database test (the model called it
  cpu_spike): restart now needs the API to burn the CPU itself.
- The live site went unwatched after its 12-hour credentials expired: `make creds` wrote new
  ones, but the tunnel and remediation read them only at container creation. `make creds` now
  recreates both.
- Training failed on the new data (`'web_down' is not in list`): the sudden-scenario list was
  hand-kept and missed web_down; it is now taken from the scenarios' `sudden` flag.
- Data generation with the copy's fixes on would produce only "prevented" (ambiguous,
  excluded) episodes: `make copy-fixes-pause` / `copy-fixes-resume` around `make data-gen`.

### Next / blockers
- Done 6 Dec: heartbeat check live and green since 10:40 UTC; retrain task re-registered
  (every 3 h); owner decided to keep v4 (candidate v6 not promoted by hand).
- Slack approve buttons live since 6 Dec: Slack app "PMIMS approvals" in the owner's own
  workspace (both tokens verified, Socket Mode connected, `slack_buttons: true`). Not yet
  seen with a real live-site approval.
- Owner: regenerate the two Slack tokens once (they passed through a chat transcript).
