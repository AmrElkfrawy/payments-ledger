"""Outbox events, webhook fan-out, delivery, retries and replay, against real HTTP and real PostgreSQL."""

import json
import random
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import worker
from app.db import SessionLocal, engine
from app.ledger import transfer
from app.webhooks import TOLERANCE, sign, verify
from tests.helpers import post


class Receiver:
    """A real HTTP server in a thread. behaviour() decides each answer: an int status, or "timeout".
    With no secret_of, signatures aren't checked (for tests about something else)."""

    def __init__(self, secret_of=lambda: None, behaviour=lambda: 200):
        self.received, self.bad_signatures, self.lock = [], [], threading.Lock()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                with receiver.lock:
                    secret = secret_of()
                    if secret is None or verify(secret, self.headers["Ledger-Signature"], body):
                        receiver.received.append((int(self.headers["Ledger-Event-Id"]), json.loads(body)))
                    else:
                        receiver.bad_signatures.append(body)
                answer = behaviour()
                if answer == "timeout":
                    time.sleep(worker.TIMEOUT * 2)  # the worker gives up first: it will send this event again
                    answer = 200
                try:
                    self.send_response(answer)
                    self.end_headers()
                except OSError:
                    pass  # the worker already hung up

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}/hooks"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fast_retries(monkeypatch):
    monkeypatch.setattr(worker, "BASE_DELAY", 0.01)
    monkeypatch.setattr(worker, "MAX_DELAY", 0.05)
    monkeypatch.setattr(worker, "TIMEOUT", 0.2)


@pytest.fixture
def setup(client, shop):
    """The shop from conftest plus a receiver and a webhook endpoint pointing at it."""
    secret = {}
    receiver = Receiver(secret_of=lambda: secret["value"])
    endpoint = post(client, "/webhook-endpoints", shop["headers"], {"url": receiver.url}).json()
    secret["value"] = endpoint["secret"]
    yield shop, receiver, endpoint
    receiver.close()


def pay(client, shop, amount=10):
    return post(client, "/transfers", shop["headers"], {"from_account_id": shop["customer"],
                "to_account_id": shop["shop"], "amount": amount, "currency": "EGP"})


def run_worker_once():
    with SessionLocal() as session:
        worker.fan_out(session)
    with SessionLocal() as session:
        worker.deliver_due(session)


def events(db):
    rows = db.execute(text("SELECT id, type, payload FROM outbox_events ORDER BY id")).all()
    db.commit()
    return rows


def deliveries(db):
    rows = db.execute(text("SELECT id, event_id, status, attempts, last_status_code FROM webhook_deliveries "
                           "ORDER BY id")).all()
    db.commit()
    return rows


# Signatures

def test_a_signature_verifies_only_with_the_right_secret_body_and_time():
    header = sign("whsec_a", '{"id":1}', timestamp=1_000_000)

    assert verify("whsec_a", header, '{"id":1}', now=1_000_000 + TOLERANCE)
    assert not verify("whsec_b", header, '{"id":1}', now=1_000_000)  # wrong secret
    assert not verify("whsec_a", header, '{"id":2}', now=1_000_000)  # body changed
    assert not verify("whsec_a", header, '{"id":1}', now=1_000_000 + TOLERANCE + 1)  # replayed too late
    assert not verify("whsec_a", "garbage", '{"id":1}', now=1_000_000)


# The outbox

def test_every_money_movement_writes_its_event(client, db, shop):
    headers = shop["headers"]
    entry = pay(client, shop).json()["id"]
    hold = post(client, "/holds", headers, {"account_id": shop["customer"], "amount": 100, "currency": "EGP"}).json()
    post(client, f"/holds/{hold['id']}/capture", headers, {"to_account_id": shop["shop"], "amount": 60})
    post(client, "/refunds", headers, {"hold_id": hold["id"], "amount": 10})
    voided = post(client, "/holds", headers, {"account_id": shop["customer"], "amount": 5, "currency": "EGP"}).json()
    post(client, f"/holds/{voided['id']}/void", headers)
    post(client, f"/entries/{entry}/reverse", headers)

    types = [row.type for row in events(db)]
    # the first event is the shop fixture's own funding transfer
    assert types == ["transfer.created", "transfer.created", "hold.created", "hold.captured", "refund.created",
                     "hold.created", "hold.voided", "entry.reversed"]
    assert events(db)[1].payload == {"entry_id": entry, "from_account_id": shop["customer"],
                                     "to_account_id": shop["shop"], "amount": 10, "currency": "EGP",
                                     "description": ""}


