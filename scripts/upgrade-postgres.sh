#!/bin/bash
# ==============================================================================
# UPGRADE POSTGRES SCRIPT
# Safely upgrades PostgreSQL by dumping the data, backing up the data folder,
# and restoring the data into the new version container.
#
# Usage:
#   make upgrade-postgres                          # migrate to the tag already
#                                                  # set in docker-compose-security.yaml
#   make upgrade-postgres VERSION=19.0-alpine3.23  # rewrite the tag AND migrate
#
# Behavior is driven by comparing the compose tag against the RUNNING server
# version: same tag -> nothing to do; same major -> restart only; different
# major -> full dump/restore migration.
# ==============================================================================
set -e

# Change to root of the project
cd "$(dirname "$0")/.."

NEW_VERSION=$1

# Source .env to get DB credentials
if [ -f .env ]; then
  source ./.env
fi
DB_USER=${CROWDSEC_DB_USER:-crowdsec}
DB_NAME=${CROWDSEC_DB_NAME:-crowdsec}
PROJECT_NAME=${PROJECT_NAME:-stack}

echo "🔍 Locating crowdsec-db container..."
DB_CONTAINER=$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=crowdsec-db" --filter "status=running" | head -n 1)
if [ -z "$DB_CONTAINER" ]; then
    echo "❌ ERROR: crowdsec-db container is not running."
    echo "Please ensure the stack is running with 'make start' before upgrading."
    exit 1
fi

echo "🔍 Checking if the current database container is healthy..."
if ! docker inspect -f '{{.State.Health.Status}}' "$DB_CONTAINER" 2>/dev/null | grep -q "healthy"; then
    echo "❌ ERROR: Container $DB_CONTAINER is not healthy."
    echo "You must revert to the old PostgreSQL image version in docker-compose-security.yaml"
    echo "and run 'make start' so the database is running and healthy before you can upgrade."
    exit 1
fi

# Optional argument: rewrite the compose tag ourselves. Without it, the tag
# already present in docker-compose-security.yaml is the migration target.
if [ -n "$NEW_VERSION" ]; then
    echo "🔄 Updating docker-compose-security.yaml to version $NEW_VERSION..."
    # Using Python for reliable YAML replacement without regex edge cases
    python3 -c "
import sys, re
file_path = 'docker-compose-security.yaml'
with open(file_path, 'r') as f:
    content = f.read()

new_content = re.sub(r'image:\s*postgres:.*', f'image: postgres:{sys.argv[1]}', content)

with open(file_path, 'w') as f:
    f.write(new_content)
" "$NEW_VERSION"
    echo "✅ Configuration updated."
fi

TARGET_TAG=$(grep -E '^[[:space:]]*image:[[:space:]]*postgres:' docker-compose-security.yaml | awk '{print $2}' | tr -d "'\"" | head -n 1 | sed 's/^postgres://')
if [ -z "$TARGET_TAG" ]; then
    echo "❌ ERROR: Could not read the postgres image tag from docker-compose-security.yaml."
    exit 1
fi

RUNNING_TAG=$(docker inspect -f '{{.Config.Image}}' "$DB_CONTAINER")
RUNNING_VERSION=$(docker exec "$DB_CONTAINER" psql -U "$DB_USER" -d "$DB_NAME" -tAc "SHOW server_version;" 2>/dev/null | tr -d '[:space:]')
if [ -z "$RUNNING_VERSION" ]; then
    echo "❌ ERROR: Could not read the running server version from the crowdsec-db container."
    exit 1
fi

if [ "$RUNNING_TAG" = "postgres:$TARGET_TAG" ]; then
    echo "✅ The running container is already postgres:$TARGET_TAG — nothing to do."
    exit 0
fi

TARGET_MAJOR=${TARGET_TAG%%.*}
RUNNING_MAJOR=${RUNNING_VERSION%%.*}

if [ "$TARGET_MAJOR" = "$RUNNING_MAJOR" ]; then
    echo "ℹ️  Target tag $TARGET_TAG has the same major version as the running one ($RUNNING_VERSION)."
    echo "   No data migration is needed — just run 'make restart' to pick up the new tag."
    exit 0
fi

