"""Regression coverage for issue assignee storage compatibility."""

from __future__ import annotations

import sqlite3

from veritwin.twins.github.models import issue_assignee_logins


def test_issue_assignee_logins_supports_legacy_and_ordered_storage() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        legacy = conn.execute("SELECT 'alice' AS assignee").fetchone()
        assert issue_assignee_logins(legacy) == ["alice"]

        migrated = conn.execute("SELECT 'alice' AS assignee, NULL AS assignees_json").fetchone()
        assert issue_assignee_logins(migrated) == ["alice"]

        ordered = conn.execute(
            "SELECT 'alice' AS assignee, ? AS assignees_json",
            ('["alice", "bob"]',),
        ).fetchone()
        assert issue_assignee_logins(ordered) == ["alice", "bob"]

        empty = conn.execute("SELECT NULL AS assignee, '[]' AS assignees_json").fetchone()
        assert issue_assignee_logins(empty) == []
    finally:
        conn.close()