def test_refused_or_rolled_back_work_writes_no_event(client, db, shop, merchant):
    before = len(events(db))
    assert pay(client, shop, amount=10_000).status_code == 422  # insufficient funds: the savepoint undoes it all
    with Session(engine) as session:
        transfer(session, merchant[0], shop["customer"], shop["shop"], 10, "EGP")
        session.rollback()  # e.g. the request crashed after the transfer

    assert len(events(db)) == before


def test_an_idempotent_retry_writes_no_second_event(client, db, shop):
    before = len(events(db))
    body = {"from_account_id": shop["customer"], "to_account_id": shop["shop"], "amount": 10, "currency": "EGP"}
    post(client, "/transfers", shop["headers"], body, key="pay-1")
    post(client, "/transfers", shop["headers"], body, key="pay-1")

    assert len(events(db)) == before + 1


# Fan-out

def test_an_endpoint_only_gets_the_event_types_it_asked_for(client, db, shop):
    receiver = Receiver()
    try:
        post(client, "/webhook-endpoints", shop["headers"], {"url": receiver.url, "events": ["hold.created"]})
        pay(client, shop)
        post(client, "/holds", shop["headers"], {"account_id": shop["customer"], "amount": 1, "currency": "EGP"})
        with SessionLocal() as session:
            worker.fan_out(session)
    finally:
        receiver.close()

    by_type = db.execute(text("SELECT e.type FROM webhook_deliveries d JOIN outbox_events e ON e.id = d.event_id")).all()
    assert [row.type for row in by_type] == ["hold.created"]


def test_events_go_only_to_their_own_merchants_endpoints(client, db, shop, other_merchant):
    receiver = Receiver()
    try:
        post(client, "/webhook-endpoints", other_merchant[1], {"url": receiver.url})
        pay(client, shop)
        with SessionLocal() as session:
            worker.fan_out(session)
    finally:
        receiver.close()

    assert deliveries(db) == []


def test_fanning_out_twice_creates_each_delivery_once(client, db, setup):
    shop, _, _ = setup
    pay(client, shop)
    with SessionLocal() as session:
        first = worker.fan_out(session)
    db.execute(text("UPDATE outbox_events SET dispatched_at = NULL"))  # as if a worker crashed before noting it
    db.commit()
    with SessionLocal() as session:
        worker.fan_out(session)

    assert first == 2  # the shop fixture's funding transfer, and this one
    assert len(deliveries(db)) == 2  # the unique (event, endpoint) pair kept the second pass from duplicating


# Delivery and retries

def test_a_delivery_is_signed_and_marked_succeeded(client, db, setup, fast_retries):
    shop, receiver, _ = setup
    entry = pay(client, shop).json()["id"]

    run_worker_once()

    assert receiver.bad_signatures == []
    assert receiver.received[-1][1]["type"] == "transfer.created"
    assert receiver.received[-1][1]["data"]["entry_id"] == entry
    assert {row.status for row in deliveries(db)} == {"succeeded"}


def test_a_failing_receiver_is_retried_then_given_up_on(client, db, shop, fast_retries, monkeypatch):
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 3)
    receiver = Receiver(behaviour=lambda: 503)
    try:
        post(client, "/webhook-endpoints", shop["headers"], {"url": receiver.url, "events": ["hold.created"]})
        post(client, "/holds", shop["headers"], {"account_id": shop["customer"], "amount": 1, "currency": "EGP"})
        run_worker_once()
        deadline = time.monotonic() + 10
        while deliveries(db)[0].status == "pending" and time.monotonic() < deadline:
            run_worker_once()
    finally:
        receiver.close()

    (delivery,) = deliveries(db)
    assert (delivery.status, delivery.attempts, delivery.last_status_code) == ("failed", 3, 503)
    assert len(receiver.received) == 3


