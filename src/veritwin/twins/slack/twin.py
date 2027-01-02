"""Isolated Slack SaaS twin plugin backed by SQLite."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.twins.slack.models import (
    SlackAPIError,
    generate_slack_ts,
    paginate_items,
    parse_json_list,
    parse_slack_params,
    serialize_channel_row,
    serialize_message_row,
    slack_error,
    slack_ok,
    validate_bearer_token,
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


def _parse_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off", ""}:
            return False
    return default


def _optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _fetch_default_identity(conn: sqlite3.Connection) -> dict[str, Any] | None:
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


def _resolve_default_user_id(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        """
        SELECT id FROM slack_users
        WHERE deleted = 0
        ORDER BY is_bot DESC, id ASC
        LIMIT 1
        """
    ).fetchone()
    return str(row["id"]) if row is not None else None


def _channel_exists(conn: sqlite3.Connection, channel_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM slack_channels WHERE id = ? LIMIT 1",
        (channel_id,),
    ).fetchone()
    return row is not None


def _user_exists(conn: sqlite3.Connection, user_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM slack_users WHERE id = ? LIMIT 1",
        (user_id,),
    ).fetchone()
    return row is not None


def _attach_reactions(
    conn: sqlite3.Connection,
    channel_id: str,
    message: dict[str, Any],
) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT name, user_id
        FROM slack_reactions
        WHERE channel_id = ? AND message_ts = ?
        ORDER BY created_at ASC, name ASC, user_id ASC
        """,
        (channel_id, message["ts"]),
    ).fetchall()
    if not rows:
        return message
    grouped: dict[str, list[str]] = {}
    for row in rows:
        grouped.setdefault(str(row["name"]), []).append(str(row["user_id"]))
    enriched = dict(message)
    enriched["reactions"] = [
        {"name": name, "users": users, "count": len(users)} for name, users in grouped.items()
    ]
    return enriched


def _list_channels(
    conn: sqlite3.Connection,
    *,
    exclude_archived: bool = False,
    types: str | None = None,
    cursor: str | None = None,
    limit: int | str | None = None,
) -> dict[str, Any]:
    clauses: list[str] = []
    if exclude_archived:
        clauses.append("is_archived = 0")

    if types:
        requested = {t.strip() for t in types.split(",") if t.strip()}
        type_predicates: list[str] = []
        if "public_channel" in requested:
            type_predicates.append("(is_channel = 1 AND is_private = 0)")
        if "private_channel" in requested:
            type_predicates.append("(is_channel = 1 AND is_private = 1)")
        if "im" in requested:
            type_predicates.append("is_im = 1")
        if "mpim" in requested:
            type_predicates.append("is_mpim = 1")
        valid_types = {"public_channel", "private_channel", "im", "mpim"}
        if not type_predicates or not requested <= valid_types:
            return slack_error("invalid_types")
        clauses.append("(" + " OR ".join(type_predicates) + ")")

    sql = "SELECT * FROM slack_channels"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id ASC"
    rows = conn.execute(sql).fetchall()
    serialized = [serialize_channel_row(row) for row in rows]
    page, response_metadata = paginate_items(serialized, cursor=cursor, limit=limit)
    return slack_ok(channels=page, response_metadata=response_metadata)


def _get_history(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    cursor: str | None = None,
    limit: int | str | None = None,
    oldest: str | None = None,
    latest: str | None = None,
) -> dict[str, Any]:
    if not channel or not _channel_exists(conn, channel):
        return slack_error("channel_not_found")

    clauses = ["channel_id = ?", "(thread_ts IS NULL OR thread_ts = ts)"]
    params: list[Any] = [channel]
    if oldest is not None:
        clauses.append("CAST(ts AS REAL) >= CAST(? AS REAL)")
        params.append(oldest)
    if latest is not None:
        clauses.append("CAST(ts AS REAL) <= CAST(? AS REAL)")
        params.append(latest)

    sql = (
        "SELECT * FROM slack_messages WHERE "
        + " AND ".join(clauses)
        + " ORDER BY CAST(ts AS REAL) DESC, ts DESC"
    )
    rows = conn.execute(sql, params).fetchall()
    messages = [_attach_reactions(conn, channel, serialize_message_row(row)) for row in rows]
    page, response_metadata = paginate_items(messages, cursor=cursor, limit=limit)
    return slack_ok(
        messages=page,
        has_more=bool(response_metadata["next_cursor"]),
        response_metadata=response_metadata,
    )


