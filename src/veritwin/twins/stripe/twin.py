"""Stateful Stripe SaaS twin implementation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.twins.stripe.form_parser import (
    FormParseError,
    coerce_bool,
    coerce_int,
    coerce_metadata,
    coerce_optional_int,
    parse_stripe_request_body,
)
from veritwin.twins.stripe.models import (
    STRIPE_API_VERSION,
    StripeAPIError,
    generate_stripe_id,
    paginate_rows,
    serialize_charge,
    serialize_customer,
    serialize_payment_intent,
    stripe_list_envelope,
    validate_stripe_auth,
)

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")

STRIPE_TABLES: tuple[str, ...] = (
    "stripe_customers",
    "stripe_payment_intents",
    "stripe_charges",
    "stripe_refunds",
    "stripe_subscriptions",
    "stripe_events",
    "stripe_idempotency_keys",
)


def _now_ts() -> int:
    return int(time.time())


def _response_headers(*, idempotent_replayed: bool = False) -> dict[str, str]:
    headers = {
        "Request-Id": generate_stripe_id("req"),
        "Stripe-Version": STRIPE_API_VERSION,
    }
    if idempotent_replayed:
        headers["Idempotent-Replayed"] = "true"
    return headers


def _json_response(
    payload: dict[str, Any],
    *,
    status_code: int = 200,
    idempotent_replayed: bool = False,
) -> JSONResponse:
    return JSONResponse(
        content=payload,
        status_code=status_code,
        headers=_response_headers(idempotent_replayed=idempotent_replayed),
    )


def _error_response(err: StripeAPIError) -> JSONResponse:
    return JSONResponse(
        content=err.to_envelope(),
        status_code=err.status_code,
        headers=_response_headers(),
    )


def _hash_request(method: str, path: str, params: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"method": method.upper(), "path": path, "params": params},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _lookup_idempotency(
    conn: sqlite3.Connection,
    key: str,
    method: str,
    path: str,
    request_hash: str,
) -> JSONResponse | None:
    row = conn.execute(
        "SELECT method, path, request_hash, status_code, response_json "
        "FROM stripe_idempotency_keys WHERE idempotency_key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return None
    if (
        row["method"] != method.upper()
        or row["path"] != path
        or row["request_hash"] != request_hash
    ):
        raise StripeAPIError(
            400,
            "idempotency_error",
            f"Keys for idempotent requests can only be used with the same parameters they "
            f"were first used with. Try using a key other than '{key}' if you meant to "
            "execute a different request.",
            code="idempotency_key_in_use",
        )
    return _json_response(
        json.loads(row["response_json"]),
        status_code=int(row["status_code"]),
        idempotent_replayed=True,
    )


def _store_idempotency(
    conn: sqlite3.Connection,
    key: str,
    method: str,
    path: str,
    request_hash: str,
    status_code: int,
    payload: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT INTO stripe_idempotency_keys "
        "(idempotency_key, method, path, request_hash, status_code, response_json, created) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (key, method.upper(), path, request_hash, status_code, json.dumps(payload), _now_ts()),
    )


def _record_event(
    conn: sqlite3.Connection,
    event_type: str,
    data_object: dict[str, Any],
    *,
    created: int | None = None,
) -> str:
    event_id = generate_stripe_id("evt")
    conn.execute(
        "INSERT INTO stripe_events (id, type, api_version, data_json, created) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            event_id,
            event_type,
            STRIPE_API_VERSION,
            json.dumps(data_object),
            created if created is not None else _now_ts(),
        ),
    )
    return event_id


def _require_customer(conn: sqlite3.Connection, customer_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM stripe_customers WHERE id = ? AND deleted = 0",
        (customer_id,),
    ).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such customer: '{customer_id}'",
            code="resource_missing",
            param="customer",
        )
    return row


def _create_customer_record(conn: sqlite3.Connection, params: dict[str, Any]) -> dict[str, Any]:
    customer_id = str(params.get("id") or generate_stripe_id("cus"))
    balance = coerce_optional_int(params.get("balance"), "balance")
    metadata = coerce_metadata(params.get("metadata"))
    created = coerce_optional_int(params.get("created"), "created")
    now = created if created is not None else _now_ts()

    conn.execute(
        "INSERT INTO stripe_customers "
        "(id, email, name, description, currency, balance, metadata_json, created, deleted) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)",
        (
            customer_id,
            params.get("email"),
            params.get("name"),
            params.get("description"),
            str(params["currency"]).lower() if params.get("currency") else None,
            balance if balance is not None else 0,
            json.dumps(metadata),
            now,
        ),
    )
    row = conn.execute("SELECT * FROM stripe_customers WHERE id = ?", (customer_id,)).fetchone()
    customer_obj = serialize_customer(row)
    _record_event(conn, "customer.created", customer_obj, created=now)
    return customer_obj


def _update_customer_record(
    conn: sqlite3.Connection,
    customer_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = _require_customer(conn, customer_id)
    email = params["email"] if "email" in params else row["email"]
    name = params["name"] if "name" in params else row["name"]
    description = params["description"] if "description" in params else row["description"]
    currency = (
        str(params["currency"]).lower()
        if "currency" in params and params["currency"] is not None
        else row["currency"]
    )
    balance = (
        coerce_int(params["balance"], "balance") if "balance" in params else int(row["balance"])
    )
    if "metadata" in params:
        existing_meta = json.loads(row["metadata_json"])
        existing_meta.update(coerce_metadata(params["metadata"]))
        metadata_json = json.dumps(existing_meta)
    else:
        metadata_json = row["metadata_json"]

    conn.execute(
        "UPDATE stripe_customers "
        "SET email = ?, name = ?, description = ?, currency = ?, balance = ?, metadata_json = ? "
        "WHERE id = ?",
        (email, name, description, currency, balance, metadata_json, customer_id),
    )
    updated = conn.execute("SELECT * FROM stripe_customers WHERE id = ?", (customer_id,)).fetchone()
    customer_obj = serialize_customer(updated)
    _record_event(conn, "customer.updated", customer_obj)
    return customer_obj


def _confirm_payment_intent_record(
    conn: sqlite3.Connection,
    pi_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM stripe_payment_intents WHERE id = ?", (pi_id,)).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such payment_intent: '{pi_id}'",
            code="resource_missing",
        )
    if row["status"] == "succeeded":
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"PaymentIntent '{pi_id}' has already succeeded.",
            code="payment_intent_unexpected_state",
        )
    if row["status"] == "canceled":
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"PaymentIntent '{pi_id}' is canceled and cannot be confirmed.",
            code="payment_intent_unexpected_state",
        )

    now = _now_ts()
    charge_id = generate_stripe_id("ch")
    payment_method = params.get("payment_method") or row["payment_method"] or "pm_card_visa"
    amount = int(row["amount"])

    conn.execute(
        "INSERT INTO stripe_charges "
        "(id, customer_id, payment_intent_id, amount, amount_refunded, currency, status, "
        "paid, refunded, description, metadata_json, created) "
        "VALUES (?, ?, ?, ?, 0, ?, 'succeeded', 1, 0, ?, ?, ?)",
        (
            charge_id,
            row["customer_id"],
            pi_id,
            amount,
            row["currency"],
            row["description"],
            row["metadata_json"],
            now,
        ),
    )
    conn.execute(
        "UPDATE stripe_payment_intents "
        "SET status = 'succeeded', amount_received = ?, payment_method = ?, latest_charge_id = ? "
        "WHERE id = ?",
        (amount, payment_method, charge_id, pi_id),
    )

    charge_row = conn.execute("SELECT * FROM stripe_charges WHERE id = ?", (charge_id,)).fetchone()
    updated_pi = conn.execute(
        "SELECT * FROM stripe_payment_intents WHERE id = ?", (pi_id,)
    ).fetchone()
    pi_obj = serialize_payment_intent(updated_pi)
    _record_event(conn, "charge.succeeded", serialize_charge(charge_row), created=now)
    _record_event(conn, "payment_intent.succeeded", pi_obj, created=now)
    return pi_obj


def _create_payment_intent_record(
    conn: sqlite3.Connection, params: dict[str, Any]
) -> dict[str, Any]:
    if "amount" not in params:
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Missing required param: amount.",
            code="parameter_missing",
            param="amount",
        )
    amount = coerce_int(params["amount"], "amount")
    if amount <= 0:
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Invalid positive integer for amount.",
            code="parameter_invalid_integer",
            param="amount",
        )

    raw_currency = params.get("currency")
    if not raw_currency or not str(raw_currency).strip():
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Missing required param: currency.",
            code="parameter_missing",
            param="currency",
        )
    currency = str(raw_currency).strip().lower()

    customer_id = params.get("customer")
    if customer_id is not None and str(customer_id).strip() != "":
        customer_id = str(customer_id)
        _require_customer(conn, customer_id)
    else:
        customer_id = None

    metadata = coerce_metadata(params.get("metadata"))
    confirm = coerce_bool(params["confirm"], "confirm") if "confirm" in params else False
    pi_id = str(params.get("id") or generate_stripe_id("pi"))
    payment_method = params.get("payment_method")
    initial_status = "requires_confirmation" if payment_method else "requires_payment_method"
    created = coerce_optional_int(params.get("created"), "created")
    now = created if created is not None else _now_ts()

    conn.execute(
        "INSERT INTO stripe_payment_intents "
        "(id, customer_id, amount, amount_received, currency, status, payment_method, "
        "description, latest_charge_id, cancellation_reason, metadata_json, created) "
        "VALUES (?, ?, ?, 0, ?, ?, ?, ?, NULL, NULL, ?, ?)",
        (
            pi_id,
            customer_id,
            amount,
            currency,
            initial_status,
            payment_method,
            params.get("description"),
            json.dumps(metadata),
            now,
        ),
    )

    row = conn.execute("SELECT * FROM stripe_payment_intents WHERE id = ?", (pi_id,)).fetchone()
    pi_obj = serialize_payment_intent(row)
    _record_event(conn, "payment_intent.created", pi_obj, created=now)

    if confirm:
        return _confirm_payment_intent_record(conn, pi_id, params)
    return pi_obj


def _cancel_payment_intent_record(
    conn: sqlite3.Connection,
    pi_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM stripe_payment_intents WHERE id = ?", (pi_id,)).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such payment_intent: '{pi_id}'",
            code="resource_missing",
        )
    if row["status"] == "succeeded":
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"You cannot cancel PaymentIntent '{pi_id}' because it has already succeeded.",
            code="payment_intent_unexpected_state",
        )
    if row["status"] == "canceled":
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"PaymentIntent '{pi_id}' is already canceled.",
            code="payment_intent_unexpected_state",
        )

    reason = params.get("cancellation_reason")
    conn.execute(
        "UPDATE stripe_payment_intents SET status = 'canceled', cancellation_reason = ? "
        "WHERE id = ?",
        (reason, pi_id),
    )
    updated = conn.execute("SELECT * FROM stripe_payment_intents WHERE id = ?", (pi_id,)).fetchone()
    pi_obj = serialize_payment_intent(updated)
    _record_event(conn, "payment_intent.canceled", pi_obj)
    return pi_obj


class StripeTwin(BaseTwin):
    """Stateful Stripe REST and MCP twin backed by relational SQLite tables."""

    @property
    def meta(self) -> TwinMeta:
        return TwinMeta(
            name="stripe",
            version="2026-01",
            mount_prefix="/stripe",
            tables=STRIPE_TABLES,
            description="Stateful Stripe Billing & Payments twin (REST + MCP).",
            tags=("payments", "billing", "saas"),
        )

    def schema_sql(self) -> str:
        return _SCHEMA_PATH.read_text(encoding="utf-8")

    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        now = _now_ts()

        for customer in fixture.get("customers", []):
            metadata = coerce_metadata(customer.get("metadata"))
            conn.execute(
                "INSERT INTO stripe_customers "
                "(id, email, name, description, currency, balance, metadata_json, "
                "created, deleted) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    customer["id"],
                    customer.get("email"),
                    customer.get("name"),
                    customer.get("description"),
                    customer.get("currency"),
                    int(customer.get("balance", 0)),
                    json.dumps(metadata),
                    int(customer.get("created", now)),
                    1 if customer.get("deleted", False) else 0,
                ),
            )

        for intent in fixture.get("payment_intents", []):
            metadata = coerce_metadata(intent.get("metadata"))
            conn.execute(
                "INSERT INTO stripe_payment_intents "
                "(id, customer_id, amount, amount_received, currency, status, payment_method, "
                "description, latest_charge_id, cancellation_reason, metadata_json, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    intent["id"],
                    intent.get("customer") or intent.get("customer_id"),
                    int(intent["amount"]),
                    int(intent.get("amount_received", 0)),
                    str(intent.get("currency", "usd")).lower(),
                    intent.get("status", "requires_payment_method"),
                    intent.get("payment_method"),
                    intent.get("description"),
                    intent.get("latest_charge") or intent.get("latest_charge_id"),
                    intent.get("cancellation_reason"),
                    json.dumps(metadata),
                    int(intent.get("created", now)),
                ),
            )

        for charge in fixture.get("charges", []):
            metadata = coerce_metadata(charge.get("metadata"))
            conn.execute(
                "INSERT INTO stripe_charges "
                "(id, customer_id, payment_intent_id, amount, amount_refunded, currency, status, "
                "paid, refunded, description, metadata_json, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    charge["id"],
                    charge.get("customer") or charge.get("customer_id"),
                    charge.get("payment_intent") or charge.get("payment_intent_id"),
                    int(charge["amount"]),
                    int(charge.get("amount_refunded", 0)),
                    str(charge.get("currency", "usd")).lower(),
                    charge.get("status", "succeeded"),
                    1 if charge.get("paid", True) else 0,
                    1 if charge.get("refunded", False) else 0,
                    charge.get("description"),
                    json.dumps(metadata),
                    int(charge.get("created", now)),
                ),
            )

        for refund in fixture.get("refunds", []):
            metadata = coerce_metadata(refund.get("metadata"))
            conn.execute(
                "INSERT INTO stripe_refunds "
                "(id, charge_id, payment_intent_id, amount, currency, status, reason, "
                "metadata_json, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    refund["id"],
                    refund.get("charge") or refund["charge_id"],
                    refund.get("payment_intent") or refund.get("payment_intent_id"),
                    int(refund["amount"]),
                    str(refund.get("currency", "usd")).lower(),
                    refund.get("status", "succeeded"),
                    refund.get("reason"),
                    json.dumps(metadata),
                    int(refund.get("created", now)),
                ),
            )

        for sub in fixture.get("subscriptions", []):
            metadata = coerce_metadata(sub.get("metadata"))
            period_start = int(sub.get("current_period_start", now))
            conn.execute(
                "INSERT INTO stripe_subscriptions "
                "(id, customer_id, status, price_id, quantity, currency, unit_amount, "
                "cancel_at_period_end, current_period_start, current_period_end, canceled_at, "
                "metadata_json, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sub["id"],
                    sub.get("customer") or sub["customer_id"],
                    sub.get("status", "active"),
                    sub.get("price_id", "price_default"),
                    int(sub.get("quantity", 1)),
                    str(sub.get("currency", "usd")).lower(),
                    int(sub.get("unit_amount", 0)),
                    1 if sub.get("cancel_at_period_end", False) else 0,
                    period_start,
                    int(sub.get("current_period_end", period_start + 30 * 86400)),
                    sub.get("canceled_at"),
                    json.dumps(metadata),
                    int(sub.get("created", now)),
                ),
            )

        for event in fixture.get("events", []):
            conn.execute(
                "INSERT INTO stripe_events (id, type, api_version, data_json, created) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    event["id"],
                    event["type"],
                    event.get("api_version", STRIPE_API_VERSION),
                    json.dumps(event.get("data", {})),
                    int(event.get("created", now)),
                ),
            )

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        router = APIRouter(tags=["stripe"])

        async def _execute_write(
            request: Request,
            handler: Callable[[sqlite3.Connection, dict[str, Any]], dict[str, Any]],
            *,
            status_code: int = 200,
        ) -> JSONResponse:
            try:
                validate_stripe_auth(request.headers.get("authorization"))
                raw_body = await request.body()
                params = parse_stripe_request_body(request.headers.get("content-type"), raw_body)
                conn = get_conn()
                idempotency_key = request.headers.get("idempotency-key")
                request_hash = _hash_request(request.method, request.url.path, params)
                if idempotency_key:
                    cached = _lookup_idempotency(
                        conn, idempotency_key, request.method, request.url.path, request_hash
                    )
                    if cached is not None:
                        return cached

                payload = handler(conn, params)
                if idempotency_key:
                    _store_idempotency(
                        conn,
                        idempotency_key,
                        request.method,
                        request.url.path,
                        request_hash,
                        status_code,
                        payload,
                    )
                conn.commit()
                return _json_response(payload, status_code=status_code)
            except FormParseError as exc:
                return _error_response(
                    StripeAPIError(400, "invalid_request_error", str(exc), param=exc.param)
                )
            except StripeAPIError as exc:
                return _error_response(exc)

        async def _execute_read(
            request: Request,
            handler: Callable[[sqlite3.Connection], dict[str, Any]],
        ) -> JSONResponse:
            try:
                validate_stripe_auth(request.headers.get("authorization"))
                return _json_response(handler(get_conn()))
            except StripeAPIError as exc:
                return _error_response(exc)

        @router.post("/v1/customers")
        async def create_customer(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_customer_record)

        @router.get("/v1/customers")
        async def list_customers(
            request: Request,
            limit: int = 10,
            starting_after: str | None = None,
            ending_before: str | None = None,
            email: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                if email is not None:
                    rows = conn.execute(
                        "SELECT * FROM stripe_customers WHERE deleted = 0 AND email = ? "
                        "ORDER BY created DESC, rowid DESC",
                        (email,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM stripe_customers WHERE deleted = 0 "
                        "ORDER BY created DESC, rowid DESC"
                    ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_customer(r) for r in page],
                    has_more=has_more,
                    url="/v1/customers",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/customers/{customer_id}")
        async def retrieve_customer(customer_id: str, request: Request) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                row = conn.execute(
                    "SELECT * FROM stripe_customers WHERE id = ?",
                    (customer_id,),
                ).fetchone()
                if row is None:
                    raise StripeAPIError(
                        404,
                        "invalid_request_error",
                        f"No such customer: '{customer_id}'",
                        code="resource_missing",
                    )
                if int(row["deleted"]) == 1:
                    return {"id": row["id"], "object": "customer", "deleted": True}
                return serialize_customer(row)

            return await _execute_read(request, _handle)

        @router.post("/v1/customers/{customer_id}")
        async def update_customer(customer_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _update_customer_record(conn, customer_id, params),
            )

        @router.delete("/v1/customers/{customer_id}")
        async def delete_customer(customer_id: str, request: Request) -> JSONResponse:
            def _handle(conn: sqlite3.Connection, _params: dict[str, Any]) -> dict[str, Any]:
                row = _require_customer(conn, customer_id)
                conn.execute("UPDATE stripe_customers SET deleted = 1 WHERE id = ?", (customer_id,))
                result = {"id": row["id"], "object": "customer", "deleted": True}
                _record_event(conn, "customer.deleted", result)
                return result

            return await _execute_write(request, _handle)

        @router.post("/v1/payment_intents")
        async def create_payment_intent(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_payment_intent_record)

        @router.get("/v1/payment_intents")
        async def list_payment_intents(
            request: Request,
            limit: int = 10,
            starting_after: str | None = None,
            ending_before: str | None = None,
            customer: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                if customer is not None:
                    rows = conn.execute(
                        "SELECT * FROM stripe_payment_intents WHERE customer_id = ? "
                        "ORDER BY created DESC, rowid DESC",
                        (customer,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM stripe_payment_intents ORDER BY created DESC, rowid DESC"
                    ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_payment_intent(r) for r in page],
                    has_more=has_more,
                    url="/v1/payment_intents",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/payment_intents/{pi_id}")
        async def retrieve_payment_intent(pi_id: str, request: Request) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                row = conn.execute(
                    "SELECT * FROM stripe_payment_intents WHERE id = ?",
                    (pi_id,),
                ).fetchone()
                if row is None:
                    raise StripeAPIError(
                        404,
                        "invalid_request_error",
                        f"No such payment_intent: '{pi_id}'",
                        code="resource_missing",
                    )
                return serialize_payment_intent(row)

            return await _execute_read(request, _handle)

        @router.post("/v1/payment_intents/{pi_id}/confirm")
        async def confirm_payment_intent(pi_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _confirm_payment_intent_record(conn, pi_id, params),
            )

        @router.post("/v1/payment_intents/{pi_id}/cancel")
        async def cancel_payment_intent(pi_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _cancel_payment_intent_record(conn, pi_id, params),
            )

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        return []


def create_twin() -> StripeTwin:
    """Factory used by TwinRegistry discovery."""
    return StripeTwin()


__all__ = ["STRIPE_TABLES", "StripeTwin", "create_twin"]
