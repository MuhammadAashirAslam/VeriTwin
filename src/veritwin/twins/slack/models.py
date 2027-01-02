"""Typed domain models, errors, wire helpers, and serializers for the Slack twin."""

from __future__ import annotations

import base64
import binascii
import json
import re
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs

SLACK_MIN_LIMIT = 1
SLACK_MAX_LIMIT = 1000
SLACK_DEFAULT_LIMIT = 100
SLACK_MAX_OPEN_USERS = 8

# Slack channel names: lowercase letters, digits, hyphens and underscores, 1-80 chars.
_CHANNEL_NAME_RE = re.compile(r"\A[a-z0-9_-]{1,80}\Z")

CONVERSATION_TYPES: frozenset[str] = frozenset({"public_channel", "private_channel", "mpim", "im"})

STANDARD_SLACK_ERRORS: frozenset[str] = frozenset(
    {
        "not_authed",
        "invalid_auth",
        "channel_not_found",
        "not_in_channel",
        "invalid_arguments",
        "message_not_found",
        "already_reacted",
        "already_pinned",
        "invalid_cursor",
        "invalid_name",
        "invalid_types",
        "name_taken",
        "already_archived",
        "is_archived",
        "cant_archive_general",
        "cant_leave_general",
        "last_member",
        "method_not_supported_for_channel_type",
        "thread_not_found",
        "user_not_found",
        "user_disabled",
        "too_many_users",
    }
)

_TS_LOCK = threading.Lock()
_LAST_TS_SECOND = -1
_LAST_TS_SEQ = 0


class SlackAPIError(Exception):
    """Structured Slack Web API error carrying a Slack ``error`` code."""

    def __init__(self, error: str, *, status_code: int = 200) -> None:
        super().__init__(error)
        self.error = error
        self.status_code = status_code

    def to_payload(self) -> dict[str, Any]:
        """Serialize this error as a Slack Web API failure envelope."""
        return slack_error(self.error)


def slack_ok(**fields: Any) -> dict[str, Any]:
    """Build a standard Slack Web API success envelope: ``{"ok": True, ...}``."""
    payload: dict[str, Any] = {"ok": True}
    payload.update(fields)
    return payload


def slack_error(error: str, **fields: Any) -> dict[str, Any]:
    """Build a standard Slack Web API error envelope: ``{"ok": False, "error": ...}``."""
    payload: dict[str, Any] = {"ok": False, "error": error}
    payload.update(fields)
    return payload


def validate_bearer_token(headers: Mapping[str, str]) -> str | None:
    """Validate a Slack ``Authorization: Bearer xoxb-*|xoxp-*`` header.

    Returns the extracted token on success, or raises ``SlackAPIError`` with
    ``not_authed`` (missing header) or ``invalid_auth`` (malformed token).
    """
    auth_header = ""
    for key, value in headers.items():
        if key.lower() == "authorization":
            auth_header = value.strip()
            break

    if not auth_header:
        raise SlackAPIError("not_authed", status_code=401)

    parts = auth_header.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise SlackAPIError("invalid_auth", status_code=401)

    token = parts[1].strip()
    if not token or any(ch.isspace() for ch in token):
        raise SlackAPIError("invalid_auth", status_code=401)

    if not token.startswith(("xoxb-", "xoxp-")):
        raise SlackAPIError("invalid_auth", status_code=401)
    suffix = token[5:]

    if not suffix:
        raise SlackAPIError("invalid_auth", status_code=401)

    return token


def _decode_json_body(raw_body: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_body)
    except ValueError as exc:
        raise SlackAPIError("invalid_arguments") from exc
    if not isinstance(parsed, dict):
        raise SlackAPIError("invalid_arguments")
    return dict(parsed)


def _decode_form_body(raw_body: bytes) -> dict[str, Any]:
    parsed = parse_qs(raw_body.decode("utf-8", errors="replace"), keep_blank_values=True)
    result: dict[str, Any] = {}
    for key, values in parsed.items():
        if not values:
            continue
        result[key] = values[0] if len(values) == 1 else values
    return result


