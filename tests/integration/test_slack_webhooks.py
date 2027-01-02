"""Integration tests for signed Slack Events API deliveries through the VeriTwin server."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import pytest
from fastapi import APIRouter, Request
from httpx import ASGITransport, AsyncClient

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.core.registry import TwinRegistry
from veritwin.core.webhooks import verify_slack_webhook
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app
from veritwin.twins.slack import SlackTwin, get_slack_seed

SECRET = "slack-signing-secret-for-tests"
TS = "1735690000.000300"


class SlackWireTwin(BaseTwin):
    """Minimal twin answering with Slack's documented response shapes."""

    @property
    def meta(self) -> TwinMeta:
        return TwinMeta(
            name="slack", version="0.0.1", mount_prefix="/slack", tables=("slack_calls",)
        )

    def schema_sql(self) -> str:
        return "CREATE TABLE IF NOT EXISTS slack_calls (id INTEGER PRIMARY KEY, channel TEXT);"

    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        del conn, fixture

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        router = APIRouter()

        @router.post("/api/chat.postMessage")
        async def post_message(request: Request) -> dict[str, Any]:
            if "json" in request.headers.get("content-type", ""):
                args: dict[str, Any] = await request.json()
            else:
                args = dict(parse_qsl((await request.body()).decode()))
            if args["channel"] == "missing":
                return {"ok": False, "error": "channel_not_found"}
            channel = {"#billing": "C02BILLING"}.get(args["channel"], args["channel"])
            conn = get_conn()
            conn.execute("INSERT INTO slack_calls (channel) VALUES (?)", (channel,))
            conn.commit()
            message = {
                "type": "message",
                "user": "U03BOT",
                "text": args["text"],
                "team": "T01VERITWIN",
                "ts": TS,
                **{k: args[k] for k in ("blocks", "thread_ts") if k in args},
            }
            return {"ok": True, "channel": channel, "ts": TS, "message": message}

        @router.post("/api/reactions.add")
        async def add_reaction(request: Request) -> dict[str, Any]:
            args = await request.json()
            if args["name"] == "duplicate":
                return {"ok": False, "error": "already_reacted"}
            return {"ok": True}

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        return []


@dataclass(slots=True)
class Receiver:
    """Local HTTP endpoint recording the exact bytes each delivery sent."""

    url: str = ""
    requests: list[tuple[dict[str, str], bytes]] = field(default_factory=list)

    def verified_payloads(self) -> list[dict[str, Any]]:
        for headers, body in self.requests:
            assert verify_slack_webhook(
                SECRET,
                headers["x-slack-request-timestamp"],
                headers["x-slack-signature"],
                body,
                tolerance_seconds=300,
            )
        return [json.loads(body) for _, body in self.requests]


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    state = Receiver()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state.requests.append(({k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.url = f"http://127.0.0.1:{server.server_port}/slack/events"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
async def client(tmp_path: Path, receiver: Receiver) -> AsyncIterator[AsyncClient]:
    registry = TwinRegistry()
    registry.register(SlackWireTwin())
    config = ServerConfig(db_path=tmp_path / "state.db", store_dir=tmp_path / "snapshots")
    runtime = VeriTwinRuntime(config, registry=registry)
    app = create_app(runtime=runtime)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
        created = await http.post(
            "/_veritwin/webhooks",
            json={"url": receiver.url, "service": "slack", "secret": SECRET},
        )
        assert created.status_code == 201
        try:
            yield http
        finally:
            runtime.close()


async def _deliveries(client: AsyncClient) -> list[dict[str, Any]]:
    response = await client.get("/_veritwin/webhooks")
    assert response.status_code == 200
    return response.json()["deliveries"]


async def _fail_after_commit(client: AsyncClient, path: str) -> None:
    rule = {
        "id": "slack-ctf",
        "match": {"protocol": "rest", "service": "slack", "method": "POST", "path_glob": path},
        "action": {"type": "commit_then_fail", "status_code": 503},
    }
    assert (await client.post("/_veritwin/chaos/rules", json=rule)).status_code == 201


async def test_post_message_sends_signed_message_channels_event(
    client: AsyncClient, receiver: Receiver
) -> None:
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "*Refund* é ✅"}}]
    response = await client.post(
        "/slack/api/chat.postMessage",
        json={"channel": "#billing", "text": "Refund é ✅", "blocks": blocks, "thread_ts": "1.2"},
    )
    assert response.json()["ok"] is True

    [payload] = receiver.verified_payloads()
    assert payload["type"] == "event_callback"
    assert payload["team_id"] == "T01VERITWIN"
    assert payload["event_id"].startswith("Ev")
    assert payload["event"] == {
        "type": "message",
        "channel": "C02BILLING",
        "channel_type": "channel",
        "user": "U03BOT",
        "team": "T01VERITWIN",
        "text": "Refund é ✅",
        "blocks": blocks,
        "thread_ts": "1.2",
        "ts": TS,
        "event_ts": TS,
    }

    [delivery] = await _deliveries(client)
    headers, _ = receiver.requests[0]
    assert delivery["ok"] is True
    assert delivery["event_type"] == "message.channels"
    assert delivery["payload"] == payload
    assert delivery["signature_header"] == "X-Slack-Signature"
    assert delivery["signature_value"] == headers["x-slack-signature"]


