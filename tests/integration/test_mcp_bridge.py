"""Integration tests for dual-era MCP bridge (stateless 2026, stateful 2025, stdio)."""

from __future__ import annotations

import io
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from veritwin.core.mcp_bridge import MCP_PROTOCOL_STATEFUL, MCP_PROTOCOL_STATELESS
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app


@dataclass(frozen=True, slots=True)
class MCPEnv:
    runtime: VeriTwinRuntime
    client: AsyncClient


@pytest.fixture
async def mcp_env(tmp_path: Path) -> AsyncIterator[MCPEnv]:
    runtime = VeriTwinRuntime(
        ServerConfig(
            db_path=tmp_path / "state.db",
            store_dir=tmp_path / "snapshots",
            use_default_seeds=True,
        )
    )
    app = create_app(runtime=runtime)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        try:
            yield MCPEnv(runtime=runtime, client=client)
        finally:
            runtime.close()


async def test_stateless_mcp_2026_lists_tools_and_shares_sqlite_with_rest(
    mcp_env: MCPEnv,
) -> None:
    client = mcp_env.client

    list_resp = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert list_resp.status_code == 200
    assert list_resp.headers["mcp-protocol-version"] == MCP_PROTOCOL_STATELESS
    tools = list_resp.json()["result"]["tools"]
    assert len(tools) == 31
    names = {t["name"] for t in tools}
    assert "stripe_create_refund" in names
    assert "github_merge_pull_request" in names
    assert "resend_list_emails" in names
    assert "slack_list_channels" in names

    call_resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "stripe_create_refund",
                "arguments": {"charge": "ch_twin_001", "amount": 5000},
            },
        },
    )
    assert call_resp.status_code == 200
    call_result = call_resp.json()["result"]
    assert call_result["isError"] is False
    assert call_result["structuredContent"]["amount"] == 5000

    rest_charge = await client.get(
        "/stripe/v1/charges/ch_twin_001",
        headers={"Authorization": "Bearer sk_test_verify_001"},
    )
    assert rest_charge.status_code == 200
    assert rest_charge.json()["amount_refunded"] == 5000


async def test_stateful_mcp_2025_session_lifecycle_and_shared_state(
    mcp_env: MCPEnv,
) -> None:
    client = mcp_env.client

    no_session = await client.post(
        "/mcp-legacy",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert no_session.status_code == 400

    init_resp = await client.post(
        "/mcp-legacy",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "test-client", "version": "1.0"}},
        },
    )
    assert init_resp.status_code == 200
    assert init_resp.headers["mcp-protocol-version"] == MCP_PROTOCOL_STATEFUL
    session_id = init_resp.headers["mcp-session-id"]
    assert session_id.startswith("mcp_sess_")
    assert init_resp.json()["result"]["protocolVersion"] == MCP_PROTOCOL_STATEFUL

    sess_headers = {"Mcp-Session-Id": session_id}

    notif = await client.post(
        "/mcp-legacy",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=sess_headers,
    )
    assert notif.status_code == 202

    sse_ready = await client.get("/mcp-legacy", headers=sess_headers)
    assert sse_ready.status_code == 200
    assert "text/event-stream" in sse_ready.headers["content-type"]

    comment_call = await client.post(
        "/mcp-legacy",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "github_add_issue_comment",
                "arguments": {
                    "owner": "acme",
                    "repo": "support",
                    "issue_number": 42,
                    "body": "Posted over MCP 2025 session.",
                },
            },
        },
        headers=sess_headers,
    )
    assert comment_call.status_code == 200
    assert comment_call.json()["result"]["isError"] is False

    rest_comments = await client.get("/github/repos/acme/support/issues/42/comments")
    assert any(c["body"] == "Posted over MCP 2025 session." for c in rest_comments.json())

    closed = await client.delete("/mcp-legacy", headers=sess_headers)
    assert closed.status_code == 204

    after_close = await client.post(
        "/mcp-legacy",
        json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
        headers=sess_headers,
    )
    assert after_close.status_code == 404


async def test_mcp_elicitation_require_mode_and_approval(mcp_env: MCPEnv) -> None:
    client = mcp_env.client

    cfg_resp = await client.post(
        "/_veritwin/mcp/config",
        json={"elicitation_mode": "require"},
    )
    assert cfg_resp.status_code == 200
    assert cfg_resp.json()["elicitation_mode"] == "require"

    blocked_refund = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "stripe_create_refund",
                "arguments": {"charge": "ch_twin_001", "amount": 2000},
            },
        },
    )
    assert blocked_refund.status_code == 200
    assert blocked_refund.json()["result"]["structuredContent"]["type"] == "input_required"

    blocked_merge = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "github_merge_pull_request",
                "arguments": {"owner": "acme", "repo": "backend", "pull_number": 10},
            },
        },
    )
    assert blocked_merge.status_code == 200
    assert blocked_merge.json()["result"]["structuredContent"]["type"] == "input_required"

    # Confirm DB remained untouched while approval was pending.
    charge = await client.get(
        "/stripe/v1/charges/ch_twin_001",
        headers={"Authorization": "Bearer sk_test_verify_001"},
    )
    assert charge.json()["amount_refunded"] == 0

    # Approve via _meta flag.
    approved_refund = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "stripe_create_refund",
                "arguments": {"charge": "ch_twin_001", "amount": 2000},
                "_meta": {"elicitation_approved": True},
            },
        },
    )
    assert approved_refund.status_code == 200
    assert approved_refund.json()["result"]["structuredContent"]["amount"] == 2000

    # Approve via HTTP header.
    approved_merge = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "github_merge_pull_request",
                "arguments": {"owner": "acme", "repo": "backend", "pull_number": 10},
            },
        },
        headers={"X-VeriTwin-Elicitation-Approved": "true"},
    )
    assert approved_merge.status_code == 200
    assert approved_merge.json()["result"]["structuredContent"]["merged"] is True


async def test_mcp_stdio_transport_round_trip(mcp_env: MCPEnv) -> None:
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "stripe_list_customers", "arguments": {"limit": 2}},
            }
        ),
    ]
    reader = io.StringIO("\n".join(lines) + "\n")
    writer = io.StringIO()
    await mcp_env.runtime.mcp_bridge.serve_stdio(reader, writer)

    responses = [json.loads(line) for line in writer.getvalue().splitlines() if line.strip()]
    assert len(responses) == 3
    assert responses[0]["result"]["protocolVersion"] == MCP_PROTOCOL_STATEFUL
    assert len(responses[1]["result"]["tools"]) == 31
    assert len(responses[2]["result"]["structuredContent"]["data"]) == 2