def parse_slack_params(
    *,
    method: str,
    content_type: str = "",
    raw_body: bytes = b"",
    query_params: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Parse Slack request parameters from query strings, JSON, or form-encoded bodies."""
    params: dict[str, Any] = dict(query_params) if query_params else {}
    if method.upper() == "GET" or not raw_body.strip():
        return params

    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type == "application/json":
        body_params = _decode_json_body(raw_body)
    elif media_type == "application/x-www-form-urlencoded":
        body_params = _decode_form_body(raw_body)
    elif raw_body.lstrip().startswith(b"{"):
        body_params = _decode_json_body(raw_body)
    else:
        body_params = _decode_form_body(raw_body)

    params.update(body_params)
    return params


def clamp_slack_limit(limit: int | str | None, *, default: int = SLACK_DEFAULT_LIMIT) -> int:
    """Clamp a Slack pagination ``limit`` into the inclusive ``1..1000`` range."""
    if limit is None or limit == "":
        return max(SLACK_MIN_LIMIT, min(SLACK_MAX_LIMIT, default))
    if isinstance(limit, bool | float):
        raise SlackAPIError("invalid_arguments")
    try:
        parsed = int(limit)
    except (TypeError, ValueError) as exc:
        raise SlackAPIError("invalid_arguments") from exc
    return max(SLACK_MIN_LIMIT, min(SLACK_MAX_LIMIT, parsed))


def parse_slack_bool(value: Any, *, default: bool = False) -> bool:
    """Parse a Slack boolean flag sent as JSON, form, or query value."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1"):
            return True
        if normalized in ("false", "0"):
            return False
    raise SlackAPIError("invalid_arguments")


