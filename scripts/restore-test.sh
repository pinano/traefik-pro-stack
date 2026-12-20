#!/bin/bash
# =============================================================================
# restore-test.sh — prove that the latest DB dumps actually restore.
# =============================================================================
# Spins up a disposable MariaDB container (same major version as prod),
# loads the chosen dump, counts databases/tables, prints the biggest tables
# and cleans up. Production is never touched: the test container is isolated
# on its own namespace and removed on exit.
#
# Usage:
#   sudo ./scripts/restore-test.sh [dump_file]
#   (default: the newest *.sql in /var/backups/incoming)
#
# Scheduled suggestion: first day of the month, after the nightly dumps.
# =============================================================================
set -uo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/incoming}"
MARIADB_IMAGE="${MARIADB_IMAGE:-mariadb:12.3.3}"   # keep in sync with prod
CONTAINER="restore-test-$$"
ROOT_PW="restore-test-$$"

[ "$(id -u)" -eq 0 ] || { echo "❌ Run with sudo — dumps are root-only (600)."; exit 1; }

DUMP=${1:-}
if [ -z "$DUMP" ]; then
    DUMP=$(ls -1t "$BACKUP_DIR"/*.sql 2>/dev/null | head -n 1)
fi
[ -n "$DUMP" ] && [ -f "$DUMP" ] || { echo "❌ No dump found in $BACKUP_DIR"; exit 1; }

SIZE_MB=$(( $(stat -c %s "$DUMP") / 1024 / 1024 ))
echo "📄 Dump:  $DUMP (${SIZE_MB} MB)"
echo "🖥  Disposable container: $MARIADB_IMAGE"

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1; }
trap cleanup EXIT

docker run -d --rm --name "$CONTAINER" \
    --label DCB-Notifications=none \
    -e MARIADB_ROOT_PASSWORD="$ROOT_PW" \
    "$MARIADB_IMAGE" >/dev/null || { echo "❌ Could not start $MARIADB_IMAGE"; exit 1; }

echo "⏳ Waiting for MariaDB to accept connections..."
READY=0
for _ in $(seq 1 60); do
    if docker exec "$CONTAINER" mariadb-admin ping -uroot -p"$ROOT_PW" --silent 2>/dev/null | grep -q alive; then
        READY=1; break
    fi
    sleep 2
done
[ "$READY" -eq 1 ] || { echo "❌ MariaDB never became ready"; exit 1; }

echo "⏳ Loading dump (${SIZE_MB} MB)..."
START=$(date +%s)
LOAD_ERR=$(docker exec -i "$CONTAINER" mariadb -uroot -p"$ROOT_PW" 2>&1 < "$DUMP")
if [ $? -ne 0 ]; then
    echo "❌ Dump load failed:"
    echo "$LOAD_ERR" | head -5
    exit 1
fi
SECS=$(( $(date +%s) - START ))

echo ""
echo "🔍 Verification (information_schema):"
docker exec "$CONTAINER" mariadb -uroot -p"$ROOT_PW" -e "
    SELECT '   - user databases' AS check_name, COUNT(*) AS value
      FROM information_schema.SCHEMATA
     WHERE SCHEMA_NAME NOT IN ('information_schema','mysql','performance_schema','sys')
    UNION ALL
    SELECT '   - total tables', COUNT(*)
      FROM information_schema.TABLES
     WHERE TABLE_SCHEMA NOT IN ('information_schema','mysql','performance_schema','sys')
    UNION ALL
    SELECT '   - total table rows (approx)', SUM(TABLE_ROWS)
      FROM information_schema.TABLES
     WHERE TABLE_SCHEMA NOT IN ('information_schema','mysql','performance_schema','sys');
    SELECT CONCAT('   - top tables: ', TABLE_SCHEMA, '.', TABLE_NAME, ' (', TABLE_ROWS, ' rows)') AS top_tables
      FROM information_schema.TABLES
     WHERE TABLE_SCHEMA NOT IN ('information_schema','mysql','performance_schema','sys')
     ORDER BY TABLE_ROWS DESC LIMIT 5;
" 2>/dev/null

echo ""
echo "⏱  Load time: ${SECS}s"
echo "✅ RESTORE TEST PASSED — the dump is restorable. Container removed."
