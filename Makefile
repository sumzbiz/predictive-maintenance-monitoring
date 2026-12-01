# =====================================================================
# PMIMS Makefile – the single entry point for every workflow.
# Run from Linux / macOS / WSL Ubuntu   (Windows: open WSL, cd /mnt/d/predict)
# `make` or `make help` lists every target.
# =====================================================================
SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

# ---- Configuration (override on the command line: make plan AWS_REGION=us-east-1) ----
PY          ?= python3
VENV        ?= .venv
BIN         := $(VENV)/bin
AWS_PROFILE ?= pmims
AWS_REGION  ?= ap-south-1
export AWS_PROFILE AWS_REGION

TF_BOOTSTRAP := infra/bootstrap
TF_ENV       := infra/envs/dev
# Re-enter the repo by absolute path at the start of a command. Docker Desktop re-mounts
# /mnt/d inside WSL the first time it bind-mounts a new path; a running `make` is then left
# in a directory that no longer exists (getcwd fails). Found twice in `make check`.
IN_REPO = cd "$(CURDIR)" &&
COMPOSE_LOCAL := docker compose --env-file .env -f docker-compose.local.yml

# Helper: fail with a friendly message if a file from a later phase is missing.
#   $(call need,<path>,<phase number>)
define need
	@test -e $(1) || { echo "'$(1)' does not exist yet - it is delivered in Phase $(2)."; exit 1; }
endef

# Helper: ask for an explicit typed confirmation before dangerous actions.
#   $(call confirm,<word>,<message>)
define confirm
	@read -r -p "$(2) Type '$(1)' to continue: " ans && [ "$$ans" = "$(1)" ] || { echo "Aborted."; exit 1; }
endef

.PHONY: help
help: ## Show this help
	@echo "PMIMS - Predictive Maintenance & Infrastructure Monitoring System"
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

fmt: $(BIN)/activate ## Auto-format Python and Terraform
	$(BIN)/ruff format .
	$(BIN)/ruff check --fix .
	@command -v terraform >/dev/null && terraform fmt -recursive infra 2>/dev/null || true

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
validate-config: ## Syntax-check Prometheus config/rules and Alertmanager config
	$(IN_REPO) docker run --rm -v "$(CURDIR)/monitoring":/m:ro --entrypoint promtool $(PROM_IMAGE) \
		check rules $$(cd monitoring && find prometheus/rules -name '*.yml' | sed 's#^#/m/#')
	$(IN_REPO) docker run --rm -v "$(CURDIR)/monitoring":/m:ro \
		-v "$(CURDIR)/monitoring/prometheus/rules/common":/etc/prometheus/rules/common:ro \
		-v "$(CURDIR)/monitoring/prometheus/rules/local":/etc/prometheus/rules/env:ro \
		--entrypoint promtool $(PROM_IMAGE) check config --syntax-only /m/prometheus/prometheus.local.yml
	$(IN_REPO) docker run --rm -v "$(CURDIR)/monitoring":/m:ro \
		-v "$(CURDIR)/monitoring/prometheus/rules/common":/etc/prometheus/rules/common:ro \
		-v "$(CURDIR)/monitoring/prometheus/rules/aws":/etc/prometheus/rules/env:ro \
		--entrypoint promtool $(PROM_IMAGE) check config --syntax-only /m/prometheus/prometheus.aws.yml
	$(IN_REPO) ECR_REGISTRY=x IMAGE_TAG=y GRAFANA_ADMIN_PASSWORD=z LOADGEN_TARGETS=t \
		docker compose -f docker-compose.yml config --quiet # the AWS stack definition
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
# Local stack (Phase 1)
# ---------------------------------------------------------------------
.PHONY: local-up local-down local-status local-logs alertmanager-config
# Seconds local-status keeps retrying (rate() series need ~1 min of data after start-up).
CHECK_RETRY ?= 180
local-up: .env alertmanager-config ## Start the whole system locally (simulated targets)
	$(call need,docker-compose.local.yml,1)
	$(IN_REPO) $(COMPOSE_LOCAL) up -d --build
	@$(IN_REPO) echo "Grafana: http://localhost:3000   Prometheus: http://localhost:9090"

alertmanager-config: .env ## Render Alertmanager config + notification secrets from .env
	$(PY) scripts/render_alertmanager.py

local-down: ## Stop the local stack (keeps volumes)
	$(call need,docker-compose.local.yml,1)
	$(COMPOSE_LOCAL) down

