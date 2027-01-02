"""Isolated Slack SaaS twin plugin backed by SQLite."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.twins.slack.models import (
    SLACK_MAX_OPEN_USERS,
    SlackAPIError,
    generate_slack_ts,
    paginate_items,
    parse_conversation_types,
    parse_json_list,
    parse_slack_bool,
    parse_slack_params,
    parse_slack_ts,
    parse_user_ids,
    serialize_channel_row,
    serialize_message_row,
    slack_error,
    slack_ok,
    ts_sort_key,
    validate_bearer_token,
    validate_channel_name,
)

SLACK_TABLES: tuple[str, ...] = (
    "slack_workspaces",
    "slack_users",
    "slack_channels",
    "slack_channel_members",
    "slack_messages",
    "slack_reactions",
    "slack_pins",
    "slack_files",
)

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def _dump_json_field(value: Any, default: str) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return default
    return json.dumps(value)


def _fetch_default_identity(
    conn: sqlite3.Connection,
    *,
    user: str | None = None,
) -> dict[str, Any] | None:
    if user is None:
        row = conn.execute(
            """
            SELECT
                w.id AS team_id,
                w.name AS team,
                w.url AS url,
                u.id AS user_id,
                u.name AS user
            FROM slack_workspaces w
            JOIN slack_users u ON u.team_id = w.id
            WHERE u.deleted = 0
            ORDER BY u.is_bot DESC, u.id ASC
            LIMIT 1
            """
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT
                w.id AS team_id,
                w.name AS team,
                w.url AS url,
                u.id AS user_id,
                u.name AS user
            FROM slack_workspaces w
            JOIN slack_users u ON u.team_id = w.id
            WHERE u.deleted = 0
              AND (lower(u.id) = lower(?) OR lower(u.name) = lower(?))
            ORDER BY u.id ASC
            LIMIT 1
            """,
            (user, user),
        ).fetchone()
    if row is None:
        return None
    return {
        "ok": True,
        "url": str(row["url"]),
        "team": str(row["team"]),
        "user": str(row["user"]),
        "team_id": str(row["team_id"]),
        "user_id": str(row["user_id"]),
    }


def _list_channels(conn: sqlite3.Connection, *, exclude_archived: bool = False) -> dict[str, Any]:
    sql = "SELECT * FROM slack_channels"
    params: list[Any] = []
    if exclude_archived:
        sql += " WHERE is_archived = 0"
    sql += " ORDER BY id ASC"
    rows = conn.execute(sql, params).fetchall()
    return {
        "ok": True,
        "channels": [serialize_channel_row(row) for row in rows],
        "response_metadata": {"next_cursor": ""},
    }


def _require_str(params: Mapping[str, Any], key: str, *, error: str = "invalid_arguments") -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SlackAPIError(error)
    return value.strip()


def _resolve_channel(conn: sqlite3.Connection, params: Mapping[str, Any]) -> sqlite3.Row:
    """Find a channel by ID, or by name with or without the leading ``#``."""
    channel = _require_str(params, "channel", error="channel_not_found")
    row = conn.execute(
        """
        SELECT * FROM slack_channels
        WHERE id = ? OR name = ?
        ORDER BY id = ? DESC, id ASC
        LIMIT 1
        """,
        (channel, channel.removeprefix("#"), channel),
    ).fetchone()
    if row is None:
        raise SlackAPIError("channel_not_found")
    return row


def _resolve_open_channel(conn: sqlite3.Connection, params: Mapping[str, Any]) -> sqlite3.Row:
    channel = _resolve_channel(conn, params)
    if channel["is_archived"]:
        raise SlackAPIError("is_archived")
    return channel


def _message_content(params: Mapping[str, Any]) -> dict[str, Any]:
    """Return the content fields present in a request, keyed by column name."""
    content: dict[str, Any] = {}
    text = params.get("text")
    if text is not None:
        if not isinstance(text, str):
            raise SlackAPIError("invalid_arguments")
        content["text"] = text
    if "blocks" in params:
        blocks = parse_json_list(params["blocks"], error="invalid_blocks_format")
        content["blocks_json"] = json.dumps(blocks)
    if "attachments" in params:
        attachments = parse_json_list(params["attachments"], error="invalid_arguments")
        content["attachments_json"] = json.dumps(attachments)
    return content


def _require_content(content: Mapping[str, Any]) -> None:
    if (
        not str(content.get("text", "")).strip()
        and content.get("blocks_json", "[]") == "[]"
        and content.get("attachments_json", "[]") == "[]"
    ):
        raise SlackAPIError("no_text")


