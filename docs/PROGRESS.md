# PMIMS – Progress Log

Updated at the end of every phase: **done / next / blockers**.

| Phase | Status |
|---|---|
| 0 – Plan | ✅ done |
| 1 – Local stack | ⏭ next |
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
