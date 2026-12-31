"""Integration tests for Stripe twin wire depth, metadata merge, decline cards, and MCP tools."""

from __future__ import annotations

import socket
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import stripe
import uvicorn
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.server import ServerConfig, create_app
from veritwin.twins._conformance.suite import assert_twin_conforms
from veritwin.twins.stripe import StripeTwin
from veritwin.twins.stripe.models import merge_stripe_metadata
from veritwin.twins.stripe.seeds import get_stripe_seed


@dataclass(frozen=True, slots=True)
class LiveStripeServer:
    base_url: str
    conn: sqlite3.Connection
    client: stripe.StripeClient
    twin: StripeTwin


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def live_stripe(tmp_path: Path) -> Iterator[LiveStripeServer]:
    db_path = tmp_path / "stripe_depth.db"
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    configure_sqlite_connection(conn)

    twin = StripeTwin()
    twin.initialize(conn, get_stripe_seed())

    app = FastAPI(title="VeriTwin Stripe Depth Test")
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
        "sk_test_twin_depth_001",
        base_addresses={"api": base_url},
        max_network_retries=0,
    )
    try:
        yield LiveStripeServer(base_url=base_url, conn=conn, client=client, twin=twin)
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        conn.close()


def test_merge_stripe_metadata_helper() -> None:
    existing = {"env": "prod", "tier": "pro", "owner": "alice"}
    merged = merge_stripe_metadata(existing, {"tier": "enterprise", "owner": "", "region": "us"})
    assert merged == {"env": "prod", "tier": "enterprise", "region": "us"}
    assert existing == {"env": "prod", "tier": "pro", "owner": "alice"}

    cleared = merge_stripe_metadata(merged, {"env": None})
    assert cleared == {"tier": "enterprise", "region": "us"}


def test_stripe_depth_conformance_and_seeds(live_stripe: LiveStripeServer) -> None:
    report = assert_twin_conforms(live_stripe.twin, fixture=get_stripe_seed())
    assert report.twin_name == "stripe"
    assert report.tool_count == 13
    assert "stripe_products" in report.tables_verified
    assert "stripe_prices" in report.tables_verified
    assert "stripe_payment_methods" in report.tables_verified
    assert "stripe_checkout_sessions" in report.tables_verified

    client = live_stripe.client
    pro = client.v1.products.retrieve("prod_twin_pro")
    ent = client.v1.products.retrieve("prod_twin_enterprise")
    assert pro.name == "Pro Plan"
    assert ent.name == "Enterprise Plan"

    pro_price = client.v1.prices.retrieve("price_pro_monthly")
    ent_price = client.v1.prices.retrieve("price_enterprise_monthly")
    assert pro_price.unit_amount == 4900
    assert pro_price.currency == "usd"
    assert ent_price.unit_amount == 5000
    assert ent_price.currency == "usd"

    pm = client.v1.payment_methods.retrieve("pm_twin_alice_visa")
    assert pm.customer == "cus_twin_alice"
    assert pm.type == "card"


def test_stripe_sdk_products_crud_and_metadata_deletion(live_stripe: LiveStripeServer) -> None:
    client = live_stripe.client

    created = client.v1.products.create(
        params={
            "name": "Analytics Add-on",
            "description": "Real-time metrics",
            "metadata": {"keep": "yes", "drop_me": "bye", "tier": "v1"},
        }
    )
    assert created.id.startswith("prod_twin_")
    assert created.active is True
    assert created.metadata is not None
    assert dict(created.metadata) == {"keep": "yes", "drop_me": "bye", "tier": "v1"}

    updated = client.v1.products.update(
        created.id,
        params={
            "description": "Updated metrics",
            "active": False,
            "metadata": {"drop_me": "", "tier": "v2", "added": "ok"},
        },
    )
    assert updated.description == "Updated metrics"
    assert updated.active is False
    assert updated.metadata is not None
    assert dict(updated.metadata) == {"keep": "yes", "tier": "v2", "added": "ok"}

    fetched = client.v1.products.retrieve(created.id)
    assert fetched.active is False
    assert fetched.metadata is not None
    assert "drop_me" not in fetched.metadata

    inactive = client.v1.products.list(params={"active": False})
    assert [p.id for p in inactive.data] == [created.id]

    active_page1 = client.v1.products.list(params={"active": True, "limit": 1})
    assert len(active_page1.data) == 1
    assert active_page1.has_more is True
    active_page2 = client.v1.products.list(
        params={"active": True, "limit": 1, "starting_after": active_page1.data[0].id}
    )
    assert len(active_page2.data) == 1
    assert active_page2.has_more is False

    # Metadata deletion also works on customers, payment_intents, and subscriptions.
    cus = client.v1.customers.create(
        params={"email": "meta@acme.dev", "metadata": {"a": "1", "b": "2"}}
    )
    cus_upd = client.v1.customers.update(cus.id, params={"metadata": {"b": "", "c": "3"}})
    assert cus_upd.metadata is not None
    assert dict(cus_upd.metadata) == {"a": "1", "c": "3"}

    pi = client.v1.payment_intents.create(
        params={
            "amount": 1500,
            "currency": "usd",
            "customer": cus.id,
            "metadata": {"x": "10", "y": "20"},
        }
    )
    pi_upd = client.v1.payment_intents.update(pi.id, params={"metadata": {"y": "", "z": "30"}})
    assert pi_upd.metadata is not None
    assert dict(pi_upd.metadata) == {"x": "10", "z": "30"}

    sub = client.v1.subscriptions.create(
        params={
            "customer": cus.id,
            "items": [{"price": "price_pro_monthly", "quantity": 1}],
            "metadata": {"k1": "v1", "k2": "v2"},
        }
    )
    sub_upd = client.v1.subscriptions.update(sub.id, params={"metadata": {"k1": "", "k3": "v3"}})
    assert sub_upd.metadata is not None
    assert dict(sub_upd.metadata) == {"k2": "v2", "k3": "v3"}


