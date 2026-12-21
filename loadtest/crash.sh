#!/usr/bin/env bash
# Crash test: steady load on the production-like API, kill it mid-run (SIGKILL: no graceful shutdown), start it
# again, then reconcile. Requests in flight at the kill fail on the client side; the ledger must have no trace of
# half-done work.  Usage: loadtest/crash.sh [rate]   Needs: docker compose --profile prod up -d api-prod
set -uo pipefail
cd "$(dirname "$0")/.."
mkdir -p loadtest/results
KEY=$(docker compose run --rm -T api python -m app.create_merchant "Crash test" | grep -o 'ldg_[^ ]*')
docker compose --profile load run --rm -T -e API_KEY="$KEY" -e RATE="${1:-100}" -e SCENARIO=steady -e DURATION=40s \
  -e BASE_URL=http://api-prod:8000 k6 run --quiet ledger.js &
LOAD=$!
sleep 20
echo ">>> killing the API in the middle of the load"
docker compose --profile prod kill api-prod
sleep 3
echo ">>> starting it again"
docker compose --profile prod start api-prod
wait $LOAD   # k6 reports the requests that failed while the API was down
echo ">>> reconciling"
docker compose run --rm -T api python -m app.reconcile
