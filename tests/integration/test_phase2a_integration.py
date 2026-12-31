"""End-to-end integration tests for Phase 2A runtime, webhooks, chaos v2, and fidelity."""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.webhooks import verify_stripe_webhook
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app


@dataclass(frozen=True, slots=True)
class Phase2AEnv:
    runtime: VeriTwinRuntime
    app: FastAPI
    client: AsyncClient


@pytest.fixture
async def phase2a_env(tmp_path: Path) -> AsyncIterator[Phase2AEnv]:
    config = ServerConfig(
        db_path=tmp_path / "state.db",
        store_dir=tmp_path / "snapshots",
        use_default_seeds=True,
    )
    runtime = VeriTwinRuntime(config)
    app = create_app(runtime=runtime)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        try:
            yield Phase2AEnv(runtime=runtime, app=app, client=client)
        finally:
            runtime.close()


@contextmanager
def _capture_webhook_server() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    received: list[dict[str, Any]] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length)
            headers = {k.lower(): v for k, v in self.headers.items()}
            with lock:
                received.append({"path": self.path, "headers": headers, "body": raw_body})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"received":true}')

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host, port = server.server_address[0], server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}/hooks", received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


async def test_host_header_routing_and_control_plane_exemption(phase2a_env: Phase2AEnv) -> None:
    client = phase2a_env.client

    stripe_resp = await client.get(
        "/v1/charges/ch_twin_001",
        headers={
            "Host": "stripe.localhost",
            "Authorization": "Bearer sk_test_host_001",
        },
    )
    assert stripe_resp.status_code == 200
    assert stripe_resp.json()["id"] == "ch_twin_001"

    stripe_port_resp = await client.get(
        "/v1/charges/ch_twin_001",
        headers={
            "Host": "stripe.localhost:8792",
            "Authorization": "Bearer sk_test_host_002",
        },
    )
    assert stripe_port_resp.status_code == 200
    assert stripe_port_resp.json()["id"] == "ch_twin_001"

    github_resp = await client.get(
        "/repos/acme/support/issues/42",
        headers={
            "X-Twin-Host": "github.run1.twins.local",
            "Authorization": "Bearer actor:agent-bot",
        },
    )
    assert github_resp.status_code == 200
    assert github_resp.json()["number"] == 42

    # Control-plane paths must NOT be rewritten even when a twin Host header is present.
    health_resp = await client.get("/health", headers={"Host": "stripe.localhost"})
    assert health_resp.status_code == 200
    assert health_resp.json()["status"] == "ok"

    # Already-prefixed paths must NOT be double-prefixed.
    prefixed_resp = await client.get(
        "/stripe/v1/charges/ch_twin_001",
        headers={
            "Host": "stripe.localhost",
            "Authorization": "Bearer sk_test_host_003",
        },
    )
    assert prefixed_resp.status_code == 200
    assert prefixed_resp.json()["id"] == "ch_twin_001"


