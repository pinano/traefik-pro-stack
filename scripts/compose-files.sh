#!/bin/bash

# =============================================================================
# compose-files.sh - Shared Compose File List Builder
# =============================================================================
# Single source of truth for the Docker Compose file list.
# Sourced by: start.sh, stop.sh, Makefile
#
# Exports: COMPOSE_FILES (string of -f flags)
#
# Usage:
#   source scripts/compose-files.sh          # from project root
#   source "$SCRIPT_DIR/compose-files.sh"    # from another script
# =============================================================================

# If environment variables are not exported in caller, read them safely from .env
ENV_CANDIDATE=""
if [ -f "./.env" ]; then
    ENV_CANDIDATE="./.env"
elif [ -f "../.env" ]; then
    ENV_CANDIDATE="../.env"
fi

if [ -n "$ENV_CANDIDATE" ]; then
    if [ -z "$GRAFANA_ENABLED" ]; then
        GRAFANA_ENABLED=$(grep -E '^[[:space:]]*GRAFANA_ENABLED=' "$ENV_CANDIDATE" 2>/dev/null | cut -d= -f2- | tr -d '\"'\'' ' || true)
    fi
    if [ -z "$WATCHDOG_ENABLED" ]; then
        WATCHDOG_ENABLED=$(grep -E '^[[:space:]]*WATCHDOG_ENABLED=' "$ENV_CANDIDATE" 2>/dev/null | cut -d= -f2- | tr -d '\"'\'' ' || true)
    fi
    if [ -z "$BACKREST_ENABLED" ]; then
        BACKREST_ENABLED=$(grep -E '^[[:space:]]*BACKREST_ENABLED=' "$ENV_CANDIDATE" 2>/dev/null | cut -d= -f2- | tr -d '\"'\'' ' || true)
    fi
    if [ -z "$PHPMYADMIN_ENABLED" ]; then
        PHPMYADMIN_ENABLED=$(grep -E '^[[:space:]]*PHPMYADMIN_ENABLED=' "$ENV_CANDIDATE" 2>/dev/null | cut -d= -f2- | tr -d '\"'\'' ' || true)
    fi
    if [ -z "$FILEBROWSER_ENABLED" ]; then
        FILEBROWSER_ENABLED=$(grep -E '^[[:space:]]*FILEBROWSER_ENABLED=' "$ENV_CANDIDATE" 2>/dev/null | cut -d= -f2- | tr -d '\"'\'' ' || true)
    fi
    if [ -z "$TRAEFIK_ACME_ENV_TYPE" ]; then
        TRAEFIK_ACME_ENV_TYPE=$(grep -E '^[[:space:]]*TRAEFIK_ACME_ENV_TYPE=' "$ENV_CANDIDATE" 2>/dev/null | cut -d= -f2- | tr -d '\"'\'' ' || true)
    fi
fi

# Base compose files (always included)
COMPOSE_FILES="-f docker-compose-edge.yaml \
               -f docker-compose-security.yaml \
               -f docker-compose-dashboard.yaml"

# Add Observability (Grafana, Loki, Alloy, Prometheus) if enabled (defaults to true)
GRAFANA_ENABLED_VAL="${GRAFANA_ENABLED:-true}"
GRAFANA_ENABLED_VAL=$(echo "$GRAFANA_ENABLED_VAL" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
if [ "$GRAFANA_ENABLED_VAL" != "false" ]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose-observability.yaml"
fi

# Add Watchdog (SSL, DNS, CrowdSec health monitor) if enabled (defaults to false in local, true in staging/prod)
WATCHDOG_ENABLEDD_VAL="${WATCHDOG_ENABLED:-}"
if [ -z "$WATCHDOG_ENABLEDD_VAL" ]; then
    if [ "${TRAEFIK_ACME_ENV_TYPE:-local}" = "local" ]; then
        WATCHDOG_ENABLEDD_VAL="false"
    else
        WATCHDOG_ENABLEDD_VAL="true"
    fi
fi
WATCHDOG_ENABLEDD_VAL=$(echo "$WATCHDOG_ENABLEDD_VAL" | tr -d '\"'\'' ' | tr '[:upper:]' '[:lower:]')
if [ "$WATCHDOG_ENABLEDD_VAL" != "false" ]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose-watchdog.yaml"
fi

# Add Anubis if active domains exist (flag set by generate-config.py)
if [ -f ".anubis_available" ]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose-anubis-assets.yaml"
    if [ -f "docker-compose-anubis-generated.yaml" ]; then
        COMPOSE_FILES="$COMPOSE_FILES -f docker-compose-anubis-generated.yaml"
    fi
fi

# Add Apache logs if host Apache was detected and observability is enabled
if [ -f ".apache_host_available" ] && [ "$GRAFANA_ENABLED_VAL" != "false" ]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose-apache-logs.yaml"
fi

# Add Maintenance container if mode is active
if [ -f ".maintenance_mode" ]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose-maintenance.yaml"
fi

# Add Backrest (Restic Web UI) if enabled
BACKREST_ENABLED="${BACKREST_ENABLED:-false}"
if [ "$BACKREST_ENABLED" = "true" ]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose-backrest.yaml"
fi

# Add phpMyAdmin if enabled
PHPMYADMIN_ENABLED="${PHPMYADMIN_ENABLED:-false}"
if [ "$PHPMYADMIN_ENABLED" = "true" ]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose-phpmyadmin.yaml"
fi

# Add Filebrowser if enabled
FILEBROWSER_ENABLED="${FILEBROWSER_ENABLED:-false}"
if [ "$FILEBROWSER_ENABLED" = "true" ]; then
    COMPOSE_FILES="$COMPOSE_FILES -f docker-compose-filebrowser.yaml"
fi

export COMPOSE_FILES