local-status: ## Show containers and Prometheus target health
	$(call need,scripts/check_targets.py,1)
	$(IN_REPO) $(COMPOSE_LOCAL) ps --format 'table {{.Name}}\t{{.Status}}'
	$(IN_REPO) $(PY) scripts/check_targets.py --retry $(CHECK_RETRY)

local-logs: ## Follow logs of the local stack
	$(COMPOSE_LOCAL) logs -f --tail=100

# ---------------------------------------------------------------------
# Chaos & data (Phase 2)   e.g. make chaos SCENARIO=disk_fill TARGET=target-1
# ---------------------------------------------------------------------
SCENARIO ?= disk_fill
TARGET   ?= target-1
RAMP     ?= 10
HOURS    ?= 3
FIRST    ?=
.PHONY: chaos data-gen data-gen-stop export-data
chaos: ## Run one labelled chaos episode (SCENARIO=disk_fill|memory_leak|cpu_spike|service_crash TARGET=target-1 RAMP=10 minutes)
	$(call need,chaos/run.py,2)
	$(PY) chaos/run.py --scenario $(SCENARIO) --target $(TARGET) --ramp-minutes $(RAMP)

data-gen: ## Generate HOURS (default 3) of labelled data in the BACKGROUND (container pmims-datagen), then export
	$(call need,chaos/generate_dataset.py,2)
	$(COMPOSE_LOCAL) --profile tools run -d --rm --build --name pmims-datagen chaos-runner \
		chaos/generate_dataset.py --hours $(HOURS) --first "$(FIRST)" \
		--prometheus http://prometheus:9090 --grafana http://grafana:3000 \
		--log-file data/logs/data-gen.log
	@echo "Running in the background. Follow: tail -f data/logs/data-gen.log"
	@echo "Stop early (faults are removed cleanly): make data-gen-stop"

data-gen-stop: ## Stop a running data generation cleanly
	docker stop -t 120 pmims-datagen

export-data: ## Export the metrics of all labelled episodes to data/raw/*.csv
	$(PY) chaos/export_dataset.py

# ---------------------------------------------------------------------
# ML (Phase 3)
# ---------------------------------------------------------------------
.PHONY: train notebooks experiments
MLFLOW_URI ?= http://localhost:5000
train: $(BIN)/activate ## Train + evaluate models, log to MLflow, promote if better
	$(call need,services/ml-service/train.py,3)
	$(IN_REPO) MLFLOW_TRACKING_URI=$(MLFLOW_URI) $(BIN)/python services/ml-service/train.py

notebooks: $(BIN)/activate ## Regenerate and execute the EDA + evaluation notebooks
	$(IN_REPO) $(BIN)/python notebooks/build_notebooks.py --execute

experiments: $(BIN)/activate ## Re-run the after-effect + drift-guard experiments (RESULTS.md 5)
	$(IN_REPO) $(BIN)/python scripts/experiments.py

# ---------------------------------------------------------------------
# End-to-end (Phase 4)
# ---------------------------------------------------------------------
.PHONY: e2e-local local-scale-in
E2E_SCENARIO ?= disk_fill
e2e-local: ## Chaos -> prediction -> alert -> remediation log, locally (E2E_SCENARIO=..., TARGET=...)
	$(IN_REPO) $(PY) scripts/e2e.py --scenario $(E2E_SCENARIO) --target $(TARGET)

local-scale-in: ## Remove app replicas started by the scale_out_app remediation
	docker ps -aq --filter label=pmims.scaled=true | xargs -r docker stop

# ---------------------------------------------------------------------
# AWS (Phase 5) - apply/destroy always ask for typed confirmation
# ---------------------------------------------------------------------
.PHONY: tf-bootstrap plan apply deploy smoke aws-results destroy destroy-bootstrap cd-enable cd-disable
# State bucket name contains the account id (bucket names are global).
TF_STATE_BUCKET = pmims-tfstate-$$(aws sts get-caller-identity --query Account --output text)-$(AWS_REGION)
# Grafana is opened only to this /32: MY_IP_CIDR from .env, else the IPv4 AWS sees right now.
OPERATOR_CIDR = $$(v=$$(grep -E '^MY_IP_CIDR=.+' .env 2>/dev/null | cut -d= -f2); \
	[ -n "$$v" ] && echo "$$v" || echo "$$(curl -s -4 --max-time 10 https://checkip.amazonaws.com)/32")
