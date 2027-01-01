"""Conformance and cross-protocol shared-state tests for the GitHub twin."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.registry import default_registry
from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins._conformance.suite import assert_twin_conforms
from veritwin.twins.github import GitHubTwin
from veritwin.twins.github.models import GitHubAPIError
from veritwin.twins.github.seeds import get_github_seed


def test_github_twin_passes_conformance_suite() -> None:
    report = assert_twin_conforms(GitHubTwin(), fixture=get_github_seed())
    assert report.twin_name == "github"
    assert "plugin_isolation" in report.checks_passed
    assert "seed_integrity" in report.checks_passed
    assert report.tool_count == 15
    assert report.route_count >= 20


def test_default_registry_discovers_both_github_and_stripe() -> None:
    registry = default_registry()
    assert {"github", "stripe"}.issubset(set(registry.names()))
    assert "resend" in registry.names()
    assert "slack" in registry.names()


def test_get_github_seed_returns_isolated_copies() -> None:
    seed_a = get_github_seed()
    seed_b = get_github_seed()
    seed_a["issues"].clear()
    assert len(seed_b["issues"]) == 3

    with pytest.raises(ValueError, match="Unknown GitHub seed fixture"):
        get_github_seed("nonexistent")


async def test_github_mcp_mutations_visible_via_rest() -> None:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    try:
        twin = GitHubTwin()
        twin.initialize(conn, get_github_seed())
        tools = {tool.name: tool for tool in twin.mcp_tools()}

        comment = await tools["github_add_issue_comment"].handler(
            conn,
            {
                "owner": "acme",
                "repo": "support",
                "issue_number": 42,
                "body": "Issued $50 partial refund.",
            },
        )
        assert comment["body"] == "Issued $50 partial refund."

        merge_result = await tools["github_merge_pull_request"].handler(
            conn,
            {"owner": "acme", "repo": "backend", "pull_number": 10},
        )
        assert merge_result["merged"] is True
        assert len(merge_result["sha"]) == 40

        with pytest.raises(GitHubAPIError) as already_merged:
            await tools["github_merge_pull_request"].handler(
                conn,
                {"owner": "acme", "repo": "backend", "pull_number": 10},
            )
        assert already_merged.value.status_code == 405

        app = FastAPI()
        app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            comments_resp = await client.get("/github/repos/acme/support/issues/42/comments")
            assert comments_resp.status_code == 200
            bodies = [c["body"] for c in comments_resp.json()]
            assert "Issued $50 partial refund." in bodies

            pr_resp = await client.get("/github/repos/acme/backend/pulls/10")
            assert pr_resp.status_code == 200
            pr_body = pr_resp.json()
            assert pr_body["state"] == "closed"
            assert pr_body["merged"] is True
            assert pr_body["merge_commit_sha"] == merge_result["sha"]
    finally:
        conn.close()


def test_github_twin_migrates_issue_milestone_column() -> None:
    """A pre-existing state.db without milestone_number migrates instead of raising."""
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    conn.executescript(
        """
        CREATE TABLE github_issues (
            id INTEGER PRIMARY KEY,
            repo_id INTEGER NOT NULL,
            number INTEGER NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'open',
            author TEXT NOT NULL,
            assignee TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            closed_at TEXT
        );
        """
    )
    conn.commit()

    twin = GitHubTwin()
    twin.initialize(conn)
    twin.initialize(conn)

    columns = {row[1] for row in conn.execute("PRAGMA table_info(github_issues)").fetchall()}
    assert "milestone_number" in columns
    assert "state_reason" in columns
    assert "closed_by" in columns
    conn.close()
