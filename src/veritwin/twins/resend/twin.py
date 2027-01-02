"""Stateful Resend SaaS twin implementation."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.twins.resend.models import (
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
        async def list_emails() -> JSONResponse:
            return JSONResponse(content=_list_emails(get_conn()))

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
