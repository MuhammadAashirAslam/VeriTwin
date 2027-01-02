"""Regression tests for the twin.py / graphql.py circular import (issue #63)."""

from __future__ import annotations

import base64
import sqlite3
import subprocess
import sys

import pytest

from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins.github import GitHubTwin, graphql


@pytest.mark.parametrize("module", ["graphql", "repository", "twin"])
def test_module_imports_in_fresh_process(module: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", f"import veritwin.twins.github.{module}"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_execute_works_without_add_comment() -> None:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    try:
        GitHubTwin().initialize(
            conn,
            {
                "repos": [{"owner": "acme", "name": "support"}],
                "issues": [{"repo": "acme/support", "number": 1, "title": "First"}],
            },
        )
        issue_id = conn.execute("SELECT id FROM github_issues").fetchone()[0]
        node_id = base64.b64encode(f"I_{issue_id}".encode("ascii")).decode("ascii")

        response = graphql.execute(
            conn,
            "alice",
            {
                "query": """
                    mutation($id: ID!) {
                      addComment(input: {subjectId: $id, body: "direct"}) {
                        commentEdge { node { body } }
                      }
                    }
                """,
                "variables": {"id": node_id},
            },
        )

        assert response == {"data": {"addComment": {"commentEdge": {"node": {"body": "direct"}}}}}
    finally:
        conn.close()
