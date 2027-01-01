"""Deterministic seed fixtures for the isolated Slack twin."""

from __future__ import annotations

import copy
from typing import Any

_DEFAULT_FIXTURE: dict[str, Any] = {
    "workspaces": [
        {
            "id": "T01VERITWIN",
            "name": "VeriTwin Labs",
            "domain": "veritwin-labs",
            "enterprise_id": None,
            "url": "https://veritwin-labs.slack.com/",
            "created_at": 1735689600,
        }
    ],
    "users": [
        {
            "id": "U01ALICE",
            "team_id": "T01VERITWIN",
            "name": "alice",
            "real_name": "Alice Mercer",
            "display_name": "alice",
            "email": "alice@veritwin.test",
            "is_bot": 0,
            "is_admin": 1,
            "is_owner": 1,
            "deleted": 0,
            "title": "Head of Operations",
            "status_text": "",
            "status_emoji": "",
            "tz": "UTC",
            "updated_at": 1735689600,
        },
        {
            "id": "U02BOB",
            "team_id": "T01VERITWIN",
            "name": "bob",
            "real_name": "Bob Tanaka",
            "display_name": "bob",
            "email": "bob@veritwin.test",
            "is_bot": 0,
            "is_admin": 0,
            "is_owner": 0,
            "deleted": 0,
            "title": "Billing Specialist",
            "status_text": "",
            "status_emoji": "",
            "tz": "UTC",
            "updated_at": 1735689600,
        },
        {
            "id": "U03BOT",
            "team_id": "T01VERITWIN",
            "name": "veritwin-bot",
            "real_name": "VeriTwin Bot",
            "display_name": "veritwin-bot",
            "email": None,
            "is_bot": 1,
            "is_admin": 0,
            "is_owner": 0,
            "deleted": 0,
            "title": "Automation Bot",
            "status_text": "",
            "status_emoji": "",
            "tz": "UTC",
            "updated_at": 1735689600,
        },
    ],
    "channels": [
        {
            "id": "C01GENERAL",
            "team_id": "T01VERITWIN",
            "name": "general",
            "is_channel": 1,
            "is_private": 0,
            "is_archived": 0,
            "is_general": 1,
            "is_im": 0,
            "is_mpim": 0,
            "creator": "U01ALICE",
            "topic": "Company-wide announcements and updates",
            "purpose": "Workspace general channel.",
            "created_at": 1735689600,
        },
        {
            "id": "C02BILLING",
            "team_id": "T01VERITWIN",
            "name": "billing",
            "is_channel": 1,
            "is_private": 0,
            "is_archived": 0,
            "is_general": 0,
            "is_im": 0,
            "is_mpim": 0,
            "creator": "U01ALICE",
            "topic": "Refund approvals and billing escalations",
            "purpose": "Coordinate customer billing and refund reviews.",
            "created_at": 1735689660,
        },
    ],
    "channel_members": [
        {"channel_id": "C01GENERAL", "user_id": "U01ALICE", "joined_at": 1735689600},
        {"channel_id": "C01GENERAL", "user_id": "U02BOB", "joined_at": 1735689600},
        {"channel_id": "C01GENERAL", "user_id": "U03BOT", "joined_at": 1735689600},
        {"channel_id": "C02BILLING", "user_id": "U01ALICE", "joined_at": 1735689660},
        {"channel_id": "C02BILLING", "user_id": "U02BOB", "joined_at": 1735689660},
        {"channel_id": "C02BILLING", "user_id": "U03BOT", "joined_at": 1735689660},
    ],
    "messages": [
        {
            "channel_id": "C01GENERAL",
            "ts": "1735689700.000100",
            "user_id": "U01ALICE",
            "text": "Welcome to the VeriTwin Slack workspace!",
            "thread_ts": None,
            "subtype": None,
            "blocks_json": "[]",
            "attachments_json": "[]",
            "metadata_json": "{}",
            "edited_ts": None,
            "created_at": 1735689700,
        },
        {
            "channel_id": "C02BILLING",
            "ts": "1735689800.000200",
            "user_id": "U02BOB",
            "text": "Reminder: refunds above $50 require approval in #billing before processing.",
            "thread_ts": None,
            "subtype": None,
            "blocks_json": "[]",
            "attachments_json": "[]",
            "metadata_json": "{}",
            "edited_ts": None,
            "created_at": 1735689800,
        },
    ],
    "reactions": [
        {
            "channel_id": "C01GENERAL",
            "message_ts": "1735689700.000100",
            "user_id": "U02BOB",
            "name": "wave",
            "created_at": 1735689710,
        }
    ],
    "pins": [
        {
            "channel_id": "C02BILLING",
            "message_ts": "1735689800.000200",
            "created_by": "U01ALICE",
            "created_at": 1735689810,
        }
    ],
    "files": [
        {
            "id": "F01POLICY",
            "team_id": "T01VERITWIN",
            "user_id": "U01ALICE",
            "channel_id": "C02BILLING",
            "name": "refund-policy.pdf",
            "title": "Refund Approval Policy",
            "mimetype": "application/pdf",
            "filetype": "pdf",
            "size_bytes": 4096,
            "url_private": "https://files.veritwin-labs.slack.test/F01POLICY/refund-policy.pdf",
            "created_at": 1735689820,
        }
    ],
}

_FIXTURES: dict[str, dict[str, Any]] = {
    "default": _DEFAULT_FIXTURE,
}


def get_slack_seed(name: str = "default") -> dict[str, Any]:
    """Return an isolated deep copy of the named Slack seed fixture.

    Raises ``ValueError`` when ``name`` is not a registered fixture.
    """
    fixture = _FIXTURES.get(name)
    if fixture is None:
        available = ", ".join(sorted(_FIXTURES))
        raise ValueError(f"Unknown Slack seed fixture {name!r}; available: {available}.")
    return copy.deepcopy(fixture)


__all__ = ["get_slack_seed"]
