
# Makefile - Project Management
# Wraps existing scripts and provides utility commands for the Docker stack.

# =============================================================================
# CONFIGURATION
# =============================================================================

# Default shell
SHELL := /bin/bash

# Default target
.DEFAULT_GOAL := help

# ==============================================================================
# HELP COMMAND INTERCEPTOR
# ==============================================================================
# Intercepts 'make <target> help' or 'make help <target>' and routes to 'make help-<target>'
ifneq ($(filter help,$(MAKECMDGOALS)),)
  HELP_TARGET := $(firstword $(filter-out help,$(MAKECMDGOALS)))
  ifneq ($(HELP_TARGET),)
    # Turn all targets except help into dummy targets to suppress "No rule to make target"
    $(eval $(filter-out help,$(MAKECMDGOALS)):;@:)
    # Make 'help' execute the specific help target
    $(eval help:;@$(MAKE) -s help-$(HELP_TARGET))
    # Skip parsing the rest of the Makefile to avoid overriding warnings
    SKIP_MAKEFILE := 1
  endif
endif

ifndef SKIP_MAKEFILE

# Suppress LibreSSL warnings on macOS (urllib3 v2 compatibility)
export PYTHONWARNINGS := ignore:urllib3 v2 only supports

# Define Python interpreter (prioritizes virtual environment)
ifneq (,$(wildcard .venv/bin/python3))
    PYTHON := .venv/bin/python3
else ifneq (,$(wildcard venv/bin/python3))
    PYTHON := venv/bin/python3
else
    PYTHON := python3
endif

# Load environment variables from .env if it exists
ifneq (,$(wildcard .env))
    include .env
    export
endif

# =============================================================================
# DOCKER COMPOSE CONFIGURATION
# =============================================================================

# Build compose file list from shared script (single source of truth)
COMPOSE_FILES := $(shell . scripts/compose-files.sh && echo $$COMPOSE_FILES)

# Extract PROJECT_NAME from .env (default to 'stack' if not found)
PROJECT_NAME := $(shell grep '^PROJECT_NAME=' .env 2>/dev/null | cut -d= -f2 || echo stack)

export TRAEFIK_CERT_RESOLVER ?= ""

# Resolve path variables if they are empty or set to placeholder/default values
ifeq ($(DASHBOARD_APP_PATH_HOST),REPLACE_ME)
    DASHBOARD_APP_PATH_HOST := $(shell pwd)
    export DASHBOARD_APP_PATH_HOST
endif
ifeq ($(DASHBOARD_APP_PATH_HOST),)
    DASHBOARD_APP_PATH_HOST := $(shell pwd)
    export DASHBOARD_APP_PATH_HOST
endif

# Default tail for logs (can be overridden with tail=N)
tail ?= all

# Extract TRAEFIK_ACME_ENV_TYPE from .env
TRAEFIK_ACME_ENV_TYPE := $(shell grep '^TRAEFIK_ACME_ENV_TYPE=' .env 2>/dev/null | cut -d= -f2)