@pytest.mark.parametrize(
    ("channel", "event_type", "channel_type"),
    [
        ("C01GENERAL", "message.channels", "channel"),
        ("G01PRIVATE", "message.groups", "group"),
        ("D01DIRECT", "message.im", "im"),
    ],
)
async def test_form_encoded_message_event_follows_conversation_kind(
    client: AsyncClient,
    receiver: Receiver,
    channel: str,
    event_type: str,
    channel_type: str,
) -> None:
    await client.post("/slack/api/chat.postMessage", data={"channel": channel, "text": "hi"})

    [payload] = receiver.verified_payloads()
    assert payload["event"]["channel_type"] == channel_type
    assert payload["event"]["text"] == "hi"
    assert [d["event_type"] for d in await _deliveries(client)] == [event_type]


async def test_add_reaction_sends_signed_reaction_added_event(
    client: AsyncClient, receiver: Receiver
) -> None:
    await client.post(
        "/slack/api/reactions.add",
        json={"channel": "C02BILLING", "name": "eyes", "timestamp": TS},
    )

    [payload] = receiver.verified_payloads()
    event = payload["event"]
    assert event.pop("event_ts")
    assert event == {
        "type": "reaction_added",
        "reaction": "eyes",
        "item": {"type": "message", "channel": "C02BILLING", "ts": TS},
    }
    assert [d["event_type"] for d in await _deliveries(client)] == ["reaction_added"]


async def test_slack_error_responses_send_no_event(client: AsyncClient, receiver: Receiver) -> None:
    message = await client.post(
        "/slack/api/chat.postMessage", json={"channel": "missing", "text": "hi"}
    )
    reaction = await client.post(
        "/slack/api/reactions.add",
        json={"channel": "C02BILLING", "name": "duplicate", "timestamp": TS},
    )

    # Slack reports these failures with HTTP 200.
    assert (message.status_code, reaction.status_code) == (200, 200)
    assert receiver.requests == []
    assert await _deliveries(client) == []


async def test_commit_then_fail_delivers_the_same_event_as_a_normal_call(
    client: AsyncClient, receiver: Receiver
) -> None:
    body = {"channel": "#billing", "text": "Refund issued"}
    assert (await client.post("/slack/api/chat.postMessage", json=body)).status_code == 200
    await _fail_after_commit(client, "/slack/api/*")
    failed = await client.post("/slack/api/chat.postMessage", json=body)
    assert failed.status_code == 503
    assert failed.headers["x-veritwin-fault"] == "commit_then_fail"

    normal, under_chaos = receiver.verified_payloads()
    assert under_chaos["event"] == normal["event"]
    assert under_chaos["event"]["ts"] == TS
    deliveries = await _deliveries(client)
    assert [(d["event_type"], d["ok"]) for d in deliveries] == [("message.channels", True)] * 2