async def test_commit_then_fail_triggers_signed_webhook_and_idempotent_replay(
    phase2a_env: Phase2AEnv,
) -> None:
    client = phase2a_env.client
    runtime = phase2a_env.runtime

    with _capture_webhook_server() as (hook_url, received):
        sub_resp = await client.post(
            "/_veritwin/webhooks",
            json={
                "service": "stripe",
                "url": hook_url,
                "events": ["charge.refunded"],
            },
        )
        assert sub_resp.status_code == 201
        created = sub_resp.json()
        webhook_id = created["id"]
        raw_secret = created["secret"]
        assert raw_secret.startswith("whsec_")

        # Listing masks raw secret.
        list_resp = await client.get("/_veritwin/webhooks")
        assert list_resp.status_code == 200
        listed_subs = list_resp.json()["subscriptions"]
        assert len(listed_subs) == 1
        assert listed_subs[0]["secret"] != raw_secret

        # Configure commit_then_fail on call #1 to POST /stripe/v1/refunds*.
        rule_resp = await client.post(
            "/_veritwin/chaos/rules",
            json={
                "id": "refund-commit-fail",
                "enabled": True,
                "match": {
                    "protocol": "rest",
                    "service": "stripe",
                    "method": "POST",
                    "path_glob": "/stripe/v1/refunds*",
                    "on_call_numbers": [1],
                },
                "action": {
                    "type": "commit_then_fail",
                    "status_code": 500,
                },
            },
        )
        assert rule_resp.status_code == 201

        refund_headers = {
            "Authorization": "Bearer sk_test_ctf_001",
            "Idempotency-Key": "idem-ctf-refund-1",
        }
        call1 = await client.post(
            "/stripe/v1/refunds",
            data={"charge": "ch_twin_001", "amount": "1200"},
            headers=refund_headers,
        )
        assert call1.status_code == 500
        assert call1.headers.get("x-veritwin-fault") == "commit_then_fail"

        # Refund row WAS committed in SQLite despite the 500 response.
        count_after_1 = int(
            runtime.store.connection.execute(
                "SELECT COUNT(*) FROM stripe_refunds WHERE charge_id = ? AND amount = ?",
                ("ch_twin_001", 1200),
            ).fetchone()[0]
        )
        assert count_after_1 == 1

        # Signed webhook WAS delivered for the committed mutation.
        assert len(received) == 1
        sig_header = received[0]["headers"]["stripe-signature"]
        assert verify_stripe_webhook(raw_secret, sig_header, received[0]["body"])

        # Delivery log exposes the recorded delivery.
        deliveries_resp = await client.get("/_veritwin/webhooks")
        deliveries = deliveries_resp.json()["deliveries"]
        assert len(deliveries) == 1
        assert deliveries[0]["event_type"] == "charge.refunded"
        assert deliveries[0]["ok"] is True
        assert deliveries[0]["signature_header"] == "Stripe-Signature"

        # Call #2 with the same Idempotency-Key replays cached 200 with NO duplicate row!
        call2 = await client.post(
            "/stripe/v1/refunds",
            data={"charge": "ch_twin_001", "amount": "1200"},
            headers=refund_headers,
        )
        assert call2.status_code == 200
        assert call2.json()["object"] == "refund"
        assert call2.json()["amount"] == 1200

        count_after_2 = int(
            runtime.store.connection.execute(
                "SELECT COUNT(*) FROM stripe_refunds WHERE charge_id = ? AND amount = ?",
                ("ch_twin_001", 1200),
            ).fetchone()[0]
        )
        assert count_after_2 == 1

        # Control plane clear + delete routes (ensure /deliveries isn't captured as {webhook_id}).
        clear_resp = await client.delete("/_veritwin/webhooks/deliveries")
        assert clear_resp.status_code == 200
        assert clear_resp.json() == {"cleared": True}

        del_resp = await client.delete(f"/_veritwin/webhooks/{webhook_id}")
        assert del_resp.status_code == 200
        assert del_resp.json() == {"deleted": webhook_id}

        del_missing = await client.delete("/_veritwin/webhooks/wh_missing")
        assert del_missing.status_code == 404


async def test_penalty_backoff_rate_limit_control_plane(phase2a_env: Phase2AEnv) -> None:
    client = phase2a_env.client

    put_resp = await client.put(
        "/_veritwin/chaos/rate-limits",
        json=[
            {
                "id": "stripe-rl-penalty",
                "enabled": True,
                "service": "stripe",
                "limit": 1,
                "window_seconds": 60.0,
                "retry_after": 1,
                "penalty_seconds": 5.0,
                "max_penalty_seconds": 30.0,
            }
        ],
    )
    assert put_resp.status_code == 200
    assert len(put_resp.json()["rules"]) == 1

    get_resp = await client.get("/_veritwin/chaos/rate-limits")
    assert get_resp.status_code == 200
    assert get_resp.json()["rules"][0]["id"] == "stripe-rl-penalty"

    headers = {"Authorization": "Bearer sk_test_rl_001"}
    r1 = await client.get("/stripe/v1/charges/ch_twin_001", headers=headers)
    assert r1.status_code == 200

    r2 = await client.get("/stripe/v1/charges/ch_twin_001", headers=headers)
    assert r2.status_code == 429
    assert r2.headers.get("x-veritwin-rate-limited") == "true"
    assert int(r2.headers["retry-after"]) >= 1
    first_penalty = float(r2.headers["x-veritwin-rate-penalty"])
    assert first_penalty >= 5.0

    r3 = await client.get("/stripe/v1/charges/ch_twin_001", headers=headers)
    assert r3.status_code == 429
    second_penalty = float(r3.headers["x-veritwin-rate-penalty"])
    assert second_penalty > first_penalty

    post_resp = await client.post(
        "/_veritwin/chaos/rate-limits",
        json={
            "id": "github-rl",
            "enabled": True,
            "service": "github",
            "limit": 10,
            "window_seconds": 60.0,
        },
    )
    assert post_resp.status_code == 201

    del_resp = await client.delete("/_veritwin/chaos/rate-limits/github-rl")
    assert del_resp.status_code == 200
    assert del_resp.json() == {"deleted": "github-rl"}

    del_missing = await client.delete("/_veritwin/chaos/rate-limits/does-not-exist")
    assert del_missing.status_code == 404


