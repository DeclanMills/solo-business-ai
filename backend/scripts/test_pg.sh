#!/usr/bin/env bash
# Run the backend pytest suite against a throwaway local PostgreSQL instance.
#
# Safety guarantees:
# - Unsets DATABASE_URL and ambient PG* variables so a live database can never
#   be contacted.
# - Initializes a brand-new cluster under /tmp, binds strictly to 127.0.0.1 on
#   port 55433 (override with PG_TEST_PORT), and creates a database named
#   solo_test.
# - Stops the server and deletes the temporary data directory on exit.

set -euo pipefail

unset DATABASE_URL PGHOST PGPORT PGUSER PGPASSWORD PGDATABASE PGOPTIONS PGSERVICE PGPASSFILE

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

PG_PORT="${PG_TEST_PORT:-55433}"
PG_USER="solo"
PG_DB="solo_test"

for bin in initdb pg_ctl createdb; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "error: required PostgreSQL binary '$bin' not found in PATH" >&2
    exit 1
  fi
done

PG_TMPDIR="$(mktemp -d /tmp/solo-pg-test.XXXXXX)"
PG_DATA="${PG_TMPDIR}/data"
PG_SOCK="${PG_TMPDIR}/sock"
PG_LOG="${PG_TMPDIR}/postgres.log"
mkdir -p "$PG_SOCK"

cleanup() {
  if [ -d "$PG_DATA" ] && pg_ctl -D "$PG_DATA" status >/dev/null 2>&1; then
    pg_ctl -D "$PG_DATA" -m fast stop -w >/dev/null 2>&1 \
      || pg_ctl -D "$PG_DATA" -m immediate stop -w >/dev/null 2>&1 \
      || true
  fi
  rm -rf "$PG_TMPDIR"
}
trap cleanup EXIT INT TERM

initdb -D "$PG_DATA" -U "$PG_USER" --auth=trust --encoding=UTF8 --no-locale >/dev/null

if ! pg_ctl -D "$PG_DATA" -l "$PG_LOG" \
  -o "-h 127.0.0.1 -p ${PG_PORT} -k ${PG_SOCK} -F" \
  start -w >/dev/null; then
  echo "error: failed to start throwaway PostgreSQL on 127.0.0.1:${PG_PORT}" >&2
  [ -f "$PG_LOG" ] && cat "$PG_LOG" >&2
  exit 1
fi

createdb -h 127.0.0.1 -p "$PG_PORT" -U "$PG_USER" "$PG_DB"

export TEST_DATABASE_URL="postgresql://${PG_USER}@127.0.0.1:${PG_PORT}/${PG_DB}"

cd "$BACKEND_DIR"
if [ "$#" -eq 0 ]; then
  env -u DATABASE_URL python -m pytest -q
else
  env -u DATABASE_URL python -m pytest "$@"
fi
