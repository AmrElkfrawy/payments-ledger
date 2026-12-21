"""Prometheus metrics. GET /metrics on the API; the worker serves its own on port 9100.

Two kinds:
- counted in this process as things happen: requests and their latency (API), delivery attempts (worker);
- read from the database at scrape time (LedgerCollector): outbox lag, deliveries by status, the last
  reconciliation. Reading them from the database keeps them right whichever process changed the data.
"""

import logging

from prometheus_client import Counter, Histogram
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import text

from app.db import SessionLocal

log = logging.getLogger("ledger.metrics")

REQUESTS = Counter("ledger_http_requests_total", "HTTP requests answered", ["method", "route", "status"])
LATENCY = Histogram("ledger_http_request_duration_seconds", "Time to answer an HTTP request", ["method", "route"],
                    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5))
WEBHOOK_ATTEMPTS = Counter("ledger_webhook_attempts_total", "Webhook delivery attempts", ["result"])

LEDGER_STATE = text("""
    SELECT
        (SELECT coalesce(extract(epoch FROM now() - min(created_at)), 0)
           FROM outbox_events WHERE dispatched_at IS NULL) AS outbox_lag,
        (SELECT coalesce(extract(epoch FROM now() - min(next_attempt_at)), 0)
           FROM webhook_deliveries WHERE status = 'pending' AND next_attempt_at <= now()) AS delivery_lag,
        (SELECT mismatch_count FROM reconciliation_reports ORDER BY id DESC LIMIT 1) AS mismatches,
        (SELECT extract(epoch FROM finished_at) FROM reconciliation_reports ORDER BY id DESC LIMIT 1) AS reconciled_at
""")


class LedgerCollector(Collector):
    def collect(self):
        up = GaugeMetricFamily("ledger_database_up", "1 if the metrics query reached the database")
        try:
            with SessionLocal() as session:
                state = session.execute(LEDGER_STATE).one()
                statuses = dict(session.execute(text("SELECT status, count(*) FROM webhook_deliveries "
                                                     "GROUP BY status")).all())
        except Exception:
            log.exception("metrics query failed")
            up.add_metric([], 0)
            yield up
            return
        up.add_metric([], 1)
        yield up
        yield GaugeMetricFamily("ledger_outbox_lag_seconds",
                                "Age of the oldest event not yet fanned out to webhooks (0 when none)",
                                value=float(state.outbox_lag))
        yield GaugeMetricFamily("ledger_webhook_delivery_lag_seconds",
                                "How long the most overdue pending delivery has been waiting (0 when none)",
                                value=float(state.delivery_lag))
        deliveries = GaugeMetricFamily("ledger_webhook_deliveries", "Webhook deliveries by status", labels=["status"])
        for status in ("pending", "succeeded", "failed"):
            deliveries.add_metric([status], statuses.get(status, 0))
        yield deliveries
        if state.reconciled_at is not None:  # absent until the job has run once
            yield GaugeMetricFamily("ledger_reconciliation_mismatches", "Mismatches found by the last reconciliation",
                                    value=state.mismatches)
            yield GaugeMetricFamily("ledger_reconciliation_last_run_timestamp_seconds",
                                    "When the last reconciliation finished", value=float(state.reconciled_at))
