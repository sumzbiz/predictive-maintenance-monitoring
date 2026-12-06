# =====================================================================
# PMIMS Makefile - the single entry point for every workflow.
# PMIMS watches the CLIENS website: the live site on AWS and its production copy on this PC.
# Run from Linux / macOS / WSL Ubuntu   (Windows: open WSL, cd /mnt/d/predict)
# `make` or `make help` lists every target.
# =====================================================================
SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

# ---- Configuration (override on the command line: make chaos SCENARIO=cpu_spike) ----
PY          ?= python3
VENV        ?= .venv
BIN         := $(VENV)/bin
AWS_PROFILE ?= pmims
AWS_REGION  ?= ap-south-1
export AWS_PROFILE AWS_REGION

CLIENS_DIR   ?= Cliens-main
CLIENS_TF    := $(CLIENS_DIR)/infra/aws
TARGETS_DIR  := monitoring/prometheus/targets
# Re-enter the repo by absolute path at the start of a command. Docker Desktop re-mounts
# /mnt/d inside WSL the first time it bind-mounts a new path; a running `make` is then left
# in a directory that no longer exists (getcwd fails). Found twice in `make check`.
IN_REPO = cd "$(CURDIR)" &&
COMPOSE := docker compose --env-file .env -f docker-compose.yml
# The CLIENS production copy (its own compose project, started by its own npm script).
COPY_PROJECT    := cliens-prod-local
COPY_SERVICES   := api web db metrics-gateway node-exporter cadvisor
COPY_API        := $(COPY_PROJECT)-api-1
# Sized like the t3.small the real site runs on (same cap as chaos/run.py CliensCopyExecutor).
COPY_API_LIMITS := --cpus 2 --memory 1700m --memory-swap 1700m

# Helper: ask for an explicit typed confirmation before dangerous actions.
#   $(call confirm,<word>,<message>)
define confirm
	@read -r -p "$(2) Type '$(1)' to continue: " ans && [ "$$ans" = "$(1)" ] || { echo "Aborted."; exit 1; }
endef