def test_a_redirect_counts_as_a_failure(client, db, shop, fast_retries):
    receiver = Receiver(behaviour=lambda: 301)
    try:
        post(client, "/webhook-endpoints", shop["headers"], {"url": receiver.url, "events": ["hold.created"]})
        post(client, "/holds", shop["headers"], {"account_id": shop["customer"], "amount": 1, "currency": "EGP"})
        run_worker_once()
    finally:
        receiver.close()

    (delivery,) = deliveries(db)
    assert (delivery.status, delivery.last_status_code) == ("pending", 301)


def test_a_reply_that_is_not_http_is_a_failed_attempt_and_others_still_go_out(client, db, setup):
    shop, receiver, _ = setup
    garbage = socket.create_server(("127.0.0.1", 0))  # answers like an SSH server, not an HTTP one

    def answer_garbage():
        while True:
            try:
                conn, _ = garbage.accept()
            except OSError:
                return  # closed at the end of the test
            with conn:
                conn.recv(65536)
                conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")

    threading.Thread(target=answer_garbage, daemon=True).start()
    try:
        post(client, "/webhook-endpoints", shop["headers"],
             {"url": f"http://127.0.0.1:{garbage.getsockname()[1]}/hooks"})
        pay(client, shop)
        run_worker_once()
    finally:
        garbage.close()

    good, bad = (db.execute(text("SELECT status, attempts, last_status_code, last_error FROM webhook_deliveries "
                                 "WHERE endpoint_id = :e"), {"e": e}).all() for e in sorted(endpoint_ids(db)))
    db.commit()
    assert good and {(r.status, r.attempts) for r in good} == {("succeeded", 1)}  # the bad reply stopped nothing
    assert bad and {(r.status, r.attempts, r.last_status_code) for r in bad} == {("pending", 1, None)}
    assert all("BadStatusLine" in r.last_error for r in bad)
    assert len(receiver.received) == len(good)


def endpoint_ids(db):
    return db.scalars(text("SELECT id FROM webhook_endpoints")).all()


def test_a_crash_mid_batch_keeps_the_deliveries_already_sent(client, db, setup, monkeypatch):
    shop, receiver, _ = setup
    for _ in range(3):
        pay(client, shop)
    with SessionLocal() as session:
        worker.fan_out(session)
    total = len(deliveries(db))

    real_send, sent = worker.send, []

    def send_then_die(*args):
        if len(sent) == 2:
            raise RuntimeError("worker killed")  # the process dies before recording the third delivery
        sent.append(args)
        return real_send(*args)

    monkeypatch.setattr(worker, "send", send_then_die)
    with SessionLocal() as session, pytest.raises(RuntimeError):
        worker.deliver_due(session)

    statuses = [row.status for row in deliveries(db)]
    assert statuses.count("succeeded") == 2  # committed one by one: a restart won't send these two again
    assert statuses.count("pending") == total - 2


def test_backoff_doubles_with_full_jitter_and_is_capped():
    for attempts in (1, 2, 5, 30):
        ceiling = min(worker.MAX_DELAY, worker.BASE_DELAY * 2 ** (attempts - 1))
        waits = [worker.backoff(attempts) for _ in range(500)]
        assert all(0 <= wait <= ceiling for wait in waits)
        assert max(waits) > ceiling * 0.8  # really spread over the whole range, not a fixed delay
    assert worker.backoff(30) <= 3600


def test_a_second_worker_skips_rows_the_first_one_holds(client, db, setup):
    shop, _, _ = setup
    pay(client, shop)
    with SessionLocal() as session:
        worker.fan_out(session)

    with SessionLocal() as first:
        first.execute(text("SELECT id FROM webhook_deliveries FOR UPDATE"))  # worker 1 is mid-send on every row
        with SessionLocal() as second:
            second.execute(text("SET lock_timeout = '2s'"))  # waiting would fail here instead of hanging the test
            assert worker.deliver_due(second) == 0  # SKIP LOCKED: nothing for worker 2, and no waiting


# Listing and replay

