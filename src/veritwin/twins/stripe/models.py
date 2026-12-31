"""Stripe wire schemas, auth validation, error envelopes, pagination, and serializers."""

from __future__ import annotations

import base64
import binascii
import json
import secrets
import sqlite3
from collections.abc import Sequence
from typing import Any

STRIPE_API_VERSION = "2026-01-28.clover"
_VALID_KEY_PREFIXES = ("sk_test_", "rk_test_")


class StripeAPIError(Exception):
    """Structured error mirroring Stripe's JSON error envelope."""

    def __init__(
        self,
        status_code: int,
        error_type: str,
        message: str,
        *,
        code: str | None = None,
        param: str | None = None,
        decline_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.message = message
        self.code = code
        self.param = param
        self.decline_code = decline_code

    def to_envelope(self) -> dict[str, Any]:
        """Serialize this error into a Stripe API error response payload."""
        error_body: dict[str, Any] = {
            "type": self.error_type,
            "message": self.message,
        }
        if self.code is not None:
            error_body["code"] = self.code
        if self.param is not None:
            error_body["param"] = self.param
        if self.decline_code is not None:
            error_body["decline_code"] = self.decline_code
        return {"error": error_body}


def merge_stripe_metadata(existing: dict[str, str], patch: dict[str, Any]) -> dict[str, str]:
    """Merge Stripe metadata updates, deleting keys mapped to empty string or None."""
    merged: dict[str, str] = {str(k): str(v) for k, v in existing.items()}
    for key, value in patch.items():
        str_key = str(key)
        if value is None or value == "":
            merged.pop(str_key, None)
        else:
            merged[str_key] = str(value)
    return merged


def generate_stripe_id(prefix: str) -> str:
    """Generate a realistic Stripe-style object identifier."""
    return f"{prefix}_twin_{secrets.token_hex(8)}"


def validate_stripe_auth(authorization: str | None) -> str:
    """Validate Bearer or HTTP Basic Stripe API key authorization headers."""
    if not authorization or not authorization.strip():
        raise StripeAPIError(
            401,
            "invalid_request_error",
            "You did not provide an API key. You need to provide your API key in the "
            "Authorization header using Bearer auth (e.g. 'Authorization: Bearer KEY').",
            code="api_key_missing",
        )

    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2:
        raise StripeAPIError(
            401,
            "invalid_request_error",
            "Invalid Authorization header format.",
            code="api_key_invalid",
        )

    scheme, credential = parts[0].lower(), parts[1].strip()
    if scheme == "bearer":
        api_key = credential
    elif scheme == "basic":
        try:
            decoded = base64.b64decode(credential, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise StripeAPIError(
                401,
                "invalid_request_error",
                "Invalid Basic authorization encoding.",
                code="api_key_invalid",
            ) from exc
        api_key = decoded.split(":", 1)[0]
    else:
        raise StripeAPIError(
            401,
            "invalid_request_error",
            f"Unsupported Authorization scheme {parts[0]!r}. Use Bearer or Basic auth.",
            code="api_key_invalid",
        )

    if not api_key.startswith(_VALID_KEY_PREFIXES) or len(api_key) <= len(_VALID_KEY_PREFIXES[0]):
        raise StripeAPIError(
            401,
            "invalid_request_error",
            f"Invalid API Key provided: {api_key[:12]!r}. Use a test key starting with "
            "'sk_test_' or 'rk_test_'.",
            code="api_key_invalid",
        )
    return api_key


def stripe_list_envelope(
    data: list[dict[str, Any]],
    *,
    has_more: bool,
    url: str,
) -> dict[str, Any]:
    """Wrap serialized resources in Stripe's canonical list response envelope."""
    return {
        "object": "list",
        "data": data,
        "has_more": has_more,
        "url": url,
    }


def paginate_rows(
    rows: Sequence[sqlite3.Row],
    *,
    limit: int = 10,
    starting_after: str | None = None,
    ending_before: str | None = None,
) -> tuple[list[sqlite3.Row], bool]:
    """Apply Stripe cursor-based pagination over rows ordered newest-first."""
    if limit < 1:
        raise StripeAPIError(
            400,
            "invalid_request_error",
            "Invalid limit: must be a positive integer.",
            param="limit",
        )
    effective_limit = min(limit, 100)

    items = list(rows)
    if starting_after is not None:
        idx = _find_row_index(items, starting_after, param="starting_after")
        if ending_before is not None:
            raise StripeAPIError(
                400,
                "invalid_request_error",
                "You cannot specify both starting_after and ending_before.",
            )
        sliced = items[idx + 1 :]
        return sliced[:effective_limit], len(sliced) > effective_limit

    if ending_before is not None:
        idx = _find_row_index(items, ending_before, param="ending_before")
        before_items = items[:idx]
        if len(before_items) > effective_limit:
            return before_items[-effective_limit:], True
        return before_items, False

    return items[:effective_limit], len(items) > effective_limit


def _find_row_index(rows: list[sqlite3.Row], target_id: str, *, param: str) -> int:
    for idx, row in enumerate(rows):
        if row["id"] == target_id:
            return idx
    raise StripeAPIError(
        400,
        "invalid_request_error",
        f"No such object: '{target_id}'",
        code="resource_missing",
        param=param,
    )


def _decode_json(raw: str, fallback: Any) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


def serialize_customer(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_customers row to Stripe's Customer JSON object."""
    return {
        "id": row["id"],
        "object": "customer",
        "balance": int(row["balance"]),
        "created": int(row["created"]),
        "currency": row["currency"],
        "delinquent": False,
        "description": row["description"],
        "email": row["email"],
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "name": row["name"],
    }


def serialize_payment_intent(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_payment_intents row to Stripe's PaymentIntent JSON object."""
    return {
        "id": row["id"],
        "object": "payment_intent",
        "amount": int(row["amount"]),
        "amount_received": int(row["amount_received"]),
        "cancellation_reason": row["cancellation_reason"],
        "created": int(row["created"]),
        "currency": row["currency"],
        "customer": row["customer_id"],
        "description": row["description"],
        "latest_charge": row["latest_charge_id"],
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "payment_method": row["payment_method"],
        "status": row["status"],
    }


def serialize_charge(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_charges row to Stripe's Charge JSON object."""
    amount = int(row["amount"])
    amount_refunded = int(row["amount_refunded"])
    return {
        "id": row["id"],
        "object": "charge",
        "amount": amount,
        "amount_captured": amount if bool(row["paid"]) else 0,
        "amount_refunded": amount_refunded,
        "captured": bool(row["paid"]),
        "created": int(row["created"]),
        "currency": row["currency"],
        "customer": row["customer_id"],
        "description": row["description"],
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "paid": bool(row["paid"]),
        "payment_intent": row["payment_intent_id"],
        "refunded": bool(row["refunded"]),
        "status": row["status"],
    }


def serialize_refund(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_refunds row to Stripe's Refund JSON object."""
    return {
        "id": row["id"],
        "object": "refund",
        "amount": int(row["amount"]),
        "charge": row["charge_id"],
        "created": int(row["created"]),
        "currency": row["currency"],
        "metadata": _decode_json(row["metadata_json"], {}),
        "payment_intent": row["payment_intent_id"],
        "reason": row["reason"],
        "status": row["status"],
    }


def serialize_subscription(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_subscriptions row to Stripe's Subscription JSON object."""
    price_id = row["price_id"]
    currency = row["currency"]
    unit_amount = int(row["unit_amount"])
    quantity = int(row["quantity"])
    item_id = f"si_{row['id'].removeprefix('sub_')}"
    return {
        "id": row["id"],
        "object": "subscription",
        "cancel_at_period_end": bool(row["cancel_at_period_end"]),
        "canceled_at": row["canceled_at"],
        "created": int(row["created"]),
        "currency": currency,
        "current_period_end": int(row["current_period_end"]),
        "current_period_start": int(row["current_period_start"]),
        "customer": row["customer_id"],
        "items": {
            "object": "list",
            "data": [
                {
                    "id": item_id,
                    "object": "subscription_item",
                    "price": {
                        "id": price_id,
                        "object": "price",
                        "active": True,
                        "currency": currency,
                        "unit_amount": unit_amount,
                    },
                    "quantity": quantity,
                }
            ],
            "has_more": False,
            "url": f"/v1/subscription_items?subscription={row['id']}",
        },
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "status": row["status"],
    }


def serialize_event(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_events row to Stripe's Event JSON object."""
    return {
        "id": row["id"],
        "object": "event",
        "api_version": row["api_version"],
        "created": int(row["created"]),
        "data": {"object": _decode_json(row["data_json"], {})},
        "livemode": False,
        "pending_webhooks": 0,
        "type": row["type"],
    }


def serialize_product(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_products row to Stripe's Product JSON object."""
    return {
        "id": row["id"],
        "object": "product",
        "active": bool(row["active"]),
        "created": int(row["created"]),
        "description": row["description"],
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "name": row["name"],
    }


def serialize_price(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_prices row to Stripe's Price JSON object."""
    price_type = str(row["type"])
    interval = row["recurring_interval"]
    recurring: dict[str, Any] | None = None
    if price_type == "recurring" and interval:
        recurring = {"interval": str(interval), "interval_count": 1}
    return {
        "id": row["id"],
        "object": "price",
        "active": bool(row["active"]),
        "created": int(row["created"]),
        "currency": row["currency"],
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "product": row["product_id"],
        "recurring": recurring,
        "type": price_type,
        "unit_amount": int(row["unit_amount"]),
    }


def serialize_payment_method(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_payment_methods row to Stripe's PaymentMethod JSON object."""
    return {
        "id": row["id"],
        "object": "payment_method",
        "card": {
            "brand": row["card_brand"],
            "exp_month": int(row["card_exp_month"]),
            "exp_year": int(row["card_exp_year"]),
            "last4": row["card_last4"],
        },
        "created": int(row["created"]),
        "customer": row["customer_id"],
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "type": row["type"],
    }


def serialize_checkout_session(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_checkout_sessions row to Stripe's Checkout Session JSON object."""
    amount_total = int(row["amount_total"])
    line_items = _decode_json(row["line_items_json"], [])
    return {
        "id": row["id"],
        "object": "checkout.session",
        "amount_subtotal": amount_total,
        "amount_total": amount_total,
        "cancel_url": row["cancel_url"],
        "created": int(row["created"]),
        "currency": row["currency"],
        "customer": row["customer_id"],
        "line_items": {
            "object": "list",
            "data": line_items,
            "has_more": False,
            "url": f"/v1/checkout/sessions/{row['id']}/line_items",
        },
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "mode": row["mode"],
        "payment_intent": row["payment_intent_id"],
        "payment_status": row["payment_status"],
        "status": row["status"],
        "success_url": row["success_url"],
        "url": row["url"],
    }


__all__ = [
    "STRIPE_API_VERSION",
    "StripeAPIError",
    "generate_stripe_id",
    "merge_stripe_metadata",
    "paginate_rows",
    "serialize_charge",
    "serialize_checkout_session",
    "serialize_customer",
    "serialize_event",
    "serialize_payment_intent",
    "serialize_payment_method",
    "serialize_price",
    "serialize_product",
    "serialize_refund",
    "serialize_subscription",
    "stripe_list_envelope",
    "validate_stripe_auth",
]