def test_stripe_sdk_prices_and_payment_methods(live_stripe: LiveStripeServer) -> None:
    client = live_stripe.client

    one_time = client.v1.prices.create(
        params={
            "product": "prod_twin_pro",
            "currency": "usd",
            "unit_amount": 9900,
            "metadata": {"kind": "setup"},
        }
    )
    assert one_time.id.startswith("price_twin_")
    assert one_time.type == "one_time"
    assert one_time.recurring is None
    assert one_time.unit_amount == 9900

    recurring = client.v1.prices.create(
        params={
            "product": "prod_twin_pro",
            "currency": "usd",
            "unit_amount": 49000,
            "recurring": {"interval": "year"},
        }
    )
    assert recurring.type == "recurring"
    assert recurring.recurring is not None
    assert recurring.recurring["interval"] == "year"

    fetched_price = client.v1.prices.retrieve(recurring.id)
    assert fetched_price.id == recurring.id

    pro_prices = client.v1.prices.list(params={"product": "prod_twin_pro"})
    pro_price_ids = {p.id for p in pro_prices.data}
    assert {one_time.id, recurring.id, "price_pro_monthly"}.issubset(pro_price_ids)

    pm = client.v1.payment_methods.create(
        params={
            "type": "card",
            "card": {"number": "4242424242424242", "exp_month": 6, "exp_year": 2031},
            "metadata": {"source": "sdk"},
        }
    )
    assert pm.id.startswith("pm_twin_")
    assert pm.customer is None

    attached = client.v1.payment_methods.attach(pm.id, params={"customer": "cus_twin_bob"})
    assert attached.customer == "cus_twin_bob"

    bob_pms = client.v1.payment_methods.list(params={"customer": "cus_twin_bob"})
    assert [m.id for m in bob_pms.data] == [pm.id]

    detached = client.v1.payment_methods.detach(pm.id)
    assert detached.customer is None
    assert client.v1.payment_methods.list(params={"customer": "cus_twin_bob"}).data == []