def _get_message(conn: sqlite3.Connection, channel_id: str, ts: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM slack_messages WHERE channel_id = ? AND ts = ?", (channel_id, ts)
    ).fetchone()


def _require_message(conn: sqlite3.Connection, channel_id: str, ts: str) -> sqlite3.Row:
    row = _get_message(conn, channel_id, ts)
    if row is None:
        raise SlackAPIError("message_not_found")
    return row


def _fetch_message_reactions(
    conn: sqlite3.Connection,
    channel_id: str,
    message_ts: str,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT name, user_id
        FROM slack_reactions
        WHERE channel_id = ? AND message_ts = ?
        ORDER BY created_at ASC, name ASC, user_id ASC
        """,
        (channel_id, message_ts),
    ).fetchall()
    grouped: dict[str, list[str]] = {}
    for reaction in rows:
        name = str(reaction["name"])
        grouped.setdefault(name, []).append(str(reaction["user_id"]))
    return [{"name": name, "users": users, "count": len(users)} for name, users in grouped.items()]


def _serialize_message(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """Serialize a message with hydrated thread summary and reactions.

    Thread counts, ``latest_reply`` (ordered numerically via ``Decimal``), and
    reactions are read live from SQLite so mutations and snapshot restores never
    leave derived fields stale.
    """
    channel_id = str(row["channel_id"])
    ts = str(row["ts"])
    message = serialize_message_row(row)

    reply_rows = conn.execute(
        """
        SELECT ts
        FROM slack_messages
        WHERE channel_id = ? AND thread_ts = ? AND ts != ?
        """,
        (channel_id, ts, ts),
    ).fetchall()
    if reply_rows:
        reply_ts_values = [str(r["ts"]) for r in reply_rows]
        message["thread_ts"] = ts
        message["reply_count"] = len(reply_ts_values)
        message["latest_reply"] = max(reply_ts_values, key=ts_sort_key)

    reactions = _fetch_message_reactions(conn, channel_id, ts)
    if reactions:
        message["reactions"] = reactions

    return message


def _resolve_thread(
    conn: sqlite3.Connection, channel_id: str, params: Mapping[str, Any]
) -> str | None:
    """Return the ``ts`` of the thread's parent, also when given the ``ts`` of a reply."""
    if params.get("thread_ts") in (None, ""):
        return None
    parent = _get_message(conn, channel_id, _require_str(params, "thread_ts"))
    if parent is None:
        raise SlackAPIError("thread_not_found")
    return str(parent["thread_ts"] or parent["ts"])


def _next_message_ts(conn: sqlite3.Connection, channel_id: str) -> str:
    # Seeded or restored messages can already use a ts that the generator returns.
    while True:
        ts = generate_slack_ts()
        if _get_message(conn, channel_id, ts) is None:
            return ts


def _post_message(conn: sqlite3.Connection, params: Mapping[str, Any]) -> dict[str, Any]:
    channel = _resolve_open_channel(conn, params)
    channel_id = str(channel["id"])
    content = _message_content(params)
    _require_content(content)
    thread_ts = _resolve_thread(conn, channel_id, params)
    identity = _fetch_default_identity(conn)
    ts = _next_message_ts(conn, channel_id)
    conn.execute(
        """
        INSERT INTO slack_messages
            (channel_id, ts, user_id, text, thread_ts, blocks_json, attachments_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            channel_id,
            ts,
            identity["user_id"] if identity else None,
            content.get("text", ""),
            thread_ts,
            content.get("blocks_json", "[]"),
            content.get("attachments_json", "[]"),
            int(ts.partition(".")[0]),
        ),
    )
    message = _serialize_message(conn, _require_message(conn, channel_id, ts))
    message["team"] = str(channel["team_id"])
    return slack_ok(channel=channel_id, ts=ts, message=message)


def _update_message(conn: sqlite3.Connection, params: Mapping[str, Any]) -> dict[str, Any]:
    channel_id = str(_resolve_open_channel(conn, params)["id"])
    ts = _require_str(params, "ts")
    row = _require_message(conn, channel_id, ts)
    changes = _message_content(params)
    if not changes:
        raise SlackAPIError("no_text")
    # Fields that are left out keep their value; an empty list clears blocks or attachments.
    content = {key: row[key] for key in ("text", "blocks_json", "attachments_json")} | changes
    _require_content(content)
    conn.execute(
        """
        UPDATE slack_messages
        SET text = ?, blocks_json = ?, attachments_json = ?, edited_ts = ?
        WHERE channel_id = ? AND ts = ?
        """,
        (
            content["text"],
            content["blocks_json"],
            content["attachments_json"],
            generate_slack_ts(),
            channel_id,
            ts,
        ),
    )
    message = _serialize_message(conn, _require_message(conn, channel_id, ts))
    return slack_ok(channel=channel_id, ts=ts, text=message["text"], message=message)


def _delete_message(conn: sqlite3.Connection, params: Mapping[str, Any]) -> dict[str, Any]:
    channel_id = str(_resolve_open_channel(conn, params)["id"])
    ts = _require_str(params, "ts")
    _require_message(conn, channel_id, ts)
    conn.execute("DELETE FROM slack_messages WHERE channel_id = ? AND ts = ?", (channel_id, ts))
    return slack_ok(channel=channel_id, ts=ts)


def _post_ephemeral(conn: sqlite3.Connection, params: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an ephemeral message. Slack never stores one, so neither does the twin."""
    channel_id = str(_resolve_open_channel(conn, params)["id"])
    user_id = _require_str(params, "user")
    member = conn.execute(
        "SELECT 1 FROM slack_channel_members WHERE channel_id = ? AND user_id = ?",
        (channel_id, user_id),
    ).fetchone()
    if member is None:
        raise SlackAPIError("user_not_in_channel")
    _require_content(_message_content(params))
    _resolve_thread(conn, channel_id, params)
    return slack_ok(message_ts=generate_slack_ts())


_CHAT_METHODS: dict[str, Callable[[sqlite3.Connection, Mapping[str, Any]], dict[str, Any]]] = {
    "chat.postMessage": _post_message,
    "chat.update": _update_message,
    "chat.delete": _delete_message,
    "chat.postEphemeral": _post_ephemeral,
}


type ConversationHandler = Callable[
    [sqlite3.Connection, Mapping[str, Any], Mapping[str, Any]], dict[str, Any]
]

_READ_VERBS: tuple[str, ...] = ("GET", "POST")
_WRITE_VERBS: tuple[str, ...] = ("POST",)


def _caller_identity(conn: sqlite3.Connection, token: str | None) -> dict[str, Any]:
    """Return the ``auth.test`` identity a Slack token acts as.

    The twin keeps no OAuth grants, so a token may name its user right after the
    ``xoxb-``/``xoxp-`` prefix (``xoxp-U01ALICE`` or ``xoxp-alice-123``). Any other
    token acts as the workspace bot.
    """
    if token is not None:
        suffix = token[5:]
        for candidate in dict.fromkeys((suffix, suffix.partition("-")[0])):
            if candidate:
                identity = _fetch_default_identity(conn, user=candidate)
                if identity is not None:
                    return identity
    identity = _fetch_default_identity(conn)
    if identity is None:
        raise SlackAPIError("invalid_auth", status_code=401)
    return identity


def _cursor(params: Mapping[str, Any]) -> str | None:
    cursor = params.get("cursor")
    if cursor is None or cursor == "":
        return None
    if not isinstance(cursor, str):
        raise SlackAPIError("invalid_cursor")
    return cursor


def _get_channel(conn: sqlite3.Connection, channel_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM slack_channels WHERE id = ?", (channel_id,)).fetchone()
    if row is None:
        raise SlackAPIError("channel_not_found")
    return row


def _channel_param(conn: sqlite3.Connection, params: Mapping[str, Any]) -> sqlite3.Row:
    """Find the conversation named by ``channel``; ``conversations.*`` only take IDs."""
    return _get_channel(conn, _require_str(params, "channel", error="channel_not_found"))


def _is_dm(row: sqlite3.Row) -> bool:
    return bool(row["is_im"] or row["is_mpim"])


def _is_restricted(row: sqlite3.Row) -> bool:
    return bool(row["is_private"]) or _is_dm(row)


def _member_ids(conn: sqlite3.Connection, channel_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT user_id FROM slack_channel_members WHERE channel_id = ? ORDER BY user_id ASC",
        (channel_id,),
    ).fetchall()
    return [str(row["user_id"]) for row in rows]


def _is_member(conn: sqlite3.Connection, channel_id: str, user_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM slack_channel_members WHERE channel_id = ? AND user_id = ?",
        (channel_id, user_id),
    ).fetchone()
    return row is not None


def _require_access(conn: sqlite3.Connection, row: sqlite3.Row, user_id: str) -> None:
    """Private channels, IMs and MPIMs are only visible to their members."""
    if _is_restricted(row) and not _is_member(conn, str(row["id"]), user_id):
        raise SlackAPIError("not_in_channel")


def _visible_channel(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> sqlite3.Row:
    row = _channel_param(conn, params)
    _require_access(conn, row, str(caller["user_id"]))
    return row


def _serialize_conversation(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    user_id: str,
    *,
    include_num_members: bool = True,
) -> dict[str, Any]:
    members = _member_ids(conn, str(row["id"]))
    im_user: str | None = None
    if row["is_im"]:
        # A self-DM has the caller as its only member.
        im_user = next((member for member in members if member != user_id), user_id)
    return serialize_channel_row(
        row,
        is_member=user_id in members,
        num_members=len(members) if include_num_members else None,
        im_user=im_user,
    )


def _matches_types(row: sqlite3.Row, types: frozenset[str], *, is_member: bool) -> bool:
    if row["is_im"]:
        return "im" in types and is_member
    if row["is_mpim"]:
        return "mpim" in types and is_member
    if row["is_private"]:
        return "private_channel" in types and is_member
    return "public_channel" in types


def _new_channel_id(
    conn: sqlite3.Connection, prefix: str, *, team_id: str, dm_kind: str | None = None
) -> str:
    """Return an unused channel ID; for DMs, also keep the ``<kind>-<id>`` name unused."""
    while True:
        channel_id = f"{prefix}{uuid.uuid4().hex[:10].upper()}"
        name = f"{dm_kind}-{channel_id.lower()}" if dm_kind else None
        taken = conn.execute(
            "SELECT 1 FROM slack_channels WHERE id = ? OR (team_id = ? AND name = ?)",
            (channel_id, team_id, name),
        ).fetchone()
        if taken is None:
            return channel_id


def _team_id(conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]) -> str:
    """Return the requested workspace, defaulting to the caller's own."""
    team_id = params.get("team_id")
    if team_id is None or team_id == "":
        return str(caller["team_id"])
    if not isinstance(team_id, str) or not team_id.strip():
        raise SlackAPIError("invalid_arguments")
    team_id = team_id.strip()
    if conn.execute("SELECT 1 FROM slack_workspaces WHERE id = ?", (team_id,)).fetchone() is None:
        raise SlackAPIError("invalid_arguments")
    return team_id


def _in_window(
    ts: Decimal, *, oldest: Decimal | None, latest: Decimal | None, inclusive: bool
) -> bool:
    if oldest is not None and (ts < oldest if inclusive else ts <= oldest):
        return False
    return not (latest is not None and (ts > latest if inclusive else ts >= latest))


def _page_messages(
    conn: sqlite3.Connection,
    rows: list[sqlite3.Row],
    params: Mapping[str, Any],
    *,
    newest_first: bool,
) -> dict[str, Any]:
    """Filter by ``oldest``/``latest``/``inclusive``, order numerically, then paginate."""
    oldest = parse_slack_ts(params.get("oldest"))
    latest = parse_slack_ts(params.get("latest"))
    inclusive = parse_slack_bool(params.get("inclusive"))
    selected = [
        row
        for row in rows
        if _in_window(
            ts_sort_key(str(row["ts"])), oldest=oldest, latest=latest, inclusive=inclusive
        )
    ]
    selected.sort(key=lambda row: ts_sort_key(str(row["ts"])), reverse=newest_first)
    page, metadata = paginate_items(selected, cursor=_cursor(params), limit=params.get("limit"))
    return slack_ok(
        messages=[_serialize_message(conn, row) for row in page],
        has_more=bool(metadata["next_cursor"]),
        response_metadata=metadata,
    )


def _list_conversations(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    types = parse_conversation_types(params.get("types"))
    exclude_archived = parse_slack_bool(params.get("exclude_archived"))
    team_id = _team_id(conn, params, caller)
    user_id = str(caller["user_id"])
    rows = conn.execute(
        "SELECT * FROM slack_channels WHERE team_id = ? ORDER BY id ASC", (team_id,)
    ).fetchall()
    matched = [
        row
        for row in rows
        if not (exclude_archived and row["is_archived"])
        and _matches_types(row, types, is_member=_is_member(conn, str(row["id"]), user_id))
    ]
    page, metadata = paginate_items(matched, cursor=_cursor(params), limit=params.get("limit"))
    return slack_ok(
        channels=[_serialize_conversation(conn, row, user_id) for row in page],
        response_metadata=metadata,
    )


def _conversation_info(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    row = _visible_channel(conn, params, caller)
    # Slack only counts members when asked to.
    include_num_members = parse_slack_bool(params.get("include_num_members"))
    channel = _serialize_conversation(
        conn, row, str(caller["user_id"]), include_num_members=include_num_members
    )
    return slack_ok(channel=channel)


def _create_conversation(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    name = validate_channel_name(params.get("name"))
    is_private = parse_slack_bool(params.get("is_private"))
    team_id = _team_id(conn, params, caller)
    user_id = str(caller["user_id"])
    taken = conn.execute(
        "SELECT 1 FROM slack_channels WHERE team_id = ? AND lower(name) = ?", (team_id, name)
    ).fetchone()
    if taken is not None:
        raise SlackAPIError("name_taken")

    channel_id = _new_channel_id(conn, "G" if is_private else "C", team_id=team_id)
    now = int(time.time())
    try:
        conn.execute(
            """
            INSERT INTO slack_channels
                (id, team_id, name, is_channel, is_private, creator, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (channel_id, team_id, name, int(not is_private), int(is_private), user_id, now),
        )
        conn.execute(
            "INSERT INTO slack_channel_members (channel_id, user_id, joined_at) VALUES (?, ?, ?)",
            (channel_id, user_id, now),
        )
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        if "slack_channels.team_id, slack_channels.name" in str(exc):
            raise SlackAPIError("name_taken") from exc
        raise SlackAPIError("invalid_arguments") from exc
    return slack_ok(channel=_serialize_conversation(conn, _get_channel(conn, channel_id), user_id))


def _archive_conversation(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    row = _channel_param(conn, params)
    if _is_dm(row):
        raise SlackAPIError("method_not_supported_for_channel_type")
    if row["is_general"]:
        raise SlackAPIError("cant_archive_general")
    _require_access(conn, row, str(caller["user_id"]))
    if row["is_archived"]:
        raise SlackAPIError("already_archived")
    conn.execute("UPDATE slack_channels SET is_archived = 1 WHERE id = ?", (row["id"],))
    return slack_ok()


def _join_conversation(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    row = _channel_param(conn, params)
    # Only public channels can be joined; members of the others are invited instead.
    if _is_restricted(row):
        raise SlackAPIError("method_not_supported_for_channel_type")
    if row["is_archived"]:
        raise SlackAPIError("is_archived")
    channel_id = str(row["id"])
    user_id = str(caller["user_id"])
    if _is_member(conn, channel_id, user_id):
        return slack_ok(
            channel=_serialize_conversation(conn, row, user_id),
            warning="already_in_channel",
            response_metadata={"warnings": ["already_in_channel"]},
        )
    conn.execute(
        "INSERT INTO slack_channel_members (channel_id, user_id, joined_at) VALUES (?, ?, ?)",
        (channel_id, user_id, int(time.time())),
    )
    return slack_ok(channel=_serialize_conversation(conn, row, user_id))


def _leave_conversation(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    row = _channel_param(conn, params)
    if _is_dm(row):
        raise SlackAPIError("method_not_supported_for_channel_type")
    if row["is_general"]:
        raise SlackAPIError("cant_leave_general")
    channel_id = str(row["id"])
    user_id = str(caller["user_id"])
    _require_access(conn, row, user_id)
    if row["is_archived"]:
        raise SlackAPIError("is_archived")
    members = _member_ids(conn, channel_id)
    if user_id not in members:
        raise SlackAPIError("not_in_channel")
    if row["is_private"] and members == [user_id]:
        raise SlackAPIError("last_member")
    conn.execute(
        "DELETE FROM slack_channel_members WHERE channel_id = ? AND user_id = ?",
        (channel_id, user_id),
    )
    return slack_ok()


def _conversation_members(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    row = _visible_channel(conn, params, caller)
    members, metadata = paginate_items(
        _member_ids(conn, str(row["id"])), cursor=_cursor(params), limit=params.get("limit")
    )
    return slack_ok(members=members, response_metadata=metadata)


def _find_dm(
    conn: sqlite3.Connection, team_id: str, participants: list[str], *, is_mpim: bool
) -> sqlite3.Row | None:
    column = "is_mpim" if is_mpim else "is_im"
    rows = conn.execute(
        f"SELECT * FROM slack_channels WHERE team_id = ? AND {column} = 1 ORDER BY id ASC",
        (team_id,),
    ).fetchall()
    return next((row for row in rows if _member_ids(conn, str(row["id"])) == participants), None)


def _open_reply(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    user_id: str,
    *,
    return_im: bool,
    already_open: bool,
) -> dict[str, Any]:
    channel = _serialize_conversation(conn, row, user_id) if return_im else {"id": str(row["id"])}
    if already_open:
        return slack_ok(no_op=True, already_open=True, channel=channel)
    return slack_ok(channel=channel)


def _open_conversation(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    has_channel = params.get("channel") not in (None, "")
    has_users = params.get("users") not in (None, "")
    if has_channel == has_users:
        raise SlackAPIError("invalid_arguments")
    return_im = parse_slack_bool(params.get("return_im"))
    user_id = str(caller["user_id"])

    if has_channel:
        row = _channel_param(conn, params)
        if not _is_dm(row):
            raise SlackAPIError("method_not_supported_for_channel_type")
        _require_access(conn, row, user_id)
        return _open_reply(conn, row, user_id, return_im=return_im, already_open=True)

    users = parse_user_ids(params.get("users"))
    if len(users) > SLACK_MAX_OPEN_USERS:
        raise SlackAPIError("too_many_users")
    team_id = str(caller["team_id"])
    placeholders = ", ".join("?" for _ in users)
    deleted = {
        str(row["id"]): bool(row["deleted"])
        for row in conn.execute(
            f"SELECT id, deleted FROM slack_users WHERE team_id = ? AND id IN ({placeholders})",
            (team_id, *users),
        ).fetchall()
    }
    for member in users:
        if member not in deleted:
            raise SlackAPIError("user_not_found")
        if deleted[member]:
            raise SlackAPIError("user_disabled")

    participants = sorted({*users, user_id})
    is_mpim = len(participants) > 2
    existing = _find_dm(conn, team_id, participants, is_mpim=is_mpim)
    if existing is not None:
        return _open_reply(conn, existing, user_id, return_im=return_im, already_open=True)
    if parse_slack_bool(params.get("prevent_creation")):
        raise SlackAPIError("channel_not_found")

    kind = "mpdm" if is_mpim else "dm"
    channel_id = _new_channel_id(conn, "G" if is_mpim else "D", team_id=team_id, dm_kind=kind)
    now = int(time.time())
    conn.execute(
        """
        INSERT INTO slack_channels
            (id, team_id, name, is_channel, is_private, is_im, is_mpim, creator, created_at)
        VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?)
        """,
        (
            channel_id,
            team_id,
            f"{kind}-{channel_id.lower()}",
            int(is_mpim),
            int(not is_mpim),
            int(is_mpim),
            user_id,
            now,
        ),
    )
    conn.executemany(
        "INSERT INTO slack_channel_members (channel_id, user_id, joined_at) VALUES (?, ?, ?)",
        [(channel_id, member, now) for member in participants],
    )
    row = _get_channel(conn, channel_id)
    return _open_reply(conn, row, user_id, return_im=return_im, already_open=False)


def _conversation_history(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    row = _visible_channel(conn, params, caller)
    # Thread replies stay out of the channel history, as in Slack.
    rows = conn.execute(
        """
        SELECT * FROM slack_messages
        WHERE channel_id = ? AND (thread_ts IS NULL OR thread_ts = ts)
        """,
        (row["id"],),
    ).fetchall()
    return _page_messages(conn, rows, params, newest_first=True)


def _conversation_replies(
    conn: sqlite3.Connection, params: Mapping[str, Any], caller: Mapping[str, Any]
) -> dict[str, Any]:
    channel_id = str(_visible_channel(conn, params, caller)["id"])
    anchor = _get_message(conn, channel_id, _require_str(params, "ts"))
    if anchor is None:
        raise SlackAPIError("thread_not_found")
    # The ts of any reply also finds the whole thread.
    parent_ts = str(anchor["thread_ts"] or anchor["ts"])
    rows = conn.execute(
        "SELECT * FROM slack_messages WHERE channel_id = ? AND (ts = ? OR thread_ts = ?)",
        (channel_id, parent_ts, parent_ts),
    ).fetchall()
    return _page_messages(conn, rows, params, newest_first=False)


_CONVERSATION_METHODS: dict[str, tuple[ConversationHandler, tuple[str, ...]]] = {
    "conversations.list": (_list_conversations, _READ_VERBS),
    "conversations.info": (_conversation_info, _READ_VERBS),
    "conversations.create": (_create_conversation, _WRITE_VERBS),
    "conversations.archive": (_archive_conversation, _WRITE_VERBS),
    "conversations.join": (_join_conversation, _WRITE_VERBS),
    "conversations.leave": (_leave_conversation, _WRITE_VERBS),
    "conversations.members": (_conversation_members, _READ_VERBS),
    "conversations.open": (_open_conversation, _WRITE_VERBS),
    "conversations.history": (_conversation_history, _READ_VERBS),
    "conversations.replies": (_conversation_replies, _READ_VERBS),
}


class SlackTwin(BaseTwin):
    """SQLite-backed Slack Web API twin plugin scaffold."""

    @property
    def meta(self) -> TwinMeta:
        return TwinMeta(
            name="slack",
            version="0.1.0",
            mount_prefix="/slack",
            tables=SLACK_TABLES,
            description="Isolated SQLite-backed Slack Web API and MCP twin.",
            tags=("slack", "messaging", "chat"),
        )

    def schema_sql(self) -> str:
        return _SCHEMA_PATH.read_text(encoding="utf-8")

    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        for ws in fixture.get("workspaces", ()):
            conn.execute(
                """
                INSERT OR REPLACE INTO slack_workspaces
                    (id, name, domain, enterprise_id, url, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    ws["id"],
                    ws["name"],
                    ws["domain"],
                    ws.get("enterprise_id"),
                    ws.get("url", ""),
                    int(ws.get("created_at", 0)),
                ),
            )

        for user in fixture.get("users", ()):
            conn.execute(
                """
                INSERT OR REPLACE INTO slack_users
                    (id, team_id, name, real_name, display_name, email, is_bot, is_admin,
                     is_owner, deleted, title, status_text, status_emoji, tz, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user["id"],
                    user["team_id"],
                    user["name"],
                    user["real_name"],
                    user.get("display_name", ""),
                    user.get("email"),
                    int(bool(user.get("is_bot", False))),
                    int(bool(user.get("is_admin", False))),
                    int(bool(user.get("is_owner", False))),
                    int(bool(user.get("deleted", False))),
                    user.get("title", ""),
                    user.get("status_text", ""),
                    user.get("status_emoji", ""),
                    user.get("tz", "UTC"),
                    int(user.get("updated_at", 0)),
                ),
            )

        for channel in fixture.get("channels", ()):
            conn.execute(
                """
                INSERT OR REPLACE INTO slack_channels
                    (id, team_id, name, is_channel, is_private, is_archived, is_general,
                     is_im, is_mpim, creator, topic, purpose, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    channel["id"],
                    channel["team_id"],
                    channel["name"],
                    int(bool(channel.get("is_channel", True))),
                    int(bool(channel.get("is_private", False))),
                    int(bool(channel.get("is_archived", False))),
                    int(bool(channel.get("is_general", False))),
                    int(bool(channel.get("is_im", False))),
                    int(bool(channel.get("is_mpim", False))),
                    channel.get("creator"),
                    channel.get("topic", ""),
                    channel.get("purpose", ""),
                    int(channel.get("created_at", 0)),
                ),
            )

        for member in fixture.get("channel_members", ()):
            conn.execute(
                """
                INSERT OR REPLACE INTO slack_channel_members (channel_id, user_id, joined_at)
                VALUES (?, ?, ?)
                """,
                (
                    member["channel_id"],
                    member["user_id"],
                    int(member.get("joined_at", 0)),
                ),
            )

        for message in fixture.get("messages", ()):
            conn.execute(
                """
                INSERT OR REPLACE INTO slack_messages
                    (channel_id, ts, user_id, text, thread_ts, subtype,
                     blocks_json, attachments_json, metadata_json, edited_ts, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message["channel_id"],
                    message["ts"],
                    message.get("user_id"),
                    message.get("text", ""),
                    message.get("thread_ts"),
                    message.get("subtype"),
                    _dump_json_field(message.get("blocks_json"), "[]"),
                    _dump_json_field(message.get("attachments_json"), "[]"),
                    _dump_json_field(message.get("metadata_json"), "{}"),
                    message.get("edited_ts"),
                    int(message.get("created_at", 0)),
                ),
            )

        for reaction in fixture.get("reactions", ()):
            conn.execute(
                """
                INSERT OR REPLACE INTO slack_reactions
                    (channel_id, message_ts, user_id, name, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    reaction["channel_id"],
                    reaction["message_ts"],
                    reaction["user_id"],
                    reaction["name"],
                    int(reaction.get("created_at", 0)),
                ),
            )

        for pin in fixture.get("pins", ()):
            conn.execute(
                """
                INSERT OR REPLACE INTO slack_pins (channel_id, message_ts, created_by, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    pin["channel_id"],
                    pin["message_ts"],
                    pin["created_by"],
                    int(pin.get("created_at", 0)),
                ),
            )

        for file_row in fixture.get("files", ()):
            conn.execute(
                """
                INSERT OR REPLACE INTO slack_files
                    (id, team_id, user_id, channel_id, name, title,
                     mimetype, filetype, size_bytes, url_private, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    file_row["id"],
                    file_row["team_id"],
                    file_row.get("user_id"),
                    file_row.get("channel_id"),
                    file_row["name"],
                    file_row.get("title", ""),
                    file_row.get("mimetype", "application/octet-stream"),
                    file_row.get("filetype", ""),
                    int(file_row.get("size_bytes", 0)),
                    file_row.get("url_private", ""),
                    int(file_row.get("created_at", 0)),
                ),
            )

    def authenticate_request(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
    ) -> tuple[int, dict[str, Any]] | None:
        try:
            validate_bearer_token(headers)
        except SlackAPIError as exc:
            return (exc.status_code, exc.to_payload())
        return None

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        router = APIRouter(tags=["slack"])

        @router.post("/api/api.test")
        async def api_test(request: Request) -> JSONResponse:
            raw = await request.body()
            try:
                args = parse_slack_params(
                    method=request.method,
                    content_type=request.headers.get("content-type", ""),
                    raw_body=raw,
                    query_params=request.query_params,
                )
            except SlackAPIError as exc:
                return JSONResponse(exc.to_payload())
            error = args.get("error")
            if isinstance(error, str) and error:
                return JSONResponse(slack_error(error, args=args))
            return JSONResponse(slack_ok(args=args))

        @router.post("/api/auth.test")
        async def auth_test() -> JSONResponse:
            conn = get_conn()
            identity = _fetch_default_identity(conn)
            if identity is None:
                return JSONResponse(slack_error("invalid_auth"))
            return JSONResponse(identity)

        def add_chat_route(
            method: str,
            handler: Callable[[sqlite3.Connection, Mapping[str, Any]], dict[str, Any]],
        ) -> None:
            async def chat_route(request: Request) -> JSONResponse:
                raw = await request.body()
                conn = get_conn()
                try:
                    validate_bearer_token(request.headers)
                    params = parse_slack_params(
                        method=request.method,
                        content_type=request.headers.get("content-type", ""),
                        raw_body=raw,
                        query_params=request.query_params,
                    )
                    payload = handler(conn, params)
                except SlackAPIError as exc:
                    conn.rollback()
                    return JSONResponse(exc.to_payload(), status_code=exc.status_code)
                conn.commit()
                return JSONResponse(payload)

            router.add_api_route(f"/api/{method}", chat_route, methods=["POST"], name=method)

        for method, handler in _CHAT_METHODS.items():
            add_chat_route(method, handler)

        def add_conversation_route(
            method: str, handler: ConversationHandler, verbs: tuple[str, ...]
        ) -> None:
            async def conversation_route(request: Request) -> JSONResponse:
                raw = await request.body()
                conn = get_conn()
                try:
                    token = validate_bearer_token(request.headers)
                    params = parse_slack_params(
                        method=request.method,
                        content_type=request.headers.get("content-type", ""),
                        raw_body=raw,
                        query_params=request.query_params,
                    )
                    payload = handler(conn, params, _caller_identity(conn, token))
                except SlackAPIError as exc:
                    conn.rollback()
                    return JSONResponse(exc.to_payload(), status_code=exc.status_code)
                conn.commit()
                return JSONResponse(payload)

            # One route per verb keeps each OpenAPI operation ID unique.
            for verb in verbs:
                router.add_api_route(
                    f"/api/{method}", conversation_route, methods=[verb], name=method
                )

        for method, (handler, verbs) in _CONVERSATION_METHODS.items():
            add_conversation_route(method, handler, verbs)

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        async def handle_list_channels(
            conn: sqlite3.Connection,
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            exclude_archived = bool(arguments.get("exclude_archived", False))
            return _list_channels(conn, exclude_archived=exclude_archived)

        return [
            MCPToolSpec(
                name="slack_list_channels",
                description="List Slack channels stored in the twin SQLite database.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "exclude_archived": {
                            "type": "boolean",
                            "description": "When true, omit archived channels.",
                        }
                    },
                    "additionalProperties": False,
                },
                handler=handle_list_channels,
                mutates_state=False,
            )
        ]


def create_twin() -> SlackTwin:
    """Factory used by VeriTwin's plugin registry."""
    return SlackTwin()


__all__ = ["SLACK_TABLES", "SlackTwin", "create_twin"]
