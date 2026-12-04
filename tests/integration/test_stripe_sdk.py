"""Integration tests running the unmodified official stripe-python SDK against StripeTwin."""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import stripe
import uvicorn
from fastapi import FastAPI

from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins.stripe import StripeTwin


@dataclass(frozen=True, slots=True)
class LiveStripeServer:
    base_url: str
    conn: sqlite3.Connection
    client: stripe.StripeClient


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def live_stripe(tmp_path: Path) -> Iterator[LiveStripeServer]:
    db_path = tmp_path / "stripe_twin.db"
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    configure_sqlite_connection(conn)

    twin = StripeTwin()
    twin.initialize(conn)

    app = FastAPI(title="VeriTwin Stripe Test")
    app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while not server.started:
        if time.monotonic() > deadline:
            server.should_exit = True
            raise RuntimeError("StripeTwin uvicorn server failed to start in time.")
        time.sleep(0.02)

    base_url = f"http://127.0.0.1:{port}/stripe"
    client = stripe.StripeClient(
        "sk_test_twin_integration_001",
        base_addresses={"api": base_url},
        max_network_retries=0,
    )
    try:
        yield LiveStripeServer(base_url=base_url, conn=conn, client=client)
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        conn.close()


def test_stripe_sdk_customer_crud_and_pagination(live_stripe: LiveStripeServer) -> None:
    client = live_stripe.client

    created = client.v1.customers.create(
        params={
            "email": "alice@acme.dev",
            "name": "Alice",
            "metadata": {"order_id": "42", "tier": "pro"},
        }
    )
    assert created.id.startswith("cus_twin_")
    assert created.email == "alice@acme.dev"
    assert created.metadata is not None
    assert created.metadata["order_id"] == "42"

    fetched = client.v1.customers.retrieve(created.id)
    assert fetched.id == created.id
    assert fetched.name == "Alice"

    updated = client.v1.customers.update(
        created.id,
        params={"name": "Alice Smith", "metadata": {"tier": "enterprise"}},
    )
    assert updated.name == "Alice Smith"
    assert updated.metadata is not None
    assert updated.metadata["order_id"] == "42"
    assert updated.metadata["tier"] == "enterprise"

    second = client.v1.customers.create(params={"email": "bob@acme.dev", "name": "Bob"})
    page1 = client.v1.customers.list(params={"limit": 1})
    assert len(page1.data) == 1
    assert page1.has_more is True
    assert page1.data[0].id == second.id

    page2 = client.v1.customers.list(params={"limit": 1, "starting_after": second.id})
    assert [c.id for c in page2.data] == [created.id]
    assert page2.has_more is False

    deleted = client.v1.customers.delete(created.id)
    assert deleted.deleted is True
    active_list = client.v1.customers.list()
    assert [c.id for c in active_list.data] == [second.id]


def test_stripe_sdk_payment_intent_confirm_and_cancel(live_stripe: LiveStripeServer) -> None:
    client = live_stripe.client
    customer = client.v1.customers.create(params={"email": "payer@acme.dev"})

    pi = client.v1.payment_intents.create(
        params={"amount": 8000, "currency": "usd", "customer": customer.id}
    )
    assert pi.id.startswith("pi_twin_")
    assert pi.status == "requires_payment_method"
    assert pi.amount_received == 0

    confirmed = client.v1.payment_intents.confirm(pi.id, params={"payment_method": "pm_card_visa"})
    assert confirmed.status == "succeeded"
    assert confirmed.amount_received == 8000
    assert confirmed.latest_charge is not None

    charge_count = live_stripe.conn.execute("SELECT COUNT(*) FROM stripe_charges").fetchone()[0]
    assert charge_count == 1

    pi2 = client.v1.payment_intents.create(
        params={"amount": 2500, "currency": "usd", "customer": customer.id}
    )
    canceled = client.v1.payment_intents.cancel(
        pi2.id, params={"cancellation_reason": "requested_by_customer"}
    )
    assert canceled.status == "canceled"
    assert canceled.cancellation_reason == "requested_by_customer"

    with pytest.raises(stripe.InvalidRequestError):
        client.v1.payment_intents.confirm(pi2.id)


