"""Stripe wire schemas, auth validation, error envelopes, pagination, and serializers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import secrets
import sqlite3
from collections.abc import Sequence
from typing import Any

STRIPE_API_VERSION = "2026-01-28.clover"
_VALID_KEY_PREFIXES = ("sk_test_", "rk_test_")
_ERROR_DOC_BASE = "https://stripe.com/docs/error-codes"
_REQUEST_LOG_BASE = "https://dashboard.stripe.com/test/logs"
_OMIT_DOC_URL_CODES = frozenset({"amount_too_large"})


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
        doc_url: str | None = None,
        request_log_url: str | None = None,
        advice_code: str | None = None,
        network_advice_code: str | None = None,
        network_decline_code: str | None = None,
        charge: str | None = None,
        payment_method: dict[str, Any] | None = None,
        payment_intent: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.message = message
        self.code = code
        self.param = param
        self.decline_code = decline_code
        self.doc_url = doc_url
        self.request_log_url = request_log_url
        self.advice_code = advice_code
        self.network_advice_code = network_advice_code
        self.network_decline_code = network_decline_code
        self.charge = charge
        self.payment_method = payment_method
        self.payment_intent = payment_intent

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
        if self.advice_code is not None:
            error_body["advice_code"] = self.advice_code
        if self.network_advice_code is not None:
            error_body["network_advice_code"] = self.network_advice_code
        if self.network_decline_code is not None:
            error_body["network_decline_code"] = self.network_decline_code
        if self.charge is not None:
            error_body["charge"] = self.charge
        if self.payment_method is not None:
            error_body["payment_method"] = self.payment_method
        if self.payment_intent is not None:
            error_body["payment_intent"] = self.payment_intent
        if self.status_code != 401:
            error_body["request_log_url"] = (
                self.request_log_url
                if self.request_log_url is not None
                else f"{_REQUEST_LOG_BASE}/{generate_stripe_id('req')}"
            )
            if self.doc_url is not None:
                error_body["doc_url"] = self.doc_url
            elif (
                self.code is not None
                and self.error_type != "idempotency_error"
                and self.code not in _OMIT_DOC_URL_CODES
            ):
                error_body["doc_url"] = f"{_ERROR_DOC_BASE}/{self.code.replace('_', '-')}"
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


def _billing_details_obj() -> dict[str, Any]:
    return {
        "address": {
            "city": None,
            "country": None,
            "line1": None,
            "line2": None,
            "postal_code": None,
            "state": None,
        },
        "email": None,
        "name": None,
        "phone": None,
        "tax_id": None,
    }


def _card_details_obj(
    *,
    amount_authorized: int,
    brand: str = "visa",
    exp_month: int = 12,
    exp_year: int = 2030,
    last4: str = "4242",
    funding: str = "credit",
) -> dict[str, Any]:
    return {
        "amount_authorized": amount_authorized,
        "authorization_code": "000000",
        "brand": brand,
        "checks": {
            "address_line1_check": None,
            "address_postal_code_check": None,
            "cvc_check": "pass",
        },
        "country": "US",
        "electronic_commerce_indicator": "07",
        "exp_month": exp_month,
        "exp_year": exp_year,
        "extended_authorization": {"status": "disabled"},
        "fingerprint": hashlib.sha256(f"{brand}:{last4}".encode()).hexdigest()[:16],
        "funding": funding,
        "incremental_authorization": {"status": "unavailable"},
        "installments": None,
        "last4": last4,
        "mandate": None,
        "multicapture": {"status": "unavailable"},
        "network": brand,
        "network_token": {"used": False},
        "network_transaction_id": "000000000000000",
        "overcapture": {"maximum_amount_capturable": amount_authorized, "status": "unavailable"},
        "regulated_status": "unregulated",
        "three_d_secure": None,
        "transaction_link_id": None,
        "wallet": None,
    }


def _invoice_prefix(customer_id: str) -> str:
    return hashlib.sha256(customer_id.encode("utf-8")).hexdigest()[:8].upper()


def _client_secret(pi_id: str) -> str:
    digest = hashlib.sha256(pi_id.encode("utf-8")).hexdigest()[:24]
    return f"{pi_id}_secret_{digest}"


def build_ephemeral_card_payment_method(
    pm_id: str,
    created: int,
    *,
    brand: str = "visa",
    last4: str = "4242",
    exp_month: int = 12,
    exp_year: int = 2030,
) -> dict[str, Any]:
    """Build a Stripe-shaped card PaymentMethod payload for 402 error envelopes."""
    return {
        "id": pm_id,
        "object": "payment_method",
        "allow_redisplay": "unspecified",
        "billing_details": _billing_details_obj(),
        "card": {
            "brand": brand,
            "exp_month": exp_month,
            "exp_year": exp_year,
            "funding": "credit",
            "last4": last4,
        },
        "created": created,
        "customer": None,
        "customer_account": None,
        "livemode": False,
        "metadata": {},
        "shared_payment_granted_token": None,
        "type": "card",
    }


def serialize_customer(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_customers row to Stripe's Customer JSON object."""
    customer_id = str(row["id"])
    return {
        "id": customer_id,
        "object": "customer",
        "address": None,
        "balance": int(row["balance"]),
        "created": int(row["created"]),
        "currency": row["currency"],
        "customer_account": None,
        "default_source": None,
        "delinquent": False,
        "description": row["description"],
        "discount": None,
        "email": row["email"],
        "invoice_prefix": _invoice_prefix(customer_id),
        "invoice_settings": {
            "custom_fields": None,
            "default_payment_method": None,
            "footer": None,
            "rendering_options": None,
        },
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "name": row["name"],
        "next_invoice_sequence": 1,
        "phone": None,
        "preferred_locales": [],
        "shipping": None,
        "tax_exempt": "none",
        "test_clock": None,
    }


