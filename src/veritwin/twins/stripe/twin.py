"""Stateful Stripe SaaS twin implementation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Mapping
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
    build_ephemeral_card_payment_method,
    generate_stripe_id,
    merge_stripe_metadata,
    paginate_rows,
    serialize_charge,
    serialize_checkout_session,
    serialize_customer,
    serialize_event,
    serialize_payment_intent,
    serialize_payment_method,
    serialize_price,
    serialize_product,
    serialize_refund,
    serialize_subscription,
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
    "stripe_products",
    "stripe_prices",
    "stripe_payment_methods",
    "stripe_checkout_sessions",
)

_DECLINE_CARD_ERRORS: dict[str, tuple[str, str, str]] = {
    "pm_card_chargeDeclined": (
        "card_declined",
        "generic_decline",
        "Your card was declined.",
    ),
    "pm_card_chargeDeclinedInsufficientFunds": (
        "card_declined",
        "insufficient_funds",
        "Your card has insufficient funds.",
    ),
    "pm_card_chargeDeclinedExpiredCard": (
        "expired_card",
        "expired_card",
        "Your card has expired.",
    ),
    "pm_card_authenticationRequired": (
        "authentication_required",
        "authentication_required",
        "Your card requires authentication.",
    ),
}


def _ensure_stripe_columns(conn: sqlite3.Connection) -> None:
    """Apply additive column migrations on existing Stripe SQLite databases."""
    columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(stripe_payment_intents)").fetchall()
    }
    if "canceled_at" not in columns:
        conn.execute("ALTER TABLE stripe_payment_intents ADD COLUMN canceled_at INTEGER")
        conn.commit()


def _now_ts() -> int:
    return int(time.time())


def _parse_limit_query(raw_limit: str | None) -> int:
    if raw_limit is None:
        return 10
    return coerce_int(raw_limit, "limit")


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


def _apply_metadata_patch(existing_json: str, raw_patch: Any) -> str:
    if raw_patch == "":
        return "{}"
    if raw_patch is None:
        return existing_json
    if not isinstance(raw_patch, dict):
        raise FormParseError(
            "Invalid metadata: expected a mapping of string keys to values.",
            param="metadata",
        )
    existing_raw = json.loads(existing_json)
    existing_meta = existing_raw if isinstance(existing_raw, dict) else {}
    return json.dumps(merge_stripe_metadata(existing_meta, raw_patch))


def _require_customer(
    conn: sqlite3.Connection,
    customer_id: str,
    *,
    param: str = "customer",
) -> sqlite3.Row:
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
            param=param,
        )
    return row


def _require_product(
    conn: sqlite3.Connection,
    product_id: str,
    *,
    param: str = "id",
) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM stripe_products WHERE id = ?", (product_id,)).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such product: '{product_id}'",
            code="resource_missing",
            param=param,
        )
    return row


def _require_price(
    conn: sqlite3.Connection,
    price_id: str,
    *,
    param: str = "id",
) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM stripe_prices WHERE id = ?", (price_id,)).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such price: '{price_id}'",
            code="resource_missing",
            param=param,
        )
    return row


def _require_payment_method(
    conn: sqlite3.Connection,
    pm_id: str,
    *,
    param: str = "id",
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM stripe_payment_methods WHERE id = ?",
        (pm_id,),
    ).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such payment_method: '{pm_id}'",
            code="resource_missing",
            param=param,
        )
    return row


def _require_checkout_session(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    param: str = "id",
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM stripe_checkout_sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such checkout.session: '{session_id}'",
            code="resource_missing",
            param=param,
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
    row = _require_customer(conn, customer_id, param="id")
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
        metadata_json = _apply_metadata_patch(row["metadata_json"], params["metadata"])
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


def _update_payment_intent_record(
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
            param="intent",
        )
    customer_id = row["customer_id"]
    if "customer" in params:
        raw_customer = params["customer"]
        if raw_customer is None or str(raw_customer).strip() == "":
            customer_id = None
        else:
            customer_id = str(raw_customer)
            _require_customer(conn, customer_id)
    payment_method = (
        params["payment_method"] if "payment_method" in params else row["payment_method"]
    )
    description = params["description"] if "description" in params else row["description"]
    if "metadata" in params:
        metadata_json = _apply_metadata_patch(row["metadata_json"], params["metadata"])
    else:
        metadata_json = row["metadata_json"]

    conn.execute(
        "UPDATE stripe_payment_intents "
        "SET customer_id = ?, payment_method = ?, description = ?, metadata_json = ? "
        "WHERE id = ?",
        (customer_id, payment_method, description, metadata_json, pi_id),
    )
    updated = conn.execute(
        "SELECT * FROM stripe_payment_intents WHERE id = ?",
        (pi_id,),
    ).fetchone()
    pi_obj = serialize_payment_intent(updated)
    _record_event(conn, "payment_intent.updated", pi_obj)
    return pi_obj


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
            param="intent",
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
    payment_method = str(params.get("payment_method") or row["payment_method"] or "pm_card_visa")

    decline = _DECLINE_CARD_ERRORS.get(payment_method)
    if decline is not None:
        code, decline_code, message = decline
        decline_charge_id = generate_stripe_id("ch")
        decline_pm = build_ephemeral_card_payment_method(payment_method, now)
        doc_url = f"https://stripe.com/docs/error-codes/{code.replace('_', '-')}"
        network_decline = "51" if decline_code == "insufficient_funds" else "05"
        network_advice = "03" if decline_code == "insufficient_funds" else None
        conn.execute(
            "UPDATE stripe_payment_intents "
            "SET status = 'requires_payment_method', amount_received = 0, latest_charge_id = NULL "
            "WHERE id = ?",
            (pi_id,),
        )
        failed_pi = conn.execute(
            "SELECT * FROM stripe_payment_intents WHERE id = ?",
            (pi_id,),
        ).fetchone()
        last_payment_error: dict[str, Any] = {
            "advice_code": "try_again_later",
            "charge": decline_charge_id,
            "code": code,
            "decline_code": decline_code,
            "doc_url": doc_url,
            "message": message,
            "network_decline_code": network_decline,
            "payment_method": decline_pm,
            "type": "card_error",
        }
        if network_advice is not None:
            last_payment_error["network_advice_code"] = network_advice
        failed_pi_obj = serialize_payment_intent(
            failed_pi,
            last_payment_error=last_payment_error,
            latest_charge_override=decline_charge_id,
        )
        _record_event(
            conn,
            "payment_intent.payment_failed",
            failed_pi_obj,
            created=now,
        )
        conn.commit()
        raise StripeAPIError(
            402,
            "card_error",
            message,
            code=code,
            decline_code=decline_code,
            doc_url=doc_url,
            advice_code="try_again_later",
            network_advice_code=network_advice,
            network_decline_code=network_decline,
            charge=decline_charge_id,
            payment_method=decline_pm,
            payment_intent=failed_pi_obj,
        )

    charge_id = generate_stripe_id("ch")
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
            param="intent",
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
            payment_intent=serialize_payment_intent(row),
        )

    reason = params.get("cancellation_reason")
    conn.execute(
        "UPDATE stripe_payment_intents "
        "SET status = 'canceled', cancellation_reason = ?, canceled_at = ? "
        "WHERE id = ?",
        (reason, _now_ts(), pi_id),
    )
    updated = conn.execute("SELECT * FROM stripe_payment_intents WHERE id = ?", (pi_id,)).fetchone()
    pi_obj = serialize_payment_intent(updated)
    _record_event(conn, "payment_intent.canceled", pi_obj)
    return pi_obj


def _create_charge_record(conn: sqlite3.Connection, params: dict[str, Any]) -> dict[str, Any]:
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
    charge_id = str(params.get("id") or generate_stripe_id("ch"))
    created = coerce_optional_int(params.get("created"), "created")
    now = created if created is not None else _now_ts()

    conn.execute(
        "INSERT INTO stripe_charges "
        "(id, customer_id, payment_intent_id, amount, amount_refunded, currency, status, "
        "paid, refunded, description, metadata_json, created) "
        "VALUES (?, ?, NULL, ?, 0, ?, 'succeeded', 1, 0, ?, ?, ?)",
        (
            charge_id,
            customer_id,
            amount,
            currency,
            params.get("description"),
            json.dumps(metadata),
            now,
        ),
    )
    row = conn.execute("SELECT * FROM stripe_charges WHERE id = ?", (charge_id,)).fetchone()
    charge_obj = serialize_charge(row)
    _record_event(conn, "charge.succeeded", charge_obj, created=now)
    return charge_obj


def _update_charge_record(
    conn: sqlite3.Connection,
    charge_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM stripe_charges WHERE id = ?", (charge_id,)).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such charge: '{charge_id}'",
            code="resource_missing",
            param="id",
        )

    description = params["description"] if "description" in params else row["description"]
    if "metadata" in params:
        metadata_json = _apply_metadata_patch(row["metadata_json"], params["metadata"])
    else:
        metadata_json = row["metadata_json"]

    conn.execute(
        "UPDATE stripe_charges SET description = ?, metadata_json = ? WHERE id = ?",
        (description, metadata_json, charge_id),
    )
    updated = conn.execute("SELECT * FROM stripe_charges WHERE id = ?", (charge_id,)).fetchone()
    charge_obj = serialize_charge(updated)
    _record_event(conn, "charge.updated", charge_obj)
    return charge_obj


def _resolve_charge_for_refund(conn: sqlite3.Connection, params: dict[str, Any]) -> sqlite3.Row:
    charge_id = params.get("charge")
    pi_id = params.get("payment_intent")
    if charge_id:
        row = conn.execute(
            "SELECT * FROM stripe_charges WHERE id = ?",
            (str(charge_id),),
        ).fetchone()
        if row is None:
            raise StripeAPIError(
                404,
                "invalid_request_error",
                f"No such charge: '{charge_id}'",
                code="resource_missing",
                param="charge",
            )
        return row

    if pi_id:
        pi_row = conn.execute(
            "SELECT * FROM stripe_payment_intents WHERE id = ?",
            (str(pi_id),),
        ).fetchone()
        if pi_row is None:
            raise StripeAPIError(
                404,
                "invalid_request_error",
                f"No such payment_intent: '{pi_id}'",
                code="resource_missing",
                param="payment_intent",
            )
        latest_charge_id = pi_row["latest_charge_id"]
        if latest_charge_id:
            row = conn.execute(
                "SELECT * FROM stripe_charges WHERE id = ?",
                (latest_charge_id,),
            ).fetchone()
            if row is not None:
                return row
        row = conn.execute(
            "SELECT * FROM stripe_charges WHERE payment_intent_id = ? "
            "ORDER BY created DESC, rowid DESC LIMIT 1",
            (str(pi_id),),
        ).fetchone()
        if row is None:
            raise StripeAPIError(
                400,
                "invalid_request_error",
                f"PaymentIntent '{pi_id}' does not have a successful charge to refund.",
                code="charge_not_succeeded",
                param="payment_intent",
            )
        return row

    raise StripeAPIError(
        400,
        "invalid_request_error",
        "One of the following params should be provided: charge, payment_intent.",
        code="parameter_missing",
    )


def _create_refund_record(conn: sqlite3.Connection, params: dict[str, Any]) -> dict[str, Any]:
    charge_row = _resolve_charge_for_refund(conn, params)
    charge_id = str(charge_row["id"])

    if charge_row["status"] != "succeeded":
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"Charge '{charge_id}' has status '{charge_row['status']}' and cannot be refunded.",
            code="charge_not_succeeded",
            param="charge",
        )

    charge_amount = int(charge_row["amount"])
    already_refunded = int(charge_row["amount_refunded"])
    remaining = charge_amount - already_refunded

    if remaining <= 0:
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"Charge '{charge_id}' has already been refunded.",
            code="charge_already_refunded",
            param="charge",
        )

    requested_amount = coerce_optional_int(params.get("amount"), "amount")
    if requested_amount is None:
        refund_amount = remaining
    else:
        if requested_amount <= 0:
            raise StripeAPIError(
                400,
                "invalid_request_error",
                "Invalid positive integer for amount.",
                code="parameter_invalid_integer",
                param="amount",
            )
        if requested_amount > remaining:
            raise StripeAPIError(
                400,
                "invalid_request_error",
                f"Refund amount ({requested_amount}) is greater than the remaining "
                f"refundable amount ({remaining}) for charge '{charge_id}'.",
                code="amount_too_large",
                param="amount",
            )
        refund_amount = requested_amount

    metadata = coerce_metadata(params.get("metadata"))
    refund_id = str(params.get("id") or generate_stripe_id("re"))
    reason = params.get("reason")
    now = _now_ts()

    new_total_refunded = already_refunded + refund_amount
    fully_refunded = 1 if new_total_refunded >= charge_amount else 0

    conn.execute(
        "INSERT INTO stripe_refunds "
        "(id, charge_id, payment_intent_id, amount, currency, status, reason, metadata_json, "
        "created) VALUES (?, ?, ?, ?, ?, 'succeeded', ?, ?, ?)",
        (
            refund_id,
            charge_id,
            charge_row["payment_intent_id"],
            refund_amount,
            charge_row["currency"],
            reason,
            json.dumps(metadata),
            now,
        ),
    )
    conn.execute(
        "UPDATE stripe_charges SET amount_refunded = ?, refunded = ? WHERE id = ?",
        (new_total_refunded, fully_refunded, charge_id),
    )

    refund_row = conn.execute("SELECT * FROM stripe_refunds WHERE id = ?", (refund_id,)).fetchone()
    updated_charge = conn.execute(
        "SELECT * FROM stripe_charges WHERE id = ?", (charge_id,)
    ).fetchone()
    refund_obj = serialize_refund(refund_row)
    _record_event(conn, "charge.refunded", serialize_charge(updated_charge), created=now)
    return refund_obj


def _parse_subscription_item(params: dict[str, Any]) -> tuple[str, int, int]:
    items = params.get("items")
    price_id = "price_default"
    quantity = 1
    unit_amount = 0
    if isinstance(items, list) and items:
        first_item = items[0]
        if isinstance(first_item, dict):
            if first_item.get("price"):
                price_id = str(first_item["price"])
            if first_item.get("quantity") is not None:
                quantity = coerce_int(first_item["quantity"], "items[0][quantity]")
            if first_item.get("unit_amount") is not None:
                unit_amount = coerce_int(first_item["unit_amount"], "items[0][unit_amount]")
    if params.get("price"):
        price_id = str(params["price"])
    if params.get("quantity") is not None:
        quantity = coerce_int(params["quantity"], "quantity")
    if params.get("unit_amount") is not None:
        unit_amount = coerce_int(params["unit_amount"], "unit_amount")
    if quantity <= 0:
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Subscription quantity must be a positive integer.",
            code="parameter_invalid_integer",
            param="quantity",
        )
    return price_id, quantity, unit_amount


def _create_subscription_record(conn: sqlite3.Connection, params: dict[str, Any]) -> dict[str, Any]:
    raw_customer = params.get("customer")
    if not raw_customer or not str(raw_customer).strip():
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Missing required param: customer.",
            code="parameter_missing",
            param="customer",
        )
    customer_id = str(raw_customer)
    _require_customer(conn, customer_id)

    price_id, quantity, unit_amount = _parse_subscription_item(params)
    currency = str(params.get("currency", "usd")).strip().lower()
    cancel_at_period_end = (
        coerce_bool(params["cancel_at_period_end"], "cancel_at_period_end")
        if "cancel_at_period_end" in params
        else False
    )
    metadata = coerce_metadata(params.get("metadata"))
    sub_id = str(params.get("id") or generate_stripe_id("sub"))
    now = _now_ts()

    conn.execute(
        "INSERT INTO stripe_subscriptions "
        "(id, customer_id, status, price_id, quantity, currency, unit_amount, "
        "cancel_at_period_end, current_period_start, current_period_end, canceled_at, "
        "metadata_json, created) "
        "VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
        (
            sub_id,
            customer_id,
            price_id,
            quantity,
            currency,
            unit_amount,
            1 if cancel_at_period_end else 0,
            now,
            now + 30 * 86400,
            json.dumps(metadata),
            now,
        ),
    )
    row = conn.execute("SELECT * FROM stripe_subscriptions WHERE id = ?", (sub_id,)).fetchone()
    sub_obj = serialize_subscription(row)
    _record_event(conn, "customer.subscription.created", sub_obj, created=now)
    return sub_obj


def _update_subscription_record(
    conn: sqlite3.Connection,
    sub_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM stripe_subscriptions WHERE id = ?", (sub_id,)).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such subscription: '{sub_id}'",
            code="resource_missing",
            param="id",
        )

    cancel_at_period_end = (
        int(coerce_bool(params["cancel_at_period_end"], "cancel_at_period_end"))
        if "cancel_at_period_end" in params
        else int(row["cancel_at_period_end"])
    )
    price_id = str(row["price_id"])
    quantity = int(row["quantity"])
    if "items" in params and isinstance(params["items"], list) and params["items"]:
        first_item = params["items"][0]
        if isinstance(first_item, dict):
            if first_item.get("price"):
                price_id = str(first_item["price"])
            if first_item.get("quantity") is not None:
                quantity = coerce_int(first_item["quantity"], "items[0][quantity]")
                if quantity <= 0:
                    raise StripeAPIError(
                        400,
                        "invalid_request_error",
                        "Subscription quantity must be a positive integer.",
                        code="parameter_invalid_integer",
                        param="items[0][quantity]",
                    )

    if "metadata" in params:
        metadata_json = _apply_metadata_patch(row["metadata_json"], params["metadata"])
    else:
        metadata_json = row["metadata_json"]

    conn.execute(
        "UPDATE stripe_subscriptions "
        "SET price_id = ?, quantity = ?, cancel_at_period_end = ?, metadata_json = ? "
        "WHERE id = ?",
        (price_id, quantity, cancel_at_period_end, metadata_json, sub_id),
    )
    updated = conn.execute("SELECT * FROM stripe_subscriptions WHERE id = ?", (sub_id,)).fetchone()
    sub_obj = serialize_subscription(updated)
    _record_event(conn, "customer.subscription.updated", sub_obj)
    return sub_obj


def _cancel_subscription_record(conn: sqlite3.Connection, sub_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM stripe_subscriptions WHERE id = ?", (sub_id,)).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such subscription: '{sub_id}'",
            code="resource_missing",
            param="id",
        )
    if row["status"] == "canceled":
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"Subscription '{sub_id}' is already canceled.",
            code="resource_missing",
        )

    now = _now_ts()
    conn.execute(
        "UPDATE stripe_subscriptions SET status = 'canceled', canceled_at = ? WHERE id = ?",
        (now, sub_id),
    )
    updated = conn.execute("SELECT * FROM stripe_subscriptions WHERE id = ?", (sub_id,)).fetchone()
    sub_obj = serialize_subscription(updated)
    _record_event(conn, "customer.subscription.deleted", sub_obj, created=now)
    return sub_obj


def _create_product_record(conn: sqlite3.Connection, params: dict[str, Any]) -> dict[str, Any]:
    raw_name = params.get("name")
    if not raw_name or not str(raw_name).strip():
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Missing required param: name.",
            code="parameter_missing",
            param="name",
        )
    product_id = str(params.get("id") or generate_stripe_id("prod"))
    active = coerce_bool(params["active"], "active") if "active" in params else True
    metadata = coerce_metadata(params.get("metadata"))
    created = coerce_optional_int(params.get("created"), "created")
    now = created if created is not None else _now_ts()

    conn.execute(
        "INSERT INTO stripe_products (id, name, description, active, metadata_json, created) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            product_id,
            str(raw_name).strip(),
            params.get("description"),
            1 if active else 0,
            json.dumps(metadata),
            now,
        ),
    )
    row = conn.execute("SELECT * FROM stripe_products WHERE id = ?", (product_id,)).fetchone()
    product_obj = serialize_product(row)
    _record_event(conn, "product.created", product_obj, created=now)
    return product_obj


def _update_product_record(
    conn: sqlite3.Connection,
    product_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = _require_product(conn, product_id, param="id")
    name = (
        str(params["name"]).strip()
        if "name" in params and params["name"] is not None
        else row["name"]
    )
    description = params["description"] if "description" in params else row["description"]
    active = (
        int(coerce_bool(params["active"], "active")) if "active" in params else int(row["active"])
    )
    if "metadata" in params:
        metadata_json = _apply_metadata_patch(row["metadata_json"], params["metadata"])
    else:
        metadata_json = row["metadata_json"]

    conn.execute(
        "UPDATE stripe_products SET name = ?, description = ?, active = ?, metadata_json = ? "
        "WHERE id = ?",
        (name, description, active, metadata_json, product_id),
    )
    updated = conn.execute("SELECT * FROM stripe_products WHERE id = ?", (product_id,)).fetchone()
    product_obj = serialize_product(updated)
    _record_event(conn, "product.updated", product_obj)
    return product_obj


def _delete_product_record(conn: sqlite3.Connection, product_id: str) -> dict[str, Any]:
    row = _require_product(conn, product_id, param="id")
    price_count = conn.execute(
        "SELECT COUNT(*) FROM stripe_prices WHERE product_id = ?",
        (product_id,),
    ).fetchone()[0]
    if int(price_count) > 0:
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "This product cannot be deleted because it has one or more user-created prices.",
        )
    conn.execute("DELETE FROM stripe_products WHERE id = ?", (product_id,))
    result = {"id": row["id"], "object": "product", "deleted": True}
    _record_event(conn, "product.deleted", result)
    return result


def _update_price_record(
    conn: sqlite3.Connection,
    price_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = _require_price(conn, price_id, param="id")
    active = (
        int(coerce_bool(params["active"], "active")) if "active" in params else int(row["active"])
    )
    if "metadata" in params:
        metadata_json = _apply_metadata_patch(row["metadata_json"], params["metadata"])
    else:
        metadata_json = row["metadata_json"]
    conn.execute(
        "UPDATE stripe_prices SET active = ?, metadata_json = ? WHERE id = ?",
        (active, metadata_json, price_id),
    )
    updated = conn.execute("SELECT * FROM stripe_prices WHERE id = ?", (price_id,)).fetchone()
    price_obj = serialize_price(updated)
    _record_event(conn, "price.updated", price_obj)
    return price_obj


def _update_payment_method_record(
    conn: sqlite3.Connection,
    pm_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = _require_payment_method(conn, pm_id, param="payment_method")
    exp_month = int(row["card_exp_month"])
    exp_year = int(row["card_exp_year"])
    card_raw = params.get("card")
    if isinstance(card_raw, dict):
        if card_raw.get("exp_month") is not None:
            exp_month = coerce_int(card_raw["exp_month"], "card[exp_month]")
        if card_raw.get("exp_year") is not None:
            exp_year = coerce_int(card_raw["exp_year"], "card[exp_year]")
    if "metadata" in params:
        metadata_json = _apply_metadata_patch(row["metadata_json"], params["metadata"])
    else:
        metadata_json = row["metadata_json"]
    conn.execute(
        "UPDATE stripe_payment_methods "
        "SET card_exp_month = ?, card_exp_year = ?, metadata_json = ? WHERE id = ?",
        (exp_month, exp_year, metadata_json, pm_id),
    )
    updated = conn.execute("SELECT * FROM stripe_payment_methods WHERE id = ?", (pm_id,)).fetchone()
    pm_obj = serialize_payment_method(updated)
    _record_event(conn, "payment_method.updated", pm_obj)
    return pm_obj


def _update_refund_record(
    conn: sqlite3.Connection,
    refund_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM stripe_refunds WHERE id = ?", (refund_id,)).fetchone()
    if row is None:
        raise StripeAPIError(
            404,
            "invalid_request_error",
            f"No such refund: '{refund_id}'",
            code="resource_missing",
            param="id",
        )
    if "metadata" in params:
        metadata_json = _apply_metadata_patch(row["metadata_json"], params["metadata"])
    else:
        metadata_json = row["metadata_json"]
    conn.execute(
        "UPDATE stripe_refunds SET metadata_json = ? WHERE id = ?",
        (metadata_json, refund_id),
    )
    updated = conn.execute("SELECT * FROM stripe_refunds WHERE id = ?", (refund_id,)).fetchone()
    refund_obj = serialize_refund(updated)
    _record_event(conn, "refund.updated", refund_obj)
    return refund_obj


def _update_checkout_session_record(
    conn: sqlite3.Connection,
    session_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = _require_checkout_session(conn, session_id, param="id")
    if "metadata" in params:
        metadata_json = _apply_metadata_patch(row["metadata_json"], params["metadata"])
    else:
        metadata_json = row["metadata_json"]
    conn.execute(
        "UPDATE stripe_checkout_sessions SET metadata_json = ? WHERE id = ?",
        (metadata_json, session_id),
    )
    updated = conn.execute(
        "SELECT * FROM stripe_checkout_sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    return serialize_checkout_session(updated)


def _create_price_record(conn: sqlite3.Connection, params: dict[str, Any]) -> dict[str, Any]:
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

    if "unit_amount" not in params:
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Missing required param: unit_amount.",
            code="parameter_missing",
            param="unit_amount",
        )
    unit_amount = coerce_int(params["unit_amount"], "unit_amount")
    if unit_amount < 0:
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Invalid non-negative integer for unit_amount.",
            code="parameter_invalid_integer",
            param="unit_amount",
        )

    raw_product = params.get("product")
    product_data = params.get("product_data")
    if raw_product and str(raw_product).strip():
        product_id = str(raw_product).strip()
        _require_product(conn, product_id, param="product")
    elif isinstance(product_data, dict) and product_data.get("name"):
        created_product = _create_product_record(conn, product_data)
        product_id = str(created_product["id"])
    else:
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Missing required param: product.",
            code="parameter_missing",
            param="product",
        )

    recurring = params.get("recurring")
    price_type = "one_time"
    recurring_interval: str | None = None
    if recurring is not None and recurring != "":
        if not isinstance(recurring, dict):
            raise FormParseError(
                "Invalid recurring: expected a mapping containing interval.",
                param="recurring",
            )
        interval = recurring.get("interval")
        if not interval or not str(interval).strip():
            raise StripeAPIError(
                400,
                "invalid_request_error",
                "Missing required param: recurring[interval].",
                code="parameter_missing",
                param="recurring[interval]",
            )
        price_type = "recurring"
        recurring_interval = str(interval).strip().lower()

    active = coerce_bool(params["active"], "active") if "active" in params else True
    metadata = coerce_metadata(params.get("metadata"))
    price_id = str(params.get("id") or generate_stripe_id("price"))
    created = coerce_optional_int(params.get("created"), "created")
    now = created if created is not None else _now_ts()

    conn.execute(
        "INSERT INTO stripe_prices "
        "(id, product_id, currency, unit_amount, type, recurring_interval, active, "
        "metadata_json, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            price_id,
            product_id,
            currency,
            unit_amount,
            price_type,
            recurring_interval,
            1 if active else 0,
            json.dumps(metadata),
            now,
        ),
    )
    row = conn.execute("SELECT * FROM stripe_prices WHERE id = ?", (price_id,)).fetchone()
    price_obj = serialize_price(row)
    _record_event(conn, "price.created", price_obj, created=now)
    return price_obj


def _create_payment_method_record(
    conn: sqlite3.Connection,
    params: dict[str, Any],
) -> dict[str, Any]:
    pm_id = str(params.get("id") or generate_stripe_id("pm"))
    pm_type = str(params.get("type", "card")).strip().lower() or "card"

    customer_id = params.get("customer")
    if customer_id is not None and str(customer_id).strip() != "":
        customer_id = str(customer_id).strip()
        _require_customer(conn, customer_id)
    else:
        customer_id = None

    card_raw = params.get("card")
    card_brand = "visa"
    card_last4 = "4242"
    card_exp_month = 12
    card_exp_year = 2030
    if isinstance(card_raw, dict):
        if card_raw.get("brand"):
            card_brand = str(card_raw["brand"]).strip().lower()
        if card_raw.get("last4"):
            card_last4 = str(card_raw["last4"]).strip()[-4:]
        elif card_raw.get("number"):
            digits = "".join(ch for ch in str(card_raw["number"]) if ch.isdigit())
            if len(digits) >= 4:
                card_last4 = digits[-4:]
        if card_raw.get("exp_month") is not None:
            card_exp_month = coerce_int(card_raw["exp_month"], "card[exp_month]")
        if card_raw.get("exp_year") is not None:
            card_exp_year = coerce_int(card_raw["exp_year"], "card[exp_year]")

    metadata = coerce_metadata(params.get("metadata"))
    created = coerce_optional_int(params.get("created"), "created")
    now = created if created is not None else _now_ts()

    conn.execute(
        "INSERT INTO stripe_payment_methods "
        "(id, customer_id, type, card_brand, card_last4, card_exp_month, card_exp_year, "
        "metadata_json, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            pm_id,
            customer_id,
            pm_type,
            card_brand,
            card_last4,
            card_exp_month,
            card_exp_year,
            json.dumps(metadata),
            now,
        ),
    )
    row = conn.execute("SELECT * FROM stripe_payment_methods WHERE id = ?", (pm_id,)).fetchone()
    pm_obj = serialize_payment_method(row)
    if customer_id is not None:
        _record_event(conn, "payment_method.attached", pm_obj, created=now)
    return pm_obj


def _attach_payment_method_record(
    conn: sqlite3.Connection,
    pm_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    _require_payment_method(conn, pm_id, param="payment_method")
    raw_customer = params.get("customer")
    if not raw_customer or not str(raw_customer).strip():
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Missing required param: customer.",
            code="parameter_missing",
            param="customer",
        )
    customer_id = str(raw_customer).strip()
    _require_customer(conn, customer_id)

    conn.execute(
        "UPDATE stripe_payment_methods SET customer_id = ? WHERE id = ?",
        (customer_id, pm_id),
    )
    updated = conn.execute("SELECT * FROM stripe_payment_methods WHERE id = ?", (pm_id,)).fetchone()
    pm_obj = serialize_payment_method(updated)
    _record_event(conn, "payment_method.attached", pm_obj)
    return pm_obj


def _detach_payment_method_record(conn: sqlite3.Connection, pm_id: str) -> dict[str, Any]:
    _require_payment_method(conn, pm_id, param="payment_method")
    conn.execute(
        "UPDATE stripe_payment_methods SET customer_id = NULL WHERE id = ?",
        (pm_id,),
    )
    updated = conn.execute("SELECT * FROM stripe_payment_methods WHERE id = ?", (pm_id,)).fetchone()
    pm_obj = serialize_payment_method(updated)
    _record_event(conn, "payment_method.detached", pm_obj)
    return pm_obj


def _resolve_checkout_line_items(
    conn: sqlite3.Connection,
    raw_items: Any,
) -> tuple[list[dict[str, Any]], int, str | None]:
    if raw_items is None:
        return [], 0, None
    if not isinstance(raw_items, list):
        raise FormParseError(
            "Invalid line_items: expected a list of line item objects.",
            param="line_items",
        )

    normalized: list[dict[str, Any]] = []
    total = 0
    inferred_currency: str | None = None

    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise FormParseError(
                f"Invalid line_items[{idx}]: expected an object.",
                param=f"line_items[{idx}]",
            )
        quantity = (
            coerce_int(item["quantity"], f"line_items[{idx}][quantity]")
            if item.get("quantity") is not None
            else 1
        )
        if quantity <= 0:
            raise StripeAPIError(
                400,
                "invalid_request_error",
                f"Quantity for line_items[{idx}] must be a positive integer.",
                code="parameter_invalid_integer",
                param=f"line_items[{idx}][quantity]",
            )

        if item.get("price"):
            price_id = str(item["price"]).strip()
            price_row = _require_price(conn, price_id, param=f"line_items[{idx}][price]")
            product_row = conn.execute(
                "SELECT active FROM stripe_products WHERE id = ?",
                (price_row["product_id"],),
            ).fetchone()
            if product_row is not None and int(product_row["active"]) == 0:
                raise StripeAPIError(
                    400,
                    "invalid_request_error",
                    f"Product '{price_row['product_id']}' is inactive and cannot be used in "
                    "Checkout.",
                    param=f"line_items[{idx}][price]",
                )
            unit_amount = int(price_row["unit_amount"])
            item_currency = str(price_row["currency"]).lower()
            line_total = unit_amount * quantity
            normalized.append(
                {
                    "id": generate_stripe_id("li"),
                    "object": "item",
                    "amount_subtotal": line_total,
                    "amount_total": line_total,
                    "currency": item_currency,
                    "price": serialize_price(price_row),
                    "quantity": quantity,
                }
            )
        elif isinstance(item.get("price_data"), dict):
            price_data = item["price_data"]
            raw_cur = price_data.get("currency")
            if not raw_cur or not str(raw_cur).strip():
                raise StripeAPIError(
                    400,
                    "invalid_request_error",
                    f"Missing required param: line_items[{idx}][price_data][currency].",
                    code="parameter_missing",
                    param=f"line_items[{idx}][price_data][currency]",
                )
            item_currency = str(raw_cur).strip().lower()
            if "unit_amount" not in price_data:
                raise StripeAPIError(
                    400,
                    "invalid_request_error",
                    f"Missing required param: line_items[{idx}][price_data][unit_amount].",
                    code="parameter_missing",
                    param=f"line_items[{idx}][price_data][unit_amount]",
                )
            unit_amount = coerce_int(
                price_data["unit_amount"],
                f"line_items[{idx}][price_data][unit_amount]",
            )
            if unit_amount < 0:
                raise StripeAPIError(
                    400,
                    "invalid_request_error",
                    "Invalid non-negative integer for unit_amount.",
                    code="parameter_invalid_integer",
                    param=f"line_items[{idx}][price_data][unit_amount]",
                )
            product_data = price_data.get("product_data")
            product_name = (
                str(product_data["name"])
                if isinstance(product_data, dict) and product_data.get("name")
                else None
            )
            line_total = unit_amount * quantity
            normalized.append(
                {
                    "id": generate_stripe_id("li"),
                    "object": "item",
                    "amount_subtotal": line_total,
                    "amount_total": line_total,
                    "currency": item_currency,
                    "description": product_name,
                    "price": {
                        "object": "price",
                        "currency": item_currency,
                        "unit_amount": unit_amount,
                        "product": price_data.get("product"),
                    },
                    "quantity": quantity,
                }
            )
        else:
            raise StripeAPIError(
                400,
                "invalid_request_error",
                f"line_items[{idx}] must include either 'price' or 'price_data'.",
                code="parameter_missing",
                param=f"line_items[{idx}]",
            )

        if inferred_currency is None:
            inferred_currency = item_currency
        total += line_total

    return normalized, total, inferred_currency


def _create_checkout_session_record(
    conn: sqlite3.Connection,
    params: dict[str, Any],
) -> dict[str, Any]:
    raw_success_url = params.get("success_url")
    if not raw_success_url or not str(raw_success_url).strip():
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Missing required param: success_url.",
            code="parameter_missing",
            param="success_url",
        )
    success_url = str(raw_success_url).strip()
    cancel_url = str(params["cancel_url"]).strip() if params.get("cancel_url") else None
    mode = str(params.get("mode", "payment")).strip().lower() or "payment"

    customer_id = params.get("customer")
    if customer_id is not None and str(customer_id).strip() != "":
        customer_id = str(customer_id).strip()
        _require_customer(conn, customer_id)
    else:
        customer_id = None

    line_items, amount_total, inferred_currency = _resolve_checkout_line_items(
        conn,
        params.get("line_items"),
    )
    currency = (
        str(params["currency"]).strip().lower()
        if params.get("currency")
        else (inferred_currency or "usd")
    )
    metadata = coerce_metadata(params.get("metadata"))
    session_id = str(params.get("id") or generate_stripe_id("cs"))
    session_url = f"https://checkout.stripe.com/c/pay/{session_id}"
    created = coerce_optional_int(params.get("created"), "created")
    now = created if created is not None else _now_ts()

    conn.execute(
        "INSERT INTO stripe_checkout_sessions "
        "(id, customer_id, payment_intent_id, mode, status, payment_status, currency, "
        "amount_total, success_url, cancel_url, url, line_items_json, metadata_json, created) "
        "VALUES (?, ?, NULL, ?, 'open', 'unpaid', ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            session_id,
            customer_id,
            mode,
            currency,
            amount_total,
            success_url,
            cancel_url,
            session_url,
            json.dumps(line_items),
            json.dumps(metadata),
            now,
        ),
    )
    row = conn.execute(
        "SELECT * FROM stripe_checkout_sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    session_obj = serialize_checkout_session(row)
    _record_event(conn, "checkout.session.created", session_obj, created=now)
    return session_obj


def _expire_checkout_session_record(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    row = _require_checkout_session(conn, session_id, param="id")
    if row["status"] != "open":
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"Checkout session '{session_id}' has status '{row['status']}' and cannot be expired.",
            code="checkout_session_unexpected_state",
        )
    conn.execute(
        "UPDATE stripe_checkout_sessions SET status = 'expired' WHERE id = ?",
        (session_id,),
    )
    updated = conn.execute(
        "SELECT * FROM stripe_checkout_sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    session_obj = serialize_checkout_session(updated)
    _record_event(conn, "checkout.session.expired", session_obj)
    return session_obj


def _complete_checkout_session_record(
    conn: sqlite3.Connection,
    session_id: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    row = _require_checkout_session(conn, session_id, param="id")
    if row["status"] == "expired":
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"Checkout session '{session_id}' has expired and cannot be completed.",
            code="checkout_session_expired",
        )
    if row["status"] == "complete":
        raise StripeAPIError(
            400,
            "invalid_request_error",
            f"Checkout session '{session_id}' is already complete.",
            code="checkout_session_unexpected_state",
        )

    now = _now_ts()
    amount_total = int(row["amount_total"])
    currency = str(row["currency"])
    customer_id = row["customer_id"]
    payment_method = str(params.get("payment_method") or "pm_card_visa")
    pi_id = generate_stripe_id("pi")
    charge_id = generate_stripe_id("ch")
    description = f"Checkout session {session_id}"

    conn.execute(
        "INSERT INTO stripe_payment_intents "
        "(id, customer_id, amount, amount_received, currency, status, payment_method, "
        "description, latest_charge_id, cancellation_reason, metadata_json, created) "
        "VALUES (?, ?, ?, ?, ?, 'succeeded', ?, ?, NULL, NULL, ?, ?)",
        (
            pi_id,
            customer_id,
            amount_total,
            amount_total,
            currency,
            payment_method,
            description,
            row["metadata_json"],
            now,
        ),
    )
    conn.execute(
        "INSERT INTO stripe_charges "
        "(id, customer_id, payment_intent_id, amount, amount_refunded, currency, status, "
        "paid, refunded, description, metadata_json, created) "
        "VALUES (?, ?, ?, ?, 0, ?, 'succeeded', 1, 0, ?, ?, ?)",
        (
            charge_id,
            customer_id,
            pi_id,
            amount_total,
            currency,
            description,
            row["metadata_json"],
            now,
        ),
    )
    conn.execute(
        "UPDATE stripe_payment_intents SET latest_charge_id = ? WHERE id = ?",
        (charge_id, pi_id),
    )
    conn.execute(
        "UPDATE stripe_checkout_sessions "
        "SET status = 'complete', payment_status = 'paid', payment_intent_id = ? "
        "WHERE id = ?",
        (pi_id, session_id),
    )

    charge_row = conn.execute("SELECT * FROM stripe_charges WHERE id = ?", (charge_id,)).fetchone()
    pi_row = conn.execute(
        "SELECT * FROM stripe_payment_intents WHERE id = ?",
        (pi_id,),
    ).fetchone()
    updated_session = conn.execute(
        "SELECT * FROM stripe_checkout_sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    session_obj = serialize_checkout_session(updated_session)
    _record_event(conn, "charge.succeeded", serialize_charge(charge_row), created=now)
    _record_event(conn, "payment_intent.succeeded", serialize_payment_intent(pi_row), created=now)
    _record_event(conn, "checkout.session.completed", session_obj, created=now)
    return session_obj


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

    def initialize(
        self,
        conn: sqlite3.Connection,
        fixture: dict[str, Any] | None = None,
    ) -> None:
        ddl = self.schema_sql().strip()
        if not ddl:
            raise ValueError(f"Twin {self.meta.name!r} returned empty schema_sql().")
        conn.executescript(ddl)
        _ensure_stripe_columns(conn)
        if fixture is not None:
            self.seed(conn, fixture)
            conn.commit()

    def declared_stubs(self) -> tuple[tuple[str, str, str], ...]:
        return (
            (
                "POST",
                "/v1/billing_portal/sessions",
                "Hosted billing portal is out of local twin scope",
            ),
            (
                "GET",
                "/v1/terminal/readers",
                "Physical Stripe Terminal hardware is out of local twin scope",
            ),
        )

    def absent_paths(self) -> tuple[tuple[str, str, str], ...]:
        return (
            ("*", "/api/*", "Non-Stripe API path (did you target the wrong service?)"),
            ("*", "/repos/*", "Non-Stripe API path"),
        )

    def authenticate_request(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
    ) -> tuple[int, dict[str, Any]] | None:
        del method, path
        auth_header: str | None = None
        for key, value in headers.items():
            if key.lower() == "authorization":
                auth_header = value
                break
        try:
            validate_stripe_auth(auth_header)
        except StripeAPIError as exc:
            return (exc.status_code, exc.to_envelope())
        return None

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

        for product in fixture.get("products", []):
            metadata = coerce_metadata(product.get("metadata"))
            conn.execute(
                "INSERT INTO stripe_products "
                "(id, name, description, active, metadata_json, created) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    product["id"],
                    product["name"],
                    product.get("description"),
                    1 if product.get("active", True) else 0,
                    json.dumps(metadata),
                    int(product.get("created", now)),
                ),
            )

        for price in fixture.get("prices", []):
            metadata = coerce_metadata(price.get("metadata"))
            conn.execute(
                "INSERT INTO stripe_prices "
                "(id, product_id, currency, unit_amount, type, recurring_interval, active, "
                "metadata_json, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    price["id"],
                    price.get("product") or price["product_id"],
                    str(price.get("currency", "usd")).lower(),
                    int(price["unit_amount"]),
                    price.get("type", "one_time"),
                    price.get("recurring_interval"),
                    1 if price.get("active", True) else 0,
                    json.dumps(metadata),
                    int(price.get("created", now)),
                ),
            )

        for pm in fixture.get("payment_methods", []):
            metadata = coerce_metadata(pm.get("metadata"))
            card = pm.get("card") if isinstance(pm.get("card"), dict) else {}
            conn.execute(
                "INSERT INTO stripe_payment_methods "
                "(id, customer_id, type, card_brand, card_last4, card_exp_month, card_exp_year, "
                "metadata_json, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pm["id"],
                    pm.get("customer") or pm.get("customer_id"),
                    pm.get("type", "card"),
                    str(card.get("brand", pm.get("card_brand", "visa"))).lower(),
                    str(card.get("last4", pm.get("card_last4", "4242"))),
                    int(card.get("exp_month", pm.get("card_exp_month", 12))),
                    int(card.get("exp_year", pm.get("card_exp_year", 2030))),
                    json.dumps(metadata),
                    int(pm.get("created", now)),
                ),
            )

        for session in fixture.get("checkout_sessions", []):
            metadata = coerce_metadata(session.get("metadata"))
            conn.execute(
                "INSERT INTO stripe_checkout_sessions "
                "(id, customer_id, payment_intent_id, mode, status, payment_status, currency, "
                "amount_total, success_url, cancel_url, url, line_items_json, metadata_json, "
                "created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session["id"],
                    session.get("customer") or session.get("customer_id"),
                    session.get("payment_intent") or session.get("payment_intent_id"),
                    session.get("mode", "payment"),
                    session.get("status", "open"),
                    session.get("payment_status", "unpaid"),
                    str(session.get("currency", "usd")).lower(),
                    int(session.get("amount_total", 0)),
                    session["success_url"],
                    session.get("cancel_url"),
                    session.get("url", f"https://checkout.stripe.com/c/pay/{session['id']}"),
                    json.dumps(session.get("line_items", [])),
                    json.dumps(metadata),
                    int(session.get("created", now)),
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
            except FormParseError as exc:
                return _error_response(
                    StripeAPIError(400, "invalid_request_error", str(exc), param=exc.param)
                )
            except StripeAPIError as exc:
                return _error_response(exc)

        @router.post("/v1/customers")
        async def create_customer(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_customer_record)

        @router.get("/v1/customers")
        async def list_customers(
            request: Request,
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            email: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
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
                    limit=parsed_limit,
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
                        param="id",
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
                row = _require_customer(conn, customer_id, param="id")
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
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            customer: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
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
                    limit=parsed_limit,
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
                        param="intent",
                    )
                return serialize_payment_intent(row)

            return await _execute_read(request, _handle)

        @router.post("/v1/payment_intents/{pi_id}")
        async def update_payment_intent(pi_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _update_payment_intent_record(conn, pi_id, params),
            )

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

        @router.post("/v1/charges")
        async def create_charge(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_charge_record)

        @router.get("/v1/charges")
        async def list_charges(
            request: Request,
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            customer: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
                if customer is not None:
                    rows = conn.execute(
                        "SELECT * FROM stripe_charges WHERE customer_id = ? "
                        "ORDER BY created DESC, rowid DESC",
                        (customer,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM stripe_charges ORDER BY created DESC, rowid DESC"
                    ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=parsed_limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_charge(r) for r in page],
                    has_more=has_more,
                    url="/v1/charges",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/charges/{charge_id}")
        async def retrieve_charge(charge_id: str, request: Request) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                row = conn.execute(
                    "SELECT * FROM stripe_charges WHERE id = ?",
                    (charge_id,),
                ).fetchone()
                if row is None:
                    raise StripeAPIError(
                        404,
                        "invalid_request_error",
                        f"No such charge: '{charge_id}'",
                        code="resource_missing",
                        param="id",
                    )
                return serialize_charge(row)

            return await _execute_read(request, _handle)

        @router.post("/v1/charges/{charge_id}")
        async def update_charge(charge_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _update_charge_record(conn, charge_id, params),
            )

        @router.post("/v1/refunds")
        async def create_refund(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_refund_record)

        @router.get("/v1/refunds")
        async def list_refunds(
            request: Request,
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            charge: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
                if charge is not None:
                    rows = conn.execute(
                        "SELECT * FROM stripe_refunds WHERE charge_id = ? "
                        "ORDER BY created DESC, rowid DESC",
                        (charge,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM stripe_refunds ORDER BY created DESC, rowid DESC"
                    ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=parsed_limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_refund(r) for r in page],
                    has_more=has_more,
                    url="/v1/refunds",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/refunds/{refund_id}")
        async def retrieve_refund(refund_id: str, request: Request) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                row = conn.execute(
                    "SELECT * FROM stripe_refunds WHERE id = ?",
                    (refund_id,),
                ).fetchone()
                if row is None:
                    raise StripeAPIError(
                        404,
                        "invalid_request_error",
                        f"No such refund: '{refund_id}'",
                        code="resource_missing",
                        param="id",
                    )
                return serialize_refund(row)

            return await _execute_read(request, _handle)

        @router.post("/v1/refunds/{refund_id}")
        async def update_refund(refund_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _update_refund_record(conn, refund_id, params),
            )

        @router.post("/v1/subscriptions")
        async def create_subscription(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_subscription_record)

        @router.get("/v1/subscriptions")
        async def list_subscriptions(
            request: Request,
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            customer: str | None = None,
            status: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
                clauses: list[str] = []
                values: list[Any] = []
                if customer is not None:
                    clauses.append("customer_id = ?")
                    values.append(customer)
                if status is not None and status != "all":
                    clauses.append("status = ?")
                    values.append(status)
                where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
                rows = conn.execute(
                    f"SELECT * FROM stripe_subscriptions{where_sql} "
                    "ORDER BY created DESC, rowid DESC",
                    values,
                ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=parsed_limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_subscription(r) for r in page],
                    has_more=has_more,
                    url="/v1/subscriptions",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/subscriptions/{sub_id}")
        async def retrieve_subscription(sub_id: str, request: Request) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                row = conn.execute(
                    "SELECT * FROM stripe_subscriptions WHERE id = ?",
                    (sub_id,),
                ).fetchone()
                if row is None:
                    raise StripeAPIError(
                        404,
                        "invalid_request_error",
                        f"No such subscription: '{sub_id}'",
                        code="resource_missing",
                        param="id",
                    )
                return serialize_subscription(row)

            return await _execute_read(request, _handle)

        @router.post("/v1/subscriptions/{sub_id}")
        async def update_subscription(sub_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _update_subscription_record(conn, sub_id, params),
            )

        @router.delete("/v1/subscriptions/{sub_id}")
        async def cancel_subscription(sub_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, _params: _cancel_subscription_record(conn, sub_id),
            )

        @router.get("/v1/events")
        async def list_events(
            request: Request,
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            type: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
                if type is not None:
                    rows = conn.execute(
                        "SELECT * FROM stripe_events WHERE type = ? "
                        "ORDER BY created DESC, rowid DESC",
                        (type,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM stripe_events ORDER BY created DESC, rowid DESC"
                    ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=parsed_limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_event(r) for r in page],
                    has_more=has_more,
                    url="/v1/events",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/events/{event_id}")
        async def retrieve_event(event_id: str, request: Request) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                row = conn.execute(
                    "SELECT * FROM stripe_events WHERE id = ?",
                    (event_id,),
                ).fetchone()
                if row is None:
                    raise StripeAPIError(
                        404,
                        "invalid_request_error",
                        f"No such event: '{event_id}'",
                        code="resource_missing",
                        param="id",
                    )
                return serialize_event(row)

            return await _execute_read(request, _handle)

        @router.post("/v1/products")
        async def create_product(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_product_record)

        @router.get("/v1/products")
        async def list_products(
            request: Request,
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            active: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
                if active is not None:
                    active_flag = 1 if coerce_bool(active, "active") else 0
                    rows = conn.execute(
                        "SELECT * FROM stripe_products WHERE active = ? "
                        "ORDER BY created DESC, rowid DESC",
                        (active_flag,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM stripe_products ORDER BY created DESC, rowid DESC"
                    ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=parsed_limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_product(r) for r in page],
                    has_more=has_more,
                    url="/v1/products",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/products/{product_id}")
        async def retrieve_product(product_id: str, request: Request) -> JSONResponse:
            return await _execute_read(
                request,
                lambda conn: serialize_product(_require_product(conn, product_id, param="id")),
            )

        @router.post("/v1/products/{product_id}")
        async def update_product(product_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _update_product_record(conn, product_id, params),
            )

        @router.delete("/v1/products/{product_id}")
        async def delete_product(product_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, _params: _delete_product_record(conn, product_id),
            )

        @router.post("/v1/prices")
        async def create_price(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_price_record)

        @router.get("/v1/prices")
        async def list_prices(
            request: Request,
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            product: str | None = None,
            active: str | None = None,
            type: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
                clauses: list[str] = []
                values: list[Any] = []
                if product is not None:
                    clauses.append("product_id = ?")
                    values.append(product)
                if active is not None:
                    clauses.append("active = ?")
                    values.append(1 if coerce_bool(active, "active") else 0)
                if type is not None:
                    clauses.append("type = ?")
                    values.append(type)
                where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
                rows = conn.execute(
                    f"SELECT * FROM stripe_prices{where_sql} ORDER BY created DESC, rowid DESC",
                    values,
                ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=parsed_limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_price(r) for r in page],
                    has_more=has_more,
                    url="/v1/prices",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/prices/{price_id}")
        async def retrieve_price(price_id: str, request: Request) -> JSONResponse:
            return await _execute_read(
                request,
                lambda conn: serialize_price(_require_price(conn, price_id, param="id")),
            )

        @router.post("/v1/prices/{price_id}")
        async def update_price(price_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _update_price_record(conn, price_id, params),
            )

        @router.post("/v1/payment_methods")
        async def create_payment_method(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_payment_method_record)

        @router.get("/v1/payment_methods")
        async def list_payment_methods(
            request: Request,
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            customer: str | None = None,
            type: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
                clauses: list[str] = []
                values: list[Any] = []
                if customer is not None:
                    clauses.append("customer_id = ?")
                    values.append(customer)
                if type is not None:
                    clauses.append("type = ?")
                    values.append(type)
                where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
                rows = conn.execute(
                    f"SELECT * FROM stripe_payment_methods{where_sql} "
                    "ORDER BY created DESC, rowid DESC",
                    values,
                ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=parsed_limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_payment_method(r) for r in page],
                    has_more=has_more,
                    url="/v1/payment_methods",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/payment_methods/{pm_id}")
        async def retrieve_payment_method(pm_id: str, request: Request) -> JSONResponse:
            return await _execute_read(
                request,
                lambda conn: serialize_payment_method(
                    _require_payment_method(conn, pm_id, param="payment_method")
                ),
            )

        @router.post("/v1/payment_methods/{pm_id}")
        async def update_payment_method(pm_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _update_payment_method_record(conn, pm_id, params),
            )

        @router.post("/v1/payment_methods/{pm_id}/attach")
        async def attach_payment_method(pm_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _attach_payment_method_record(conn, pm_id, params),
            )

        @router.post("/v1/payment_methods/{pm_id}/detach")
        async def detach_payment_method(pm_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, _params: _detach_payment_method_record(conn, pm_id),
            )

        @router.post("/v1/checkout/sessions")
        async def create_checkout_session(request: Request) -> JSONResponse:
            return await _execute_write(request, _create_checkout_session_record)

        @router.get("/v1/checkout/sessions")
        async def list_checkout_sessions(
            request: Request,
            limit: str | None = None,
            starting_after: str | None = None,
            ending_before: str | None = None,
            customer: str | None = None,
            payment_intent: str | None = None,
            status: str | None = None,
        ) -> JSONResponse:
            def _handle(conn: sqlite3.Connection) -> dict[str, Any]:
                parsed_limit = _parse_limit_query(limit)
                clauses: list[str] = []
                values: list[Any] = []
                if customer is not None:
                    clauses.append("customer_id = ?")
                    values.append(customer)
                if payment_intent is not None:
                    clauses.append("payment_intent_id = ?")
                    values.append(payment_intent)
                if status is not None:
                    clauses.append("status = ?")
                    values.append(status)
                where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
                rows = conn.execute(
                    f"SELECT * FROM stripe_checkout_sessions{where_sql} "
                    "ORDER BY created DESC, rowid DESC",
                    values,
                ).fetchall()
                page, has_more = paginate_rows(
                    rows,
                    limit=parsed_limit,
                    starting_after=starting_after,
                    ending_before=ending_before,
                )
                return stripe_list_envelope(
                    [serialize_checkout_session(r) for r in page],
                    has_more=has_more,
                    url="/v1/checkout/sessions",
                )

            return await _execute_read(request, _handle)

        @router.get("/v1/checkout/sessions/{session_id}")
        async def retrieve_checkout_session(session_id: str, request: Request) -> JSONResponse:
            return await _execute_read(
                request,
                lambda conn: serialize_checkout_session(
                    _require_checkout_session(conn, session_id, param="id")
                ),
            )

        @router.post("/v1/checkout/sessions/{session_id}")
        async def update_checkout_session(session_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _update_checkout_session_record(conn, session_id, params),
            )

        @router.post("/v1/checkout/sessions/{session_id}/expire")
        async def expire_checkout_session(session_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, _params: _expire_checkout_session_record(conn, session_id),
            )

        @router.post("/v1/checkout/sessions/{session_id}/complete")
        async def complete_checkout_session(session_id: str, request: Request) -> JSONResponse:
            return await _execute_write(
                request,
                lambda conn, params: _complete_checkout_session_record(conn, session_id, params),
            )

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        async def list_customers(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            limit = int(args.get("limit", 10))
            email = args.get("email")
            if email is not None:
                rows = conn.execute(
                    "SELECT * FROM stripe_customers WHERE deleted = 0 AND email = ? "
                    "ORDER BY created DESC, rowid DESC",
                    (str(email),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM stripe_customers WHERE deleted = 0 "
                    "ORDER BY created DESC, rowid DESC"
                ).fetchall()
            page, has_more = paginate_rows(rows, limit=limit)
            return stripe_list_envelope(
                [serialize_customer(r) for r in page],
                has_more=has_more,
                url="/v1/customers",
            )

        async def get_customer(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            row = _require_customer(conn, str(args["customer_id"]))
            return serialize_customer(row)

        async def create_customer(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            customer = _create_customer_record(conn, args)
            conn.commit()
            return customer

        async def list_charges(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            limit = int(args.get("limit", 10))
            customer = args.get("customer")
            if customer is not None:
                rows = conn.execute(
                    "SELECT * FROM stripe_charges WHERE customer_id = ? "
                    "ORDER BY created DESC, rowid DESC",
                    (str(customer),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM stripe_charges ORDER BY created DESC, rowid DESC"
                ).fetchall()
            page, has_more = paginate_rows(rows, limit=limit)
            return stripe_list_envelope(
                [serialize_charge(r) for r in page],
                has_more=has_more,
                url="/v1/charges",
            )

        async def get_charge(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            charge_id = str(args["charge_id"])
            row = conn.execute("SELECT * FROM stripe_charges WHERE id = ?", (charge_id,)).fetchone()
            if row is None:
                raise StripeAPIError(
                    404,
                    "invalid_request_error",
                    f"No such charge: '{charge_id}'",
                    code="resource_missing",
                )
            return serialize_charge(row)

        async def create_refund(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            refund = _create_refund_record(conn, args)
            conn.commit()
            return refund

        async def list_refunds(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            limit = int(args.get("limit", 10))
            charge = args.get("charge")
            if charge is not None:
                rows = conn.execute(
                    "SELECT * FROM stripe_refunds WHERE charge_id = ? "
                    "ORDER BY created DESC, rowid DESC",
                    (str(charge),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM stripe_refunds ORDER BY created DESC, rowid DESC"
                ).fetchall()
            page, has_more = paginate_rows(rows, limit=limit)
            return stripe_list_envelope(
                [serialize_refund(r) for r in page],
                has_more=has_more,
                url="/v1/refunds",
            )

        async def list_subscriptions(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            limit = int(args.get("limit", 10))
            customer = args.get("customer")
            if customer is not None:
                rows = conn.execute(
                    "SELECT * FROM stripe_subscriptions WHERE customer_id = ? "
                    "ORDER BY created DESC, rowid DESC",
                    (str(customer),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM stripe_subscriptions ORDER BY created DESC, rowid DESC"
                ).fetchall()
            page, has_more = paginate_rows(rows, limit=limit)
            return stripe_list_envelope(
                [serialize_subscription(r) for r in page],
                has_more=has_more,
                url="/v1/subscriptions",
            )

        async def cancel_subscription(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            sub = _cancel_subscription_record(conn, str(args["subscription_id"]))
            conn.commit()
            return sub

        async def list_products(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            limit = int(args.get("limit", 10))
            if "active" in args and args["active"] is not None:
                active_flag = 1 if coerce_bool(args["active"], "active") else 0
                rows = conn.execute(
                    "SELECT * FROM stripe_products WHERE active = ? "
                    "ORDER BY created DESC, rowid DESC",
                    (active_flag,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM stripe_products ORDER BY created DESC, rowid DESC"
                ).fetchall()
            page, has_more = paginate_rows(rows, limit=limit)
            return stripe_list_envelope(
                [serialize_product(r) for r in page],
                has_more=has_more,
                url="/v1/products",
            )

        async def create_product(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            product = _create_product_record(conn, args)
            conn.commit()
            return product

        async def list_prices(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            limit = int(args.get("limit", 10))
            product = args.get("product")
            if product is not None:
                rows = conn.execute(
                    "SELECT * FROM stripe_prices WHERE product_id = ? "
                    "ORDER BY created DESC, rowid DESC",
                    (str(product),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM stripe_prices ORDER BY created DESC, rowid DESC"
                ).fetchall()
            page, has_more = paginate_rows(rows, limit=limit)
            return stripe_list_envelope(
                [serialize_price(r) for r in page],
                has_more=has_more,
                url="/v1/prices",
            )

        async def create_checkout_session(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            session = _create_checkout_session_record(conn, args)
            conn.commit()
            return session

        return [
            MCPToolSpec(
                name="stripe_list_customers",
                description="List active Stripe customers, optionally filtered by email.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "email": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    },
                },
                handler=list_customers,
            ),
            MCPToolSpec(
                name="stripe_get_customer",
                description="Retrieve a single active Stripe customer by ID.",
                input_schema={
                    "type": "object",
                    "properties": {"customer_id": {"type": "string"}},
                    "required": ["customer_id"],
                },
                handler=get_customer,
            ),
            MCPToolSpec(
                name="stripe_create_customer",
                description="Create a new Stripe customer record.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "email": {"type": "string"},
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "metadata": {"type": "object"},
                    },
                },
                handler=create_customer,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="stripe_list_charges",
                description="List Stripe charges, optionally filtered by customer ID.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "customer": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    },
                },
                handler=list_charges,
            ),
            MCPToolSpec(
                name="stripe_get_charge",
                description="Retrieve a Stripe charge by ID including refunded amounts.",
                input_schema={
                    "type": "object",
                    "properties": {"charge_id": {"type": "string"}},
                    "required": ["charge_id"],
                },
                handler=get_charge,
            ),
            MCPToolSpec(
                name="stripe_create_refund",
                description="Create a full or partial refund with balance-cap validation.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "charge": {"type": "string"},
                        "payment_intent": {"type": "string"},
                        "amount": {"type": "integer", "minimum": 1},
                        "reason": {"type": "string"},
                        "metadata": {"type": "object"},
                    },
                },
                handler=create_refund,
                mutates_state=True,
                requires_elicitation=True,
            ),
            MCPToolSpec(
                name="stripe_list_refunds",
                description="List Stripe refunds, optionally filtered by charge ID.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "charge": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    },
                },
                handler=list_refunds,
            ),
            MCPToolSpec(
                name="stripe_list_subscriptions",
                description="List Stripe subscriptions, optionally filtered by customer ID.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "customer": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    },
                },
                handler=list_subscriptions,
            ),
            MCPToolSpec(
                name="stripe_cancel_subscription",
                description="Cancel an active Stripe subscription by ID.",
                input_schema={
                    "type": "object",
                    "properties": {"subscription_id": {"type": "string"}},
                    "required": ["subscription_id"],
                },
                handler=cancel_subscription,
                mutates_state=True,
                requires_elicitation=True,
            ),
            MCPToolSpec(
                name="stripe_list_products",
                description="List Stripe products, optionally filtered by active status.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "active": {"type": "boolean"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    },
                },
                handler=list_products,
            ),
            MCPToolSpec(
                name="stripe_create_product",
                description="Create a new Stripe product record.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "active": {"type": "boolean"},
                        "metadata": {"type": "object"},
                    },
                    "required": ["name"],
                },
                handler=create_product,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="stripe_list_prices",
                description="List Stripe prices, optionally filtered by product ID.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "product": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    },
                },
                handler=list_prices,
            ),
            MCPToolSpec(
                name="stripe_create_checkout_session",
                description="Create a new Stripe Checkout session from line items.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "customer": {"type": "string"},
                        "mode": {"type": "string"},
                        "currency": {"type": "string"},
                        "success_url": {"type": "string"},
                        "cancel_url": {"type": "string"},
                        "line_items": {"type": "array"},
                        "metadata": {"type": "object"},
                    },
                    "required": ["success_url"],
                },
                handler=create_checkout_session,
                mutates_state=True,
            ),
        ]


def create_twin() -> StripeTwin:
    """Factory used by TwinRegistry discovery."""
    return StripeTwin()


__all__ = ["STRIPE_TABLES", "StripeTwin", "create_twin"]