.PHONY: help
help: ## Show this help
	@echo "PMIMS - Predictive Maintenance & Infrastructure Monitoring System, watching CLIENS"
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-20s\033[0m %s\n", $$1, $$2}'

# ---------------------------------------------------------------------
# Developer setup & quality checks
# ---------------------------------------------------------------------
.PHONY: setup lint fmt test test-docker validate-config dashboards secrets-scan check
setup: $(BIN)/activate .env ## Create .venv, install dev tools and git hooks
	$(BIN)/pre-commit install --install-hooks
	@echo "Setup done. Activate with: source $(VENV)/bin/activate"

$(BIN)/activate: requirements-dev.txt
	@# Ubuntu ships venv support separately: if this fails, run `sudo apt install python3-venv`.
	$(PY) -m venv $(VENV) || { rm -rf $(VENV); \
		echo "ERROR: python venv support missing. Run: sudo apt install python3-venv"; exit 1; }
	$(BIN)/pip install --quiet --upgrade pip
	$(BIN)/pip install --quiet -r requirements-dev.txt
	@touch $@

.env:
	@cp .env.example .env
	@echo "Created .env from .env.example - fill in your values (never commit it)."

lint: $(BIN)/activate ## Run every pre-commit hook on all files
	$(IN_REPO) $(BIN)/pre-commit run --all-files

fmt: $(BIN)/activate ## Auto-format Python
	$(BIN)/ruff format .
	$(BIN)/ruff check --fix .

test: $(BIN)/activate ## Run unit tests with coverage
	$(IN_REPO) $(BIN)/pytest --cov --cov-report=term-missing

# Same tests in a throwaway container: needs only Docker (no local venv).
test-docker: ## Run unit tests inside a python:3.12 container
	docker run --rm -v "$(CURDIR)":/src -w /src $(PY_IMAGE) sh -c \
		"pip install -q --root-user-action=ignore -r requirements-dev.txt && \
		 python -m pytest -p no:cacheprovider --cov --cov-report=term-missing"

PY_IMAGE      := python:3.12-slim-bookworm
PROM_IMAGE    := prom/prometheus:v3.5.0
AM_IMAGE      := prom/alertmanager:v0.28.1
validate-config: ## Syntax-check Prometheus config/rules, the compose file and Alertmanager config
	$(IN_REPO) docker run --rm -v "$(CURDIR)/monitoring/prometheus":/etc/prometheus:ro \
		--entrypoint promtool $(PROM_IMAGE) check rules $$(cd monitoring/prometheus && ls rules/*.yml | sed 's#^#/etc/prometheus/#')
	$(IN_REPO) docker run --rm -v "$(CURDIR)/monitoring/prometheus":/etc/prometheus:ro \
		--entrypoint promtool $(PROM_IMAGE) check config --syntax-only /etc/prometheus/prometheus.yml
	$(IN_REPO) GRAFANA_ADMIN_PASSWORD=x docker compose --env-file /dev/null -f docker-compose.yml config --quiet
	@# Alertmanager: validate a config rendered with dummy secrets (both channels enabled).
	$(IN_REPO) $(PY) scripts/render_alertmanager.py --example --out monitoring/alertmanager/generated-example
	$(IN_REPO) docker run --rm \
		-v "$(CURDIR)/monitoring/alertmanager/generated-example":/etc/alertmanager/generated:ro \
		-v "$(CURDIR)/monitoring/alertmanager/templates":/etc/alertmanager/templates:ro \
		--entrypoint amtool $(AM_IMAGE) check-config /etc/alertmanager/generated/alertmanager.yml
	@# Unit tests of the alert rules (monitoring/prometheus/tests/*.yml).
	$(IN_REPO) docker run --rm -v "$(CURDIR)/monitoring/prometheus":/p:ro -w /p/tests \
		--entrypoint promtool $(PROM_IMAGE) test rules alerts_test.yml

dashboards: ## Regenerate Grafana dashboard JSON from monitoring/grafana/build_dashboards.py
	$(IN_REPO) $(PY) monitoring/grafana/build_dashboards.py

secrets-scan: $(BIN)/activate ## Scan the FULL git history for secrets (gitleaks)
	$(IN_REPO) $(BIN)/pre-commit run gitleaks-history --hook-stage manual

check: lint test validate-config secrets-scan ## Everything CI runs locally

# ---------------------------------------------------------------------
# Running the system (this PC)
# ---------------------------------------------------------------------
.PHONY: up down status logs alertmanager-config creds targets copy-up copy-down local-up cliens-up
CHECK_RETRY ?= 180
up: .env alertmanager-config targets copy-up ## Start everything: credentials, the CLIENS test copy, the monitoring stack
	@$(IN_REPO) bash scripts/cliens_credentials.sh || echo "WARNING: no AWS session credentials - the live site cannot be watched until 'make up' succeeds with the pmims profile."
	$(IN_REPO) $(COMPOSE) up -d --build --remove-orphans
	@echo "Control Room: http://localhost:8090   Grafana: http://localhost:3000   Prometheus: http://localhost:9090"
	@echo "Status: make status   (session credentials last 12 h: run 'make up' again to renew)"

# Old names, kept so earlier notes still work.
local-up cliens-up: up

down: ## Stop the monitoring stack (keeps all data; the CLIENS copy keeps running: make copy-down)
	$(IN_REPO) $(COMPOSE) down

status: ## Containers, scrape health, normalised signals and predictions for both CLIENS hosts
	$(IN_REPO) $(COMPOSE) ps --format 'table {{.Name}}\t{{.Status}}'
	@$(IN_REPO) docker logs --tail 2 pmims-cliens-tunnel 2>&1 || true
	@$(IN_REPO) $(PY) scripts/cliens_status.py
	$(IN_REPO) $(PY) scripts/check_targets.py --retry $(CHECK_RETRY)

logs: ## Follow the logs of the monitoring stack
	$(IN_REPO) $(COMPOSE) logs -f --tail=100

alertmanager-config: .env ## Render Alertmanager config + notification secrets from .env
	$(IN_REPO) $(PY) scripts/render_alertmanager.py

creds: ## Renew the 12-hour AWS session credentials (tunnel + live-site fixes)
	$(IN_REPO) bash scripts/cliens_credentials.sh
	@# Both containers read the file only when they are created (env_file): recreate them, or
	@# they keep the expired credentials (2026-12-06: the live site was unwatched until then).
	@if docker ps --format '{{.Names}}' | grep -q '^pmims-cliens-tunnel$$'; then 		$(IN_REPO) $(COMPOSE) up -d --no-deps --force-recreate cliens-tunnel remediation-service; 	fi

targets: ## Write the live site's outside-check targets from CLIENS's Terraform output
	@$(IN_REPO) mkdir -p $(TARGETS_DIR) && \
	url=$$(terraform -chdir=$(CLIENS_TF) output -raw url 2>/dev/null || true); \
	if [ -n "$$url" ]; then \
		printf '[{"targets": ["%s/", "%s/api/health/ready"], "labels": {"host": "cliens"}}]\n' "$$url" "$$url" > $(TARGETS_DIR)/live-probe.json; \
		echo "Live CLIENS site: $$url"; \
	else \
		echo '[]' > $(TARGETS_DIR)/live-probe.json; \
		echo "WARNING: no CLIENS deployment found ($(CLIENS_TF) has no 'url' output): only the copy is checked from outside."; \
	fi

copy-up: ## Start the CLIENS production copy on this PC (if not running) and size it like the t3.small
	@$(IN_REPO) stopped=""; absent=0; for s in $(COPY_SERVICES); do c="$(COPY_PROJECT)-$$s-1"; \
		if ! docker container inspect "$$c" >/dev/null 2>&1; then absent=1; \
		elif [ "$$(docker inspect -f '{{.State.Running}}' "$$c")" != true ]; then stopped="$$stopped $$c"; fi; done; \
	if [ "$$absent" = 1 ]; then \
		echo "Building and starting the CLIENS test copy (npm run prod:up in $(CLIENS_DIR)) ..."; \
		cd "$(CLIENS_DIR)" && npm run --silent prod:up; \
	elif [ -n "$$stopped" ]; then echo "Starting the CLIENS test copy:$$stopped"; docker start $$stopped >/dev/null; \
	else echo "CLIENS test copy already running."; fi
	@$(IN_REPO) docker update $(COPY_API_LIMITS) $(COPY_API) >/dev/null && \
		echo "Test copy's API capped like the live t3.small (2 vCPU, 1.7 GB)."

copy-down: ## Stop the CLIENS production copy (its board then shows the API down)
	$(IN_REPO) cd "$(CLIENS_DIR)" && npm run --silent prod:down

# ---------------------------------------------------------------------
# Failure tests - ONLY on the copy (host cliens-local), never the live site
#   e.g. make chaos SCENARIO=memory_leak RAMP=15
# ---------------------------------------------------------------------
SCENARIO ?= memory_leak
RAMP     ?= 10
HOURS    ?= 3
FIRST    ?=
.PHONY: chaos data-gen data-gen-stop copy-fixes-pause copy-fixes-resume export-data e2e
chaos: ## One labelled failure test on the copy (SCENARIO=memory_leak|cpu_spike|slow_database|service_crash|web_down RAMP=10)
	$(IN_REPO) $(PY) chaos/run.py --scenario $(SCENARIO) --ramp-minutes $(RAMP)

data-gen: ## HOURS (default 3) of labelled tests on the copy, in the BACKGROUND (container pmims-datagen)
	$(IN_REPO) $(COMPOSE) --profile tools run -d --rm --build --name pmims-datagen chaos-runner \
		chaos/generate_dataset.py --hours $(HOURS) --first "$(FIRST)" \
		--prometheus http://prometheus:9090 --grafana http://grafana:3000 \
		--log-file data/logs/data-gen.log
	@echo "Running in the background. Follow: tail -f data/logs/data-gen.log"
	@echo "Stop early (faults are removed cleanly): make data-gen-stop"

data-gen-stop: ## Stop a running data generation cleanly
	docker stop -t 120 pmims-datagen

# Training data needs tests that reach their failure. An automatic fix on the copy stops a test
# early, and such episodes are excluded from training ("ambiguous"). So pause the copy's fixes
# (dry-run: still decided and logged) while generating data; the live site is not affected.
copy-fixes-pause: ## Copy's automatic fixes -> dry-run (for make data-gen); the live site unchanged
	$(IN_REPO) CLIENS_FORCE_DRY_RUN_HOSTS=cliens-local $(COMPOSE) up -d --no-deps --force-recreate remediation-service

copy-fixes-resume: ## Undo copy-fixes-pause: back to the settings in .env
	$(IN_REPO) $(COMPOSE) up -d --no-deps --force-recreate remediation-service

export-data: ## Export the CLIENS hosts' metrics of all labelled tests to data/cliens/raw/
	$(IN_REPO) $(PY) chaos/export_dataset.py

e2e: ## Failure test -> prediction -> alert -> fix -> recovery, with a report (SCENARIO=..., RAMP=15)
	$(IN_REPO) $(PY) scripts/e2e.py --scenario $(SCENARIO) --ramp-minutes $(RAMP)

# ---------------------------------------------------------------------
# AI - train, compare, promote only if better
# ---------------------------------------------------------------------
.PHONY: train retrain retrain-when-due retrain-task retrain-task-remove notebooks experiments
MLFLOW_URI   ?= http://localhost:5000
RETRAIN_DAYS ?= 7
train: $(BIN)/activate ## Train + evaluate a candidate on all data (no promotion)
	$(IN_REPO) $(BIN)/python scripts/cliens_train.py --mlflow-uri $(MLFLOW_URI)

retrain: $(BIN)/activate ## Export the last RETRAIN_DAYS of CLIENS data, retrain, promote only if better
	$(IN_REPO) RETRAIN_DAYS=$(RETRAIN_DAYS) MLFLOW_URI=$(MLFLOW_URI) bash scripts/retrain.sh

retrain-when-due: $(BIN)/activate ## Retrain if a week has passed or drift persisted 6 h (the task runs this every 3 h)
	$(IN_REPO) $(BIN)/python scripts/retrain_when_due.py

retrain-task: ## Install the Windows task that runs 'make retrain-when-due' every 3 hours (catches up after sleep)
	$(IN_REPO) powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$$(wslpath -w scripts/retrain_task.ps1)" -Install

retrain-task-remove: ## Remove the weekly retrain task
	$(IN_REPO) powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$$(wslpath -w scripts/retrain_task.ps1)" -Remove

notebooks: $(BIN)/activate ## Regenerate and execute the EDA + evaluation notebooks (lab history data)
	$(IN_REPO) $(BIN)/python notebooks/build_notebooks.py --execute

experiments: $(BIN)/activate ## Re-run the after-effect + drift-guard experiments (RESULTS.md 5, lab history data)
	$(IN_REPO) $(BIN)/python scripts/experiments.py

# ---------------------------------------------------------------------
# CLIENS on AWS - its own Terraform + deploy script (Cliens-main/infra/aws, deploy/deploy.sh).
# apply and destroy always ask for a typed confirmation.
# ---------------------------------------------------------------------
.PHONY: plan apply deploy smoke destroy
plan: ## terraform plan for the CLIENS site (writes Cliens-main/infra/aws/tfplan)
	terraform -chdir=$(CLIENS_TF) init -input=false
	terraform -chdir=$(CLIENS_TF) plan -input=false -out=tfplan

apply: ## Apply the saved CLIENS plan (asks for confirmation; PAID resources)
	@test -f $(CLIENS_TF)/tfplan || { echo "No saved plan: run 'make plan' first."; exit 1; }
	$(call confirm,apply,This creates/changes PAID AWS resources for the CLIENS site.)
	terraform -chdir=$(CLIENS_TF) apply tfplan
	rm -f $(CLIENS_TF)/tfplan

deploy: ## Build and deploy CLIENS to its instance (S3 + SSM, no SSH), then refresh the outside checks
	cd $(CLIENS_DIR) && bash deploy/deploy.sh
	$(MAKE) --no-print-directory targets smoke

smoke: ## Check the live CLIENS site from outside (home page + API readiness)
	@url=$$(terraform -chdir=$(CLIENS_TF) output -raw url) && \
	curl -fsS -o /dev/null --max-time 15 "$$url/" && echo "OK   $$url/" && \
	curl -fsS -o /dev/null --max-time 15 "$$url/api/health/ready" && echo "OK   $$url/api/health/ready"

destroy: ## Tear down the CLIENS site on AWS (asks for confirmation; the site goes offline)
	$(call confirm,destroy,This DELETES the live CLIENS website and its AWS resources.)
	terraform -chdir=$(CLIENS_TF) destroy
	@echo '[]' > $(TARGETS_DIR)/live-probe.json
	@echo "Done. PMIMS keeps watching the test copy; the live site's board will show it down."

# ---------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------
.PHONY: clean
clean: ## Remove caches (keeps .venv, data/ and .env)
	find . -type d \( -name __pycache__ -o -name .pytest_cache -o -name .ruff_cache \) -prune -exec rm -rf {} +
	rm -f .coverage coverage.xml