def test_stripe_sdk_checkout_sessions_lifecycle(live_stripe: LiveStripeServer) -> None:
    client = live_stripe.client
    headers = {"Authorization": "Bearer sk_test_twin_depth_001"}

    # Price reference + inline price_data computes exact amount_total.
    session = client.v1.checkout.sessions.create(
        params={
            "mode": "payment",
            "customer": "cus_twin_alice",
            "success_url": "https://example.com/success",
            "cancel_url": "https://example.com/cancel",
            "line_items": [
                {"price": "price_pro_monthly", "quantity": 2},
                {
                    "price_data": {
                        "currency": "usd",
                        "unit_amount": 1500,
                        "product_data": {"name": "Onboarding fee"},
                    },
                    "quantity": 1,
                },
            ],
            "metadata": {"cart_id": "cart_1"},
        }
    )
    assert session.id.startswith("cs_twin_")
    assert session.status == "open"
    assert session.payment_status == "unpaid"
    assert session.amount_total == 4900 * 2 + 1500
    assert session.currency == "usd"
    assert session.url is not None and session.id in session.url

    retrieved = client.v1.checkout.sessions.retrieve(session.id)
    assert retrieved.id == session.id

    listed = client.v1.checkout.sessions.list(params={"customer": "cus_twin_alice"})
    assert session.id in [s.id for s in listed.data]

    # Complete via REST action endpoint.
    complete_resp = httpx.post(
        f"{live_stripe.base_url}/v1/checkout/sessions/{session.id}/complete",
        headers=headers,
    )
    assert complete_resp.status_code == 200
    completed = complete_resp.json()
    assert completed["status"] == "complete"
    assert completed["payment_status"] == "paid"
    assert completed["payment_intent"] is not None

    pi = client.v1.payment_intents.retrieve(completed["payment_intent"])
    assert pi.status == "succeeded"
    assert pi.amount == 11300
    assert pi.latest_charge is not None

    ch = client.v1.charges.retrieve(str(pi.latest_charge))
    assert ch.status == "succeeded"
    assert ch.amount == 11300

    events = client.v1.events.list(params={"type": "checkout.session.completed"})
    assert any(e.data["object"]["id"] == session.id for e in events.data)

    # Expire a new open session and verify completing it returns 400.
    to_expire = client.v1.checkout.sessions.create(
        params={
            "mode": "payment",
            "success_url": "https://example.com/ok",
            "line_items": [{"price": "price_pro_monthly", "quantity": 1}],
        }
    )
    expired = client.v1.checkout.sessions.expire(to_expire.id)
    assert expired.status == "expired"

    bad_complete = httpx.post(
        f"{live_stripe.base_url}/v1/checkout/sessions/{to_expire.id}/complete",
        headers=headers,
    )
    assert bad_complete.status_code == 400
    assert bad_complete.json()["error"]["type"] == "invalid_request_error"


@pytest.mark.parametrize(
    ("payment_method", "expected_code", "expected_decline_code"),
    [
        ("pm_card_chargeDeclined", "card_declined", "generic_decline"),
        ("pm_card_chargeDeclinedInsufficientFunds", "card_declined", "insufficient_funds"),
        ("pm_card_chargeDeclinedExpiredCard", "expired_card", "expired_card"),
        ("pm_card_authenticationRequired", "authentication_required", "authentication_required"),
    ],
)
def test_stripe_sdk_decline_test_cards(
    live_stripe: LiveStripeServer,
    payment_method: str,
    expected_code: str,
    expected_decline_code: str,
) -> None:
    client = live_stripe.client
    charges_before = live_stripe.conn.execute("SELECT COUNT(*) FROM stripe_charges").fetchone()[0]

    # Path 1: confirm on create
    with pytest.raises(stripe.CardError) as create_err:
        client.v1.payment_intents.create(
            params={
                "amount": 2500,
                "currency": "usd",
                "customer": "cus_twin_alice",
                "payment_method": payment_method,
                "confirm": True,
            }
        )
    assert create_err.value.http_status == 402
    assert create_err.value.code == expected_code
    err_body = create_err.value.json_body
    assert isinstance(err_body, dict)
    assert err_body["error"]["decline_code"] == expected_decline_code

    # Path 2: create then confirm
    pi = client.v1.payment_intents.create(
        params={
            "amount": 3200,
            "currency": "usd",
            "customer": "cus_twin_alice",
        }
    )
    with pytest.raises(stripe.CardError) as confirm_err:
        client.v1.payment_intents.confirm(pi.id, params={"payment_method": payment_method})
    assert confirm_err.value.http_status == 402
    assert confirm_err.value.code == expected_code
    confirm_body = confirm_err.value.json_body
    assert isinstance(confirm_body, dict)
    assert confirm_body["error"]["decline_code"] == expected_decline_code

    refetched = client.v1.payment_intents.retrieve(pi.id)
    assert refetched.status == "requires_payment_method"
    assert refetched.latest_charge is None

    charges_after = live_stripe.conn.execute("SELECT COUNT(*) FROM stripe_charges").fetchone()[0]
    assert charges_after == charges_before

    failed_events = client.v1.events.list(params={"type": "payment_intent.payment_failed"})
    assert len(failed_events.data) >= 2


