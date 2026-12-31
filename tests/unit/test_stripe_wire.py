"""Unit tests for Stripe form parsing, auth validation, pagination, and error envelopes."""

from __future__ import annotations

import base64
import sqlite3

import pytest

from veritwin.twins.stripe.form_parser import (
    FormParseError,
    coerce_bool,
    coerce_int,
    coerce_metadata,
    coerce_optional_int,
    parse_stripe_form,
    parse_stripe_request_body,
)
from veritwin.twins.stripe.models import (
    StripeAPIError,
    generate_stripe_id,
    paginate_rows,
    stripe_list_envelope,
    validate_stripe_auth,
)


def test_parse_stripe_form_nested_dicts_and_indexed_lists() -> None:
    payload = (
        "email=alice%40acme.dev"
        "&metadata[order_id]=42"
        "&metadata[env]=prod"
        "&items[0][price]=price_pro"
        "&items[0][quantity]=2"
        "&items[1][price]=price_addon"
        "&items[1][quantity]=1"
        "&expand[]=customer"
        "&expand[]=latest_charge"
    )
    parsed = parse_stripe_form(payload)
    assert parsed == {
        "email": "alice@acme.dev",
        "metadata": {"order_id": "42", "env": "prod"},
        "items": [
            {"price": "price_pro", "quantity": "2"},
            {"price": "price_addon", "quantity": "1"},
        ],
        "expand": ["customer", "latest_charge"],
    }


def test_parse_stripe_form_unindexed_object_array_and_empty_body() -> None:
    assert parse_stripe_form(b"") == {}
    assert parse_stripe_form("   ") == {}
    parsed = parse_stripe_form("items[][price]=p_1&items[][quantity]=3")
    assert parsed == {"items": [{"price": "p_1"}, {"quantity": "3"}]}


def test_parse_stripe_form_rejects_malformed_brackets() -> None:
    with pytest.raises(FormParseError, match="Malformed bracket"):
        parse_stripe_form("metadata[unclosed=val")
    with pytest.raises(FormParseError, match="empty root key"):
        parse_stripe_form("[foo]=bar")


def test_parse_stripe_request_body_json_and_unsupported_media_type() -> None:
    parsed = parse_stripe_request_body(
        "application/json; charset=utf-8",
        b'{"amount": 5000, "currency": "usd"}',
    )
    assert parsed == {"amount": 5000, "currency": "usd"}

    with pytest.raises(FormParseError, match="Invalid JSON"):
        parse_stripe_request_body("application/json", b"{not-json")
    with pytest.raises(FormParseError, match="Unsupported Content-Type"):
        parse_stripe_request_body("text/plain", b"hello")


def test_coercion_helpers_validate_types() -> None:
    assert coerce_int("4200", "amount") == 4200
    assert coerce_int(100, "amount") == 100
    assert coerce_optional_int("", "amount") is None
    assert coerce_optional_int(None, "amount") is None
    assert coerce_bool("true", "confirm") is True
    assert coerce_bool("false", "confirm") is False
    assert coerce_bool(True, "confirm") is True
    assert coerce_metadata({"order": 99, "empty": None}) == {"order": "99"}

    with pytest.raises(FormParseError, match="boolean values"):
        coerce_int(True, "amount")
    with pytest.raises(FormParseError, match="Invalid integer"):
        coerce_int("12.5", "amount")
    with pytest.raises(FormParseError, match="Invalid boolean"):
        coerce_bool("maybe", "confirm")
    with pytest.raises(FormParseError, match="Invalid metadata"):
        coerce_metadata(["bad"])


def test_validate_stripe_auth_bearer_basic_and_errors() -> None:
    assert validate_stripe_auth("Bearer sk_test_123456") == "sk_test_123456"
    assert validate_stripe_auth("Bearer rk_test_abcdef") == "rk_test_abcdef"

    basic_token = base64.b64encode(b"sk_test_basic_99:").decode("ascii")
    assert validate_stripe_auth(f"Basic {basic_token}") == "sk_test_basic_99"

    with pytest.raises(StripeAPIError) as missing_exc:
        validate_stripe_auth(None)
    assert missing_exc.value.status_code == 401
    assert missing_exc.value.to_envelope()["error"]["code"] == "api_key_missing"

    with pytest.raises(StripeAPIError) as bad_key_exc:
        validate_stripe_auth("Bearer sk_live_not_allowed")
    assert bad_key_exc.value.status_code == 401
    assert bad_key_exc.value.to_envelope()["error"]["code"] == "api_key_invalid"

    with pytest.raises(StripeAPIError):
        validate_stripe_auth("Token sk_test_123456")


def test_generate_id_and_list_envelope() -> None:
    cid = generate_stripe_id("cus")
    assert cid.startswith("cus_twin_")
    assert len(cid) == len("cus_twin_") + 16

    env = stripe_list_envelope([{"id": cid}], has_more=True, url="/v1/customers")
    assert env == {
        "object": "list",
        "data": [{"id": cid}],
        "has_more": True,
        "url": "/v1/customers",
    }


def test_paginate_rows_cursor_and_validation() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE items (id TEXT PRIMARY KEY)")
    conn.executemany(
        "INSERT INTO items (id) VALUES (?)",
        [(f"id_{i}",) for i in range(1, 6)],
    )
    rows = conn.execute("SELECT id FROM items ORDER BY id").fetchall()
    conn.close()

    page1, has_more1 = paginate_rows(rows, limit=2)
    assert [r["id"] for r in page1] == ["id_1", "id_2"]
    assert has_more1 is True

    page2, has_more2 = paginate_rows(rows, limit=2, starting_after="id_2")
    assert [r["id"] for r in page2] == ["id_3", "id_4"]
    assert has_more2 is True

    page3, has_more3 = paginate_rows(rows, limit=2, starting_after="id_4")
    assert [r["id"] for r in page3] == ["id_5"]
    assert has_more3 is False

    prev_page, has_prev = paginate_rows(rows, limit=2, ending_before="id_4")
    assert [r["id"] for r in prev_page] == ["id_2", "id_3"]
    assert has_prev is True

    with pytest.raises(StripeAPIError) as bad_limit:
        paginate_rows(rows, limit=0)
    assert bad_limit.value.status_code == 400

    clamped, has_more_clamped = paginate_rows(rows, limit=101)
    assert [r["id"] for r in clamped] == [f"id_{i}" for i in range(1, 6)]
    assert has_more_clamped is False

    with pytest.raises(StripeAPIError) as missing_first:
        paginate_rows(rows, starting_after="id_missing", ending_before="id_3")
    assert missing_first.value.status_code == 400
    assert missing_first.value.code == "resource_missing"
    assert missing_first.value.param == "starting_after"

    with pytest.raises(StripeAPIError) as both_cursors:
        paginate_rows(rows, starting_after="id_1", ending_before="id_3")
    assert both_cursors.value.status_code == 400

    with pytest.raises(StripeAPIError) as missing_cursor:
        paginate_rows(rows, starting_after="id_missing")
    assert missing_cursor.value.code == "resource_missing"
