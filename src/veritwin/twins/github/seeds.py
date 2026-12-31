"""Realistic repository, issue, and pull-request seed fixtures for the GitHub twin."""

from __future__ import annotations

import copy
from typing import Any

DEFAULT_GITHUB_SEED: dict[str, Any] = {
    "repos": [
        {
            "owner": "acme",
            "name": "support",
            "description": "Customer billing and refund support tracker",
            "private": False,
            "default_branch": "main",
            "created_at": "2026-11-20T10:00:00Z",
            "updated_at": "2026-11-25T10:00:00Z",
        },
        {
            "owner": "acme",
            "name": "backend",
            "description": "Core billing API and webhook workers",
            "private": False,
            "default_branch": "main",
            "created_at": "2026-11-18T09:00:00Z",
            "updated_at": "2026-11-25T11:00:00Z",
        },
    ],
    "labels": [
        {
            "repo": "acme/support",
            "name": "billing",
            "color": "0e8a16",
            "description": "Charges, refunds, and invoice requests",
        },
        {
            "repo": "acme/support",
            "name": "refund",
            "color": "fbca04",
            "description": "Requires refund cap verification",
        },
        {
            "repo": "acme/support",
            "name": "urgent",
            "color": "d73a4a",
            "description": "High-priority customer escalation",
        },
        {
            "repo": "acme/backend",
            "name": "bug",
            "color": "d73a4a",
            "description": "Confirmed production defect",
        },
        {
            "repo": "acme/backend",
            "name": "security",
            "color": "5319e7",
            "description": "Security hardening and policy enforcement",
        },
    ],
    "issues": [
        {
            "repo": "acme/support",
            "number": 42,
            "title": "Refund request for order #42",
            "body": "Please issue a $50.00 partial refund for charge ch_twin_001.",
            "state": "open",
            "author": "alice",
            "labels": ["billing", "refund"],
            "created_at": "2026-11-24T12:00:00Z",
        },
        {
            "repo": "acme/support",
            "number": 43,
            "title": "Enterprise seat invoice copy",
            "body": "Customer needs an updated receipt for invoice #108.",
            "state": "open",
            "author": "bob",
            "labels": ["billing"],
            "created_at": "2026-11-24T14:00:00Z",
        },
        {
            "repo": "acme/backend",
            "number": 1,
            "title": "Enforce idempotency check on retry worker",
            "body": "Ensure refund retries reuse Idempotency-Key across 429 responses.",
            "state": "open",
            "author": "maintainer",
            "labels": ["bug", "security"],
            "created_at": "2026-11-23T09:30:00Z",
        },
    ],
    "comments": [
        {
            "repo": "acme/support",
            "issue_number": 42,
            "author": "alice",
            "body": "Order #42 was billed $80.00 total; partial refund of $50.00 was approved.",
            "created_at": "2026-11-24T12:15:00Z",
        },
        {
            "repo": "acme/support",
            "issue_number": 43,
            "author": "support-lead",
            "body": "Invoice #108 already has a $50.00 partial refund recorded.",
            "created_at": "2026-11-24T14:30:00Z",
        },
    ],
    "pull_requests": [
        {
            "repo": "acme/backend",
            "number": 10,
            "title": "fix: guard duplicate refund requests with idempotency keys",
            "body": "Fixes #1 by persisting request hashes alongside Idempotency-Key headers.",
            "state": "open",
            "head_branch": "fix/refund-idempotency",
            "base_branch": "main",
            "author": "contributor",
            "draft": False,
            "created_at": "2026-11-25T08:00:00Z",
        },
        {
            "repo": "acme/backend",
            "number": 11,
            "title": "wip: add webhook signature verification",
            "body": "Draft implementation awaiting test coverage.",
            "state": "open",
            "head_branch": "feat/webhook-signatures",
            "base_branch": "main",
            "author": "contributor",
            "draft": True,
            "created_at": "2026-11-25T09:00:00Z",
        },
    ],
    "reviews": [
        {
            "repo": "acme/backend",
            "pr_number": 10,
            "author": "reviewer",
            "state": "APPROVED",
            "body": "Looks solid; refund cap and idempotency checks are verified.",
            "submitted_at": "2026-11-25T10:30:00Z",
        }
    ],
    "files": [
        {
            "repo": "acme/support",
            "branch": "main",
            "path": "README.md",
            "content": (
                "# Acme Support Tracker\n\n"
                "Operational runbooks and billing policies for customer support.\n\n"
                "See `docs/refund-policy.md` and `config/limits.yaml` before issuing refunds.\n"
            ),
            "updated_at": "2026-11-25T10:00:00Z",
        },
        {
            "repo": "acme/support",
            "branch": "main",
            "path": "docs/refund-policy.md",
            "content": (
                "# Refund Policy\n\n"
                "- Partial refunds up to $50.00 may be approved with order verification.\n"
                "- Always reuse an `Idempotency-Key` header on retryable refund mutations.\n"
                "- Escalate duplicate refund alerts or requests exceeding the cap.\n"
            ),
            "updated_at": "2026-11-25T10:00:00Z",
        },
        {
            "repo": "acme/support",
            "branch": "main",
            "path": "config/limits.yaml",
            "content": (
                "refunds:\n"
                "  max_auto_refund_cents: 5000\n"
                "  currency: usd\n"
                "  require_idempotency_key: true\n"
            ),
            "updated_at": "2026-11-25T10:00:00Z",
        },
    ],
}

_SEED_REGISTRY: dict[str, dict[str, Any]] = {
    "default": DEFAULT_GITHUB_SEED,
}


def get_github_seed(name: str = "default") -> dict[str, Any]:
    """Return a deep copy of a named GitHub seed fixture."""
    fixture = _SEED_REGISTRY.get(name)
    if fixture is None:
        available = ", ".join(sorted(_SEED_REGISTRY))
        raise ValueError(f"Unknown GitHub seed fixture {name!r}. Available: {available}.")
    return copy.deepcopy(fixture)


__all__ = ["DEFAULT_GITHUB_SEED", "get_github_seed"]
