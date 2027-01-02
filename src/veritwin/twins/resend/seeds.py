"""Realistic email seed fixtures for the Resend twin."""

from __future__ import annotations

import copy
from typing import Any

DEFAULT_RESEND_SEED: dict[str, Any] = {
    "domains": [
        {
            "id": "dom_twin_acme",
            "name": "acme.test",
            "status": "verified",
            "region": "us-east-1",
            "created_at": "2026-01-01T00:00:00Z",
            "verified_at": "2026-01-01T00:05:00Z",
        },
    ],
    "api_keys": [
        {
            "id": "key_twin_local",
            "name": "VeriTwin Local Key",
            "token": "re_veritwin_local",
            "permission": "full_access",
            "domain_id": "dom_twin_acme",
            "created_at": "2026-01-01T00:06:00Z",
        },
    ],
    "audiences": [
        {
            "id": "aud_twin_default",
            "name": "Acme Newsletter",
            "created_at": "2026-01-01T00:10:00Z",
        },
    ],
    "contacts": [
        {
            "id": "cnt_twin_alice",
            "audience_id": "aud_twin_default",
            "email": "alice@acme.test",
            "first_name": "Alice",
            "last_name": "Rivera",
            "unsubscribed": False,
            "created_at": "2026-01-01T00:11:00Z",
        },
        {
            "id": "cnt_twin_bob",
            "audience_id": "aud_twin_default",
            "email": "bob@acme.test",
            "first_name": "Bob",
            "last_name": "Chen",
            "unsubscribed": False,
            "created_at": "2026-01-01T00:12:00Z",
        },
    ],
    "emails": [
        {
            "id": "em_twin_welcome_001",
            "from": "noreply@acme.test",
            "to": ["alice@acme.test"],
            "cc": [],
            "bcc": [],
            "reply_to": ["support@acme.test"],
            "subject": "Welcome to Acme",
            "html": "<p>Welcome aboard, Alice!</p>",
            "text": "Welcome aboard, Alice!",
            "tags": [{"name": "category", "value": "onboarding"}],
            "headers": {},
            "status": "sent",
            "domain_id": "dom_twin_acme",
            "created_at": "2026-01-01T00:15:00Z",
            "last_event": "sent",
        },
    ],
}

_SEED_REGISTRY: dict[str, dict[str, Any]] = {
    "default": DEFAULT_RESEND_SEED,
}


def get_resend_seed(name: str = "default") -> dict[str, Any]:
    """Return a deep copy of a named Resend seed fixture."""
    fixture = _SEED_REGISTRY.get(name)
    if fixture is None:
        available = ", ".join(sorted(_SEED_REGISTRY))
        raise ValueError(f"Unknown Resend seed fixture {name!r}. Available: {available}.")
    return copy.deepcopy(fixture)


__all__ = ["DEFAULT_RESEND_SEED", "get_resend_seed"]