def test_stripe_missing_object_error_parity_and_fidelity_hooks(
    live_stripe: LiveStripeServer,
) -> None:
    headers = {"Authorization": "Bearer sk_test_twin_depth_001"}
    expected_params = {
        "/v1/customers/cus_missing": "id",
        "/v1/products/prod_missing": "id",
        "/v1/prices/price_missing": "id",
        "/v1/payment_methods/pm_missing": "payment_method",
        "/v1/checkout/sessions/cs_missing": "id",
        "/v1/payment_intents/pi_missing": "intent",
        "/v1/charges/ch_missing": "id",
        "/v1/refunds/re_missing": "id",
        "/v1/subscriptions/sub_missing": "id",
        "/v1/events/evt_missing": "id",
    }
    for path, expected_param in expected_params.items():
        resp = httpx.get(f"{live_stripe.base_url}{path}", headers=headers)
        assert resp.status_code == 404, f"Expected 404 for {path}, got {resp.status_code}"
        err = resp.json()["error"]
        assert err["code"] == "resource_missing"
        assert err["param"] == expected_param

    # Missing PI/PM on mutations should use the same Stripe param names.
    for method, path, expected_param in (
        ("POST", "/v1/payment_intents/pi_missing", "intent"),
        ("POST", "/v1/payment_intents/pi_missing/confirm", "intent"),
        ("POST", "/v1/payment_intents/pi_missing/cancel", "intent"),
        ("POST", "/v1/payment_methods/pm_missing/attach", "payment_method"),
        ("POST", "/v1/payment_methods/pm_missing/detach", "payment_method"),
    ):
        resp = httpx.request(method, f"{live_stripe.base_url}{path}", headers=headers)
        assert resp.status_code == 404
        assert resp.json()["error"]["param"] == expected_param

    # List endpoints clamp limit > 100 and reject non-integer limits with Stripe 400 JSON.
    clamped = httpx.get(f"{live_stripe.base_url}/v1/customers?limit=101", headers=headers)
    assert clamped.status_code == 200
    bad_limit = httpx.get(f"{live_stripe.base_url}/v1/customers?limit=abc", headers=headers)
    assert bad_limit.status_code == 400
    assert bad_limit.json()["error"]["param"] == "limit"

    # Checkout session rejects prices belonging to an inactive product.
    inactive_prod = live_stripe.client.v1.products.create(
        params={"name": "Archived Plan", "active": False}
    )
    inactive_price = live_stripe.client.v1.prices.create(
        params={"product": inactive_prod.id, "currency": "usd", "unit_amount": 1200}
    )
    inactive_cs = httpx.post(
        f"{live_stripe.base_url}/v1/checkout/sessions",
        headers=headers,
        data={
            "mode": "payment",
            "success_url": "https://example.com/ok",
            "line_items[0][price]": inactive_price.id,
            "line_items[0][quantity]": "1",
        },
    )
    assert inactive_cs.status_code == 400
    assert inactive_cs.json()["error"]["type"] == "invalid_request_error"
    assert inactive_cs.json()["error"]["param"] == "line_items[0][price]"

    twin = live_stripe.twin
    unauth = twin.authenticate_request("GET", "/v1/products", {})
    assert unauth is not None and unauth[0] == 401
    bad_auth = twin.authenticate_request(
        "GET", "/v1/products", {"authorization": "Bearer sk_live_x"}
    )
    assert bad_auth is not None and bad_auth[0] == 401
    ok_auth = twin.authenticate_request(
        "GET", "/v1/products", {"Authorization": "Bearer sk_test_ok"}
    )
    assert ok_auth is None

    stubs = twin.declared_stubs()
    assert any(
        method == "POST" and pat == "/v1/billing_portal/sessions" for method, pat, _ in stubs
    )
    assert any(method == "GET" and pat == "/v1/terminal/readers" for method, pat, _ in stubs)

    absent = twin.absent_paths()
    assert any(pat == "/api/*" for _, pat, _ in absent)
    assert any(pat == "/repos/*" for _, pat, _ in absent)


async def test_stripe_new_mcp_tools_visible_via_rest() -> None:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    try:
        twin = StripeTwin()
        twin.initialize(conn, get_stripe_seed())
        tools = {tool.name: tool for tool in twin.mcp_tools()}

        created_product = await tools["stripe_create_product"].handler(
            conn,
            {"name": "MCP Product", "description": "Created via MCP", "metadata": {"via": "mcp"}},
        )
        assert created_product["id"].startswith("prod_twin_")

        products = await tools["stripe_list_products"].handler(conn, {"active": True})
        assert created_product["id"] in [p["id"] for p in products["data"]]

        prices = await tools["stripe_list_prices"].handler(conn, {"product": "prod_twin_pro"})
        assert [p["id"] for p in prices["data"]] == ["price_pro_monthly"]

        session = await tools["stripe_create_checkout_session"].handler(
            conn,
            {
                "customer": "cus_twin_alice",
                "success_url": "https://example.com/done",
                "line_items": [{"price": "price_pro_monthly", "quantity": 2}],
            },
        )
        assert session["amount_total"] == 9800

        app = FastAPI()
        app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            headers = {"Authorization": "Bearer sk_test_mcp_rest_001"}
            prod_resp = await client.get(
                f"/stripe/v1/products/{created_product['id']}",
                headers=headers,
            )
            assert prod_resp.status_code == 200
            assert prod_resp.json()["name"] == "MCP Product"

            cs_resp = await client.get(
                f"/stripe/v1/checkout/sessions/{session['id']}",
                headers=headers,
            )
            assert cs_resp.status_code == 200
            assert cs_resp.json()["amount_total"] == 9800
    finally:
        conn.close()