# Extract and normalize CROWDSEC_ENABLE (strip quotes, whitespace, lowercase)
CROWDSEC_ENABLE_VAL := $(strip $(subst ",,$(subst ',,$(CROWDSEC_ENABLE))))
ifeq ($(CROWDSEC_ENABLE_VAL),)
    CROWDSEC_ENABLE_VAL := $(strip $(shell grep -E '^[[:space:]]*CROWDSEC_ENABLE=' .env 2>/dev/null | cut -d= -f2- | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]'))
endif
ifeq ($(CROWDSEC_ENABLE_VAL),)
    CROWDSEC_ENABLE_VAL := true
endif
CROWDSEC_ENABLE_VAL := $(strip $(shell echo "$(CROWDSEC_ENABLE_VAL)" | tr '[:upper:]' '[:lower:]'))

# Extract and normalize GRAFANA_ENABLED (strip quotes, whitespace, lowercase, defaults to true)
GRAFANA_ENABLED_VAL := $(strip $(subst ",,$(subst ',,$(GRAFANA_ENABLED))))
ifeq ($(GRAFANA_ENABLED_VAL),)
    GRAFANA_ENABLED_VAL := $(strip $(subst ",,$(subst ',,$(GRAFANA_ENABLE))))
endif
ifeq ($(GRAFANA_ENABLED_VAL),)
    GRAFANA_ENABLED_VAL := $(strip $(shell grep -E '^[[:space:]]*GRAFANA_ENABLE(D)?=' .env 2>/dev/null | cut -d= -f2- | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]'))
endif
ifeq ($(GRAFANA_ENABLED_VAL),)
    GRAFANA_ENABLED_VAL := true
endif
GRAFANA_ENABLED_VAL := $(strip $(shell echo "$(GRAFANA_ENABLED_VAL)" | tr '[:upper:]' '[:lower:]'))

# Base Docker Compose command
ifeq ($(CROWDSEC_ENABLE_VAL),false)
    DOCKER_COMPOSE := docker compose -p $(PROJECT_NAME) $(COMPOSE_FILES)
else
    DOCKER_COMPOSE := docker compose -p $(PROJECT_NAME) --profile crowdsec $(COMPOSE_FILES)
endif

# =============================================================================
# TARGETS
# =============================================================================

# Helper: Check if a service is running (or exists) before executing a command
# Usage: $(call check_service,service_name,command)
check_service = \
	if [ -z "$$($(DOCKER_COMPOSE) ps -q $(1))" ]; then \
		echo "Service '$(1)' is not running."; \
	else \
		$(DOCKER_COMPOSE) exec $(1) $(2); \
	fi

# Helper: Extract arguments for logs and shell commands
# This allows using "make logs redis" instead of "make logs s=redis"
SUPPORTED_COMMANDS := logs shell restart rebuild crowdsec-unban crowdsec-ban crowdsec-ban-country crowdsec-unban-country crowdsec-whitelist
SUPPORTS_ARGS := $(filter $(firstword $(MAKECMDGOALS)),$(SUPPORTED_COMMANDS))
ifneq "$(SUPPORTS_ARGS)" ""
  # The remaining arguments are the service names
  SERVICE_ARGS := $(wordlist 2,$(words $(MAKECMDGOALS)),$(MAKECMDGOALS))
  # Turn them into do-nothing targets so make doesn't complain
  $(eval $(SERVICE_ARGS):;@:)
endif

##@ General

##@help help
## Displays this help message with a grouped list of all available commands.
## To see detailed information about any specific command, run 'make <command> help'.
.PHONY: help
help: ## Show this help message
	@echo "Usage: make [target] [service]"
	@echo "For detailed help on any command, run: make <target> help (e.g., make start help)"
	@awk 'BEGIN {FS = ":.*##"} /^[a-zA-Z_-]+:.*?##/ { printf "  \033[36m%-25s\033[0m %s\n", $$1, $$2 } /^##@ / { printf "\n\033[1m%s\033[0m\n", substr($$0, 5) }' $(MAKEFILE_LIST)
	@echo ""
	@echo "🔄 Updating image versions? Mandatory flow (yaegi deadlock guard): make check-updates help"
	@echo "🚀 Publishing a release or onboarding a host? make release → git push origin main --tags → make update on the host (docs/CANARY.md)"

help-%:
	@awk -v target=$* ' \
	/^##@help / { if ($$2 == target) { flag=1; next } else { flag=0 } } \
	/^## / { if (flag) print substr($$0, 4) } \
	/^[^#]/ { flag=0 } \
	' $(MAKEFILE_LIST)

##@ Versioning & Updates

##@help release
## Generates a new CalVer release (YYYY.MM.DD).
## - Aborts if there are uncommitted changes or no new commits.
## - Generates CHANGELOG.md automatically from git commit history.
## - Updates the VERSION file.
## - Tags the repository and commits the changes.
.PHONY: release
release: ## Generate a new CalVer release, update CHANGELOG.md, and create a git tag
	@./scripts/release.sh

##@help upgrade-postgres
## Safely upgrades the PostgreSQL database major version.
## - Dumps the current data
## - Backs up the old directory
## - Restores the data into the new container
## Usage: make upgrade-postgres VERSION=18.4-alpine3.23   (rewrites the compose tag)
##    or: make upgrade-postgres                          (migrates to the tag already
##                                                        set in docker-compose-security.yaml)
.PHONY: upgrade-postgres
upgrade-postgres: ## Upgrade PostgreSQL version (optional VERSION=..., else uses the compose tag)
	@./scripts/upgrade-postgres.sh $(VERSION)

##@help update
## Safely updates a production environment to the latest release.
## - Fetches the latest tags from the remote repository.
## - Checks out the highest available version tag.
## - Will NEVER pull untagged intermediate commits.
## - Interactively prompts you to rebuild and start the stack to apply changes.
## Usage: make update [version=vYYYY.MM.DD]
## Scope: CODEBASE releases (git tags). To upgrade IMAGE versions (traefik,
## crowdsec, ...) start with 'make check-updates' and the canary flow instead.

.PHONY: update
update: ## Fetch and safely upgrade the codebase (usage: make update [version=vYYYY.MM.DD])
	@./scripts/update.sh $(version)

##@help rollback
## Interactively lists recent versions and allows you to rollback.
## - Fetches the last 10 tags.
## - Presents a numbered list to choose from.
## - Performs a safe git checkout to the selected tag.
## - Interactively prompts to apply changes.

.PHONY: rollback
rollback: ## Interactively list recent versions and rollback to a specific one
	@./scripts/rollback.sh

##@help check-updates
## Scans compose files and audits registries for newer Docker image tags.
## Filters tags matching the current tag's flavor (e.g. alpine, slim).
## Read-only: it informs, it never pulls, restarts or touches production.
## This is step 1 of the mandatory upgrade workflow (docs/CANARY.md):
##   make check-updates                 # 1. discover newer image tags
##   # 2. bump the tag in the compose file (or the plugin version)
##   make canary && make canary-test    # 3. prove the combination is safe
##   make canary-down                   # 4. clean up
##   make restart traefik               # 5. only now deploy to production
## The natively-compiled edge does NOT bump through compose tags: its pins
## live in traefik-build/versions.conf, the build-traefik workflow builds and
## smoke-publishes it to GHCR, and the swap is TRAEFIK_IMAGE + 'make start'
## (docs/CANARY.md §2.2).
## Note: 'make update' upgrades the CODEBASE to a release tag; this command
## is about IMAGE tags. New images always go through the canary first.
.PHONY: check-updates
check-updates: ## Upgrade flow step 1: scan registries for newer image tags (details: make check-updates help)
	@$(PYTHON) scripts/check-image-updates.py

##@ Backup & Restore

##@help backup
## Creates a secure, timestamped backup of your operational state.
## - Backs up .env, config/domains.csv, and all small config/ files (including WAF rules and certificates).
## - Skips giant data volumes (logs, metrics) to keep the backup lightweight and fast.
## - Output is saved to the backups/ directory.

.PHONY: backup
backup: ## Create a secure backup of configuration state (excludes heavy logs)
	@./scripts/backup-traefik-stack.sh

##@help restore
## Restores a previously created backup tarball.
## - Requires interactive confirmation.
## - Overwrites current configurations with the backup state.
## - Automatically secures file permissions (e.g., chmod 600 for .env and acme.json) after extraction.
## Usage: make restore file=backups/traefik-stack_YYYYMMDD_HHMMSS.tar.gz

.PHONY: restore
restore: ## Restore configuration state from a backup tarball (usage: make restore file=...)
	@./scripts/restore.sh $(file)

##@help restore-test
## Proves that your DB dumps actually restore — a backup never test-restored
## is a hope, not a backup.
## - Spins up a disposable MariaDB (same major version as prod) on an
##   isolated network, loads the dump, counts DBs/tables, cleans up.
## - Production is never touched; the container is labeled
##   DCB-Notifications=none so the Telegram bot stays silent.
## - Without arguments it tests the newest *.sql in /var/backups/incoming/.
## - Requires sudo (reads root-owned backup files).
## Usage: make restore-test [dump=<filename>]
.PHONY: restore-test
restore-test: ## Verify a DB dump restores into a disposable MariaDB (sudo; usage: make restore-test [dump=<file>])
	@sudo ./scripts/restore-test.sh $(if $(dump),/var/backups/incoming/$(dump),)

##@help canary
## Crash-tests a traefik/plugin combination in a disposable edge before you
## rely on it: same image and live-generated CrowdSec middleware as prod,
## whoami backend, probes from an untrusted IP. Production is never touched.
## Verification half of the mandatory upgrade workflow; full runbook:
## docs/CANARY.md
##   make check-updates                 # 1. discover newer image tags
##   # 2. bump the tag in the compose file (or the plugin version)
##   make canary && make canary-test    # 3. prove the combination is safe
##   make canary-down                   # 4. clean up
##   make restart traefik               # 5. only now deploy to production
## NEVER bump + restart directly: a bad traefik/plugin combo deadlocks the
## edge (yaegi) and 404s every domain (incidents 2026-12-19/20).
.PHONY: canary canary-test canary-down
canary: ## Upgrade flow: boot an isolated canary edge (prod image + live config; details: make canary help)
	@./scripts/canary.sh up
canary-test: ## Upgrade flow: validate the canary edge (router 200 + AppSec 403 + captcha E2E + API state)
	@./scripts/canary.sh test
canary-down: ## Upgrade flow: remove the canary edge
	@./scripts/canary.sh down

##@ Environment & Config

##@help init
## Initializes the environment interactively.
## - Safely copies .env.dist to .env without overwriting existing values.
## - Auto-generates cryptographic secrets for Redis, CrowdSec API, and the Dashboard.
## - Prompts the user to configure the primary domain and email address.
.PHONY: init
init: ## Initialize environment (.env)
	@./scripts/initialize-env.sh

.PHONY: init-auto
init-auto: ## Initialize environment non-interactively (DEFAULTS=file FORCE=1)
	@./scripts/initialize-env.sh --non-interactive $(if $(DEFAULTS),--defaults-file "$(DEFAULTS)") $(if $(FORCE),--force)

##@help validate
## Validates your current .env file against .env.dist.
## - Checks if any required keys are missing.
## - Validates data types and formats (e.g., ensures boolean fields are true/false).
.PHONY: validate
validate: ## Validate .env against .env.dist keys
	@$(PYTHON) scripts/validate-env.py

##@help sync
## Synchronizes your .env file with .env.dist.
## - Adds any newly introduced configuration variables from .env.dist.
## - Removes obsolete variables from .env that no longer exist in .env.dist.
## - Preserves all your custom values.
.PHONY: sync
sync: ## Synchronize .env with .env.dist (Add missing, remove extras)
	@$(PYTHON) scripts/validate-env.py --sync

##@ Core Lifecycle

##@help start
## Boots up the entire infrastructure stack securely.
## It follows a strict 6-phase security-first sequence:
## 1. Validates environment variables.
## 2. Syncs credentials and auto-generates missing secrets.
## 3. Prepares dynamic Traefik and Anubis configurations.
## 4. Creates necessary isolated Docker networks.
## 5. Boots Redis and CrowdSec first (waiting up to 60s for healthchecks).
## 6. Starts the rest of the stack (Traefik, Grafana, Dashboard, etc).
.PHONY: start
start: ## Start the stack (calls start.sh)
	@./scripts/start.sh

##@help stop
## Gracefully stops and removes all containers in the stack.
## - Calls scripts/stop.sh which safely tears down networks and containers.
## - Data volumes are preserved.
.PHONY: stop
stop: ## Stop the stack (calls stop.sh)
	@./scripts/stop.sh

##@help restart
## Restarts the entire stack or a specific service.
## - Full restart: make restart (runs stop.sh then start.sh)
## - Single service: make restart traefik (runs docker compose restart traefik)
.PHONY: restart
restart: ## Restart the stack or a specific service (usage: make restart [service])
ifneq ($(strip $(SERVICE_ARGS)),)
	@echo "Restarting service(s): $(SERVICE_ARGS)..."
	@$(DOCKER_COMPOSE) restart $(SERVICE_ARGS)
else ifdef s
	@echo "Restarting service: $(s)..."
	@$(DOCKER_COMPOSE) restart $(s)
else
	@./scripts/stop.sh
	@./scripts/start.sh
endif

##@help ensure-networks
## Ensures all required external Docker networks exist before starting services.
.PHONY: ensure-networks
ensure-networks: ## Create external Docker networks if they do not exist
	@./scripts/ensure-networks.sh

##@help net-watcher-install
## Installs the host-level service that auto-attaches Traefik to new
## <project>_app networks as they appear (zero manual steps per project).
.PHONY: net-watcher-install
net-watcher-install: ## Auto-attach watcher: Traefik joins new <project>_app nets (sudo)
	@sudo ./scripts/net-watcher-install.sh

.PHONY: net-watcher-logs
net-watcher-logs: ## Follow the net-watcher service logs
	@sudo journalctl -u traefik-net-watcher -f --no-pager

##@help rebuild
## Rebuilds custom images from their Dockerfiles.
## - By default, rebuilds the 'dashboard' and 'watchdog' images.
## - Can rebuild a single service: make rebuild s=dashboard
# Versioned local images: every build is tagged v<VERSION>-<git-sha>
# (CalVer + commit) for deterministic rollbacks — no floating :latest.
IMAGE_TAG := v$(shell cat VERSION 2>/dev/null || date +%Y.%m.%d)$(shell s=$$(git rev-parse --short HEAD 2>/dev/null); [ -n "$$s" ] && printf '%s' "-$$s")

ifeq ($(strip $(SERVICE_ARGS))$(strip $(s)),)
REBUILD_SVCS := dashboard
ifneq (,$(findstring docker-compose-watchdog.yaml,$(COMPOSE_FILES)))
REBUILD_SVCS := dashboard watchdog
endif
else ifdef s
REBUILD_SVCS := $(s)
else
REBUILD_SVCS := $(SERVICE_ARGS)
endif

.PHONY: rebuild
rebuild: ensure-networks ## Rebuild services from Dockerfile (default: dashboard watchdog)
	@echo "🔨 Rebuilding service(s): $(REBUILD_SVCS) → tag: $(IMAGE_TAG)"
	@SVCS=""; \
	for svc in $(REBUILD_SVCS); do \
	    case $$svc in \
	        dashboard) export STACK_DASHBOARD_TAG="$(IMAGE_TAG)";; \
	        watchdog)  export STACK_WATCHDOG_TAG="$(IMAGE_TAG)";; \
	    esac; \
	    SVCS="$$SVCS $$svc"; \
	done; \
	if $(DOCKER_COMPOSE) build $$SVCS; then \
	    for svc in $(REBUILD_SVCS); do \
	        case $$svc in \
	            dashboard) VAR=STACK_DASHBOARD_TAG;; \
	            watchdog)  VAR=STACK_WATCHDOG_TAG;; \
	            *) VAR=;; \
	        esac; \
	        if [ -n "$$VAR" ] && [ -f .env ]; then \
	            python3 -c 'import re, sys; var, val = sys.argv[1], sys.argv[2]; f = open(".env", "r+", encoding="utf-8"); c = f.read(); pat = re.compile(rf"^{re.escape(var)}=.*$$", re.M); c = pat.sub(lambda _: f"{var}={val}", c, count=1) if pat.search(c) else ((c if (not c or c.endswith("\n")) else c + "\n") + f"{var}={val}\n"); f.seek(0); f.write(c); f.truncate(); f.close()' "$$VAR" "$(IMAGE_TAG)"; \
	        fi; \
	    done; \
	    chmod 600 .env 2>/dev/null || true; \
	    if $(DOCKER_COMPOSE) up -d --no-build --force-recreate $$SVCS; then \
	        for svc in $(REBUILD_SVCS); do \
	            case $$svc in \
	                dashboard|watchdog) docker rmi "stack-$$svc:latest" 2>/dev/null || true;; \
	            esac; \
	        done; \
	        echo "📌 Tag $(IMAGE_TAG) persisted to .env (rollback: set the matching *_TAG, then make start)."; \
	    else \
	        echo "❌ Failed to start rebuilt service(s)."; \
	        exit 1; \
	    fi; \
	else \
	    echo "❌ Build failed — image tag not updated in .env."; \
	    exit 1; \
	fi

##@help status
## Shows the status of all running containers in the stack.
## - Wrapper around 'docker compose ps'.
.PHONY: status
status: ## Show stack status (docker compose ps)
	@$(DOCKER_COMPOSE) ps

##@help services
## Lists all available services defined in the active docker-compose files.
.PHONY: services
services: ## List available services
	@echo "Available services:"
	@$(DOCKER_COMPOSE) ps --services

##@ Observability, Debugging & Testing

##@help test
## Runs all Infrastructure as Code (IaC) tests.
## - Executes unit tests for Python generators.
## - Executes integration tests against the live stack.
.PHONY: test
test: ## Run unit and integration tests
	@if [ ! -d ".venv" ] && [ ! -d "venv" ]; then echo "❌ Error: Virtual environment not found. Please run 'make init' first."; exit 1; fi
	@$(PYTHON) -m pip --version >/dev/null 2>&1 || ./scripts/bootstrap-pip.sh "$(PYTHON)"
	@$(PYTHON) -c "import pytest, flask" 2>/dev/null || (echo "📦 Installing testing dependencies..." && $(PYTHON) -m pip install -r scripts/requirements.txt -q)
	@echo "🧪 Running unit tests..."
	@$(PYTHON) -m pytest tests/unit/
	@echo "🌐 Running integration tests..."
	@$(PYTHON) -m pytest tests/integration/
	@echo "🧩 Running dashboard tests..."
	@$(PYTHON) -m pytest config/dashboard/tests -q
	@if $(PYTHON) -c "import playwright" 2>/dev/null; then \
		echo "🧭 Running E2E smoke tests..."; \
		$(MAKE) test-e2e; \
	else \
		echo "⏭️  Skipping E2E smoke (playwright not installed — run 'make test-e2e-setup')"; \
	fi

##@help test-e2e-setup
## Installs Playwright + Chromium for the E2E smoke test (one-time).
.PHONY: test-e2e-setup
test-e2e-setup: ## Install browser dependencies for the E2E smoke test
	@$(PYTHON) -m pip install playwright -q
	@$(PYTHON) -m playwright install chromium
	@echo "✅ E2E ready: 'make test-e2e' (auto-run by 'make test' when the stack is up)"

##@help test-e2e
## Runs the browser smoke test against the local stack (skips if it is down).
.PHONY: test-e2e
test-e2e: ## Run the Playwright smoke test (login + Certs Manager preview)
	@if $(PYTHON) -c "import playwright" 2>/dev/null; then \
		$(PYTHON) -m pytest tests/e2e/ -v; \
	else \
		echo "🧭 Playwright not installed. Run 'make test-e2e-setup' first."; \
		exit 1; \
	fi

##@help audit
## Runs a read-only security & performance audit (checks file permissions,
## .env hygiene, docker hardening, edge policy and performance sanity).
## - Exit 0 if no FAIL findings; 1 otherwise. Never modifies the system.
.PHONY: audit
audit: ## Run read-only security & performance audit (scripts/audit.sh)
	@./scripts/audit.sh

##@help health
## Executes a global health check of the infrastructure.
## - Verifies strict file permissions for .env and acme.json.
## - Tests Traefik internal routing health.
## - Verifies CrowdSec LAPI responsiveness and WAF loading.
## - Pings the Redis cache server.
## - Validates Grafana's internal API health.
.PHONY: health
health: ## Run a global health check across all core services
	@./scripts/health.sh

##@help logs
## Follows the logs of one or all services.
## - All services: make logs
## - Single service: make logs traefik
## - Limit tail: make logs traefik tail=100
.PHONY: logs
logs: ## Follow logs (usage: make logs [service] [tail=N])
ifneq ($(strip $(SERVICE_ARGS)),)
	@echo "Following logs for service: $(SERVICE_ARGS) (tail=$(tail))..."
	@-$(DOCKER_COMPOSE) logs -f --tail=$(tail) $(SERVICE_ARGS)
else ifdef s
	@echo "Following logs for service: $(s) (tail=$(tail))..."
	@-$(DOCKER_COMPOSE) logs -f --tail=$(tail) $(s)
else
	@echo "Following logs for ALL services (tail=$(tail))... (Use 'make services' to see list)"
	@sleep 2
	@-$(DOCKER_COMPOSE) logs -f --tail=$(tail)
endif

##@help shell
## Opens an interactive /bin/sh shell inside a container.
## - Usage: make shell crowdsec
## - Useful for debugging or manual inspection inside the isolated network.
.PHONY: shell
shell: ## Open a shell in a container (usage: make shell [service])
ifneq ($(strip $(SERVICE_ARGS)),)
	@$(DOCKER_COMPOSE) exec -it $(SERVICE_ARGS) /bin/sh
else ifdef s
	@$(DOCKER_COMPOSE) exec -it $(s) /bin/sh
else
	@echo "Error: Please specify a service name (e.g., 'make shell traefik')."
	@echo ""
	@make services
endif

##@ Maintenance

##@help maintenance-on
## Enables Global Maintenance Mode.
## - Intercepts all traffic to all domains via a Traefik priority 999999 rule.
## - Shows a premium HTML maintenance page.
## - Excludes the primary administration DOMAIN (defined in .env) so you can still access the dashboard.
## - Traefik will dynamically apply these rules instantly.

.PHONY: maintenance-on
maintenance-on: ## Enable global maintenance mode (blocks public traffic, allows admin)
	@./scripts/maintenance.sh on

##@help maintenance-off
## Disables Global Maintenance Mode.
## - Removes the maintenance flag and stops the maintenance container.
## - Traefik will instantly restore normal traffic flow.

.PHONY: maintenance-off
maintenance-off: ## Disable global maintenance mode
	@./scripts/maintenance.sh off

##@help pull
## Pulls the latest versions of all external images (Traefik, Redis, Grafana, etc.) defined in the compose files.
.PHONY: pull
pull: ## Pull latest images
	@$(DOCKER_COMPOSE) pull

##@help clean
## DANGEROUS: Cleans up generated configurations.
## - Deletes all auto-generated YAML routing files in config/traefik/dynamic-config/.
## - Backs up and removes the config/traefik/acme.json certificates file.
## - Requires interactive confirmation.
.PHONY: clean
clean: ## Clean generated configs and backup certificates (Requires confirmation)
	@echo "⚠️  WARNING: This action will:"
	@echo "   - Permanently delete: config/traefik/dynamic-config/*"
	@echo "   - Backup and remove:  config/traefik/acme.json"
	@echo ""
	@read -p "Are you sure you want to proceed? [y/N] " confirm; \
	if [ "$$confirm" = "y" ] || [ "$$confirm" = "Y" ]; then \
		rm -rf config/traefik/dynamic-config/*; \
		rm -f config/traefik/traefik-generated.yaml; \
		if [ -f config/traefik/acme.json ]; then \
			ts=$$(date +%Y%m%d%H%M%S); \
			mv config/traefik/acme.json config/traefik/acme.json.$$ts; \
			echo "📦 Backed up acme.json to acme.json.$$ts"; \
		fi; \
		echo "✅ Cleaned generated files."; \
	else \
		echo "Aborted."; \
	fi

##@ Valkey Utilities

exec_valkey = \
	if [ -z "$$($(DOCKER_COMPOSE) ps -q redis)" ]; then \
		echo "Service 'redis' is not running."; \
		exit 1; \
	else \
		$(DOCKER_COMPOSE) exec -e REDISCLI_AUTH="$${REDIS_PASSWORD}" redis valkey-cli --no-auth-warning $(1); \
	fi

##@help valkey-info
## Displays statistical information and metrics from the Valkey server.
.PHONY: valkey-info
valkey-info: ## Show Valkey server statistics
	@$(call exec_valkey,INFO)

##@help valkey-monitor
## Streams every command processed by the Valkey server in real-time.
## - Extremely useful for debugging cache hits/misses.
.PHONY: valkey-monitor
valkey-monitor: ## Monitor Valkey commands in real-time (Ctrl+C to stop)
	@-$(call exec_valkey,MONITOR)

##@help valkey-ping
## Sends a PING command to the Valkey server to verify connectivity and responsiveness.
.PHONY: valkey-ping
valkey-ping: ## Ping Valkey server
	@$(call exec_valkey,PING)

##@ Traefik Utilities

##@help traefik-health
## Checks the health status of the Traefik edge router container.
.PHONY: traefik-health
traefik-health: ## Check Traefik health status
	@echo "Checking Traefik health..."
	@$(DOCKER_COMPOSE) exec traefik traefik healthcheck || echo "Traefik healthcheck command not available (using default image?)"
	@echo "Checking process list:"
	@$(DOCKER_COMPOSE) top traefik

##@ Certificate Management

##@help certs-watch
## Tails the Traefik logs, filtering specifically for ACME certificate negotiation events.
## - Works with default INFO log level (captures lego logs).
.PHONY: certs-watch
certs-watch: ## Monitor ACME logs (Works at default INFO level)
	@echo "Monitoring ACME/Certificate logs... (Ctrl+C to stop)"
	@-$(DOCKER_COMPOSE) logs -f traefik | \
		grep --line-buffered -iE 'obtain|validat|challenge|acme|lego|certificat' | \
		grep --line-buffered -vE 'Adding certificate|Looking for|No ACME.*required|RequestHost|global-compress'

##@help certs-info
## Analyzes the acme.json file against config/domains.csv.
## - Prints a clean summary of which domains have valid certificates and which are missing.
.PHONY: certs-info
certs-info: ## Analyze acme.json certificates against config/domains.csv (Summary)
	@$(PYTHON) scripts/inspect-certs.py $(ARGS)

##@help certs-inspect
## Analyzes the acme.json file and prints detailed information for every certificate (Creation date, Expiration, SANs).
.PHONY: certs-inspect
certs-inspect: ## Analyze acme.json certificates against config/domains.csv (Detailed)
	@$(PYTHON) scripts/inspect-certs.py --verbose $(ARGS)

##@help certs-prune
## Analyzes acme.json for old, expired, or orphaned certificates that are no longer in config/domains.csv.
## - DRY RUN mode: only prints what would be deleted.
.PHONY: certs-prune
certs-prune: ## Remove old/unused certificates from acme.json (Dry-run)
	@$(PYTHON) scripts/prune-certs.py $(ARGS)

##@help certs-prune-force
## Analyzes acme.json for orphaned certificates and physically deletes them to prevent Traefik from loading dead certs.
.PHONY: certs-prune-force
certs-prune-force: ## Remove old/unused certificates from acme.json (Actual)
	@$(PYTHON) scripts/prune-certs.py --force $(ARGS)

# =============================================================================
# OPTIONAL INCLUDES
# =============================================================================

# Local Certificates (only if environment is local)
ifeq ($(TRAEFIK_ACME_ENV_TYPE),local)
    include scripts/make/certs.mk
endif

# CrowdSec Targets (only if enabled)
ifneq ($(CROWDSEC_ENABLE_VAL),false)
    include scripts/make/crowdsec.mk
else
# Dummy targets to print error when CrowdSec is disabled
crowdsec-%:
	@echo "⚠️  Error: CrowdSec tasks are disabled because CROWDSEC_ENABLE=false in your .env"
	@exit 1
endif

# Grafana Targets (only if enabled)
ifneq ($(GRAFANA_ENABLED_VAL),false)
    include scripts/make/grafana.mk
else
# Dummy targets to print error when Grafana is disabled
grafana-%:
	@echo "⚠️  Error: Grafana tasks are disabled because GRAFANA_ENABLED=false in your .env"
	@exit 1
endif

endif # SKIP_MAKEFILE

