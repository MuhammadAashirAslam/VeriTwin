"""Integration tests for signed Resend webhook deliveries through the VeriTwin server."""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from veritwin.core.registry import TwinRegistry
from veritwin.core.webhooks import sign_svix_webhook, verify_svix_webhook
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app
from veritwin.twins.resend import ResendTwin
from veritwin.twins.resend.seeds import get_resend_seed

SECRET = "whsec_" + base64.b64encode(b"resend-signing-secret-for-tests!").decode("ascii")


@dataclass(slots=True)
class Receiver:
    """Local HTTP endpoint recording raw bytes and headers for each webhook delivery."""

    url: str = ""
    requests: list[tuple[dict[str, str], bytes]] = field(default_factory=list)

    def verified_payloads(self) -> list[dict[str, Any]]:
        for headers, body in self.requests:
            assert verify_svix_webhook(
                SECRET,
                headers["svix-id"],
                headers["svix-timestamp"],
                headers["svix-signature"],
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
    state.url = f"http://127.0.0.1:{server.server_port}/resend/webhooks"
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
    registry.register(ResendTwin())
    config = ServerConfig(
        db_path=tmp_path / "resend_webhooks.db",
        store_dir=tmp_path / "snapshots",
        seeds={"resend": get_resend_seed("default")},
    )
    runtime = VeriTwinRuntime(config, registry=registry)
    app = create_app(runtime=runtime)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
        created = await http.post(
            "/_veritwin/webhooks",
            json={"url": receiver.url, "service": "resend", "secret": SECRET},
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


async def test_send_email_emits_signed_sent_and_delivered_events(
    client: AsyncClient,
    receiver: Receiver,
) -> None:
    response = await client.post(
        "/resend/emails",
        json={
            "from": "noreply@acme.test",
            "to": ["delivered@resend.dev"],
            "subject": "Order confirmation",
            "html": "<p>Your order is confirmed.</p>",
        },
    )
    assert response.status_code == 200
    email_id = response.json()["id"]
    assert email_id.startswith("em_")

    payloads = receiver.verified_payloads()
    assert [p["type"] for p in payloads] == ["email.sent", "email.delivered"]
    for payload in payloads:
        assert payload["data"]["email_id"] == email_id
        assert payload["data"]["from"] == "noreply@acme.test"
        assert payload["data"]["to"] == ["delivered@resend.dev"]
        assert payload["data"]["subject"] == "Order confirmation"

    deliveries = await _deliveries(client)
    assert len(deliveries) == 2
    assert [d["event_type"] for d in deliveries] == ["email.sent", "email.delivered"]
    for idx, delivery in enumerate(deliveries):
        headers, _ = receiver.requests[idx]
        assert delivery["service"] == "resend"
        assert delivery["ok"] is True
        assert delivery["status_code"] == 200
        assert delivery["signature_header"] == "svix-signature"
        assert delivery["signature_value"] == headers["svix-signature"]
        assert delivery["delivery_id"] == headers["svix-id"]


async def test_bounce_recipient_emits_sent_and_bounced_events(
    client: AsyncClient,
    receiver: Receiver,
) -> None:
    response = await client.post(
        "/resend/emails",
        json={
            "from": "noreply@acme.test",
            "to": ["bounced@resend.dev"],
            "subject": "Bounce test",
            "text": "Testing bounce event",
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "bounced"

    payloads = receiver.verified_payloads()
    assert [p["type"] for p in payloads] == ["email.sent", "email.bounced"]
    assert payloads[1]["data"]["bounce"]["message"] == "The recipient address bounced."
    assert [d["event_type"] for d in await _deliveries(client)] == [
        "email.sent",
        "email.bounced",
    ]


async def test_commit_then_fail_still_delivers_signed_resend_webhooks(
    client: AsyncClient,
    receiver: Receiver,
) -> None:
    rule = {
        "id": "resend-ctf",
        "match": {
            "protocol": "rest",
            "service": "resend",
            "method": "POST",
            "path_glob": "/resend/emails",
        },
        "action": {"type": "commit_then_fail", "status_code": 503},
    }
    assert (await client.post("/_veritwin/chaos/rules", json=rule)).status_code == 201

    failed = await client.post(
        "/resend/emails",
        json={
            "from": "noreply@acme.test",
            "to": ["alice@acme.test"],
            "subject": "Post-commit chaos delivery",
            "text": "Should still emit signed webhooks",
        },
    )
    assert failed.status_code == 503
    assert failed.headers["x-veritwin-fault"] == "commit_then_fail"

    payloads = receiver.verified_payloads()
    assert [p["type"] for p in payloads] == ["email.sent", "email.delivered"]
    assert payloads[0]["data"]["subject"] == "Post-commit chaos delivery"
    assert [d["ok"] for d in await _deliveries(client)] == [True, True]


def test_svix_signature_verification_rejects_tampering_and_replay() -> None:
    now = int(time.time())
    body = b'{"type":"email.sent","data":{"email_id":"em_123"}}'
    msg_id = "dlv_abc123def456"
    sig = sign_svix_webhook(SECRET, msg_id, now, body)

    assert verify_svix_webhook(SECRET, msg_id, now, sig, body, tolerance_seconds=300, now=now)
    assert not verify_svix_webhook(
        "whsec_" + base64.b64encode(b"wrong-secret-key-for-testing!").decode("ascii"),
        msg_id,
        now,
        sig,
        body,
    )
    assert not verify_svix_webhook(SECRET, msg_id, now, sig, b'{"tampered":true}')
    assert not verify_svix_webhook(
        SECRET,
        msg_id,
        now - 600,
        sig,
        body,
        tolerance_seconds=300,
        now=now,
    )
