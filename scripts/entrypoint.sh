#!/usr/bin/env sh
set -eu

# Run versioned schema migrations and idempotent synthetic seed before starting the API.
alembic upgrade head
python -m app.db.seed

exec "$@"