# GitHub repo allowed to deploy via OIDC (owner/name from the gh CLI; empty = no CD role).
GITHUB_REPO = $$(gh repo view --json nameWithOwner -q .nameWithOwner 2>/dev/null || true)
# Its OIDC subject prefix (new repos: immutable "repo:<owner>@<id>/<name>@<id>").
GITHUB_OIDC_SUB = $$(gh api "repos/$(GITHUB_REPO)/actions/oidc/customization/sub" \
	--jq .sub_claim_prefix 2>/dev/null || true)
TF_INIT_ENV = terraform -chdir=$(TF_ENV) init -input=false -reconfigure -backend-config="bucket=$(TF_STATE_BUCKET)"

tf-bootstrap: ## Create the remote-state S3 bucket + DynamoDB lock table
	$(call need,$(TF_BOOTSTRAP)/main.tf,5)
	terraform -chdir=$(TF_BOOTSTRAP) init -input=false
	terraform -chdir=$(TF_BOOTSTRAP) plan -input=false -out=tfplan
	$(call confirm,apply,This creates AWS resources (state bucket + lock table).)
	terraform -chdir=$(TF_BOOTSTRAP) apply tfplan

plan: ## terraform plan for envs/dev (writes tfplan)
	$(call need,$(TF_ENV)/main.tf,5)
	$(TF_INIT_ENV)
	terraform -chdir=$(TF_ENV) plan -input=false -var "operator_cidr=$(OPERATOR_CIDR)" \
		-var "github_repository=$(GITHUB_REPO)" -var "github_oidc_subject_prefix=$(GITHUB_OIDC_SUB)" -out=tfplan

apply: ## Apply the saved plan (asks for confirmation)
	$(call need,$(TF_ENV)/tfplan,5)
	$(call confirm,apply,This creates/changes PAID AWS resources.)
	terraform -chdir=$(TF_ENV) apply tfplan

deploy: ## Build+push images, store secrets in SSM, start the stacks via SSM (after plan + apply)
	$(call need,scripts/deploy.sh,5)
	bash scripts/deploy.sh

smoke: ## Smoke-test the AWS deployment
	$(call need,scripts/smoke.sh,5)
	bash scripts/smoke.sh