def test_stripe_sdk_idempotency_replay_and_mismatch(live_stripe: LiveStripeServer) -> None:
    client = live_stripe.client
    key = "idem_customer_create_001"

    first = client.v1.customers.create(
        params={"email": "idem@acme.dev"},
        options={"idempotency_key": key},
    )
    replayed = client.v1.customers.create(
        params={"email": "idem@acme.dev"},
        options={"idempotency_key": key},
    )
    assert replayed.id == first.id

    count = live_stripe.conn.execute("SELECT COUNT(*) FROM stripe_customers").fetchone()[0]
    assert count == 1

    with pytest.raises(stripe.IdempotencyError):
        client.v1.customers.create(
            params={"email": "different@acme.dev"},
            options={"idempotency_key": key},
        )


def test_stripe_sdk_auth_rejection(live_stripe: LiveStripeServer) -> None:
    bad_client = stripe.StripeClient(
        "sk_live_forbidden_key",
        base_addresses={"api": live_stripe.base_url},
        max_network_retries=0,
    )
    with pytest.raises(stripe.AuthenticationError):
        bad_client.v1.customers.list()


def test_stripe_sdk_charge_and_refund_balance_cap(live_stripe: LiveStripeServer) -> None:
    client = live_stripe.client
    customer = client.v1.customers.create(params={"email": "refund@acme.dev"})

    charge = client.v1.charges.create(
        params={
            "amount": 8000,
            "currency": "usd",
            "customer": customer.id,
            "description": "Order #42",
        }
    )
    assert charge.id.startswith("ch_twin_")
    assert charge.amount_refunded == 0
    assert charge.refunded is False

    partial = client.v1.refunds.create(
        params={"charge": charge.id, "amount": 5000, "reason": "requested_by_customer"}
    )
    assert partial.id.startswith("re_twin_")
    assert partial.amount == 5000
    assert partial.status == "succeeded"

    after_partial = client.v1.charges.retrieve(charge.id)
    assert after_partial.amount_refunded == 5000
    assert after_partial.refunded is False

    with pytest.raises(stripe.InvalidRequestError) as over_refund:
        client.v1.refunds.create(params={"charge": charge.id, "amount": 4000})
    assert over_refund.value.code == "amount_too_large"

    refund_count = live_stripe.conn.execute("SELECT COUNT(*) FROM stripe_refunds").fetchone()[0]
    assert refund_count == 1

    remainder = client.v1.refunds.create(params={"charge": charge.id})
    assert remainder.amount == 3000

    fully_refunded = client.v1.charges.retrieve(charge.id)
    assert fully_refunded.amount_refunded == 8000
    assert fully_refunded.refunded is True

    with pytest.raises(stripe.InvalidRequestError) as already_refunded:
        client.v1.refunds.create(params={"charge": charge.id, "amount": 100})
    assert already_refunded.value.code == "charge_already_refunded"

    listed_refunds = client.v1.refunds.list(params={"charge": charge.id})
    assert len(listed_refunds.data) == 2


def test_stripe_sdk_subscriptions_and_events(live_stripe: LiveStripeServer) -> None:
    client = live_stripe.client
    customer = client.v1.customers.create(params={"email": "sub@acme.dev"})

    sub = client.v1.subscriptions.create(
        params={
            "customer": customer.id,
            "items": [{"price": "price_pro_monthly", "quantity": 2}],
            "metadata": {"team": "platform"},
        }
    )
    assert sub.id.startswith("sub_twin_")
    assert sub.status == "active"
    assert sub.cancel_at_period_end is False
    sub_items = sub["items"]
    assert sub_items["data"][0]["price"]["id"] == "price_pro_monthly"
    assert sub_items["data"][0]["quantity"] == 2

    updated = client.v1.subscriptions.update(sub.id, params={"cancel_at_period_end": True})
    assert updated.cancel_at_period_end is True

    active_subs = client.v1.subscriptions.list(params={"customer": customer.id, "status": "active"})
    assert [s.id for s in active_subs.data] == [sub.id]

    canceled = client.v1.subscriptions.cancel(sub.id)
    assert canceled.status == "canceled"
    assert canceled.canceled_at is not None

    with pytest.raises(stripe.InvalidRequestError):
        client.v1.subscriptions.cancel(sub.id)

    events = client.v1.events.list(params={"type": "customer.subscription.deleted"})
    assert len(events.data) == 1
    assert events.data[0].type == "customer.subscription.deleted"
