#!/bin/sh
# Container entrypoint: prepare the data volume, then run the given command.
set -e

DB="${FUND_MONITOR_DB:-/app/data/fund_monitor.db}"
SEED="/seed/fund_monitor.db"

mkdir -p "$(dirname "$DB")" /app/logs

# First start only: import an existing database (./data/fund_monitor.db on the
# host is mounted read-only at /seed). The volume copy is never overwritten.
if [ ! -f "$DB" ] && [ -f "$SEED" ]; then
  echo "entrypoint: importing existing database from $SEED -> $DB"
  cp "$SEED" "$DB"
fi
if [ ! -f "$DB" ]; then
  echo "entrypoint: no database yet; it will be created. Use the 'update data' button to fetch from TSETMC."
fi

echo "entrypoint: starting: $*"
exec "$@"
