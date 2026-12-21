#!/usr/bin/env bash
# Load test against the running stack, then reconcile.
#   loadtest/run.sh [rate]                                   the dev API (one process), default 100 transfers/s
#   BASE_URL=http://api-prod:8000 loadtest/run.sh [rate]     the production-like API (4 processes)
# Needs the stack up (docker compose up -d, plus --profile prod up -d api-prod) and migrations applied.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p loadtest/results
KEY=$(docker compose run --rm -T api python -m app.create_merchant "Load test" | grep -o 'ldg_[^ ]*')
docker compose --profile load run --rm -T -e API_KEY="$KEY" -e RATE="${1:-100}" \
  -e BASE_URL="${BASE_URL:-http://api:8000}" k6 run --quiet ledger.js
docker compose run --rm -T api python -m app.reconcile