async def test_commit_then_fail_sends_nothing_when_slack_rejected_the_call(
    client: AsyncClient, receiver: Receiver
) -> None:
    await _fail_after_commit(client, "/slack/api/*")

    response = await client.post(
        "/slack/api/chat.postMessage", json={"channel": "missing", "text": "hi"}
    )

    assert response.status_code == 503
    assert receiver.requests == []
    assert await _deliveries(client) == []


async def test_stubbed_slack_routes_send_no_webhooks_even_with_commit_then_fail(
    tmp_path: Path,
    receiver: Receiver,
) -> None:
    registry = TwinRegistry()
    registry.register(SlackTwin())
    config = ServerConfig(
        db_path=tmp_path / "stub_slack.db",
        store_dir=tmp_path / "snapshots",
        seeds={"slack": get_slack_seed("default")},
    )
    runtime = VeriTwinRuntime(config, registry=registry)
    app = create_app(runtime=runtime)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
        try:
            created = await http.post(
                "/_veritwin/webhooks",
                json={"url": receiver.url, "service": "slack", "secret": SECRET},
            )
            assert created.status_code == 201

            slack_headers = {"Authorization": "Bearer xoxb-test-token"}
            # The direct dispatcher checks below cover stubs on routes mapped to webhook events.
            resp = await http.post(
                "/slack/api/pins.add",
                json={"channel": "C02BILLING", "timestamp": TS},
                headers=slack_headers,
            )
            assert resp.status_code == 200
            assert resp.headers.get("x-twin-stub") == "true"
            assert resp.json()["_twin_stub"] is True

            await _fail_after_commit(http, "/slack/api/*")
            resp = await http.post(
                "/slack/api/pins.add",
                json={"channel": "C02BILLING", "timestamp": TS},
                headers=slack_headers,
            )
            assert resp.status_code == 200
            assert resp.headers.get("x-twin-stub") == "true"
            assert "x-veritwin-fault" not in resp.headers

            assert receiver.requests == []
            assert await _deliveries(http) == []

            # Direct dispatcher guard also suppresses stub payloads under committed_but_failed.
            direct = runtime.webhooks.dispatch_http_mutation(
                service="slack",
                method="POST",
                path="/slack/api/chat.postMessage",
                req_body={"channel": "C02BILLING", "text": "stub"},
                resp_body={"ok": True, "_twin_stub": True, "_twin_planned": False},
                committed_but_failed=True,
            )
            assert direct == []

            for path, payload in (
                (
                    "/slack/api/reactions.add",
                    {"channel": "C02BILLING", "name": "eyes", "timestamp": TS},
                ),
                ("/slack/api/conversations.create", {"name": "new-channel"}),
            ):
                for committed_but_failed in (False, True):
                    stub_body = {"ok": True, "_twin_stub": True, "_twin_planned": False}
                    assert (
                        runtime.webhooks.dispatch_http_mutation(
                            service="slack",
                            method="POST",
                            path=path,
                            req_body=payload,
                            resp_body=stub_body,
                            committed_but_failed=committed_but_failed,
                        )
                        == []
                    )
            assert receiver.requests == []
            assert await _deliveries(http) == []

            # The same mapped calls do produce events when the response is not a stub.
            assert runtime.webhooks.events_for_http(
                "slack",
                "POST",
                "/slack/api/reactions.add",
                req_body={"channel": "C02BILLING", "name": "eyes", "timestamp": TS},
                resp_body={"ok": True},
            )
            assert runtime.webhooks.events_for_http(
                "slack",
                "POST",
                "/slack/api/conversations.create",
                req_body={"name": "new-channel"},
                resp_body={"ok": True},
            )
        finally:
            runtime.close()
