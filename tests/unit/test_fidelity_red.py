"""Unit tests and RED counter-proofs for fidelity fallback, coverage, and webhook checks."""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.core.fidelity import (
    StubTelemetryStore,
    attach_fidelity_fallback,
    extract_twin_routes,
    match_method_pattern,
    match_path_pattern,
)
from veritwin.core.webhooks import (
    sign_github_webhook,
    sign_stripe_webhook,
    verify_github_webhook,
    verify_stripe_webhook,
)


class _DummyTwin(BaseTwin):
    def __init__(self, *, enforce_auth: bool = True) -> None:
        self._enforce_auth = enforce_auth

    @property
    def meta(self) -> TwinMeta:
        return TwinMeta(
            name="demo",
            version="0.1.0",
            mount_prefix="/demo",
            tables=("demo_items",),
        )

    def schema_sql(self) -> str:
        return "CREATE TABLE IF NOT EXISTS demo_items (id TEXT PRIMARY KEY);"

    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        return None

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        router = APIRouter()

        @router.get("/v1/items/{item_id}")
        async def get_item(item_id: str) -> dict[str, str]:
            return {"id": item_id}

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        return []

    def declared_stubs(self) -> tuple[tuple[str, str, str], ...]:
        return (("GET", "/v1/terminal/readers", "Hardware readers are out of local scope"),)

    def absent_paths(self) -> tuple[tuple[str, str, str], ...]:
        return (
            ("POST", "/v1/items/{item_id}", "Items are immutable on POST"),
            ("*", "/api/*", "Wrong service path"),
        )

    def authenticate_request(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
    ) -> tuple[int, dict[str, Any]] | None:
        if not self._enforce_auth:
            return None
        auth = headers.get("authorization", "")
        if auth != "Bearer sk_test_valid":
            return (401, {"error": {"message": "Unauthorized"}})
        return None


def _build_demo_app(
    twin: BaseTwin, telemetry: StubTelemetryStore
) -> tuple[FastAPI, dict[str, Any]]:
    app = FastAPI()
    router = twin.build_router(lambda: sqlite3.connect(":memory:"))
    coverage = extract_twin_routes(twin, router)
    attach_fidelity_fallback(router, twin, telemetry)
    app.include_router(router, prefix=twin.meta.mount_prefix)
    return app, coverage


def test_segment_pattern_matcher() -> None:
    assert match_method_pattern("*", "POST") is True
    assert match_method_pattern("get", "GET") is True
    assert match_method_pattern("POST", "GET") is False

    assert match_path_pattern("/v1/items/{id}", "/v1/items/abc") is True
    assert match_path_pattern("/v1/items/{id}", "/v1/items/abc/extra") is False
    assert match_path_pattern("/repos/*/*/issues/*", "/repos/acme/app/issues/42") is True
    assert match_path_pattern("/repos/*/*/issues/*", "/repos/acme/app/issues/42/comments") is True
    assert match_path_pattern("/api/*", "/api/chat.postMessage") is True
    assert match_path_pattern("/api/*", "/api/v1/nested/path") is True
    assert match_path_pattern("/api/*", "/v1/customers") is False


def test_coverage_extraction_excludes_fallback_route() -> None:
    twin = _DummyTwin()
    telemetry = StubTelemetryStore()
    _app, coverage = _build_demo_app(twin, telemetry)

    assert coverage["provider"] == "demo"
    assert coverage["mount_prefix"] == "/demo"
    assert coverage["implemented_routes"] == 1
    assert coverage["by_method"] == {"GET": 1}
    assert coverage["endpoints"] == ["GET /v1/items/{item_id}"]
    assert len(coverage["declared_stubs"]) == 1
    assert len(coverage["absent_paths"]) == 2