def parse_slack_ts(value: Any) -> Decimal | None:
    """Parse an optional Slack ``ts`` bound such as ``oldest`` or ``latest``.

    ``Decimal`` keeps all six fractional digits, which a float would round.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        raise SlackAPIError("invalid_arguments")
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation as exc:
        raise SlackAPIError("invalid_arguments") from exc
    if not parsed.is_finite() or parsed < 0:
        raise SlackAPIError("invalid_arguments")
    return parsed


def ts_sort_key(ts: str) -> Decimal:
    """Order Slack ``ts`` strings numerically, so ``1000.000001`` sorts after ``999.000001``."""
    try:
        return Decimal(ts)
    except InvalidOperation:
        return Decimal(0)


def parse_conversation_types(value: Any) -> frozenset[str]:
    """Parse the ``conversations.list`` ``types`` filter; Slack defaults to public channels."""
    if value is None or value == "":
        return frozenset({"public_channel"})
    if isinstance(value, str):
        items: list[Any] = value.split(",")
    elif isinstance(value, list):
        items = value
    else:
        raise SlackAPIError("invalid_types")
    if not all(isinstance(item, str) for item in items):
        raise SlackAPIError("invalid_types")
    types = frozenset(item.strip() for item in items if item.strip())
    if not types or not types <= CONVERSATION_TYPES:
        raise SlackAPIError("invalid_types")
    return types


def parse_user_ids(value: Any) -> list[str]:
    """Parse a comma-separated string or list of user IDs, deduplicated in order."""
    if isinstance(value, str):
        items: list[Any] = value.split(",")
    elif isinstance(value, list):
        items = value
    else:
        raise SlackAPIError("invalid_arguments")
    if not all(isinstance(item, str) for item in items):
        raise SlackAPIError("invalid_arguments")
    users = list(dict.fromkeys(item.strip() for item in items if item.strip()))
    if not users:
        raise SlackAPIError("invalid_arguments")
    return users


def validate_channel_name(value: Any) -> str:
    """Return ``value`` if it is a valid Slack channel name, else raise ``invalid_name``."""
    if not isinstance(value, str) or _CHANNEL_NAME_RE.fullmatch(value) is None:
        raise SlackAPIError("invalid_name")
    return value


def encode_cursor(offset: int) -> str:
    """Encode a non-negative integer offset as a URL-safe base64 Slack cursor."""
    if offset < 0:
        raise ValueError("Cursor offset must be non-negative.")
    raw = f"offset:{offset}".encode()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None) -> int:
    """Decode a base64 Slack cursor into a non-negative integer offset."""
    if cursor is None or cursor == "":
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise SlackAPIError("invalid_cursor") from exc
    if not decoded.startswith("offset:"):
        raise SlackAPIError("invalid_cursor")
    raw_offset = decoded[7:]
    if not (raw_offset.isascii() and raw_offset.isdigit()):
        raise SlackAPIError("invalid_cursor")
    return int(raw_offset)


def paginate_items[T](
    items: Sequence[T],
    *,
    cursor: str | None = None,
    limit: int | str | None = SLACK_DEFAULT_LIMIT,
) -> tuple[list[T], dict[str, str]]:
    """Slice ``items`` deterministically and return ``(page, response_metadata)``."""
    offset = decode_cursor(cursor)
    page_size = clamp_slack_limit(limit)
    page = list(items[offset : offset + page_size])
    next_offset = offset + page_size
    next_cursor = encode_cursor(next_offset) if next_offset < len(items) else ""
    return page, {"next_cursor": next_cursor}


def generate_slack_ts(*, now: float | None = None) -> str:
    """Generate a monotonic Slack message timestamp ``"<unix_seconds>.<6_digit_seq>"``."""
    global _LAST_TS_SECOND, _LAST_TS_SEQ
    second = int(time.time() if now is None else now)
    with _TS_LOCK:
        if second == _LAST_TS_SECOND:
            _LAST_TS_SEQ += 1
        elif second > _LAST_TS_SECOND:
            _LAST_TS_SECOND = second
            _LAST_TS_SEQ = 0
        else:
            second = _LAST_TS_SECOND
            _LAST_TS_SEQ += 1
        seq = _LAST_TS_SEQ
    return f"{second}.{seq:06d}"


@dataclass(frozen=True, slots=True)
class SlackWorkspace:
    """Representation of a Slack workspace/team row."""

    id: str
    name: str
    domain: str
    enterprise_id: str | None = None
    url: str = ""
    created_at: int = 0


@dataclass(frozen=True, slots=True)
class SlackUser:
    """Representation of a Slack user row."""

    id: str
    team_id: str
    name: str
    real_name: str
    display_name: str = ""
    email: str | None = None
    is_bot: bool = False
    is_admin: bool = False
    is_owner: bool = False
    deleted: bool = False
    title: str = ""
    status_text: str = ""
    status_emoji: str = ""
    tz: str = "UTC"
    updated_at: int = 0


@dataclass(frozen=True, slots=True)
class SlackChannel:
    """Representation of a Slack channel/conversation row."""

    id: str
    team_id: str
    name: str
    is_channel: bool = True
    is_private: bool = False
    is_archived: bool = False
    is_general: bool = False
    is_im: bool = False
    is_mpim: bool = False
    creator: str | None = None
    topic: str = ""
    purpose: str = ""
    created_at: int = 0


def serialize_channel_row(
    row: sqlite3.Row,
    *,
    is_member: bool | None = None,
    num_members: int | None = None,
    im_user: str | None = None,
) -> dict[str, Any]:
    """Convert a ``slack_channels`` SQLite row into a Slack conversation object.

    ``is_member``, ``num_members`` and the IM peer ``user`` depend on the caller, so
    they are only included when the caller supplies them.
    """
    payload: dict[str, Any] = {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "is_channel": bool(row["is_channel"]),
        "is_private": bool(row["is_private"]),
        "is_archived": bool(row["is_archived"]),
        "is_general": bool(row["is_general"]),
        "is_im": bool(row["is_im"]),
        "is_mpim": bool(row["is_mpim"]),
        "creator": row["creator"],
        "created": int(row["created_at"]),
        "topic": {"value": str(row["topic"])},
        "purpose": {"value": str(row["purpose"])},
    }
    if is_member is not None:
        payload["is_member"] = is_member
    if num_members is not None:
        payload["num_members"] = num_members
    if im_user is not None:
        payload["user"] = im_user
    return payload


def serialize_message_row(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a ``slack_messages`` SQLite row into a Slack message object."""
    payload: dict[str, Any] = {
        "type": "message",
        "ts": str(row["ts"]),
        "user": row["user_id"],
        "text": str(row["text"]),
        "blocks": json.loads(str(row["blocks_json"] or "[]")),
        "attachments": json.loads(str(row["attachments_json"] or "[]")),
    }
    if row["thread_ts"] is not None:
        payload["thread_ts"] = str(row["thread_ts"])
    if row["subtype"] is not None:
        payload["subtype"] = str(row["subtype"])
    if row["edited_ts"] is not None:
        payload["edited"] = {"user": row["user_id"], "ts": str(row["edited_ts"])}
    return payload


def parse_json_list(value: Any, *, error: str) -> list[Any]:
    """Return ``blocks`` or ``attachments`` as a list.

    JSON bodies carry the list itself and form-encoded bodies carry it as a JSON string.
    """
    if isinstance(value, str):
        if not value.strip():
            return []
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise SlackAPIError(error) from exc
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise SlackAPIError(error)
    return value


__all__ = [
    "CONVERSATION_TYPES",
    "SLACK_DEFAULT_LIMIT",
    "SLACK_MAX_LIMIT",
    "SLACK_MAX_OPEN_USERS",
    "SLACK_MIN_LIMIT",
    "STANDARD_SLACK_ERRORS",
    "SlackAPIError",
    "SlackChannel",
    "SlackUser",
    "SlackWorkspace",
    "clamp_slack_limit",
    "decode_cursor",
    "encode_cursor",
    "generate_slack_ts",
    "paginate_items",
    "parse_conversation_types",
    "parse_json_list",
    "parse_slack_bool",
    "parse_slack_params",
    "parse_slack_ts",
    "parse_user_ids",
    "serialize_channel_row",
    "serialize_message_row",
    "slack_error",
    "slack_ok",
    "ts_sort_key",
    "validate_bearer_token",
    "validate_channel_name",
]
