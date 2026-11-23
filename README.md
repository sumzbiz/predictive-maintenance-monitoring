# PMIMS – Predictive Maintenance & Infrastructure Monitoring System

Predict server failures (disk full, memory leak, CPU saturation, crashed service) **before**
they happen, alert early with reason + confidence + suggested action, and run safe,
allowlisted, dry-run-by-default remediation.

> 🚧 Work in progress. See [docs/PLAN.md](docs/PLAN.md) for the design and
> [docs/PROGRESS.md](docs/PROGRESS.md) for status. Full setup instructions arrive in Phase 8.

## Quick start (developer)

Run in WSL Ubuntu / Linux / macOS:

```bash
cd /mnt/d/predict      # or wherever you cloned it
make setup             # .venv + pre-commit hooks + .env from template
make help              # list every workflow
```

⚠️ **AWS cost:** after any cloud demo, run `make destroy`.
