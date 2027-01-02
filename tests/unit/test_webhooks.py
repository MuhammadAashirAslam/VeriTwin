"""Unit tests for signed outbound webhooks, retries, secret masking, and middleware."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from veritwin.core.chaos import (
    ChaosAction,
    ChaosEngine,
    ChaosMatch,
    ChaosMiddleware,
    ChaosRule,
)
from veritwin.core.webhooks import (
    WebhookDispatcher,
    WebhookMiddleware,
    WebhookSubscription,
    sign_github_webhook,
    sign_slack_webhook,
    sign_stripe_webhook,
    verify_github_webhook,
    verify_slack_webhook,
    verify_stripe_webhook,
)


def test_webhook_subscription_validation_and_secret_masking() -> None:
    sub = WebhookSubscription(url="https://example.com/hook", service="stripe")
    assert sub.id.startswith("wh_")
    assert sub.secret.startswith("whsec_twin_")

    with pytest.raises(ValueError, match="http:// or https://"):
        WebhookSubscription(url="ftp://example.com/hook")

    dispatcher = WebhookDispatcher()
    dispatcher.register(sub)
    masked = dispatcher.list_subscriptions(mask_secrets=True)
    unmasked = dispatcher.list_subscriptions(mask_secrets=False)
    assert masked[0]["secret"] != sub.secret
    assert "****" in masked[0]["secret"]
    assert unmasked[0]["secret"] == sub.secret
    assert dispatcher.remove(sub.id) is True
    assert dispatcher.remove(sub.id) is False


def test_hmac_sign_and_verify_helpers() -> None:
    body = b'{"id":"evt_1","type":"charge.refunded"}'
    secret = "whsec_unit_test_secret"
    now = int(time.time())

    stripe_hdr = sign_stripe_webhook(secret, now, body)
    assert stripe_hdr.startswith(f"t={now},v1=")
    assert verify_stripe_webhook(secret, stripe_hdr, body, tolerance_seconds=60, now=now) is True
    assert verify_stripe_webhook(secret, stripe_hdr, body + b" ", now=now) is False
    assert (
        verify_stripe_webhook(secret, stripe_hdr, body, tolerance_seconds=5, now=now + 10) is False
    )
    assert verify_stripe_webhook("wrong_secret", stripe_hdr, body, now=now) is False

    gh_hdr = sign_github_webhook(secret, body)
    assert gh_hdr.startswith("sha256=")
    assert verify_github_webhook(secret, gh_hdr, body) is True
    assert verify_github_webhook(secret, gh_hdr, b"{}") is False
    assert verify_github_webhook(secret, "sha1=deadbeef", body) is False

    slack_hdr = sign_slack_webhook(secret, now, body)
    assert slack_hdr.startswith("v0=")
    assert verify_slack_webhook(secret, now, slack_hdr, body, tolerance_seconds=60, now=now) is True
    assert (
        verify_slack_webhook(secret, now, slack_hdr, body, tolerance_seconds=5, now=now + 10)
        is False
    )
    assert verify_slack_webhook(secret, now, slack_hdr, b"tampered") is False


def test_dispatcher_retries_and_event_mappings() -> None:
    calls: list[tuple[str, dict[str, str], bytes]] = []
    statuses = [500, 502, 200]

    def fake_sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> int:
        assert timeout > 0
        calls.append((url, dict(headers), body))
        return statuses.pop(0)

    dispatcher = WebhookDispatcher(sender=fake_sender)
    sub = WebhookSubscription(
        url="http://localhost:9999/hooks/stripe",
        service="stripe",
        events=["charge.refunded"],
        secret="whsec_retry_test",
        max_attempts=3,
    )
    dispatcher.register(sub)

    records = dispatcher.dispatch_http_mutation(
        service="stripe",
        method="POST",
        path="/stripe/v1/refunds",
        req_body={"charge": "ch_1"},
        resp_body={"id": "re_1", "status": "succeeded"},
        status_code=200,
    )
    assert len(records) == 1
    rec = records[0]
    assert rec.ok is True
    assert rec.attempts == 3
    assert rec.status_code == 200
    assert rec.signature_header == "Stripe-Signature"
    assert verify_stripe_webhook(sub.secret, rec.signature_value, calls[-1][2]) is True

    # Non-2xx without committed_but_failed emits nothing.
    skipped = dispatcher.dispatch_http_mutation(
        service="stripe",
        method="POST",
        path="/stripe/v1/refunds",
        status_code=400,
    )
    assert skipped == []

    # Check event mapping coverage across Stripe, GitHub, and Slack.
    assert [e[0] for e in dispatcher.events_for_http("stripe", "POST", "/stripe/v1/customers")] == [
        "customer.created"
    ]
    assert [
        e[0]
        for e in dispatcher.events_for_http(
            "stripe", "POST", "/stripe/v1/payment_intents", resp_body={"status": "succeeded"}
        )
    ] == ["payment_intent.created", "payment_intent.succeeded"]
    assert [
        e[0] for e in dispatcher.events_for_http("stripe", "POST", "/stripe/v1/subscriptions")
    ] == ["customer.subscription.created"]
    assert [
        e[0]
        for e in dispatcher.events_for_http("stripe", "PATCH", "/stripe/v1/subscriptions/sub_1")
    ] == ["customer.subscription.updated"]
    assert [
        e[0]
        for e in dispatcher.events_for_http("stripe", "DELETE", "/stripe/v1/subscriptions/sub_1")
    ] == ["customer.subscription.deleted"]
    assert [e[0] for e in dispatcher.events_for_http("stripe", "POST", "/stripe/v1/products")] == [
        "product.created"
    ]
    assert [e[0] for e in dispatcher.events_for_http("stripe", "POST", "/stripe/v1/prices")] == [
        "price.created"
    ]
    assert [
        e[0]
        for e in dispatcher.events_for_http(
            "stripe", "POST", "/stripe/v1/checkout/sessions/cs_1/complete"
        )
    ] == ["checkout.session.completed"]
    assert [
        e[0]
        for e in dispatcher.events_for_http(
            "github", "PATCH", "/github/repos/a/b/issues/1", req_body={"state": "closed"}
        )
    ] == ["issues.closed"]
    assert [
        e[0]
        for e in dispatcher.events_for_http(
            "github", "PATCH", "/github/repos/a/b/issues/1", req_body={"title": "Updated"}
        )
    ] == ["issues.edited"]
    assert [
        e[0] for e in dispatcher.events_for_http("github", "PUT", "/github/repos/a/b/contents/x.md")
    ] == ["contents.updated"]
    assert [
        e[0]
        for e in dispatcher.events_for_http("github", "POST", "/github/repos/a/b/pulls/2/reviews")
    ] == ["pull_request_review.submitted"]
    assert [
        e[0] for e in dispatcher.events_for_http("slack", "POST", "/slack/api/chat.postMessage")
    ] == ["message.channels"]
    assert [
        e[0] for e in dispatcher.events_for_http("slack", "POST", "/slack/api/reactions.add")
    ] == ["reaction_added"]
    assert [
        e[0] for e in dispatcher.events_for_http("slack", "POST", "/slack/api/conversations.create")
    ] == ["channel.created"]

    assert len(dispatcher.list_deliveries(service="stripe")) == 1
    assert dispatcher.list_deliveries(service="github") == []
    dispatcher.clear_deliveries()
    assert dispatcher.list_deliveries() == []


def test_webhook_middleware_delivers_on_commit_then_fail() -> None:
    received: list[tuple[dict[str, str], dict[str, Any], bytes]] = []

    def sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> int:
        received.append((dict(headers), json.loads(body.decode("utf-8")), body))
        return 200

    dispatcher = WebhookDispatcher(sender=sender)
    sub = WebhookSubscription(
        url="http://localhost:9999/hooks/stripe",
        service="stripe",
        events=["charge.refunded"],
        secret="whsec_ctf_delivery",
    )
    dispatcher.register(sub)

    engine = ChaosEngine(
        [
            ChaosRule(
                id="ctf-1",
                match=ChaosMatch(
                    protocol="rest",
                    service="stripe",
                    method="POST",
                    path_glob="/stripe/v1/refunds*",
                    on_call_numbers=[1],
                ),
                action=ChaosAction(type="commit_then_fail", status_code=500),
            )
        ]
    )

    app = FastAPI()

    @app.post("/stripe/v1/refunds")
    async def create_refund() -> JSONResponse:
        return JSONResponse({"id": "re_ctf", "amount": 500}, status_code=200)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    # LIFO order: Chaos inner, Webhook outer.
    app.add_middleware(
        ChaosMiddleware,
        engine=engine,
        get_mount_prefixes=lambda: {"/stripe": "stripe"},
    )
    app.add_middleware(
        WebhookMiddleware,
        dispatcher=dispatcher,
        get_mount_prefixes=lambda: {"/stripe": "stripe"},
    )

    client = TestClient(app)
    res = client.post("/stripe/v1/refunds", data={"charge": "ch_1"})
    assert res.status_code == 500
    assert res.headers["x-veritwin-fault"] == "commit_then_fail"

    assert len(received) == 1
    headers, payload, raw_body = received[0]
    assert payload["type"] == "charge.refunded"
    assert payload["data"]["object"] == {"id": "re_ctf", "amount": 500}
    assert verify_stripe_webhook(sub.secret, headers["Stripe-Signature"], raw_body) is True

    # Non-twin route passes straight through cleanly.
    assert client.get("/health").status_code == 200
    assert len(received) == 1
