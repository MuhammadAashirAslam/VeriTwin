"""Integration tests for SlackTwin MCP tools and unmodified slack_sdk.WebClient."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from veritwin.server import ServerConfig, VeriTwinRuntime, create_app
from veritwin.twins._conformance.suite import assert_twin_conforms
from veritwin.twins.slack import SlackTwin, get_slack_seed

EXPECTED_SLACK_MCP_TOOLS = {
    "slack_list_channels",
    "slack_post_message",
    "slack_get_history",
    "slack_reply_thread",
    "slack_add_reaction",
}


@dataclass(frozen=True, slots=True)
class LiveSlackServer:
    base_url: str
    api_base_url: str
    runtime: VeriTwinRuntime
    client: WebClient


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _as_dict(value: Any) -> dict[str, Any]:
    assert isinstance(value, dict)
    return value


def _as_list(value: Any) -> list[dict[str, Any]]:
    assert isinstance(value, list)
    return value


@pytest.fixture
def live_slack(tmp_path: Path) -> Iterator[LiveSlackServer]:
    runtime = VeriTwinRuntime(
        ServerConfig(
            db_path=tmp_path / "slack_twin.db",
            store_dir=tmp_path / "snapshots",
            use_default_seeds=True,
        )
    )
    app = create_app(runtime=runtime)

    port = _find_free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while not server.started:
        if time.monotonic() > deadline:
            server.should_exit = True
            raise RuntimeError("SlackTwin uvicorn server failed to start in time.")
        time.sleep(0.02)

    base_url = f"http://127.0.0.1:{port}"
    api_base_url = f"{base_url}/slack/api/"
    client = WebClient(token="xoxb-veritwin-local", base_url=api_base_url)
    try:
        yield LiveSlackServer(
            base_url=base_url,
            api_base_url=api_base_url,
            runtime=runtime,
            client=client,
        )
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        runtime.close()


def test_slack_twin_conforms_with_five_mcp_tools() -> None:
    report = assert_twin_conforms(SlackTwin(), fixture=get_slack_seed("default"))
    assert report.twin_name == "slack"
    assert report.tool_count == 5


def test_slack_sdk_webclient_end_to_end(live_slack: LiveSlackServer) -> None:
    client = live_slack.client

    auth = client.auth_test()
    assert auth["ok"] is True
    assert auth["team_id"] == "T01VERITWIN"
    assert auth["user_id"] == "U03BOT"

    channels_resp = client.conversations_list()
    assert channels_resp["ok"] is True
    channels = _as_list(channels_resp["channels"])
    channel_ids = {ch["name"]: ch["id"] for ch in channels}
    assert {"general", "billing"} <= set(channel_ids)
    general_id = str(channel_ids["general"])

    posted = client.chat_postMessage(channel=general_id, text="Hello from slack-sdk!")
    assert posted["ok"] is True
    parent_ts = posted["ts"]
    assert isinstance(parent_ts, str)
    assert _as_dict(posted["message"])["text"] == "Hello from slack-sdk!"

    reply = client.chat_postMessage(
        channel=general_id,
        thread_ts=parent_ts,
        text="Thread reply from slack-sdk",
    )
    assert reply["ok"] is True
    assert _as_dict(reply["message"])["thread_ts"] == parent_ts

    replies = client.conversations_replies(channel=general_id, ts=parent_ts)
    assert replies["ok"] is True
    reply_texts = [m["text"] for m in _as_list(replies["messages"])]
    assert reply_texts == ["Hello from slack-sdk!", "Thread reply from slack-sdk"]

    reaction = client.reactions_add(
        channel=general_id,
        timestamp=parent_ts,
        name="thumbsup",
    )
    assert reaction["ok"] is True

    history = client.conversations_history(channel=general_id)
    assert history["ok"] is True
    posted_in_history = next(m for m in _as_list(history["messages"]) if m["ts"] == parent_ts)
    assert posted_in_history["text"] == "Hello from slack-sdk!"
    assert any(r["name"] == "thumbsup" and r["count"] == 1 for r in posted_in_history["reactions"])

    with pytest.raises(SlackApiError) as exc_info:
        client.reactions_add(channel=general_id, timestamp=parent_ts, name="thumbsup")
    assert exc_info.value.response["error"] == "already_reacted"


def test_slack_mcp_tools_exposed_on_both_transports_and_share_sqlite_with_rest(
    live_slack: LiveSlackServer,
) -> None:
    with httpx.Client(base_url=live_slack.base_url, timeout=10.0) as http_client:
        # 1. Verify all 5 tools appear on /mcp (stateless 2026)
        mcp_list = http_client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert mcp_list.status_code == 200
        mcp_tool_names = {tool["name"] for tool in mcp_list.json()["result"]["tools"]}
        assert mcp_tool_names >= EXPECTED_SLACK_MCP_TOOLS

        # 2. Verify all 5 tools appear on /mcp-legacy (stateful 2025)
        init_resp = http_client.post(
            "/mcp-legacy",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "slack-test", "version": "1.0"}},
            },
        )
        assert init_resp.status_code == 200
        sess_headers = {"Mcp-Session-Id": init_resp.headers["mcp-session-id"]}

        legacy_list = http_client.post(
            "/mcp-legacy",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            headers=sess_headers,
        )
        assert legacy_list.status_code == 200
        legacy_tool_names = {tool["name"] for tool in legacy_list.json()["result"]["tools"]}
        assert legacy_tool_names >= EXPECTED_SLACK_MCP_TOOLS

        # 3. Call slack_list_channels over MCP
        channels_call = http_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "slack_list_channels", "arguments": {}},
            },
        )
        assert channels_call.status_code == 200
        channels_payload = channels_call.json()["result"]["structuredContent"]
        assert channels_payload["ok"] is True
        channel_id = channels_payload["channels"][0]["id"]

        # 4. Write a message via slack_post_message over MCP
        post_call = http_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "slack_post_message",
                    "arguments": {
                        "channel": channel_id,
                        "text": "Created via MCP slack_post_message",
                    },
                },
            },
        )
        assert post_call.status_code == 200
        post_result = post_call.json()["result"]
        assert post_result["isError"] is False
        posted_ts = post_result["structuredContent"]["ts"]

        # 5. Reply via slack_reply_thread and react via slack_add_reaction over MCP
        reply_call = http_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "slack_reply_thread",
                    "arguments": {
                        "channel": channel_id,
                        "thread_ts": posted_ts,
                        "text": "Threaded reply via MCP",
                    },
                },
            },
        )
        assert reply_call.status_code == 200
        assert reply_call.json()["result"]["structuredContent"]["ok"] is True

        react_call = http_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "slack_add_reaction",
                    "arguments": {
                        "channel": channel_id,
                        "timestamp": posted_ts,
                        "name": "rocket",
                    },
                },
            },
        )
        assert react_call.status_code == 200
        assert react_call.json()["result"]["structuredContent"]["ok"] is True

        # 6. Verify slack_get_history over MCP sees the message and reaction
        hist_call = http_client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "slack_get_history",
                    "arguments": {"channel": channel_id},
                },
            },
        )
        assert hist_call.status_code == 200
        mcp_messages = hist_call.json()["result"]["structuredContent"]["messages"]
        assert any(m["ts"] == posted_ts for m in mcp_messages)

        # 7. Verify MCP writes are immediately visible via REST conversations.history & replies
        rest_hist = live_slack.client.conversations_history(channel=channel_id)
        assert rest_hist["ok"] is True
        rest_msg = next(m for m in _as_list(rest_hist["messages"]) if m["ts"] == posted_ts)
        assert rest_msg["text"] == "Created via MCP slack_post_message"
        assert any(r["name"] == "rocket" for r in rest_msg["reactions"])

        rest_replies = live_slack.client.conversations_replies(channel=channel_id, ts=posted_ts)
        assert rest_replies["ok"] is True
        assert [m["text"] for m in _as_list(rest_replies["messages"])] == [
            "Created via MCP slack_post_message",
            "Threaded reply via MCP",
        ]
