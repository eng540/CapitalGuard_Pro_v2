#!/bin/bash

# Exit immediately if a command exits with a non-zero status.
set -e

# Run database migrations synchronously
echo "Entrypoint: Running database migrations..."
# ✅ FIX: Removed the '&' to make the command blocking.
# This ensures the script waits for migrations to complete before proceeding.
alembic upgrade head

# Optional one-shot SELECT-only audit (READ ONLY transaction, no raw text). Off unless CG_READONLY_AUDIT=1; never blocks startup.
if [ "$CG_READONLY_AUDIT" = "1" ]; then
  echo "Entrypoint: running SELECT-only audit..."
  PYTHONPATH=src:. timeout 60 python scripts/ro_audit.py || echo "RO_AUDIT failed (ignored)"
fi

# Start the main application using supervisord
echo "Entrypoint: Migrations complete. Starting supervisor..."
exec /usr/bin/supervisord -c /etc/supervisor/conf.d/supervisord.conf