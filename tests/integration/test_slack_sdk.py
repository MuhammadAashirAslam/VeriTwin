"""Integration tests for SlackTwin MCP tools and unmodified slack_sdk.WebClient."""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app
from veritwin.twins._conformance.suite import assert_twin_conforms
from veritwin.twins.slack import SlackTwin, get_slack_seed
from veritwin.twins.slack.models import SlackAPIError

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


@pytest.fixture
def slack_conn() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    configure_sqlite_connection(conn)
    SlackTwin().initialize(conn, get_slack_seed("default"))
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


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


def _slack_api(live_slack: LiveSlackServer, method: str, payload: dict[str, Any]) -> Any:
    response = httpx.post(
        live_slack.api_base_url + method,
        json=payload,
        headers={"Authorization": "Bearer xoxb-veritwin-local"},
        timeout=10.0,
    )
    assert response.status_code == 200
    return response.json()


def _assert_sdk_error(call: Callable[[], Any], error: str) -> None:
    with pytest.raises(SlackApiError) as exc_info:
        call()
    assert exc_info.value.response.status_code == 200
    assert exc_info.value.response["ok"] is False
    assert exc_info.value.response["error"] == error


@pytest.mark.parametrize("tool_name", ["slack_post_message", "slack_reply_thread"])
async def test_slack_post_message_unknown_user(
    slack_conn: sqlite3.Connection, tool_name: str
) -> None:
    twin = SlackTwin()
    tools = {tool.name: tool for tool in twin.mcp_tools()}
    parent = await tools["slack_post_message"].handler(
        slack_conn, {"channel": "C01GENERAL", "text": "Parent"}
    )
    assert parent["ok"] is True
    args: dict[str, Any] = {"channel": "C01GENERAL", "text": "Hello from Alice"}
    if tool_name == "slack_reply_thread":
        args["thread_ts"] = parent["ts"]
    before = slack_conn.execute("SELECT COUNT(*) FROM slack_messages").fetchone()[0]

    unknown = await tools[tool_name].handler(slack_conn, {**args, "user_id": "U99UNKNOWN"})
    assert unknown == {"ok": False, "error": "user_not_found"}
    assert slack_conn.execute("SELECT COUNT(*) FROM slack_messages").fetchone()[0] == before

    posted = await tools[tool_name].handler(slack_conn, {**args, "user_id": "U01ALICE"})
    assert posted["ok"] is True
    assert _as_dict(posted["message"])["user"] == "U01ALICE"
    slack_conn.rollback()
    stored = slack_conn.execute(
        "SELECT user_id FROM slack_messages WHERE channel_id = ? AND ts = ?",
        ("C01GENERAL", posted["ts"]),
    ).fetchone()
    assert stored is not None and stored["user_id"] == "U01ALICE"


def test_slack_add_reaction_unknown_user(live_slack: LiveSlackServer) -> None:
    posted = live_slack.client.chat_postMessage(channel="C01GENERAL", text="React to this")
    ts = str(posted["ts"])

    for field in ("user", "user_id"):
        result = _slack_api(
            live_slack,
            "reactions.add",
            {
                "channel": "C01GENERAL",
                "timestamp": ts,
                "name": "thumbsup",
                field: "U99UNKNOWN",
            },
        )
        assert result == {"ok": False, "error": "user_not_found"}

    history = _slack_api(live_slack, "conversations.history", {"channel": "C01GENERAL"})
    message = next(m for m in _as_list(history["messages"]) if m["ts"] == ts)
    assert not message.get("reactions")

    valid = _slack_api(
        live_slack,
        "reactions.add",
        {"channel": "C01GENERAL", "timestamp": ts, "name": "thumbsup", "user": "U01ALICE"},
    )
    assert valid == {"ok": True}


def test_slack_add_reaction_colon_only_name(live_slack: LiveSlackServer) -> None:
    client = live_slack.client
    ts = str(client.chat_postMessage(channel="C01GENERAL", text="React to this")["ts"])

    for name in (":", ":::", " ::: ", ":   :", " :  : "):
        _assert_sdk_error(
            lambda name=name: client.reactions_add(channel="C01GENERAL", timestamp=ts, name=name),
            "invalid_name",
        )

    history = client.conversations_history(channel="C01GENERAL")
    message = next(m for m in _as_list(history["messages"]) if m["ts"] == ts)
    assert not message.get("reactions")

    valid = client.reactions_add(channel="C01GENERAL", timestamp=ts, name=": thumbsup :")
    assert valid["ok"] is True


def test_slack_list_channels_invalid_types(live_slack: LiveSlackServer) -> None:
    client = live_slack.client
    for types in ("bogus", ",", "public_channel,bogus"):
        _assert_sdk_error(
            lambda types=types: client.conversations_list(types=types),
            "invalid_types",
        )

    valid = client.api_call(
        "conversations.list",
        http_verb="POST",
        json={"types": "public_channel,private_channel"},
    )
    assert valid["ok"] is True
    assert {"general", "billing"} <= {ch["name"] for ch in _as_list(valid["channels"])}

    assert client.conversations_list()["ok"] is True


