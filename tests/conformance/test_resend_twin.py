"""Conformance, registry discovery, seed isolation, and shared-state tests for Resend twin."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.registry import default_registry
from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins._conformance.suite import assert_twin_conforms
from veritwin.twins.resend import RESEND_TABLES, ResendTwin
from veritwin.twins.resend.models import hash_api_key
from veritwin.twins.resend.seeds import get_resend_seed


def test_resend_twin_passes_conformance_suite() -> None:
    report = assert_twin_conforms(ResendTwin(), fixture=get_resend_seed("default"))
    assert report.twin_name == "resend"
    assert "metadata" in report.checks_passed
    assert "schema_idempotency" in report.checks_passed
    assert "seed_integrity" in report.checks_passed
    assert "rest_router" in report.checks_passed
    assert "mcp_tools" in report.checks_passed
    assert "plugin_isolation" in report.checks_passed
    assert set(report.tables_verified) == set(RESEND_TABLES)
    assert len(report.tables_verified) == 6
    assert report.route_count >= 1
    assert report.tool_count >= 1


def test_default_registry_discovers_resend_twin() -> None:
    registry = default_registry()
    assert "resend" in registry
    twin = registry.get("resend")
    assert twin.meta.mount_prefix == "/resend"
    assert twin.meta.tables == RESEND_TABLES


def test_get_resend_seed_returns_isolated_copies() -> None:
    seed_a = get_resend_seed("default")
    seed_b = get_resend_seed("default")
    seed_a["contacts"].clear()
    seed_a["emails"][0]["to"].append("mutated@acme.test")

    assert len(seed_b["contacts"]) == 2
    assert seed_b["emails"][0]["to"] == ["alice@acme.test"]

    with pytest.raises(ValueError, match="Unknown Resend seed fixture"):
        get_resend_seed("nonexistent")


def test_resend_seed_stores_only_api_key_hash() -> None:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    try:
        twin = ResendTwin()
        twin.initialize(conn, get_resend_seed("default"))

        columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(resend_api_keys)").fetchall()
        }
        assert "key_hash" in columns
        assert "token" not in columns
        assert "key" not in columns

        row = conn.execute(
            "SELECT key_prefix, key_hash FROM resend_api_keys WHERE id = ?",
            ("key_twin_local",),
        ).fetchone()
        assert row is not None
        assert row["key_hash"] == hash_api_key("re_veritwin_local")
        assert row["key_hash"] != "re_veritwin_local"
        assert row["key_prefix"] == "re_verit"
    finally:
        conn.close()


async def test_resend_rest_and_mcp_share_sqlite_state() -> None:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    try:
        twin = ResendTwin()
        twin.initialize(conn, get_resend_seed("default"))
        tools = {tool.name: tool for tool in twin.mcp_tools()}

        app = FastAPI()
        app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            domains_resp = await client.get("/resend/domains")
            assert domains_resp.status_code == 200
            domains_rest = domains_resp.json()["data"]
            assert len(domains_rest) == 1
            assert domains_rest[0]["name"] == "acme.test"
            assert domains_rest[0]["status"] == "verified"

            domains_mcp = await tools["resend_list_domains"].handler(conn, {})
            assert domains_mcp["data"] == domains_rest

            audiences_resp = await client.get("/resend/audiences")
            assert audiences_resp.status_code == 200
            audiences = audiences_resp.json()["data"]
            assert len(audiences) == 1
            audience_id = audiences[0]["id"]

            contacts_resp = await client.get(f"/resend/audiences/{audience_id}/contacts")
            assert contacts_resp.status_code == 200
            contacts = contacts_resp.json()["data"]
            assert len(contacts) == 2

            emails_resp = await client.get(
                "/resend/emails",
                headers={"Authorization": "Bearer re_veritwin_local"},
            )
            assert emails_resp.status_code == 200
            emails_rest = emails_resp.json()["data"]
            assert len(emails_rest) == 1
            assert emails_rest[0]["from"] == "noreply@acme.test"
            assert emails_rest[0]["status"] == "sent"

            emails_mcp = await tools["resend_list_emails"].handler(conn, {})
            assert emails_mcp["data"] == emails_rest

            conn.execute(
                "INSERT INTO resend_emails "
                "(id, from_email, to_json, subject, status, domain_id, created_at, last_event) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "em_twin_shared_002",
                    "noreply@acme.test",
                    '["bob@acme.test"]',
                    "Follow-up",
                    "sent",
                    "dom_twin_acme",
                    "2026-01-01T01:00:00Z",
                    "sent",
                ),
            )
            conn.commit()

            emails_after_rest = (
                await client.get(
                    "/resend/emails",
                    headers={"Authorization": "Bearer re_veritwin_local"},
                )
            ).json()["data"]
            emails_after_mcp = (await tools["resend_list_emails"].handler(conn, {}))["data"]
            assert len(emails_after_rest) == 2
            assert emails_after_mcp == emails_after_rest
    finally:
        conn.close()