def test_events_list_their_deliveries_and_page_with_a_cursor(client, setup, fast_retries):
    shop, _, endpoint = setup
    for _ in range(2):
        pay(client, shop)
    run_worker_once()

    first = client.get("/events?limit=2", headers=shop["headers"]).json()
    second = client.get(f"/events?limit=2&after={first['next_after']}", headers=shop["headers"]).json()

    assert [e["type"] for e in first["data"] + second["data"]] == ["transfer.created"] * 3
    assert second["next_after"] is None
    delivery = first["data"][0]["deliveries"][0]
    assert (delivery["endpoint_id"], delivery["status"], delivery["attempts"]) == (endpoint["id"], "succeeded", 1)


def test_events_belong_to_one_merchant(client, setup, other_merchant):
    shop, _, _ = setup
    pay(client, shop)

    assert client.get("/events", headers=other_merchant[1]).json() == {"data": [], "next_after": None}


def test_a_finished_delivery_can_be_replayed_once_at_a_time(client, db, setup, fast_retries, other_merchant):
    shop, receiver, _ = setup
    run_worker_once()  # delivers the funding transfer's event
    delivery_id = deliveries(db)[0].id

    replay = post(client, f"/webhook-deliveries/{delivery_id}/replay", shop["headers"])
    again = post(client, f"/webhook-deliveries/{delivery_id}/replay", shop["headers"])
    theirs = post(client, f"/webhook-deliveries/{delivery_id}/replay", other_merchant[1])
    run_worker_once()

    assert (replay.status_code, replay.json()["status"], replay.json()["attempts"]) == (200, "pending", 0)
    assert again.json()["error"]["code"] == "delivery_pending"
    assert theirs.status_code == 404
    assert [event_id for event_id, _ in receiver.received] == [1, 1]  # sent, then sent again
    assert deliveries(db)[0].status == "succeeded"


# Chaos

def test_a_flaky_receiver_still_gets_every_event_and_nothing_else(client, db, shop, merchant, fast_retries,
                                                                  monkeypatch):
    """30% of answers are 500, 10% time out. Three workers run at once. Every committed event must arrive with a
    valid signature, at least once; nothing may arrive for work that was refused or rolled back."""
    monkeypatch.setattr(worker, "MAX_ATTEMPTS", 25)  # 0.4^25: never gives up by bad luck, so the test can't flake
    rng, rng_lock = random.Random(7), threading.Lock()

    def flaky():
        with rng_lock:
            roll = rng.random()
        return 500 if roll < 0.3 else "timeout" if roll < 0.4 else 200

    secret = {}
    receiver = Receiver(secret_of=lambda: secret["value"], behaviour=flaky)
    secret["value"] = post(client, "/webhook-endpoints", shop["headers"], {"url": receiver.url}).json()["secret"]
    for n in range(40):
        pay(client, shop, amount=1)
        if n % 10 == 0:
            assert pay(client, shop, amount=100_000).status_code == 422  # refused: no event
            with Session(engine) as session:  # committed nothing: no event
                transfer(session, merchant[0], shop["customer"], shop["shop"], 1, "EGP")
                session.rollback()

    stop = threading.Event()
    workers = [threading.Thread(target=worker.run_forever, args=(stop, 0.02)) for _ in range(3)]
    for thread in workers:
        thread.start()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        pending = db.execute(text("SELECT (SELECT count(*) FROM outbox_events WHERE dispatched_at IS NULL)"
                                  " + (SELECT count(*) FROM webhook_deliveries WHERE status <> 'succeeded')")).scalar()
        db.commit()
        if pending == 0:
            break
        time.sleep(0.1)
    stop.set()
    for thread in workers:
        thread.join()
    receiver.close()

    committed = {row.id for row in events(db)}
    received = [event_id for event_id, _ in receiver.received]
    assert receiver.bad_signatures == []
    assert set(received) == committed  # every event arrived
    # ...and every event is about money that really moved: one per transfer entry, none for rolled-back work.
    transfers = {row.id for row in db.execute(text("SELECT id FROM journal_entries WHERE kind = 'transfer'"))}
    db.commit()
    assert {body["data"]["entry_id"] for _, body in receiver.received} == transfers
    assert len(received) > len(committed)  # timeouts really caused re-sends: this is at-least-once
    assert {row.status for row in deliveries(db)} == {"succeeded"}
