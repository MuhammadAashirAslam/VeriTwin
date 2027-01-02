"""Unit tests for Slack wire conventions: auth, envelopes, parsing, cursors, and ts."""

from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.twins.slack import SlackTwin
from veritwin.twins.slack.models import (
    STANDARD_SLACK_ERRORS,
    SlackAPIError,
    clamp_slack_limit,
    decode_cursor,
    encode_cursor,
    generate_slack_ts,
    paginate_items,
    parse_slack_params,
    slack_error,
    slack_ok,
    validate_bearer_token,
)


def test_validate_bearer_token_accepts_xoxb_and_xoxp() -> None:
    assert validate_bearer_token({"Authorization": "Bearer xoxb-123-abc"}) == "xoxb-123-abc"
    assert validate_bearer_token({"authorization": "Bearer xoxp-user-token"}) == "xoxp-user-token"


@pytest.mark.parametrize(
    ("headers", "expected_error"),
    [
        ({}, "not_authed"),
        ({"Authorization": ""}, "not_authed"),
        ({"Authorization": "Basic abc123"}, "invalid_auth"),
        ({"Authorization": "Bearer xoxb-"}, "invalid_auth"),
        ({"Authorization": "Bearer xoxp-"}, "invalid_auth"),
        ({"Authorization": "Bearer xoxc-not-supported"}, "invalid_auth"),
        ({"Authorization": "Bearer xoxb-has space"}, "invalid_auth"),
    ],
)
def test_validate_bearer_token_rejects_missing_and_invalid(
    headers: dict[str, str],
    expected_error: str,
) -> None:
    with pytest.raises(SlackAPIError) as exc_info:
        validate_bearer_token(headers)
    assert exc_info.value.error == expected_error
    assert exc_info.value.to_payload() == {"ok": False, "error": expected_error}


def test_slack_ok_and_error_envelopes() -> None:
    assert slack_ok(channel="C01GENERAL") == {"ok": True, "channel": "C01GENERAL"}
    for code in STANDARD_SLACK_ERRORS:
        assert slack_error(code) == {"ok": False, "error": code}
    assert {
        "invalid_auth",
        "channel_not_found",
        "not_in_channel",
        "invalid_arguments",
        "message_not_found",
        "already_reacted",
        "already_pinned",
    }.issubset(STANDARD_SLACK_ERRORS)


def test_parse_slack_params_matches_for_json_form_and_get() -> None:
    from_json = parse_slack_params(
        method="POST",
        content_type="application/json; charset=utf-8",
        raw_body=b'{"channel": "C01GENERAL", "text": "hello world"}',
    )
    from_form = parse_slack_params(
        method="POST",
        content_type="application/x-www-form-urlencoded",
        raw_body=b"channel=C01GENERAL&text=hello+world",
    )
    from_query = parse_slack_params(
        method="GET",
        query_params={"channel": "C01GENERAL", "text": "hello world"},
    )
    assert from_json == from_form == from_query == {"channel": "C01GENERAL", "text": "hello world"}


def test_parse_slack_params_rejects_invalid_json() -> None:
    with pytest.raises(SlackAPIError) as exc_info:
        parse_slack_params(
            method="POST",
            content_type="application/json",
            raw_body=b"{not-json",
        )
    assert exc_info.value.error == "invalid_arguments"


def test_pagination_round_trips_and_clamps_limit() -> None:
    items = [f"item-{i}" for i in range(5)]
    page1, meta1 = paginate_items(items, cursor=None, limit=2)
    assert page1 == ["item-0", "item-1"]
    assert meta1["next_cursor"] != ""

    page2, meta2 = paginate_items(items, cursor=meta1["next_cursor"], limit=2)
    assert page2 == ["item-2", "item-3"]
    assert meta2["next_cursor"] != ""

    page3, meta3 = paginate_items(items, cursor=meta2["next_cursor"], limit=2)
    assert page3 == ["item-4"]
    assert meta3 == {"next_cursor": ""}

    assert decode_cursor(encode_cursor(42)) == 42
    assert clamp_slack_limit(0) == 1
    assert clamp_slack_limit(5000) == 1000
    assert clamp_slack_limit(None) == 100


@pytest.mark.parametrize("bad_limit", [True, False, 2.5, "abc"])
def test_clamp_slack_limit_rejects_bool_float_and_non_numeric(bad_limit: object) -> None:
    with pytest.raises(SlackAPIError) as exc_info:
        clamp_slack_limit(bad_limit)  # type: ignore[arg-type]
    assert exc_info.value.error == "invalid_arguments"


@pytest.mark.parametrize(
    "bad_cursor",
    [
        "!!!",
        "bm90LW9mZnNldA",
        encode_cursor(0).replace("A", "!"),
        "b2Zmc2V0OsKy",  # base64("offset:²") — Unicode superscript digit
    ],
)
def test_decode_cursor_rejects_malformed_values(bad_cursor: str) -> None:
    with pytest.raises(SlackAPIError) as exc_info:
        decode_cursor(bad_cursor)
    assert exc_info.value.error == "invalid_cursor"


def test_generate_slack_ts_format_and_monotonic() -> None:
    ts1 = generate_slack_ts(now=1735689600.0)
    ts2 = generate_slack_ts(now=1735689600.0)
    ts3 = generate_slack_ts(now=1735689601.0)
    pattern = re.compile(r"^\d+\.\d{6}$")
    assert pattern.match(ts1)
    assert pattern.match(ts2)
    assert pattern.match(ts3)
    assert ts1 < ts2 < ts3


def test_slack_twin_authenticate_request_hook() -> None:
    twin = SlackTwin()
    missing = twin.authenticate_request("GET", "/api/unknown", {})
    assert missing == (401, {"ok": False, "error": "not_authed"})

    invalid = twin.authenticate_request("GET", "/api/unknown", {"Authorization": "Bearer bad"})
    assert invalid == (401, {"ok": False, "error": "invalid_auth"})

    valid = twin.authenticate_request("GET", "/api/unknown", {"Authorization": "Bearer xoxb-ok"})
    assert valid is None


async def test_api_test_accepts_json_and_form_encoded() -> None:
    twin = SlackTwin()
    app = FastAPI()
    import sqlite3

    conn = sqlite3.connect(":memory:")
    try:
        app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            r_json = await client.post("/slack/api/api.test", json={"foo": "bar"})
            r_form = await client.post(
                "/slack/api/api.test",
                content="foo=bar",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert r_json.json() == {"ok": True, "args": {"foo": "bar"}}
            assert r_form.json() == {"ok": True, "args": {"foo": "bar"}}
    finally:
        conn.close()