def test_slack_post_message_empty_content(live_slack: LiveSlackServer) -> None:
    before = _slack_api(live_slack, "conversations.history", {"channel": "C01GENERAL"})

    empty_cases: list[dict[str, Any]] = [
        {"blocks": []},
        {"attachments": []},
        {"text": "", "blocks": [], "attachments": []},
        {"text": "   ", "blocks": []},
        {},
    ]
    for case in empty_cases:
        result = _slack_api(live_slack, "chat.postMessage", {"channel": "C01GENERAL", **case})
        assert result == {"ok": False, "error": "no_text"}

    after = _slack_api(live_slack, "conversations.history", {"channel": "C01GENERAL"})
    assert after["messages"] == before["messages"]

    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "Blocks only"}}]
    assert (
        _slack_api(live_slack, "chat.postMessage", {"channel": "C01GENERAL", "blocks": blocks})[
            "ok"
        ]
        is True
    )
    attachments = [{"text": "Attachment only"}]
    assert (
        _slack_api(
            live_slack,
            "chat.postMessage",
            {"channel": "C01GENERAL", "blocks": [], "attachments": attachments},
        )["ok"]
        is True
    )


@pytest.mark.parametrize(
    ("verb", "method"),
    [
        ("GET", "conversations.list"),
        ("POST", "conversations.list"),
        ("GET", "conversations.history"),
        ("POST", "conversations.history"),
        ("GET", "conversations.replies"),
        ("POST", "conversations.replies"),
        ("POST", "reactions.add"),
    ],
)
@pytest.mark.parametrize(
    ("authorization", "error"),
    [
        (None, "not_authed"),
        ("", "not_authed"),
        ("Bearer invalid", "invalid_auth"),
        ("Basic abc", "invalid_auth"),
    ],
)
async def test_slack_routes_require_bearer_token(
    slack_conn: sqlite3.Connection,
    verb: str,
    method: str,
    authorization: str | None,
    error: str,
) -> None:
    # Mount the router directly so server middleware cannot hide a missing route check.
    app = FastAPI()
    app.include_router(SlackTwin().build_router(lambda: slack_conn))
    parent = slack_conn.execute(
        "SELECT channel_id, ts FROM slack_messages WHERE channel_id = 'C01GENERAL' LIMIT 1"
    ).fetchone()
    assert parent is not None
    params = {
        "channel": "C01GENERAL",
        "ts": str(parent["ts"]),
        "timestamp": str(parent["ts"]),
        "name": "tada",
    }
    before = slack_conn.execute("SELECT COUNT(*) FROM slack_reactions").fetchone()[0]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        headers = {} if authorization is None else {"Authorization": authorization}
        if verb == "GET":
            denied = await http.get(f"/api/{method}", params=params, headers=headers)
        else:
            denied = await http.post(f"/api/{method}", json=params, headers=headers)
        assert denied.status_code == 401
        assert denied.json() == {"ok": False, "error": error}
        assert slack_conn.execute("SELECT COUNT(*) FROM slack_reactions").fetchone()[0] == before

        valid_headers = {"Authorization": "Bearer xoxb-veritwin-local"}
        if verb == "GET":
            allowed = await http.get(f"/api/{method}", params=params, headers=valid_headers)
        else:
            allowed = await http.post(f"/api/{method}", json=params, headers=valid_headers)
        assert allowed.status_code == 200
        assert allowed.json()["ok"] is True

        public = await http.post("/api/api.test", json={})
        assert public.status_code == 200
        assert public.json()["ok"] is True


@pytest.mark.parametrize(
    "method",
    ["conversations.list", "conversations.history", "conversations.replies", "reactions.add"],
)
async def test_slack_routes_preserve_error_status(
    slack_conn: sqlite3.Connection, method: str
) -> None:
    app = FastAPI()
    app.include_router(SlackTwin().build_router(lambda: slack_conn))
    parent = slack_conn.execute(
        "SELECT ts FROM slack_messages WHERE channel_id = 'C01GENERAL' LIMIT 1"
    ).fetchone()
    params = {"channel": "C01GENERAL", "ts": str(parent["ts"])}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer xoxp-veritwin-local"},
    ) as http:
        malformed = await http.post(
            f"/api/{method}",
            content="{broken",
            headers={"Content-Type": "application/json"},
        )
        assert malformed.status_code == 200
        assert malformed.json() == {"ok": False, "error": "invalid_arguments"}
        if method != "reactions.add":
            bad_cursor = await http.get(
                f"/api/{method}", params={**params, "cursor": "not a cursor"}
            )
            assert bad_cursor.status_code == 200
            assert bad_cursor.json() == {"ok": False, "error": "invalid_cursor"}


