"""Typed domain models, errors, and serializers for the Slack twin."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any


class SlackAPIError(Exception):
    """Structured Slack Web API error carrying a Slack ``error`` code."""

    def __init__(self, error: str, *, status_code: int = 200) -> None:
        super().__init__(error)
        self.error = error
        self.status_code = status_code

    def to_payload(self) -> dict[str, Any]:
        """Serialize this error as a Slack Web API failure envelope."""
        return {"ok": False, "error": self.error}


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


def serialize_channel_row(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a ``slack_channels`` SQLite row into a Slack conversation object."""
    return {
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
    return payload


__all__ = [
    "SlackAPIError",
    "SlackChannel",
    "SlackUser",
    "SlackWorkspace",
    "serialize_channel_row",
    "serialize_message_row",
]