def _get_replies(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    ts: str | None,
    cursor: str | None = None,
    limit: int | str | None = None,
) -> dict[str, Any]:
    if not channel or not _channel_exists(conn, channel):
        return slack_error("channel_not_found")
    if not ts:
        return slack_error("thread_not_found")

    parent = conn.execute(
        "SELECT 1 FROM slack_messages WHERE channel_id = ? AND ts = ? LIMIT 1",
        (channel, ts),
    ).fetchone()
    if parent is None:
        return slack_error("thread_not_found")

    rows = conn.execute(
        """
        SELECT * FROM slack_messages
        WHERE channel_id = ? AND (ts = ? OR thread_ts = ?)
        ORDER BY CAST(ts AS REAL) ASC, ts ASC
        """,
        (channel, ts, ts),
    ).fetchall()
    messages = [_attach_reactions(conn, channel, serialize_message_row(row)) for row in rows]
    page, response_metadata = paginate_items(messages, cursor=cursor, limit=limit)
    return slack_ok(
        messages=page,
        has_more=bool(response_metadata["next_cursor"]),
        response_metadata=response_metadata,
    )


def _add_reaction(
    conn: sqlite3.Connection,
    *,
    channel: str | None,
    timestamp: str | None,
    name: str | None,
    user_id: str | None = None,
) -> dict[str, Any]:
    if not channel or not _channel_exists(conn, channel):
        return slack_error("channel_not_found")
    if not timestamp:
        return slack_error("message_not_found")
    if not name or not name.strip():
        return slack_error("invalid_name")

    msg = conn.execute(
        "SELECT 1 FROM slack_messages WHERE channel_id = ? AND ts = ? LIMIT 1",
        (channel, timestamp),
    ).fetchone()
    if msg is None:
        return slack_error("message_not_found")

    resolved_user = user_id or _resolve_default_user_id(conn)
    if resolved_user is None or (user_id and not _user_exists(conn, user_id)):
        return slack_error("user_not_found")

    emoji_name = name.strip().strip(":").strip()
    if not emoji_name:
        return slack_error("invalid_name")
    existing = conn.execute(
        """
        SELECT 1 FROM slack_reactions
        WHERE channel_id = ? AND message_ts = ? AND user_id = ? AND name = ?
        LIMIT 1
        """,
        (channel, timestamp, resolved_user, emoji_name),
    ).fetchone()
    if existing is not None:
        return slack_error("already_reacted")

    created_at = int(float(generate_slack_ts()))
    conn.execute(
        """
        INSERT INTO slack_reactions (channel_id, message_ts, user_id, name, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (channel, timestamp, resolved_user, emoji_name, created_at),
    )
    conn.commit()
    return slack_ok()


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


def _serialize_message(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """Serialize a message, with ``reply_count`` and ``latest_reply`` when it has replies.

    Both are read from the replies themselves, so posting, deleting and restoring a
    snapshot cannot leave them out of date.
    """
    message = serialize_message_row(row)
    replies = conn.execute(
        """
        SELECT ts AS latest_reply, COUNT(*) OVER () AS reply_count
        FROM slack_messages
        WHERE channel_id = ? AND thread_ts = ? AND ts != ?
        ORDER BY CAST(ts AS REAL) DESC, ts DESC
        LIMIT 1
        """,
        (row["channel_id"], row["ts"], row["ts"]),
    ).fetchone()
    if replies is not None:
        message["thread_ts"] = str(row["ts"])
        message["reply_count"] = int(replies["reply_count"])
        message["latest_reply"] = str(replies["latest_reply"])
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


def _post_message(
    conn: sqlite3.Connection,
    params: Mapping[str, Any],
    *,
    user_id: str | None = None,
) -> dict[str, Any]:
    channel = _resolve_open_channel(conn, params)
    channel_id = str(channel["id"])
    content = _message_content(params)
    _require_content(content)
    thread_ts = _resolve_thread(conn, channel_id, params)
    if user_id is not None:
        if not _user_exists(conn, user_id):
            raise SlackAPIError("user_not_found")
        author: str | None = user_id
    else:
        identity = _fetch_default_identity(conn)
        author = str(identity["user_id"]) if identity else None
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
            author,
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
                    (id, team_id, user_id, channel_id, name, title, mimetype, filetype,
                     size_bytes, url_private, created_at)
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

        async def _read_params(request: Request) -> dict[str, Any]:
            raw = await request.body()
            return parse_slack_params(
                method=request.method,
                content_type=request.headers.get("content-type", ""),
                raw_body=raw,
                query_params=request.query_params,
            )

        @router.post("/api/api.test")
        async def api_test(request: Request) -> JSONResponse:
            try:
                args = await _read_params(request)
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
                    return JSONResponse(exc.to_payload(), status_code=exc.status_code)
                conn.commit()
                return JSONResponse(payload)

            router.add_api_route(f"/api/{method}", chat_route, methods=["POST"], name=method)

        for method, handler in _CHAT_METHODS.items():
            add_chat_route(method, handler)

        @router.post("/api/conversations.list")
        @router.get("/api/conversations.list", include_in_schema=False)
        async def conversations_list(request: Request) -> JSONResponse:
            try:
                validate_bearer_token(request.headers)
                args = await _read_params(request)
                payload = _list_channels(
                    get_conn(),
                    exclude_archived=_parse_bool(args.get("exclude_archived"), default=False),
                    types=_optional_str(args.get("types")),
                    cursor=_optional_str(args.get("cursor")),
                    limit=args.get("limit"),
                )
            except SlackAPIError as exc:
                return JSONResponse(exc.to_payload(), status_code=exc.status_code)
            return JSONResponse(payload)

        @router.post("/api/conversations.history")
        @router.get("/api/conversations.history", include_in_schema=False)
        async def conversations_history(request: Request) -> JSONResponse:
            try:
                validate_bearer_token(request.headers)
                args = await _read_params(request)
                payload = _get_history(
                    get_conn(),
                    channel=_optional_str(args.get("channel")),
                    cursor=_optional_str(args.get("cursor")),
                    limit=args.get("limit"),
                    oldest=_optional_str(args.get("oldest")),
                    latest=_optional_str(args.get("latest")),
                )
            except SlackAPIError as exc:
                return JSONResponse(exc.to_payload(), status_code=exc.status_code)
            return JSONResponse(payload)

        @router.post("/api/conversations.replies")
        @router.get("/api/conversations.replies", include_in_schema=False)
        async def conversations_replies(request: Request) -> JSONResponse:
            try:
                validate_bearer_token(request.headers)
                args = await _read_params(request)
                payload = _get_replies(
                    get_conn(),
                    channel=_optional_str(args.get("channel")),
                    ts=_optional_str(args.get("ts")),
                    cursor=_optional_str(args.get("cursor")),
                    limit=args.get("limit"),
                )
            except SlackAPIError as exc:
                return JSONResponse(exc.to_payload(), status_code=exc.status_code)
            return JSONResponse(payload)

        @router.post("/api/reactions.add")
        async def reactions_add(request: Request) -> JSONResponse:
            try:
                validate_bearer_token(request.headers)
                args = await _read_params(request)
                payload = _add_reaction(
                    get_conn(),
                    channel=_optional_str(args.get("channel")),
                    timestamp=_optional_str(args.get("timestamp")),
                    name=_optional_str(args.get("name")),
                    user_id=_optional_str(args.get("user") or args.get("user_id")),
                )
            except SlackAPIError as exc:
                return JSONResponse(exc.to_payload(), status_code=exc.status_code)
            return JSONResponse(payload)

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        async def handle_list_channels(
            conn: sqlite3.Connection,
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return _list_channels(
                conn,
                exclude_archived=_parse_bool(arguments.get("exclude_archived"), default=False),
                types=_optional_str(arguments.get("types")),
                cursor=_optional_str(arguments.get("cursor")),
                limit=arguments.get("limit"),
            )

        def post_from_mcp(
            conn: sqlite3.Connection,
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            try:
                payload = _post_message(
                    conn,
                    arguments,
                    user_id=_optional_str(arguments.get("user_id")),
                )
            except SlackAPIError as exc:
                return exc.to_payload()
            conn.commit()
            return payload

        async def handle_post_message(
            conn: sqlite3.Connection,
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return post_from_mcp(conn, arguments)

        async def handle_get_history(
            conn: sqlite3.Connection,
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return _get_history(
                conn,
                channel=_optional_str(arguments.get("channel")),
                cursor=_optional_str(arguments.get("cursor")),
                limit=arguments.get("limit"),
                oldest=_optional_str(arguments.get("oldest")),
                latest=_optional_str(arguments.get("latest")),
            )

        async def handle_reply_thread(
            conn: sqlite3.Connection,
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            if _optional_str(arguments.get("thread_ts")) is None:
                return slack_error("thread_not_found")
            return post_from_mcp(conn, arguments)

        async def handle_add_reaction(
            conn: sqlite3.Connection,
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return _add_reaction(
                conn,
                channel=_optional_str(arguments.get("channel")),
                timestamp=_optional_str(arguments.get("timestamp")),
                name=_optional_str(arguments.get("name")),
                user_id=_optional_str(arguments.get("user_id")),
            )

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
                        },
                        "types": {
                            "type": "string",
                            "description": "Comma-separated channel types to include.",
                        },
                        "cursor": {
                            "type": "string",
                            "description": "Pagination cursor from a previous response.",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of channels to return.",
                        },
                    },
                    "additionalProperties": False,
                },
                handler=handle_list_channels,
                mutates_state=False,
            ),
            MCPToolSpec(
                name="slack_post_message",
                description="Post a message to a Slack channel in the twin SQLite database.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel": {
                            "type": "string",
                            "description": "Target Slack channel ID.",
                        },
                        "text": {
                            "type": "string",
                            "description": "Message text to post.",
                        },
                        "thread_ts": {
                            "type": "string",
                            "description": "Optional parent message timestamp for a thread reply.",
                        },
                        "user_id": {
                            "type": "string",
                            "description": "Optional Slack user ID authoring the message.",
                        },
                        "blocks": {
                            "type": "array",
                            "description": "Optional Block Kit layout blocks.",
                        },
                        "attachments": {
                            "type": "array",
                            "description": "Optional legacy message attachments.",
                        },
                    },
                    "required": ["channel", "text"],
                    "additionalProperties": False,
                },
                handler=handle_post_message,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="slack_get_history",
                description="Fetch message history for a Slack channel from SQLite.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel": {
                            "type": "string",
                            "description": "Target Slack channel ID.",
                        },
                        "cursor": {
                            "type": "string",
                            "description": "Pagination cursor from a previous response.",
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of messages to return.",
                        },
                        "oldest": {
                            "type": "string",
                            "description": "Start of time range (inclusive Slack ts).",
                        },
                        "latest": {
                            "type": "string",
                            "description": "End of time range (inclusive Slack ts).",
                        },
                    },
                    "required": ["channel"],
                    "additionalProperties": False,
                },
                handler=handle_get_history,
                mutates_state=False,
            ),
            MCPToolSpec(
                name="slack_reply_thread",
                description="Reply to an existing Slack message thread in SQLite.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel": {
                            "type": "string",
                            "description": "Target Slack channel ID.",
                        },
                        "thread_ts": {
                            "type": "string",
                            "description": "Timestamp of the parent thread message.",
                        },
                        "text": {
                            "type": "string",
                            "description": "Reply text.",
                        },
                        "user_id": {
                            "type": "string",
                            "description": "Optional Slack user ID authoring the reply.",
                        },
                        "blocks": {
                            "type": "array",
                            "description": "Optional Block Kit layout blocks.",
                        },
                        "attachments": {
                            "type": "array",
                            "description": "Optional legacy message attachments.",
                        },
                    },
                    "required": ["channel", "thread_ts", "text"],
                    "additionalProperties": False,
                },
                handler=handle_reply_thread,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="slack_add_reaction",
                description="Add an emoji reaction to a Slack message in SQLite.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "channel": {
                            "type": "string",
                            "description": "Target Slack channel ID.",
                        },
                        "timestamp": {
                            "type": "string",
                            "description": "Timestamp of the target message.",
                        },
                        "name": {
                            "type": "string",
                            "description": "Emoji reaction name (without colons).",
                        },
                        "user_id": {
                            "type": "string",
                            "description": "Optional Slack user ID adding the reaction.",
                        },
                    },
                    "required": ["channel", "timestamp", "name"],
                    "additionalProperties": False,
                },
                handler=handle_add_reaction,
                mutates_state=True,
            ),
        ]


def create_twin() -> SlackTwin:
    """Factory used by VeriTwin's plugin registry."""
    return SlackTwin()


__all__ = ["SLACK_TABLES", "SlackTwin", "create_twin"]