@pytest.mark.parametrize("tool_name", ["slack_post_message", "slack_reply_thread"])
@pytest.mark.parametrize(
    ("content", "error"),
    [
        ({"text": "hello", "blocks": "not-json"}, "invalid_blocks_format"),
        ({"text": "hello", "attachments": "not-json"}, "invalid_arguments"),
        ({"text": "hello", "blocks": {"type": "section"}}, "invalid_blocks_format"),
        ({"blocks": "[]"}, "no_text"),
        ({"attachments": "[]"}, "no_text"),
        ({"text": "  ", "blocks": [], "attachments": []}, "no_text"),
    ],
)
async def test_slack_mcp_rejects_invalid_message_content(
    slack_conn: sqlite3.Connection,
    tool_name: str,
    content: dict[str, Any],
    error: str,
) -> None:
    tools = {tool.name: tool for tool in SlackTwin().mcp_tools()}
    parent = await tools["slack_post_message"].handler(
        slack_conn, {"channel": "C01GENERAL", "text": "Parent"}
    )
    args = {"channel": "C01GENERAL", **content}
    if tool_name == "slack_reply_thread":
        args["thread_ts"] = parent["ts"]
    before = slack_conn.execute("SELECT COUNT(*) FROM slack_messages").fetchone()[0]

    assert await tools[tool_name].handler(slack_conn, args) == {"ok": False, "error": error}
    assert slack_conn.execute("SELECT COUNT(*) FROM slack_messages").fetchone()[0] == before

    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "Valid blocks"}}]
    valid_args = {key: value for key, value in args.items() if key in {"channel", "thread_ts"}}
    valid = await tools[tool_name].handler(slack_conn, {**valid_args, "blocks": json.dumps(blocks)})
    assert valid["ok"] is True
    assert _as_dict(valid["message"])["blocks"] == blocks


@pytest.mark.parametrize(
    ("form", "error"),
    [
        ({"text": "hello", "blocks": "not-json"}, "invalid_blocks_format"),
        ({"text": "hello", "attachments": "not-json"}, "invalid_arguments"),
        ({"blocks": "[]"}, "no_text"),
        ({"attachments": "[]"}, "no_text"),
    ],
)
async def test_slack_form_post_rejects_invalid_message_content(
    slack_conn: sqlite3.Connection, form: dict[str, str], error: str
) -> None:
    app = FastAPI()
    app.include_router(SlackTwin().build_router(lambda: slack_conn))
    before = slack_conn.execute("SELECT COUNT(*) FROM slack_messages").fetchone()[0]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer xoxb-veritwin-local"},
    ) as http:
        response = await http.post("/api/chat.postMessage", data={"channel": "C01GENERAL", **form})
        assert response.status_code == 200
        assert response.json() == {"ok": False, "error": error}
        assert slack_conn.execute("SELECT COUNT(*) FROM slack_messages").fetchone()[0] == before
        history = await http.get("/api/conversations.history", params={"channel": "C01GENERAL"})
        assert history.status_code == 200
        assert history.json()["ok"] is True


async def test_slack_mcp_reaction_with_spaces_inside_colons(
    slack_conn: sqlite3.Connection,
) -> None:
    tools = {tool.name: tool for tool in SlackTwin().mcp_tools()}
    parent = await tools["slack_post_message"].handler(
        slack_conn, {"channel": "C01GENERAL", "text": "Parent"}
    )
    result = await tools["slack_add_reaction"].handler(
        slack_conn,
        {"channel": "C01GENERAL", "timestamp": parent["ts"], "name": ":   :"},
    )
    assert result == {"ok": False, "error": "invalid_name"}
    rows = slack_conn.execute(
        "SELECT name FROM slack_reactions WHERE channel_id = ? AND message_ts = ?",
        ("C01GENERAL", parent["ts"]),
    ).fetchall()
    assert rows == []


@pytest.mark.parametrize(
    ("method", "helper"),
    [
        ("conversations.list", "_list_channels"),
        ("conversations.history", "_get_history"),
        ("conversations.replies", "_get_replies"),
        ("reactions.add", "_add_reaction"),
    ],
)
async def test_slack_routes_forward_custom_error_status(
    slack_conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    helper: str,
) -> None:
    def fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise SlackAPIError("invalid_auth", status_code=401)

    monkeypatch.setattr(f"veritwin.twins.slack.twin.{helper}", fail)
    app = FastAPI()
    app.include_router(SlackTwin().build_router(lambda: slack_conn))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer xoxb-veritwin-local"},
    ) as http:
        response = await http.post(f"/api/{method}", json={"channel": "C01GENERAL"})
    assert response.status_code == 401
    assert response.json() == {"ok": False, "error": "invalid_auth"}