aws-results: ## Download the AWS dataset run (data, logs, evaluation) from S3 into data/aws/
	@bucket=$$(terraform -chdir=$(TF_ENV) output -raw artifacts_bucket) && \
	aws s3 sync --quiet "s3://$$bucket/datasets/aws/" data/aws/ && \
	{ tail -3 data/aws/logs/aws-datagen.log 2>/dev/null || true; } && \
	for f in data/aws/eval/*/metrics.json; do \
		if [ -f "$$f" ]; then echo "== $$f"; cat "$$f"; fi; done && \
	{ tail -3 data/aws/logs/aws-train.log 2>/dev/null || echo "no training log yet (run still going?)"; }

destroy: ## Tear down ALL dev AWS resources (asks for confirmation)
	$(call need,$(TF_ENV)/main.tf,5)
	$(call confirm,destroy,This DELETES every PMIMS resource in envs/dev.)
	$(TF_INIT_ENV)
	terraform -chdir=$(TF_ENV) destroy -auto-approve -var "operator_cidr=$(OPERATOR_CIDR)" \
		-var "github_repository=$(GITHUB_REPO)" -var "github_oidc_subject_prefix=$(GITHUB_OIDC_SUB)"
	-@$(MAKE) --no-print-directory cd-disable
	@echo "Done. Remote state (bootstrap) is kept; remove it with 'make destroy-bootstrap'."

cd-enable: ## Turn on GitHub CD + weekly retrain (after apply + deploy): sets the repo variables
	@arn=$$(terraform -chdir=$(TF_ENV) output -raw github_actions_role_arn) && [ -n "$$arn" ] || \
		{ echo "No CD role - run 'make plan && make apply' with gh logged in first."; exit 1; }; \
	gh variable set AWS_DEPLOY_ROLE_ARN --body "$$arn" && gh variable set AWS_DEPLOY --body true && \
	echo "CD enabled: every green CI run on main now deploys to AWS."

cd-disable: ## Turn off GitHub CD + weekly retrain (done automatically by make destroy)
	@gh variable set AWS_DEPLOY --body false && echo "CD disabled (AWS_DEPLOY=false)."

destroy-bootstrap: ## Delete the remote-state bucket + lock table (after destroy)
	$(call need,$(TF_BOOTSTRAP)/main.tf,5)
	$(call confirm,destroy,This DELETES the Terraform state bucket and lock table.)
	terraform -chdir=$(TF_BOOTSTRAP) destroy -auto-approve

# ---------------------------------------------------------------------
# CLIENS - PMIMS watching a real website (docs/CLIENS.md). Needs the local stack running.
# ---------------------------------------------------------------------
CLIENS_DIR ?= Cliens-main
CLIENS_SCRAPE := monitoring/cliens/generated/scrape.d
CLIENS_TARGETS := monitoring/cliens/generated/targets
COMPOSE_CLIENS := $(COMPOSE_LOCAL) -f docker-compose.cliens.yml
.PHONY: cliens-up cliens-down cliens-local-on cliens-local-off cliens-status

cliens-up: ## Watch CLIENS on AWS: session credentials, SSM tunnel, rules, alerts (fixes stay dry-run)
	$(IN_REPO) bash scripts/cliens_credentials.sh
	@$(IN_REPO) url=$$(terraform -chdir=$(CLIENS_DIR)/infra/aws output -raw url) && [ -n "$$url" ] || \
		{ echo "No CLIENS deployment found (terraform -chdir=$(CLIENS_DIR)/infra/aws output url)."; exit 1; }; \
	mkdir -p $(CLIENS_SCRAPE) $(CLIENS_TARGETS) && \
	printf '[{"targets": ["%s/", "%s/api/health/ready"], "labels": {"host": "cliens"}}]\n' "$$url" "$$url" > $(CLIENS_TARGETS)/aws-probe.json && \
	cp monitoring/cliens/scrape/aws.yml $(CLIENS_SCRAPE)/aws.yml && \
	echo "CLIENS live site: $$url"
	$(IN_REPO) $(COMPOSE_CLIENS) up -d --build cliens-tunnel cliens-blackbox
	$(IN_REPO) $(COMPOSE_CLIENS) up -d --build --no-deps prometheus remediation-service control-room
	@echo "Watching CLIENS. Status: make cliens-status   Stop: make cliens-down"

cliens-local-on: ## Also watch the CLIENS local production copy (for failure tests only)
	@$(IN_REPO) test -f $(CLIENS_SCRAPE)/aws.yml || { echo "Run 'make cliens-up' first."; exit 1; }
	@$(IN_REPO) printf '[{"targets": ["http://host.docker.internal/", "http://host.docker.internal/api/health/ready"], "labels": {"host": "cliens-local"}}]\n' \
		> $(CLIENS_TARGETS)/local-probe.json && cp monitoring/cliens/scrape/local.yml $(CLIENS_SCRAPE)/local.yml
	@curl -fsS -X POST http://127.0.0.1:9090/-/reload && echo "Prometheus now also scrapes the local copy (host cliens-local)."

cliens-local-off: ## Stop watching the CLIENS local production copy
	@$(IN_REPO) rm -f monitoring/cliens/generated/scrape.d/local.yml monitoring/cliens/generated/targets/local-probe.json
	@curl -fsS -X POST http://127.0.0.1:9090/-/reload && echo "Local copy jobs removed."

cliens-status: ## CLIENS: tunnel log, scrape health, latest predictions
	@$(IN_REPO) docker logs --tail 3 pmims-cliens-tunnel 2>&1 || true
	@$(IN_REPO) $(PY) scripts/cliens_status.py

cliens-down: ## Stop watching CLIENS (back to plain PMIMS; CLIENS itself keeps running)
	$(IN_REPO) rm -f monitoring/cliens/generated/scrape.d/aws.yml monitoring/cliens/generated/scrape.d/local.yml \
		monitoring/cliens/generated/targets/aws-probe.json monitoring/cliens/generated/targets/local-probe.json
	$(IN_REPO) docker rm -f pmims-cliens-tunnel pmims-cliens-blackbox >/dev/null 2>&1 || true
	$(IN_REPO) $(COMPOSE_LOCAL) up -d --build --no-deps prometheus remediation-service control-room
	@echo "CLIENS overlay removed. (The site on AWS is untouched; its credentials file expires on its own.)"

# ---------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------
.PHONY: clean
clean: ## Remove caches (keeps .venv, data/ and .env)
	find . -type d \( -name __pycache__ -o -name .pytest_cache -o -name .ruff_cache \) -prune -exec rm -rf {} +
	rm -f .coverage coverage.xml