if [ "$TARGET_MAJOR" -lt "$RUNNING_MAJOR" ]; then
    echo "⚠️  WARNING: this is a MAJOR DOWNGRADE ($RUNNING_VERSION → $TARGET_TAG)."
    echo "   PostgreSQL does not guarantee that a dump restores into an older major."
fi

DUMP_FILE="/tmp/crowdsec_pg_upgrade_dump.sql"

# Pre-flight: verify we will be able to rename the data dir AFTER the stack
# is stopped. Docker creates the bind-mount tree as root when missing, and a
# root-owned parent makes the mv fail once the stack is already down.
DATA_DIR="./data/crowdsec/postgres"
DATA_PARENT=$(dirname "$DATA_DIR")
if [ ! -d "$DATA_DIR" ]; then
    echo "❌ ERROR: $DATA_DIR does not exist — nothing to migrate."
    exit 1
fi
if [ ! -w "$DATA_PARENT" ]; then
    echo "❌ ERROR: $DATA_PARENT is not writable by $(whoami) — the data-dir"
    echo "   rename would fail once the stack is already stopped (docker usually"
    echo "   creates the bind-mount tree as root). Fix the parent dir only — do"
    echo "   NOT recurse into the postgres data files, they must keep their uid:"
    echo "     sudo chown $(whoami):$(id -gn) $DATA_PARENT"
    exit 1
fi

# Cleanup temporary dump file on exit or interruption
cleanup() {
    rm -f "$DUMP_FILE"
}
trap cleanup EXIT INT TERM

echo "🔁 Migrating database $RUNNING_VERSION → $TARGET_TAG..."
echo "📦 Exporting current database data..."
# Create dump file with strict 0600 permissions to protect database contents in /tmp
(umask 077 && : > "$DUMP_FILE")
chmod 600 "$DUMP_FILE"

# Use -c to clean (drop) database objects before recreating them. 
# This prevents conflicts if CrowdSec initializes a fresh schema on boot.
docker exec "$DB_CONTAINER" pg_dump -c -U "$DB_USER" "$DB_NAME" > "$DUMP_FILE"
echo "✅ Database exported successfully to $DUMP_FILE"

echo "🛑 Stopping the stack..."
make stop

echo "💾 Backing up old PostgreSQL data directory..."
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_DIR="./data/crowdsec/postgres_backup_$TIMESTAMP"
if [ -d "./data/crowdsec/postgres" ]; then
    mv ./data/crowdsec/postgres "$BACKUP_DIR"
    echo "✅ Old data directory moved to $BACKUP_DIR (kept until you delete it)"
else
    echo "⚠️ Warning: ./data/crowdsec/postgres not found. Skipping backup."
fi

if docker compose version >/dev/null 2>&1; then
    COMPOSE_CMD="docker compose"
else
    COMPOSE_CMD="docker-compose"
fi

echo "🚀 Starting new PostgreSQL container to initialize database..."
$COMPOSE_CMD -p "$PROJECT_NAME" -f docker-compose-security.yaml up -d crowdsec-db

echo "⏳ Waiting for the new database container to become ready..."
MAX_RETRIES=30
RETRY_COUNT=0
NEW_DB_CONTAINER=""
while true; do
    NEW_DB_CONTAINER=$(docker ps -q --filter "label=com.docker.compose.project=$PROJECT_NAME" --filter "label=com.docker.compose.service=crowdsec-db" | head -n 1)
    if [ -n "$NEW_DB_CONTAINER" ] && docker inspect -f '{{.State.Health.Status}}' "$NEW_DB_CONTAINER" 2>/dev/null | grep -q "healthy"; then
        break
    fi
    if [ $RETRY_COUNT -ge $MAX_RETRIES ]; then
        echo "❌ ERROR: New database container failed to become healthy."
        exit 1
    fi
    sleep 2
    RETRY_COUNT=$((RETRY_COUNT+1))
done

echo "📥 Importing data into the new PostgreSQL $TARGET_TAG database..."
docker exec -i "$NEW_DB_CONTAINER" psql -U "$DB_USER" "$DB_NAME" < "$DUMP_FILE"
echo "✅ Data restored successfully."

echo "🧹 Cleaning up temporary dump file..."
rm -f "$DUMP_FILE"

echo "🚀 Starting the full stack..."
make start

echo "✅ PostgreSQL upgrade completed successfully!"
