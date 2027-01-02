"""Resend wire schemas, error envelopes, hashing helpers, and row serializers."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from typing import Any


class ResendAPIError(Exception):
    """Structured error mirroring Resend's JSON error envelope."""

    def __init__(self, status_code: int, name: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.name = name
        self.message = message

    def to_envelope(self) -> dict[str, Any]:
        """Serialize this error into a Resend API error response payload."""
        return {
            "statusCode": self.status_code,
            "name": self.name,
            "message": self.message,
        }


def hash_api_key(token: str) -> str:
    """Return the SHA-256 hex digest for a Resend API key token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_resend_id(prefix: str) -> str:
    """Generate a deterministic-format Resend-style object identifier."""
    return f"{prefix}_{secrets.token_hex(8)}"


def _decode_json(raw: str, fallback: Any) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


def serialize_domain(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a resend_domains row into Resend's Domain JSON object."""
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "status": str(row["status"]),
        "region": str(row["region"]),
        "created_at": str(row["created_at"]),
        "verified_at": row["verified_at"],
    }


def serialize_api_key(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a resend_api_keys row into Resend's API key JSON object without secrets."""
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "key_prefix": str(row["key_prefix"]),
        "permission": str(row["permission"]),
        "domain_id": row["domain_id"],
        "created_at": str(row["created_at"]),
    }


def serialize_audience(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a resend_audiences row into Resend's Audience JSON object."""
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "created_at": str(row["created_at"]),
    }


def serialize_contact(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a resend_contacts row into Resend's Contact JSON object."""
    return {
        "id": str(row["id"]),
        "audience_id": str(row["audience_id"]),
        "email": str(row["email"]),
        "first_name": row["first_name"],
        "last_name": row["last_name"],
        "unsubscribed": bool(row["unsubscribed"]),
        "created_at": str(row["created_at"]),
    }


def serialize_email(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a resend_emails row into Resend's Email JSON object."""
    return {
        "id": str(row["id"]),
        "from": str(row["from_email"]),
        "to": _decode_json(str(row["to_json"]), []),
        "cc": _decode_json(str(row["cc_json"]), []),
        "bcc": _decode_json(str(row["bcc_json"]), []),
        "reply_to": _decode_json(str(row["reply_to_json"]), []),
        "subject": str(row["subject"]),
        "html": row["html"],
        "text": row["text"],
        "tags": _decode_json(str(row["tags_json"]), []),
        "headers": _decode_json(str(row["headers_json"]), {}),
        "status": str(row["status"]),
        "domain_id": row["domain_id"],
        "created_at": str(row["created_at"]),
        "last_event": str(row["last_event"]),
        "scheduled_at": row["scheduled_at"],
    }


__all__ = [
    "ResendAPIError",
    "generate_resend_id",
    "hash_api_key",
    "serialize_api_key",
    "serialize_audience",
    "serialize_contact",
    "serialize_domain",
    "serialize_email",
]
