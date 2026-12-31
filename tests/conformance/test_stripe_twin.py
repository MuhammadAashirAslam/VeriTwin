"""Conformance and cross-protocol shared-state tests for the Stripe twin."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.registry import default_registry
from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins._conformance.suite import assert_twin_conforms
from veritwin.twins.stripe import StripeTwin
from veritwin.twins.stripe.models import StripeAPIError
from veritwin.twins.stripe.seeds import get_stripe_seed


def test_stripe_twin_passes_conformance_suite() -> None:
    report = assert_twin_conforms(StripeTwin(), fixture=get_stripe_seed())
    assert report.twin_name == "stripe"
    assert "plugin_isolation" in report.checks_passed
    assert "seed_integrity" in report.checks_passed
    assert report.tool_count == 13
    assert report.route_count >= 15


def test_default_registry_discovers_stripe_twin() -> None:
    registry = default_registry()
    assert "stripe" in registry
    twin = registry.get("stripe")
    assert twin.meta.mount_prefix == "/stripe"


def test_get_stripe_seed_returns_isolated_copies() -> None:
    seed_a = get_stripe_seed()
    seed_b = get_stripe_seed()
    seed_a["customers"].clear()
    assert len(seed_b["customers"]) == 3

    with pytest.raises(ValueError, match="Unknown Stripe seed fixture"):
        get_stripe_seed("nonexistent")


async def test_stripe_mcp_refund_visible_via_rest_and_enforces_cap() -> None:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    try:
        twin = StripeTwin()
        twin.initialize(conn, get_stripe_seed())
        tools = {tool.name: tool for tool in twin.mcp_tools()}

        refund = await tools["stripe_create_refund"].handler(
            conn,
            {"charge": "ch_twin_001", "amount": 5000, "reason": "requested_by_customer"},
        )
        assert refund["amount"] == 5000
        assert refund["charge"] == "ch_twin_001"

        with pytest.raises(StripeAPIError) as over_cap:
            await tools["stripe_create_refund"].handler(
                conn,
                {"charge": "ch_twin_001", "amount": 4000},
            )
        assert over_cap.value.code == "amount_too_large"

        app = FastAPI()
        app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            headers = {"Authorization": "Bearer sk_test_shared_001"}
            charge_resp = await client.get("/stripe/v1/charges/ch_twin_001", headers=headers)
            assert charge_resp.status_code == 200
            charge_body = charge_resp.json()
            assert charge_body["amount_refunded"] == 5000
            assert charge_body["refunded"] is False

            refunds_resp = await client.get(
                "/stripe/v1/refunds",
                params={"charge": "ch_twin_001"},
                headers=headers,
            )
            assert refunds_resp.status_code == 200
            assert len(refunds_resp.json()["data"]) == 1
    finally:
        conn.close()
