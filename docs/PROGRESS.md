# PMIMS – Progress Log

Updated at the end of every phase: **done / next / blockers**.

| Phase | Status |
|---|---|
| 0 – Plan | ✅ done |
| 1 – Local stack | ✅ done |
| 2 – Chaos + data | ⬜ |
| 3 – ML | ⬜ |
| 4 – Alerting + remediation | ⬜ |
| 5 – AWS | ⬜ (approval gate: plan + cost before apply) |
| 6 – CI/CD | ⬜ |
| 7 – Evaluation | ⬜ |
| 8 – Documentation | ⬜ |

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
