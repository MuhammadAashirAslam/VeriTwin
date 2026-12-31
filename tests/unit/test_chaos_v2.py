"""Unit tests for ChaosEngine v2: penalty-backoff 429 rate limits and commit_then_fail."""

from __future__ import annotations

import math
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from veritwin.core.chaos import (
    ChaosAction,
    ChaosEngine,
    ChaosMatch,
    ChaosMiddleware,
    ChaosRule,
    RateLimitRule,
)


def test_rate_limit_crud_and_reset() -> None:
    now = [1000.0]
    engine = ChaosEngine(clock=lambda: now[0])
    rule = RateLimitRule(
        id="stripe-rl",
        service="stripe",
        limit=1,
        window_seconds=60.0,
        penalty_seconds=5.0,
        max_penalty_seconds=20.0,
    )
    engine.add_rate_limit(rule)
    assert [r.id for r in engine.list_rate_limits()] == ["stripe-rl"]

    assert (
        engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/customers").short_circuit_status
        is None
    )
    blocked = engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/customers")
    assert blocked.short_circuit_status == 429

    # Reset clears active cooldown and sliding window.
    engine.reset_counters()
    assert (
        engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/customers").short_circuit_status
        is None
    )

    engine.set_rate_limits([rule])
    assert len(engine.list_rate_limits()) == 1
    assert engine.remove_rate_limit("stripe-rl") is True
    assert engine.remove_rate_limit("stripe-rl") is False


def test_penalty_backoff_429_growth_cap_and_cooldown_expiry() -> None:
    now = [100.0]
    engine = ChaosEngine(clock=lambda: now[0])
    engine.add_rate_limit(
        RateLimitRule(
            id="rl-backoff",
            service="stripe",
            limit=2,
            window_seconds=10.0,
            penalty_seconds=2.0,
            max_penalty_seconds=5.0,
        )
    )

    # First two calls within limit succeed.
    assert engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/a").short_circuit_status is None
    now[0] = 101.0
    assert engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/a").short_circuit_status is None

    # Unrelated service is unaffected.
    assert engine.evaluate_pre_rest("github", "GET", "/github/repos").short_circuit_status is None

    # Violation 1: penalty = 2.0 * 1.5^0 = 2.0 -> cooldown_until = 104.0
    now[0] = 102.0
    v1 = engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/a")
    assert v1.short_circuit_status == 429
    assert v1.short_circuit_headers is not None
    assert v1.short_circuit_headers["Retry-After"] == "2"
    assert v1.short_circuit_headers["X-RateLimit-Limit"] == "2"
    assert v1.short_circuit_headers["X-RateLimit-Remaining"] == "0"
    assert v1.short_circuit_headers["X-RateLimit-Reset"] == str(math.ceil(104.0))
    assert v1.short_circuit_headers["X-VeriTwin-Rate-Limited"] == "true"
    assert float(v1.short_circuit_headers["X-VeriTwin-Rate-Penalty"]) == 2.0

    # Violation 2 during cooldown: penalty = 2.0 * 1.5^1 = 3.0 -> cooldown_until = 106.0
    now[0] = 103.0
    v2 = engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/a")
    assert v2.short_circuit_status == 429
    assert v2.short_circuit_headers is not None
    assert v2.short_circuit_headers["Retry-After"] == "3"
    assert float(v2.short_circuit_headers["X-VeriTwin-Rate-Penalty"]) == 3.0

    # Violation 3 during cooldown: penalty = 2.0 * 1.5^2 = 4.5 -> cooldown_until = 108.5
    now[0] = 104.0
    v3 = engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/a")
    assert v3.short_circuit_status == 429
    assert v3.short_circuit_headers is not None
    assert v3.short_circuit_headers["Retry-After"] == "5"
    assert float(v3.short_circuit_headers["X-VeriTwin-Rate-Penalty"]) == 4.5

    # Violation 4 capped at max_penalty_seconds=5.0 -> cooldown_until = 110.0
    now[0] = 105.0
    v4 = engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/a")
    assert v4.short_circuit_status == 429
    assert v4.short_circuit_headers is not None
    assert v4.short_circuit_headers["Retry-After"] == "5"
    assert float(v4.short_circuit_headers["X-VeriTwin-Rate-Penalty"]) == 5.0

    # After cooldown passes, window clears and violations reset.
    now[0] = 110.1
    assert engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/a").short_circuit_status is None
    now[0] = 110.2
    assert engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/a").short_circuit_status is None
    now[0] = 110.3
    v_reset = engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/a")
    assert v_reset.short_circuit_status == 429
    assert v_reset.short_circuit_headers is not None
    assert float(v_reset.short_circuit_headers["X-VeriTwin-Rate-Penalty"]) == 2.0


