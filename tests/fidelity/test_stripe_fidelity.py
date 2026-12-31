"""Offline Stripe REST fidelity replay suite against a live test-mode golden recording."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from tests.fidelity._comparator import compare_shape, shape_of
from veritwin.server import ServerConfig, create_app

_GOLDEN_PATH = Path(__file__).parent / "golden" / "stripe" / "rest_v2026.json"
_BASE_PREFIX = "/stripe"
_AUTH_HEADERS = {"Authorization": "Bearer sk_test_fidelity_001"}

STRIPE_VALUE_KEYS: tuple[str, ...] = (
    "object",
    "amount",
    "amount_received",
    "amount_refunded",
    "amount_total",
    "captured",
    "currency",
    "deleted",
    "description",
    "email",
    "has_more",
    "livemode",
    "mode",
    "name",
    "paid",
    "payment_status",
    "reason",
    "refunded",
    "status",
    "type",
    "unit_amount",
    "url",
)
STRIPE_ERROR_VALUE_KEYS: tuple[str, ...] = ("type", "code", "decline_code", "param")
_SKIP_VALUE_PATHS = frozenset({"url", "data[].url", "items.url", "line_items.url"})
_MAX_DEPTH = 2


def _normalize(value: Any, run_id: str) -> Any:
    if isinstance(value, str):
        return value.replace(run_id, "<run>")
    return value


def _stripe_values_of(payload: Any, keys: tuple[str, ...], run_id: str) -> dict[str, Any]:
    found: dict[str, list[Any]] = {}

    def _walk(node: Any, prefix: str, depth: int) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item, f"{prefix}[]", depth)
        elif isinstance(node, dict) and depth <= _MAX_DEPTH:
            for key, val in node.items():
                path = f"{prefix}.{key}" if prefix else key
                if path in _SKIP_VALUE_PATHS and node.get("object") != "list":
                    continue
                if key in keys and not isinstance(val, dict | list):
                    found.setdefault(path, []).append(_normalize(val, run_id))
                if isinstance(val, dict | list):
                    _walk(val, path, depth + 1)

    _walk(payload, "", 0)
    result: dict[str, Any] = {}
    for path, vals in found.items():
        result[path] = sorted(vals, key=json.dumps) if "[]" in path else vals[0]
    return result


def _form_call(
    client: TestClient,
    method: str,
    path: str,
    form: list[tuple[str, str]] | dict[str, str] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], Any]:
    req_headers = dict(_AUTH_HEADERS if headers is None else headers)
    content: bytes | None = None
    if form is not None:
        content = urlencode(form).encode("utf-8")
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"
    resp = client.request(
        method,
        f"{_BASE_PREFIX}{path}",
        content=content,
        headers=req_headers,
    )
    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
    payload: Any = resp.json() if resp.content else None
    return resp.status_code, resp_headers, payload


def _replay_stripe_cases(client: TestClient, run_id: str) -> dict[str, dict[str, Any]]:
    recorded: dict[str, dict[str, Any]] = {}

    def _capture(
        name: str,
        method: str,
        path: str,
        form: list[tuple[str, str]] | dict[str, str] | None = None,
        *,
        keys: tuple[str, ...] = STRIPE_VALUE_KEYS,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], Any]:
        status, resp_headers, payload = _form_call(client, method, path, form, headers=headers)
        effective_keys = STRIPE_ERROR_VALUE_KEYS if status >= 400 else keys
        recorded[name] = {
            "name": name,
            "status": status,
            "headers": resp_headers,
            "payload": payload,
            "shape": {k: sorted(v) for k, v in sorted(shape_of(payload).items())},
            "values": _stripe_values_of(payload, effective_keys, run_id) if effective_keys else {},
        }
        return status, resp_headers, payload

    # Auth enforcement
    _capture("no api key", "GET", "/v1/customers", headers={})
    _capture(
        "invalid api key",
        "GET",
        "/v1/customers",
        headers={"Authorization": "Bearer definitely-not-a-valid-key"},
    )

    # Customers CRUD, metadata merge/delete, pagination errors
    s_cus, _, cus = _capture(
        "create customer",
        "POST",
        "/v1/customers",
        {
            "email": f"fid-{run_id}@example.test",
            "name": f"Fidelity {run_id}",
            "metadata[keep]": "yes",
            "metadata[remove]": "old",
        },
    )
    assert s_cus == 200 and isinstance(cus, dict)
    cus_id = str(cus["id"])

    _capture("get missing customer", "GET", f"/v1/customers/cus_missing_{run_id}")
    _capture("list customers invalid limit", "GET", "/v1/customers?limit=101")
    _capture(
        "list customers conflicting cursors",
        "GET",
        "/v1/customers?starting_after=cus_a&ending_before=cus_b",
    )
    _capture("get customer", "GET", f"/v1/customers/{cus_id}")
    s_upd, _, upd = _capture(
        "update customer metadata",
        "POST",
        f"/v1/customers/{cus_id}",
        {
            "description": f"Updated {run_id}",
            "metadata[remove]": "",
            "metadata[added]": "new",
        },
    )
    if s_upd == 200 and isinstance(upd, dict) and isinstance(upd.get("metadata"), dict):
        recorded["update customer metadata"]["values"]["metadata_keys"] = sorted(
            upd["metadata"].keys()
        )
    _capture("list customers limit=1", "GET", "/v1/customers?limit=1", keys=("object", "url"))

    # Products & prices (product is marked inactive before checkout session test)
    s_prod, _, prod = _capture(
        "create product",
        "POST",
        "/v1/products",
        {"name": f"Fidelity Product {run_id}", "description": f"Desc {run_id}"},
    )
    assert s_prod == 200 and isinstance(prod, dict)
    prod_id = str(prod["id"])
    _capture("get product", "GET", f"/v1/products/{prod_id}")
    _capture("update product", "POST", f"/v1/products/{prod_id}", {"active": "false"})

    s_p1, _, p1 = _capture(
        "create one-time price",
        "POST",
        "/v1/prices",
        {"product": prod_id, "currency": "usd", "unit_amount": "1500"},
    )
    assert s_p1 == 200 and isinstance(p1, dict)
    price_id = str(p1["id"])
    _capture(
        "create recurring price",
        "POST",
        "/v1/prices",
        {
            "product": prod_id,
            "currency": "usd",
            "unit_amount": "2900",
            "recurring[interval]": "month",
        },
    )
    _capture("get price", "GET", f"/v1/prices/{price_id}")

    # PaymentIntents validation, declines, cancel
    _capture("create PI missing amount", "POST", "/v1/payment_intents", {"currency": "usd"})
    _capture(
        "create PI negative amount",
        "POST",
        "/v1/payment_intents",
        {"amount": "-100", "currency": "usd"},
    )
    _capture("get missing PI", "GET", f"/v1/payment_intents/pi_missing_{run_id}")

    s_open, _, pi_open = _capture(
        "create unconfirmed PI",
        "POST",
        "/v1/payment_intents",
        [("amount", "2500"), ("currency", "usd"), ("payment_method_types[]", "card")],
    )
    assert s_open == 200 and isinstance(pi_open, dict)
    open_pi_id = str(pi_open["id"])
    _capture(
        "update PI description",
        "POST",
        f"/v1/payment_intents/{open_pi_id}",
        {"description": f"PI {run_id}"},
    )
    _capture(
        "confirm PI declined generic",
        "POST",
        f"/v1/payment_intents/{open_pi_id}/confirm",
        {"payment_method": "pm_card_chargeDeclined"},
    )
    _capture(
        "confirm PI insufficient funds",
        "POST",
        f"/v1/payment_intents/{open_pi_id}/confirm",
        {"payment_method": "pm_card_chargeDeclinedInsufficientFunds"},
    )
    _capture(
        "cancel PI",
        "POST",
        f"/v1/payment_intents/{open_pi_id}/cancel",
        {"cancellation_reason": "requested_by_customer"},
    )
    _capture("cancel already canceled PI", "POST", f"/v1/payment_intents/{open_pi_id}/cancel")

    # Confirmed PI -> Charge -> Refund idempotency & balance cap
    s_ok, _, pi_ok = _capture(
        "create and confirm PI visa",
        "POST",
        "/v1/payment_intents",
        [
            ("amount", "5000"),
            ("currency", "usd"),
            ("payment_method", "pm_card_visa"),
            ("payment_method_types[]", "card"),
            ("confirm", "true"),
            ("description", f"Refundable {run_id}"),
        ],
    )
    assert s_ok == 200 and isinstance(pi_ok, dict)
    charge_id = str(pi_ok["latest_charge"])
    _capture("get missing charge", "GET", f"/v1/charges/ch_missing_{run_id}")
    _capture("get charge", "GET", f"/v1/charges/{charge_id}")

    idem_headers = {**_AUTH_HEADERS, "Idempotency-Key": f"fid-refund-{run_id}"}
    s_ref, _, ref_obj = _capture(
        "create partial refund",
        "POST",
        "/v1/refunds",
        {"charge": charge_id, "amount": "2000", "reason": "requested_by_customer"},
        headers=idem_headers,
    )
    assert s_ref == 200 and isinstance(ref_obj, dict)
    _capture(
        "replay idempotent refund",
        "POST",
        "/v1/refunds",
        {"charge": charge_id, "amount": "2000", "reason": "requested_by_customer"},
        headers=idem_headers,
    )
    _capture(
        "idempotency key mismatch",
        "POST",
        "/v1/refunds",
        {"charge": charge_id, "amount": "1500"},
        headers=idem_headers,
    )
    _capture(
        "over-refund rejection",
        "POST",
        "/v1/refunds",
        {"charge": charge_id, "amount": "4000"},
    )
    _capture("get refund", "GET", f"/v1/refunds/{ref_obj['id']}")
    _capture(
        "refund remaining balance",
        "POST",
        "/v1/refunds",
        {"charge": charge_id, "amount": "3000"},
    )
    _capture(
        "refund already refunded charge",
        "POST",
        "/v1/refunds",
        {"charge": charge_id, "amount": "100"},
    )

    # Inactive-product checkout session rejection matches the recorded golden case.
    _capture(
        "create checkout session",
        "POST",
        "/v1/checkout/sessions",
        {
            "mode": "payment",
            "line_items[0][price]": price_id,
            "line_items[0][quantity]": "2",
            "success_url": "https://example.test/ok",
            "cancel_url": "https://example.test/cancel",
        },
        keys=("object", "amount_total", "currency", "mode", "payment_status", "status"),
    )

    # Subscriptions, events, payment methods, cleanup
    _capture("get missing subscription", "GET", f"/v1/subscriptions/sub_missing_{run_id}")
    _capture("list events limit=1", "GET", "/v1/events?limit=1", keys=("object", "url"))
    _capture("get missing event", "GET", f"/v1/events/evt_missing_{run_id}")
    _capture("get missing payment_method", "GET", f"/v1/payment_methods/pm_missing_{run_id}")
    _capture("delete customer", "DELETE", f"/v1/customers/{cus_id}")
    return recorded


def test_stripe_twin_matches_offline_golden_recording(tmp_path: Path) -> None:
    golden = json.loads(_GOLDEN_PATH.read_text(encoding="utf-8"))
    ref_cases: list[dict[str, Any]] = golden["cases"]
    assert len(ref_cases) == 40

    config = ServerConfig(
        db_path=tmp_path / "state.db",
        store_dir=tmp_path / "snapshots",
        twins=("stripe",),
        use_default_seeds=False,
    )
    app = create_app(config=config)
    run_id = uuid.uuid4().hex[:8]

    with TestClient(app) as client:
        cases = _replay_stripe_cases(client, run_id)

    assert len(cases) == 40
    for name, case in cases.items():
        assert case["headers"].get("request-id"), f"{name}: missing Request-Id header"
        assert case["headers"].get("stripe-version"), f"{name}: missing Stripe-Version header"

    # Idempotency replay returns the identical refund ID and header flag.
    assert (
        cases["replay idempotent refund"]["payload"]["id"]
        == cases["create partial refund"]["payload"]["id"]
    )
    assert cases["replay idempotent refund"]["headers"].get("idempotent-replayed") == "true"

    status_failures: list[str] = []
    value_failures: list[str] = []
    shape_failures: list[str] = []
    coverages: list[float] = []

    for ref_case in ref_cases:
        name = str(ref_case["name"])
        assert name in cases, f"Missing golden case: {name}"
        cand = cases[name]

        if cand["status"] != int(ref_case["status"]):
            status_failures.append(f"{name}: {ref_case['status']} vs {cand['status']}")
            continue

        if ref_case["compare_values"]:
            for key, expected in ref_case["values"].items():
                actual = cand["values"].get(key, "<absent>")
                if actual != expected:
                    value_failures.append(f"{name}.{key}: {expected!r} vs {actual!r}")

        ref_replayed = bool(ref_case["headers"]["idempotent_replayed"])
        cand_replayed = cand["headers"].get("idempotent-replayed", "").lower() == "true"
        assert cand_replayed == ref_replayed, (
            f"{name}: Idempotent-Replayed {ref_replayed} vs {cand_replayed}"
        )

        if ref_case["shape"]:
            coverage, problems = compare_shape(ref_case["shape"], cand["shape"])
            coverages.append(coverage)
            if coverage < 80.0:
                shape_failures.append(f"{name}: {coverage:.1f}% ({problems[:3]})")

    assert not status_failures, f"Status mismatches: {status_failures}"
    assert not value_failures, f"Value mismatches: {value_failures}"
    assert not shape_failures, f"Per-case shape coverage below 80%: {shape_failures}"

    avg_cov = sum(coverages) / len(coverages)
    assert avg_cov >= 90.0, f"Average shape coverage too low: {avg_cov:.1f}%"


def test_stripe_active_checkout_session_lifecycle_offline(tmp_path: Path) -> None:
    config = ServerConfig(
        db_path=tmp_path / "checkout.db",
        store_dir=tmp_path / "snapshots",
        twins=("stripe",),
        use_default_seeds=False,
    )
    app = create_app(config=config)

    with TestClient(app) as client:
        s_prod, _, prod = _form_call(
            client, "POST", "/v1/products", {"name": "Active Checkout Product"}
        )
        assert s_prod == 200 and isinstance(prod, dict)

        s_price, _, price = _form_call(
            client,
            "POST",
            "/v1/prices",
            {"product": str(prod["id"]), "currency": "usd", "unit_amount": "2400"},
        )
        assert s_price == 200 and isinstance(price, dict)

        s_cs, _, cs = _form_call(
            client,
            "POST",
            "/v1/checkout/sessions",
            {
                "mode": "payment",
                "line_items[0][price]": str(price["id"]),
                "line_items[0][quantity]": "2",
                "success_url": "https://example.test/ok",
                "cancel_url": "https://example.test/cancel",
            },
        )
        assert s_cs == 200 and isinstance(cs, dict)
        assert cs["status"] == "open"
        assert cs["payment_status"] == "unpaid"
        assert cs["amount_total"] == 4800

        cs_id = str(cs["id"])
        s_get, _, got = _form_call(client, "GET", f"/v1/checkout/sessions/{cs_id}")
        assert s_get == 200 and isinstance(got, dict)
        assert got["id"] == cs_id

        s_exp, _, exp = _form_call(client, "POST", f"/v1/checkout/sessions/{cs_id}/expire")
        assert s_exp == 200 and isinstance(exp, dict)
        assert exp["status"] == "expired"

        s_exp2, _, exp2 = _form_call(client, "POST", f"/v1/checkout/sessions/{cs_id}/expire")
        assert s_exp2 == 400 and isinstance(exp2, dict)
        assert exp2["error"]["type"] == "invalid_request_error"
