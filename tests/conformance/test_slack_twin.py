"""Conformance and scaffold tests for the isolated Slack twin."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.registry import default_registry
from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins._conformance.suite import assert_twin_conforms
from veritwin.twins.slack import SLACK_TABLES, SlackTwin, get_slack_seed


def test_slack_twin_passes_conformance_suite() -> None:
    report = assert_twin_conforms(SlackTwin(), fixture=get_slack_seed("default"))
    assert report.twin_name == "slack"
    assert set(report.checks_passed) >= {
        "metadata",
        "schema_idempotency",
        "seed_integrity",
        "rest_router",
        "mcp_tools",
        "plugin_isolation",
    }
    assert set(report.tables_verified) == set(SLACK_TABLES)
    assert len(report.tables_verified) == 8
    assert report.route_count >= 2
    assert report.tool_count >= 1


def test_default_registry_discovers_slack_twin() -> None:
    registry = default_registry()
    assert "slack" in registry.names()
    twin = registry.get("slack")
    assert twin.meta.mount_prefix == "/slack"
    assert set(twin.meta.tables) == set(SLACK_TABLES)


def test_get_slack_seed_returns_isolated_copies() -> None:
    seed_a = get_slack_seed("default")
    seed_b = get_slack_seed("default")
    seed_a["channels"].clear()
    seed_a["messages"].clear()
    assert len(seed_b["channels"]) == 2
    assert {ch["name"] for ch in seed_b["channels"]} == {"general", "billing"}
    assert len(seed_b["messages"]) == 2

    with pytest.raises(ValueError, match="Unknown Slack seed fixture"):
        get_slack_seed("nonexistent")


async def test_slack_rest_and_mcp_share_sqlite_state() -> None:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    try:
        twin = SlackTwin()
        twin.initialize(conn, get_slack_seed("default"))
        tools = {tool.name: tool for tool in twin.mcp_tools()}

        channels_res = await tools["slack_list_channels"].handler(conn, {})
        assert channels_res["ok"] is True
        assert {ch["name"] for ch in channels_res["channels"]} == {"general", "billing"}

        app = FastAPI()
        app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            api_resp = await client.post("/slack/api/api.test", json={"ping": "pong"})
            assert api_resp.status_code == 200
            api_body = api_resp.json()
            assert api_body["ok"] is True
            assert api_body["args"]["ping"] == "pong"

            auth_resp = await client.post("/slack/api/auth.test")
            assert auth_resp.status_code == 200
            auth_body = auth_resp.json()
            assert auth_body["ok"] is True
            assert auth_body["team_id"] == "T01VERITWIN"
            assert auth_body["user_id"] == "U03BOT"
    finally:
        conn.close()