def test_commit_then_fail_commits_state_and_flags_scope() -> None:
    committed_rows: list[str] = []
    observed_flags: list[dict[str, Any]] = []

    engine = ChaosEngine(
        [
            ChaosRule(
                id="ctf-refund",
                match=ChaosMatch(
                    protocol="rest",
                    service="stripe",
                    method="POST",
                    path_glob="/stripe/v1/refunds*",
                    on_call_numbers=[1],
                ),
                action=ChaosAction(type="commit_then_fail", status_code=502),
            )
        ]
    )

    inner = FastAPI()

    @inner.post("/stripe/v1/refunds")
    async def create_refund() -> JSONResponse:
        committed_rows.append("re_001")
        return JSONResponse({"id": "re_001", "status": "succeeded"}, status_code=200)

    @inner.post("/stripe/v1/refunds/bad")
    async def bad_refund() -> JSONResponse:
        return JSONResponse({"error": "invalid"}, status_code=400)

    class _FlagObserverMiddleware:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            await self.app(scope, receive, send)
            if scope.get("type") == "http":
                observed_flags.append(
                    {
                        "path": scope.get("path"),
                        "committed_but_failed": scope.get("veritwin.committed_but_failed"),
                        "committed_status": scope.get("veritwin.committed_status"),
                        "chaos_events": list(
                            scope.get("state", {}).get("veritwin_chaos_events", [])
                        ),
                    }
                )

    inner.add_middleware(
        ChaosMiddleware,
        engine=engine,
        get_mount_prefixes=lambda: {"/stripe": "stripe"},
    )
    inner.add_middleware(_FlagObserverMiddleware)

    client = TestClient(inner)

    # Call #1: downstream executes and commits, then client receives injected 502.
    res1 = client.post("/stripe/v1/refunds")
    assert res1.status_code == 502
    assert committed_rows == ["re_001"]
    assert res1.headers["x-veritwin-fault"] == "commit_then_fail"
    assert res1.headers["x-veritwin-fault-rule"] == "ctf-refund"
    assert res1.json()["error"] == "committed_but_failed"
    assert res1.json()["rule_id"] == "ctf-refund"
    assert observed_flags[0]["committed_but_failed"] is True
    assert observed_flags[0]["committed_status"] == 200
    assert observed_flags[0]["chaos_events"][0]["action_type"] == "commit_then_fail"

    # Call #2: rule only matched call #1, returns normal 200.
    res2 = client.post("/stripe/v1/refunds")
    assert res2.status_code == 200
    assert len(committed_rows) == 2
    assert observed_flags[1]["committed_but_failed"] is None

    # Non-2xx response must NOT trigger commit_then_fail.
    engine.add_rule(
        ChaosRule(
            id="ctf-bad",
            match=ChaosMatch(
                protocol="rest",
                service="stripe",
                method="POST",
                path_glob="/stripe/v1/refunds/bad",
            ),
            action=ChaosAction(type="commit_then_fail", status_code=500),
        )
    )
    res3 = client.post("/stripe/v1/refunds/bad")
    assert res3.status_code == 400
    assert observed_flags[2]["committed_but_failed"] is None