def test_auth_before_stub_declared_unplanned_and_absent() -> None:
    twin = _DummyTwin(enforce_auth=True)
    telemetry = StubTelemetryStore()
    app, _coverage = _build_demo_app(twin, telemetry)
    client = TestClient(app)

    # Concrete implemented route works.
    assert client.get("/demo/v1/items/123").status_code == 200

    # Unauthenticated call to declared stub MUST return 401 BEFORE stubbing.
    unauth = client.get("/demo/v1/terminal/readers")
    assert unauth.status_code == 401
    assert "x-twin-stub" not in {k.lower() for k in unauth.headers}
    assert telemetry.report()["total_hits"] == 0

    # Authenticated call to declared stub returns loud stub marker and increments declared_hits.
    auth_headers = {"Authorization": "Bearer sk_test_valid"}
    declared = client.get("/demo/v1/terminal/readers", headers=auth_headers)
    assert declared.status_code == 200
    assert declared.headers["x-twin-stub"] == "true"
    assert declared.headers["x-twin-provider"] == "demo"
    body = declared.json()
    assert body["_twin_stub"] is True
    assert body["_twin_planned"] is True
    assert body["data"] == []

    # Authenticated call to unplanned path returns loud stub marker with planned=False.
    unplanned = client.get("/demo/v1/coupons", headers=auth_headers)
    assert unplanned.status_code == 200
    assert unplanned.headers["x-twin-stub"] == "true"
    assert unplanned.json()["_twin_stub"] is True
    assert unplanned.json()["_twin_planned"] is False

    # Absent path returns real 404 with X-VeriTwin-Absent (even when path matches GET route!).
    absent_method = client.post("/demo/v1/items/123", headers=auth_headers)
    assert absent_method.status_code == 404
    assert absent_method.headers["x-veritwin-absent"] == "true"

    absent_prefix = client.get("/demo/api/wrong", headers=auth_headers)
    assert absent_prefix.status_code == 404
    assert absent_prefix.headers["x-veritwin-absent"] == "true"

    report = telemetry.report()
    assert report["total_hits"] == 2
    assert report["declared_hits"] == 1
    assert report["unplanned_hits"] == 1
    assert report["absent_hits"] == 2
    assert report["unique_endpoints"] == 2
    assert len(report["recent"]) == 4

    # Filtered report & clear.
    assert telemetry.report(service="other")["total_hits"] == 0
    telemetry.clear()
    assert telemetry.report()["total_hits"] == 0
    assert telemetry.report()["absent_hits"] == 0


# ---------------------------------------------------------------------------
# RED counter-proofs: prove our security/fidelity checks catch weakened logic
# ---------------------------------------------------------------------------


def test_red_counterproof_auth_before_stub_catches_weakened_fallback() -> None:
    """Deliberately skipping auth_request causes unauthenticated stub leaks (RED proof)."""
    weakened_twin = _DummyTwin(enforce_auth=False)
    weakened_app, _ = _build_demo_app(weakened_twin, StubTelemetryStore())
    strong_app, _ = _build_demo_app(_DummyTwin(enforce_auth=True), StubTelemetryStore())

    weak_resp = TestClient(weakened_app).get("/demo/v1/terminal/readers")
    strong_resp = TestClient(strong_app).get("/demo/v1/terminal/readers")

    # Strong implementation rejects unauthenticated requests with 401;
    # weakened implementation silently leaks 200 _twin_stub=True.
    assert strong_resp.status_code == 401
    assert weak_resp.status_code == 200
    assert weak_resp.json()["_twin_stub"] is True
    assert strong_resp.status_code != weak_resp.status_code


def test_red_counterproof_loud_stub_marker_distinguishes_silent_empty_200() -> None:
    """A silent empty 200 lacks _twin_stub and X-Twin-Stub; fidelity fallback fails loudly."""
    silent_app = FastAPI()

    @silent_app.get("/demo/v1/coupons")
    async def silent_stub() -> JSONResponse:
        return JSONResponse({"data": []}, status_code=200)

    loud_app, _ = _build_demo_app(_DummyTwin(enforce_auth=True), StubTelemetryStore())

    silent_resp = TestClient(silent_app).get("/demo/v1/coupons")
    loud_resp = TestClient(loud_app).get(
        "/demo/v1/coupons",
        headers={"Authorization": "Bearer sk_test_valid"},
    )

    def has_stub_contract(resp: Any) -> bool:
        return (
            resp.headers.get("x-twin-stub") == "true"
            and resp.json().get("_twin_stub") is True
            and bool(resp.json().get("_twin_warning"))
        )

    assert has_stub_contract(loud_resp) is True
    assert has_stub_contract(silent_resp) is False


def test_red_counterproof_webhook_signature_rejects_tampered_and_naive_check() -> None:
    """Proves real HMAC verification catches payload tampering that naive prefix checks miss."""
    secret = "whsec_red_counterproof"
    body = b'{"amount":100}'
    tampered = b'{"amount":999999}'

    stripe_sig = sign_stripe_webhook(secret, 1700000000, body)
    gh_sig = sign_github_webhook(secret, body)

    def naive_accept_format(header: str) -> bool:
        return header.startswith("sha256=") or ("t=" in header and "v1=" in header)

    # Naive format-only verifier blindly accepts tampered payloads (false positive!).
    assert naive_accept_format(stripe_sig) is True
    assert naive_accept_format(gh_sig) is True

    # Real constant-time HMAC verifiers reject tampered payloads loudly.
    assert verify_stripe_webhook(secret, stripe_sig, tampered) is False
    assert verify_github_webhook(secret, gh_sig, tampered) is False
    # Forged signature with right length/format is also rejected.
    fake_digest = hashlib.sha256(b"wrong").hexdigest()
    assert hmac.compare_digest(fake_digest, fake_digest) is True
    assert verify_github_webhook(secret, f"sha256={fake_digest}", body) is False