async def test_stripe_openapi_mutation_routes_and_trailing_slash_json(tmp_path: Path) -> None:
    app = create_app(
        config=ServerConfig(
            db_path=tmp_path / "routes.db",
            store_dir=tmp_path / "snapshots",
            twins=("stripe",),
            use_default_seeds=True,
        )
    )
    headers = {"Authorization": "Bearer sk_test_routes_001"}
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Product delete rejects products referenced by prices, succeeds otherwise.
        in_use_del = await client.delete("/stripe/v1/products/prod_twin_pro", headers=headers)
        assert in_use_del.status_code == 400
        assert in_use_del.json()["error"]["type"] == "invalid_request_error"

        prod = await client.post(
            "/stripe/v1/products",
            data={"name": "Deletable"},
            headers=headers,
        )
        assert prod.status_code == 200
        prod_id = prod.json()["id"]
        deleted = await client.delete(f"/stripe/v1/products/{prod_id}", headers=headers)
        assert deleted.status_code == 200
        assert deleted.json() == {"id": prod_id, "object": "product", "deleted": True}
        missing_del = await client.delete(f"/stripe/v1/products/{prod_id}", headers=headers)
        assert missing_del.status_code == 404

        # Price, PaymentMethod, Refund, and Checkout Session POST update routes.
        price_upd = await client.post(
            "/stripe/v1/prices/price_pro_monthly",
            data={"active": "false", "metadata[tier]": "legacy"},
            headers=headers,
        )
        assert price_upd.status_code == 200
        assert price_upd.json()["active"] is False
        assert price_upd.json()["metadata"] == {"plan": "pro", "tier": "legacy"}

        pm_upd = await client.post(
            "/stripe/v1/payment_methods/pm_twin_alice_visa",
            data={"card[exp_month]": "9", "card[exp_year]": "2033", "metadata[src]": "updated"},
            headers=headers,
        )
        assert pm_upd.status_code == 200
        assert pm_upd.json()["card"]["exp_month"] == 9
        assert pm_upd.json()["card"]["exp_year"] == 2033
        assert pm_upd.json()["metadata"] == {"label": "primary", "src": "updated"}

        ref = await client.post(
            "/stripe/v1/refunds",
            data={"charge": "ch_twin_001", "amount": "500"},
            headers=headers,
        )
        assert ref.status_code == 200
        ref_id = ref.json()["id"]
        ref_upd = await client.post(
            f"/stripe/v1/refunds/{ref_id}",
            data={"metadata[note]": "goodwill"},
            headers=headers,
        )
        assert ref_upd.status_code == 200
        assert ref_upd.json()["metadata"] == {"note": "goodwill"}

        cs = await client.post(
            "/stripe/v1/checkout/sessions",
            data={"mode": "payment", "success_url": "https://example.com/ok"},
            headers=headers,
        )
        assert cs.status_code == 200
        cs_id = cs.json()["id"]
        cs_upd = await client.post(
            f"/stripe/v1/checkout/sessions/{cs_id}",
            data={"metadata[cart]": "abc"},
            headers=headers,
        )
        assert cs_upd.status_code == 200
        assert cs_upd.json()["metadata"] == {"cart": "abc"}

        # Trailing-slash /stripe/v1/ paths return JSON 401/404 instead of 307 redirects.
        unauth_slash = await client.get("/stripe/v1/charges/", follow_redirects=False)
        assert unauth_slash.status_code == 401
        assert unauth_slash.headers["content-type"].startswith("application/json")

        authed_slash = await client.get(
            "/stripe/v1/charges/ch_twin_001/",
            headers=headers,
            follow_redirects=False,
        )
        assert authed_slash.status_code == 404
        assert authed_slash.headers["content-type"].startswith("application/json")
        assert authed_slash.json()["error"]["type"] == "invalid_request_error"

        # Host-header subdomain routing also catches trailing slashes.
        host_slash = await client.get(
            "/v1/products/",
            headers={**headers, "Host": "stripe.localhost"},
            follow_redirects=False,
        )
        assert host_slash.status_code == 404
        assert host_slash.headers["content-type"].startswith("application/json")