async def test_fidelity_auth_before_stub_unplanned_and_absent(phase2a_env: Phase2AEnv) -> None:
    client = phase2a_env.client

    # 1. Auth-before-stub: unauthenticated request to declared stub returns 401.
    unauth = await client.get("/stripe/v1/terminal/readers")
    assert unauth.status_code == 401

    # 2. Authenticated declared stub returns 200 with loud marker and logs declared_hits.
    declared = await client.get(
        "/stripe/v1/terminal/readers",
        headers={"Authorization": "Bearer sk_test_ok"},
    )
    assert declared.status_code == 200
    assert declared.headers.get("x-twin-stub") == "true"
    assert declared.json()["_twin_stub"] is True
    assert declared.json()["_twin_planned"] is True

    # 3. Unplanned stub returns 200 with loud marker and logs unplanned_hits.
    unplanned = await client.get(
        "/stripe/v1/coupons",
        headers={"Authorization": "Bearer sk_test_ok"},
    )
    assert unplanned.status_code == 200
    assert unplanned.headers.get("x-twin-stub") == "true"
    assert unplanned.json()["_twin_stub"] is True
    assert unplanned.json()["_twin_planned"] is False

    # 4. Absent path on GitHub returns real 404 and logs absent_hits.
    absent = await client.post(
        "/github/repos/acme/support/issues/42",
        json={"title": "wrong verb"},
        headers={"Authorization": "Bearer actor:agent-bot"},
    )
    assert absent.status_code == 404
    assert absent.headers.get("x-veritwin-absent") == "true"

    hits_resp = await client.get("/_veritwin/stub-hits")
    assert hits_resp.status_code == 200
    hits = hits_resp.json()
    assert hits["declared_hits"] == 1
    assert hits["unplanned_hits"] == 1
    assert hits["absent_hits"] == 1
    assert hits["total_hits"] == 2

    clear_resp = await client.delete("/_veritwin/stub-hits")
    assert clear_resp.status_code == 200
    assert clear_resp.json() == {"cleared": True}
    after_clear = (await client.get("/_veritwin/stub-hits")).json()
    assert after_clear["total_hits"] == 0
    assert after_clear["absent_hits"] == 0


async def test_coverage_endpoint_returns_stripe_and_github_inventories(
    phase2a_env: Phase2AEnv,
) -> None:
    client = phase2a_env.client

    resp = await client.get("/_veritwin/coverage")
    assert resp.status_code == 200
    cov = resp.json()["coverage"]
    assert "stripe" in cov
    assert "github" in cov
    assert cov["stripe"]["implemented_routes"] > 0
    assert cov["github"]["implemented_routes"] > 0
    assert "/{_unmatched:path}" not in " ".join(cov["stripe"]["endpoints"])
    assert "/{_unmatched:path}" not in " ".join(cov["github"]["endpoints"])

    filtered = await client.get("/_veritwin/coverage", params={"service": "stripe"})
    assert filtered.status_code == 200
    assert list(filtered.json()["coverage"].keys()) == ["stripe"]


async def test_ui_serves_updated_built_bundle(phase2a_env: Phase2AEnv) -> None:
    client = phase2a_env.client

    index_resp = await client.get("/ui/")
    assert index_resp.status_code == 200
    assert "text/html" in index_resp.headers["content-type"]
    assert "/ui/assets/" in index_resp.text

    fidelity_spa = await client.get("/ui/fidelity")
    assert fidelity_spa.status_code == 200
    assert "text/html" in fidelity_spa.headers["content-type"]