def serialize_payment_intent(
    row: sqlite3.Row,
    *,
    last_payment_error: dict[str, Any] | None = None,
    latest_charge_override: str | None = None,
) -> dict[str, Any]:
    """Convert a stripe_payment_intents row to Stripe's PaymentIntent JSON object."""
    pi_id = str(row["id"])
    canceled_at = row["canceled_at"] if "canceled_at" in set(row.keys()) else None
    latest_charge = (
        latest_charge_override if latest_charge_override is not None else row["latest_charge_id"]
    )
    return {
        "id": pi_id,
        "object": "payment_intent",
        "allowed_payment_method_types": None,
        "amount": int(row["amount"]),
        "amount_capturable": 0,
        "amount_details": {"tip": {}},
        "amount_received": int(row["amount_received"]),
        "application": None,
        "application_fee_amount": None,
        "automatic_payment_methods": None,
        "canceled_at": canceled_at,
        "cancellation_reason": row["cancellation_reason"],
        "capture_method": "automatic_async",
        "client_secret": _client_secret(pi_id),
        "confirmation_method": "automatic",
        "created": int(row["created"]),
        "currency": row["currency"],
        "customer": row["customer_id"],
        "customer_account": None,
        "description": row["description"],
        "excluded_payment_method_types": None,
        "last_payment_error": last_payment_error,
        "latest_charge": latest_charge,
        "livemode": False,
        "managed_payments": {"enabled": False},
        "metadata": _decode_json(row["metadata_json"], {}),
        "next_action": None,
        "on_behalf_of": None,
        "payment_method": row["payment_method"],
        "payment_method_configuration_details": None,
        "payment_method_options": {
            "card": {
                "installments": None,
                "mandate_options": None,
                "network": None,
                "request_three_d_secure": "automatic",
            }
        },
        "payment_method_types": ["card"],
        "payment_record": None,
        "processing": None,
        "receipt_email": None,
        "review": None,
        "setup_future_usage": None,
        "shared_payment_granted_token": None,
        "shipping": None,
        "source": None,
        "statement_descriptor": None,
        "statement_descriptor_suffix": None,
        "status": row["status"],
        "transfer_data": None,
        "transfer_group": None,
    }


