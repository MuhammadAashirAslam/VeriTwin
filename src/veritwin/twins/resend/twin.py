"""Stateful Resend SaaS twin implementation."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.twins.resend.models import (
    generate_resend_id,
    hash_api_key,
    serialize_audience,
    serialize_contact,
    serialize_domain,
    serialize_email,
)

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")

RESEND_TABLES: tuple[str, ...] = (
    "resend_api_keys",
    "resend_domains",
    "resend_audiences",
    "resend_contacts",
    "resend_emails",
    "resend_idempotency_keys",
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_api_key_fields(api_key: dict[str, Any]) -> tuple[str, str]:
    """Return ``(key_prefix, key_hash)`` ensuring raw tokens are never stored."""
    raw_token = api_key.get("token") or api_key.get("key")
    if isinstance(raw_token, str) and raw_token:
        prefix = str(api_key.get("key_prefix") or raw_token[:8])
        return prefix, hash_api_key(raw_token)
    key_hash = api_key.get("key_hash")
    if isinstance(key_hash, str) and key_hash:
        prefix = str(api_key.get("key_prefix") or "re_")
        return prefix, key_hash
    raise ValueError("Resend API key fixture entries must provide 'token' or 'key_hash'.")


def _list_domains(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute("SELECT * FROM resend_domains ORDER BY created_at DESC, id ASC").fetchall()
    return {"object": "list", "data": [serialize_domain(row) for row in rows]}


def _list_audiences(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM resend_audiences ORDER BY created_at DESC, id ASC"
    ).fetchall()
    return {"object": "list", "data": [serialize_audience(row) for row in rows]}


def _list_contacts(conn: sqlite3.Connection, audience_id: str | None = None) -> dict[str, Any]:
    if audience_id is not None:
        rows = conn.execute(
            "SELECT * FROM resend_contacts WHERE audience_id = ? ORDER BY created_at DESC, id ASC",
            (audience_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM resend_contacts ORDER BY created_at DESC, id ASC"
        ).fetchall()
    return {"object": "list", "data": [serialize_contact(row) for row in rows]}


def _list_emails(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute("SELECT * FROM resend_emails ORDER BY created_at DESC, id ASC").fetchall()
    return {"object": "list", "data": [serialize_email(row) for row in rows]}


def _error_response(status_code: int, name: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"statusCode": status_code, "name": name, "message": message},
    )


def _authorize_email_request(request: Request, conn: sqlite3.Connection) -> JSONResponse | None:
    authorization = request.headers.get("authorization")
    if not authorization:
        return _error_response(401, "missing_api_key", "API key is required.")

    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.startswith("re_"):
        return _error_response(401, "invalid_api_key", "Invalid API key.")

    row = conn.execute(
        "SELECT id FROM resend_api_keys WHERE key_hash = ?",
        (hash_api_key(token),),
    ).fetchone()
    if row is None:
        return _error_response(401, "invalid_api_key", "Invalid API key.")
    return None


def _validated_idempotency_key(request: Request) -> tuple[str | None, JSONResponse | None]:
    key = request.headers.get("idempotency-key")
    if key is None:
        return None, None
    if not key.strip() or len(key) > 256:
        return None, _error_response(
            400,
            "invalid_idempotency_key",
            "Idempotency-Key must be non-empty and at most 256 characters.",
        )
    return key.strip(), None


def _valid_email(value: Any, *, allow_display_name: bool = False) -> bool:
    if not isinstance(value, str):
        return False

    email = value
    if "<" in value or ">" in value:
        if not allow_display_name:
            return False
        match = re.fullmatch(r"\s*(?P<name>[^<>\r\n]+?)\s*<(?P<email>[^<>]+)>\s*", value)
        if match is None or not match.group("name").strip():
            return False
        email = match.group("email").strip()

    return re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", email) is not None


def _normalize_email_payload(payload: Any) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    if not isinstance(payload, dict):
        return None, _error_response(422, "validation_error", "Email request must be an object.")

    sender = payload.get("from")
    recipients = payload.get("to")
    if not _valid_email(sender, allow_display_name=True):
        return None, _error_response(422, "validation_error", "A valid from address is required.")
    if isinstance(recipients, str):
        recipients = [recipients]
    if (
        not isinstance(recipients, list)
        or not recipients
        or any(not _valid_email(recipient) for recipient in recipients)
    ):
        return None, _error_response(422, "validation_error", "A valid to address is required.")

    subject = payload.get("subject")
    if not isinstance(subject, str) or not subject.strip():
        return None, _error_response(422, "validation_error", "A subject is required.")
    html = payload.get("html")
    text = payload.get("text")
    if not ((isinstance(html, str) and html) or (isinstance(text, str) and text)):
        return None, _error_response(
            422,
            "validation_error",
            "At least one of html or text is required.",
        )

    for field in ("cc", "bcc", "reply_to"):
        value = payload.get(field, [])
        if isinstance(value, str):
            value = [value]
        allow_display_name = field == "reply_to"
        if not isinstance(value, list) or any(
            not _valid_email(item, allow_display_name=allow_display_name) for item in value
        ):
            return None, _error_response(422, "validation_error", f"Invalid {field} addresses.")
        payload[field] = value

    scheduled_at = payload.get("scheduled_at")
    status = "sent"
    if scheduled_at is not None:
        if not isinstance(scheduled_at, str):
            return None, _error_response(422, "validation_error", "scheduled_at must be a date.")
        try:
            scheduled_time = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
        except ValueError:
            return None, _error_response(422, "validation_error", "scheduled_at must be a date.")
        if scheduled_time.tzinfo is None or scheduled_time <= datetime.now(UTC):
            return None, _error_response(
                422,
                "validation_error",
                "scheduled_at must be a future date with a timezone.",
            )
        status = "scheduled"

    normalized = {
        "from": sender,
        "to": recipients,
        "cc": payload.get("cc", []),
        "bcc": payload.get("bcc", []),
        "reply_to": payload.get("reply_to", []),
        "subject": subject,
        "html": html,
        "text": text,
        "tags": payload.get("tags", []),
        "headers": payload.get("headers", {}),
        "scheduled_at": scheduled_at,
        "status": status,
    }
    if not isinstance(normalized["tags"], list) or not isinstance(normalized["headers"], dict):
        return None, _error_response(422, "validation_error", "Invalid tags or headers.")
    return normalized, None


def _request_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hash_api_key(encoded.decode("utf-8"))


def _lookup_idempotency(
    conn: sqlite3.Connection,
    key: str | None,
    method: str,
    path: str,
    payload: dict[str, Any],
) -> JSONResponse | None:
    if not key:
        return None
    row = conn.execute(
        "SELECT method, path, request_hash, status_code, response_json, created_at "
        "FROM resend_idempotency_keys WHERE idempotency_key = ?",
        (key,),
    ).fetchone()
    if row is None:
        return None

    try:
        created_at = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
    except ValueError:
        created_at = datetime.min.replace(tzinfo=UTC)
    if datetime.now(UTC) - created_at > timedelta(hours=24):
        conn.execute("DELETE FROM resend_idempotency_keys WHERE idempotency_key = ?", (key,))
        conn.commit()
        return None

    if (
        str(row["method"]).upper() != method.upper()
        or str(row["path"]) != path
        or str(row["request_hash"]) != _request_hash(payload)
    ):
        return _error_response(
            409,
            "invalid_idempotent_request",
            "This Idempotency-Key was already used with a different request.",
        )
    return JSONResponse(
        status_code=int(row["status_code"]),
        content=json.loads(str(row["response_json"])),
    )


def _store_idempotency(
    conn: sqlite3.Connection,
    key: str | None,
    method: str,
    path: str,
    payload: dict[str, Any],
    response: dict[str, Any],
    status_code: int = 200,
) -> None:
    if not key:
        return
    conn.execute(
        "INSERT OR REPLACE INTO resend_idempotency_keys "
        "(idempotency_key, method, path, request_hash, status_code, response_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            key,
            method.upper(),
            path,
            _request_hash(payload),
            status_code,
            json.dumps(response, separators=(",", ":")),
            _utc_now_iso(),
        ),
    )


def _insert_email(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    email_id = generate_resend_id("em")
    created_at = _utc_now_iso()
    status = str(payload["status"])
    conn.execute(
        "INSERT INTO resend_emails "
        "(id, from_email, to_json, cc_json, bcc_json, reply_to_json, subject, html, text, "
        "tags_json, headers_json, status, domain_id, created_at, last_event, scheduled_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            email_id,
            payload["from"],
            json.dumps(payload["to"]),
            json.dumps(payload["cc"]),
            json.dumps(payload["bcc"]),
            json.dumps(payload["reply_to"]),
            payload["subject"],
            payload["html"],
            payload["text"],
            json.dumps(payload["tags"]),
            json.dumps(payload["headers"]),
            status,
            None,
            created_at,
            status,
            payload["scheduled_at"],
        ),
    )
    row = conn.execute("SELECT * FROM resend_emails WHERE id = ?", (email_id,)).fetchone()
    assert row is not None
    return serialize_email(row)


class ResendTwin(BaseTwin):
    """Stateful Resend REST and MCP twin backed by isolated SQLite tables."""

    @property
    def meta(self) -> TwinMeta:
        return TwinMeta(
            name="resend",
            version="2026-01",
            mount_prefix="/resend",
            tables=RESEND_TABLES,
            description="Stateful Resend Email twin (REST + MCP).",
            tags=("email", "notifications", "saas"),
        )

    def schema_sql(self) -> str:
        return _SCHEMA_PATH.read_text(encoding="utf-8")

    def initialize(
        self,
        conn: sqlite3.Connection,
        fixture: dict[str, Any] | None = None,
    ) -> None:
        super().initialize(conn)
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(resend_emails)")}
        if "scheduled_at" not in columns:
            conn.execute("ALTER TABLE resend_emails ADD COLUMN scheduled_at TEXT")
            conn.commit()
        if fixture is not None:
            self.seed(conn, fixture)
            conn.commit()

    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        now = _utc_now_iso()

        for domain in fixture.get("domains", []):
            conn.execute(
                "INSERT INTO resend_domains "
                "(id, name, status, region, created_at, verified_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    domain["id"],
                    domain["name"],
                    domain.get("status", "not_started"),
                    domain.get("region", "us-east-1"),
                    domain.get("created_at", now),
                    domain.get("verified_at"),
                ),
            )

        for api_key in fixture.get("api_keys", []):
            key_prefix, key_hash = _extract_api_key_fields(api_key)
            conn.execute(
                "INSERT INTO resend_api_keys "
                "(id, name, key_prefix, key_hash, permission, domain_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    api_key["id"],
                    api_key["name"],
                    key_prefix,
                    key_hash,
                    api_key.get("permission", "full_access"),
                    api_key.get("domain_id"),
                    api_key.get("created_at", now),
                ),
            )

        for audience in fixture.get("audiences", []):
            conn.execute(
                "INSERT INTO resend_audiences (id, name, created_at) VALUES (?, ?, ?)",
                (
                    audience["id"],
                    audience["name"],
                    audience.get("created_at", now),
                ),
            )

        for contact in fixture.get("contacts", []):
            conn.execute(
                "INSERT INTO resend_contacts "
                "(id, audience_id, email, first_name, last_name, unsubscribed, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    contact["id"],
                    contact["audience_id"],
                    contact["email"],
                    contact.get("first_name"),
                    contact.get("last_name"),
                    1 if contact.get("unsubscribed", False) else 0,
                    contact.get("created_at", now),
                ),
            )

        for email in fixture.get("emails", []):
            conn.execute(
                "INSERT INTO resend_emails "
                "(id, from_email, to_json, cc_json, bcc_json, reply_to_json, subject, "
                "html, text, tags_json, headers_json, status, domain_id, created_at, last_event) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    email["id"],
                    email.get("from") or email["from_email"],
                    json.dumps(email.get("to", [])),
                    json.dumps(email.get("cc", [])),
                    json.dumps(email.get("bcc", [])),
                    json.dumps(email.get("reply_to", [])),
                    email["subject"],
                    email.get("html"),
                    email.get("text"),
                    json.dumps(email.get("tags", [])),
                    json.dumps(email.get("headers", {})),
                    email.get("status", "sent"),
                    email.get("domain_id"),
                    email.get("created_at", now),
                    email.get("last_event", email.get("status", "sent")),
                ),
            )

        for item in fixture.get("idempotency_keys", []):
            conn.execute(
                "INSERT INTO resend_idempotency_keys "
                "(idempotency_key, method, path, request_hash, status_code, response_json, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item["idempotency_key"],
                    item["method"].upper(),
                    item["path"],
                    item["request_hash"],
                    int(item["status_code"]),
                    json.dumps(item.get("response", {})),
                    item.get("created_at", now),
                ),
            )

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        router = APIRouter(tags=["resend"])

        @router.get("/domains")
        async def list_domains() -> JSONResponse:
            return JSONResponse(content=_list_domains(get_conn()))

        @router.get("/audiences")
        async def list_audiences() -> JSONResponse:
            return JSONResponse(content=_list_audiences(get_conn()))

        @router.get("/audiences/{audience_id}/contacts")
        async def list_audience_contacts(audience_id: str) -> JSONResponse:
            return JSONResponse(content=_list_contacts(get_conn(), audience_id=audience_id))

        @router.get("/emails")
        async def list_emails(request: Request) -> JSONResponse:
            conn = get_conn()
            auth_error = _authorize_email_request(request, conn)
            if auth_error is not None:
                return auth_error

            raw_limit = request.query_params.get("limit", "20")
            try:
                limit = int(raw_limit)
            except ValueError:
                return _error_response(422, "validation_error", "limit must be an integer.")
            if not 1 <= limit <= 100:
                return _error_response(422, "validation_error", "limit must be between 1 and 100.")

            after = request.query_params.get("after")
            params: tuple[Any, ...]
            where = ""
            if after is not None:
                cursor = conn.execute(
                    "SELECT created_at, id FROM resend_emails WHERE id = ?",
                    (after,),
                ).fetchone()
                if cursor is None:
                    return _error_response(422, "validation_error", "after must be an email ID.")
                where = "WHERE created_at < ? OR (created_at = ? AND id > ?) "
                params = (cursor["created_at"], cursor["created_at"], after, limit + 1)
            else:
                params = (limit + 1,)
            rows = conn.execute(
                f"SELECT * FROM resend_emails {where}ORDER BY created_at DESC, id ASC LIMIT ?",
                params,
            ).fetchall()
            has_more = len(rows) > limit
            page = rows[:limit]
            return JSONResponse(
                content={
                    "object": "list",
                    "data": [serialize_email(row) for row in page],
                    "has_more": has_more,
                }
            )

        @router.post("/emails")
        async def create_email(request: Request) -> JSONResponse:
            conn = get_conn()
            auth_error = _authorize_email_request(request, conn)
            if auth_error is not None:
                return auth_error
            key, key_error = _validated_idempotency_key(request)
            if key_error is not None:
                return key_error
            try:
                body = await request.json()
            except ValueError:
                return _error_response(422, "validation_error", "Request body must be valid JSON.")
            payload, validation_error = _normalize_email_payload(body)
            if validation_error is not None:
                return validation_error
            assert payload is not None

            cached = _lookup_idempotency(conn, key, request.method, request.url.path, payload)
            if cached is not None:
                return cached

            with conn:
                response = _insert_email(conn, payload)
                _store_idempotency(conn, key, request.method, request.url.path, payload, response)
            return JSONResponse(content=response)

        @router.post("/emails/batch")
        async def create_email_batch(request: Request) -> JSONResponse:
            conn = get_conn()
            auth_error = _authorize_email_request(request, conn)
            if auth_error is not None:
                return auth_error
            key, key_error = _validated_idempotency_key(request)
            if key_error is not None:
                return key_error
            try:
                body = await request.json()
            except ValueError:
                return _error_response(422, "validation_error", "Request body must be valid JSON.")
            if not isinstance(body, list):
                return _error_response(422, "validation_error", "Request body must be an array.")
            raw_emails = body
            if not 1 <= len(raw_emails) <= 100:
                return _error_response(
                    422,
                    "validation_error",
                    "Batch must contain 1 to 100 emails.",
                )

            emails: list[dict[str, Any]] = []
            for item in raw_emails:
                email_payload, validation_error = _normalize_email_payload(item)
                if validation_error is not None:
                    return validation_error
                assert email_payload is not None
                emails.append(email_payload)

            normalized_body = {"emails": emails}
            cached = _lookup_idempotency(
                conn,
                key,
                request.method,
                request.url.path,
                normalized_body,
            )
            if cached is not None:
                return cached

            with conn:
                response = {"data": [_insert_email(conn, item) for item in emails]}
                _store_idempotency(
                    conn,
                    key,
                    request.method,
                    request.url.path,
                    normalized_body,
                    response,
                )
            return JSONResponse(content=response)

        @router.get("/emails/{email_id}")
        async def retrieve_email(email_id: str, request: Request) -> JSONResponse:
            conn = get_conn()
            auth_error = _authorize_email_request(request, conn)
            if auth_error is not None:
                return auth_error
            row = conn.execute("SELECT * FROM resend_emails WHERE id = ?", (email_id,)).fetchone()
            if row is None:
                return _error_response(404, "not_found", "Email not found.")
            return JSONResponse(content=serialize_email(row))

        @router.post("/emails/{email_id}/cancel")
        async def cancel_email(email_id: str, request: Request) -> JSONResponse:
            conn = get_conn()
            auth_error = _authorize_email_request(request, conn)
            if auth_error is not None:
                return auth_error
            row = conn.execute("SELECT * FROM resend_emails WHERE id = ?", (email_id,)).fetchone()
            if row is None:
                return _error_response(404, "not_found", "Email not found.")
            if str(row["status"]) != "scheduled":
                return _error_response(
                    422,
                    "validation_error",
                    "Only scheduled emails can be canceled.",
                )
            with conn:
                conn.execute(
                    "UPDATE resend_emails SET status = 'canceled', last_event = 'canceled' "
                    "WHERE id = ?",
                    (email_id,),
                )
            updated = conn.execute(
                "SELECT * FROM resend_emails WHERE id = ?", (email_id,)
            ).fetchone()
            assert updated is not None
            return JSONResponse(content=serialize_email(updated))

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        async def list_domains(conn: sqlite3.Connection, _args: dict[str, Any]) -> dict[str, Any]:
            return _list_domains(conn)

        async def list_emails(conn: sqlite3.Connection, _args: dict[str, Any]) -> dict[str, Any]:
            return _list_emails(conn)

        return [
            MCPToolSpec(
                name="resend_list_domains",
                description="List Resend sender domains and their verification statuses.",
                input_schema={
                    "type": "object",
                    "properties": {},
                },
                handler=list_domains,
            ),
            MCPToolSpec(
                name="resend_list_emails",
                description="List sent Resend email records.",
                input_schema={
                    "type": "object",
                    "properties": {},
                },
                handler=list_emails,
            ),
        ]


def create_twin() -> ResendTwin:
    """Factory used by TwinRegistry discovery."""
    return ResendTwin()


__all__ = ["RESEND_TABLES", "ResendTwin", "create_twin"]