def serialize_charge(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_charges row to Stripe's Charge JSON object."""
    charge_id = str(row["id"])
    amount = int(row["amount"])
    amount_refunded = int(row["amount_refunded"])
    paid = bool(row["paid"])
    return {
        "id": charge_id,
        "object": "charge",
        "amount": amount,
        "amount_captured": amount if paid else 0,
        "amount_refunded": amount_refunded,
        "application": None,
        "application_fee": None,
        "application_fee_amount": None,
        "balance_transaction": None,
        "billing_details": _billing_details_obj(),
        "calculated_statement_descriptor": "VERITWIN",
        "captured": paid,
        "created": int(row["created"]),
        "currency": row["currency"],
        "customer": row["customer_id"],
        "description": row["description"],
        "destination": None,
        "dispute": None,
        "disputed": False,
        "failure_balance_transaction": None,
        "failure_code": None,
        "failure_message": None,
        "fraud_details": {},
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "on_behalf_of": None,
        "order": None,
        "outcome": {
            "advice_code": None,
            "network_advice_code": None,
            "network_decline_code": None,
            "network_status": "approved_by_network",
            "reason": None,
            "risk_level": "normal",
            "risk_score": 0,
            "seller_message": "Payment complete.",
            "type": "authorized",
        },
        "paid": paid,
        "payment_intent": row["payment_intent_id"],
        "payment_method": "pm_card_visa",
        "payment_method_details": {
            "card": _card_details_obj(amount_authorized=amount),
            "type": "card",
        },
        "radar_options": {},
        "receipt_email": None,
        "receipt_number": None,
        "receipt_url": f"https://pay.stripe.com/receipts/payment/{charge_id}",
        "refunded": bool(row["refunded"]),
        "review": None,
        "shipping": None,
        "source": None,
        "source_transfer": None,
        "statement_descriptor": None,
        "statement_descriptor_suffix": None,
        "status": row["status"],
        "transfer_data": None,
        "transfer_group": None,
    }


def serialize_refund(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_refunds row to Stripe's Refund JSON object."""
    refund_id = str(row["id"])
    return {
        "id": refund_id,
        "object": "refund",
        "amount": int(row["amount"]),
        "application": None,
        "balance_transaction": f"txn_{refund_id.removeprefix('re_')}",
        "charge": row["charge_id"],
        "created": int(row["created"]),
        "currency": row["currency"],
        "customer": None,
        "customer_account": None,
        "destination_details": {
            "card": {
                "reference_status": "available",
                "reference_type": "acquirer_reference_number",
                "type": "refund",
            },
            "type": "card",
        },
        "metadata": _decode_json(row["metadata_json"], {}),
        "payment_intent": row["payment_intent_id"],
        "payment_method": "pm_card_visa",
        "reason": row["reason"],
        "receipt_number": None,
        "source_transfer_reversal": None,
        "status": row["status"],
        "transfer_reversal": None,
    }


def serialize_subscription(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_subscriptions row to Stripe's Subscription JSON object."""
    sub_id = str(row["id"])
    price_id = str(row["price_id"])
    currency = str(row["currency"])
    unit_amount = int(row["unit_amount"])
    quantity = int(row["quantity"])
    created = int(row["created"])
    period_start = int(row["current_period_start"])
    period_end = int(row["current_period_end"])
    item_id = f"si_{sub_id.removeprefix('sub_')}"
    return {
        "id": sub_id,
        "object": "subscription",
        "automatic_tax": {"enabled": False},
        "billing_cycle_anchor": period_start,
        "billing_mode": {"type": "classic"},
        "billing_schedules": [],
        "cancel_at_period_end": bool(row["cancel_at_period_end"]),
        "canceled_at": row["canceled_at"],
        "collection_method": "charge_automatically",
        "created": created,
        "currency": currency,
        "current_period_end": period_end,
        "current_period_start": period_start,
        "customer": row["customer_id"],
        "discounts": [],
        "invoice_settings": {"issuer": {"type": "self"}},
        "items": {
            "object": "list",
            "data": [
                {
                    "id": item_id,
                    "object": "subscription_item",
                    "created": created,
                    "current_period_end": period_end,
                    "current_period_start": period_start,
                    "discounts": [],
                    "metadata": {},
                    "price": {
                        "id": price_id,
                        "object": "price",
                        "active": True,
                        "billing_scheme": "per_unit",
                        "created": created,
                        "currency": currency,
                        "livemode": False,
                        "metadata": {},
                        "product": "prod_default",
                        "recurring": {
                            "interval": "month",
                            "interval_count": 1,
                            "usage_type": "licensed",
                        },
                        "type": "recurring",
                        "unit_amount": unit_amount,
                    },
                    "quantity": quantity,
                    "subscription": sub_id,
                }
            ],
            "has_more": False,
            "url": f"/v1/subscription_items?subscription={sub_id}",
        },
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "start_date": created,
        "status": row["status"],
    }


def serialize_event(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_events row to Stripe's Event JSON object."""
    return {
        "id": row["id"],
        "object": "event",
        "api_version": row["api_version"],
        "created": int(row["created"]),
        "data": {
            "object": _decode_json(row["data_json"], {}),
            "previous_attributes": {},
        },
        "livemode": False,
        "pending_webhooks": 0,
        "request": {"id": None, "idempotency_key": None},
        "type": row["type"],
    }


def serialize_product(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_products row to Stripe's Product JSON object."""
    created = int(row["created"])
    return {
        "id": row["id"],
        "object": "product",
        "active": bool(row["active"]),
        "attributes": [],
        "created": created,
        "default_price": None,
        "description": row["description"],
        "images": [],
        "livemode": False,
        "marketing_features": [],
        "metadata": _decode_json(row["metadata_json"], {}),
        "name": row["name"],
        "package_dimensions": None,
        "shippable": None,
        "statement_descriptor": None,
        "tax_code": None,
        "tax_details": None,
        "type": "service",
        "unit_label": None,
        "updated": created,
        "url": None,
    }


def serialize_price(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_prices row to Stripe's Price JSON object."""
    price_type = str(row["type"])
    interval = row["recurring_interval"]
    unit_amount = int(row["unit_amount"])
    recurring: dict[str, Any] | None = None
    if price_type == "recurring" and interval:
        recurring = {
            "interval": str(interval),
            "interval_count": 1,
            "meter": None,
            "trial_period_days": None,
            "usage_type": "licensed",
        }
    return {
        "id": row["id"],
        "object": "price",
        "active": bool(row["active"]),
        "billing_scheme": "per_unit",
        "created": int(row["created"]),
        "currency": row["currency"],
        "custom_unit_amount": None,
        "livemode": False,
        "lookup_key": None,
        "metadata": _decode_json(row["metadata_json"], {}),
        "nickname": None,
        "product": row["product_id"],
        "recurring": recurring,
        "tax_behavior": "unspecified",
        "tiers_mode": None,
        "transform_quantity": None,
        "type": price_type,
        "unit_amount": unit_amount,
        "unit_amount_decimal": str(unit_amount),
    }


def serialize_payment_method(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_payment_methods row to Stripe's PaymentMethod JSON object."""
    return {
        "id": row["id"],
        "object": "payment_method",
        "allow_redisplay": "unspecified",
        "billing_details": _billing_details_obj(),
        "card": {
            "brand": row["card_brand"],
            "exp_month": int(row["card_exp_month"]),
            "exp_year": int(row["card_exp_year"]),
            "funding": "credit",
            "last4": row["card_last4"],
        },
        "created": int(row["created"]),
        "customer": row["customer_id"],
        "customer_account": None,
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "shared_payment_granted_token": None,
        "type": row["type"],
    }


def serialize_checkout_session(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a stripe_checkout_sessions row to Stripe's Checkout Session JSON object."""
    session_id = str(row["id"])
    created = int(row["created"])
    amount_total = int(row["amount_total"])
    line_items = _decode_json(row["line_items_json"], [])
    return {
        "id": session_id,
        "object": "checkout.session",
        "amount_subtotal": amount_total,
        "amount_total": amount_total,
        "automatic_tax": {"enabled": False},
        "cancel_url": row["cancel_url"],
        "created": created,
        "currency": row["currency"],
        "custom_fields": [],
        "custom_text": {
            "after_submit": None,
            "shipping_address": None,
            "submit": None,
            "terms_of_service_acceptance": None,
        },
        "customer": row["customer_id"],
        "expires_at": created + 86400,
        "line_items": {
            "object": "list",
            "data": line_items,
            "has_more": False,
            "url": f"/v1/checkout/sessions/{session_id}/line_items",
        },
        "livemode": False,
        "metadata": _decode_json(row["metadata_json"], {}),
        "mode": row["mode"],
        "payment_intent": row["payment_intent_id"],
        "payment_method_types": ["card"],
        "payment_status": row["payment_status"],
        "shipping_options": [],
        "status": row["status"],
        "success_url": row["success_url"],
        "url": row["url"],
    }


__all__ = [
    "STRIPE_API_VERSION",
    "StripeAPIError",
    "build_ephemeral_card_payment_method",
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
