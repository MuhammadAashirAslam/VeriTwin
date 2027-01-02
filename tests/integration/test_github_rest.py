"""Integration tests for GitHubTwin REST v3 endpoints."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins.github import GitHubTwin
from veritwin.twins.github.models import issue_assignee_logins


@dataclass(frozen=True, slots=True)
class GitHubClientEnv:
    client: AsyncClient
    conn: sqlite3.Connection


@pytest.fixture
async def github_env() -> AsyncIterator[GitHubClientEnv]:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    twin = GitHubTwin()
    twin.initialize(
        conn,
        {
            "repos": [
                {"owner": "acme", "name": "support", "description": "Support tracker"},
                {"owner": "acme", "name": "internal", "private": True},
            ],
            "labels": [
                {"repo": "acme/support", "name": "billing", "color": "0e8a16"},
                {"repo": "acme/support", "name": "bug", "color": "d73a4a"},
            ],
        },
    )

    app = FastAPI(title="VeriTwin GitHub Test")
    app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        try:
            yield GitHubClientEnv(client=client, conn=conn)
        finally:
            conn.close()


async def test_github_repos_and_private_auth(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:alice"}

    pub_resp = await client.get("/github/repos/acme/support")
    assert pub_resp.status_code == 200
    assert pub_resp.headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert pub_resp.json()["full_name"] == "acme/support"

    priv_unauth = await client.get("/github/repos/acme/internal")
    assert priv_unauth.status_code == 404

    priv_auth = await client.get("/github/repos/acme/internal", headers=auth)
    assert priv_auth.status_code == 200
    assert priv_auth.json()["private"] is True

    created_unauth = await client.post("/github/user/repos", json={"name": "nope"})
    assert created_unauth.status_code == 401

    created = await client.post(
        "/github/user/repos",
        json={"name": "sdk", "description": "Client SDK"},
        headers=auth,
    )
    assert created.status_code == 201
    assert created.json()["full_name"] == "alice/sdk"

    dup = await client.post("/github/user/repos", json={"name": "sdk"}, headers=auth)
    assert dup.status_code == 422


async def test_github_repo_metadata_and_live_open_issue_count(github_env: GitHubClientEnv) -> None:
    conn = github_env.conn
    repo_id = int(
        conn.execute("SELECT id FROM github_repos WHERE full_name = 'acme/support'").fetchone()[0]
    )
    created_at = "2027-01-01T00:00:00Z"
    conn.executemany(
        "INSERT INTO github_issues "
        "(repo_id, number, title, state, author, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (repo_id, 42, "Issue 42", "open", "alice", created_at, created_at),
            (repo_id, 43, "Issue 43", "open", "alice", created_at, created_at),
            (repo_id, 44, "Closed issue 44", "closed", "alice", created_at, created_at),
        ],
    )
    conn.executemany(
        "INSERT INTO github_pull_requests "
        "(repo_id, number, title, state, head_branch, base_branch, author, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (repo_id, 42, "PR 42", "open", "feature-42", "main", "alice", created_at, created_at),
            (repo_id, 44, "PR 44", "open", "feature-44", "main", "alice", created_at, created_at),
            (
                repo_id,
                45,
                "Closed PR 45",
                "closed",
                "feature-45",
                "main",
                "alice",
                created_at,
                created_at,
            ),
        ],
    )

    repo = (await github_env.client.get("/github/repos/acme/support")).json()
    listed = (await github_env.client.get("/github/users/acme/repos")).json()
    listed_repo = next(item for item in listed if item["full_name"] == "acme/support")
    for payload in (repo, listed_repo):
        assert payload["open_issues_count"] == 3
        assert payload["open_issues"] == 3
        assert payload["allow_auto_merge"] is False
        assert payload["allow_forking"] is True
        assert payload["allow_merge_commit"] is True
        assert payload["allow_rebase_merge"] is True
        assert payload["allow_squash_merge"] is True
        assert payload["has_discussions"] is False
        assert payload["has_pull_requests"] is True
        assert payload["topics"] == []
        assert payload["permissions"]["pull"] is True


async def test_github_issues_labels_comments_and_pagination(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "token actor:triage-bot"}

    for idx in range(1, 5):
        labels = ["billing"] if idx % 2 == 0 else ["bug"]
        resp = await client.post(
            "/github/repos/acme/support/issues",
            json={"title": f"Issue #{idx}", "body": "Details", "labels": labels},
            headers=auth,
        )
        assert resp.status_code == 201
        assert resp.json()["number"] == idx

    page1 = await client.get(
        "/github/repos/acme/support/issues",
        params={"state": "open", "per_page": 2, "page": 1},
    )
    assert page1.status_code == 200
    assert [i["number"] for i in page1.json()] == [4, 3]
    assert 'rel="next"' in page1.headers["Link"]
    assert 'rel="last"' in page1.headers["Link"]

    page1_asc = await client.get(
        "/github/repos/acme/support/issues",
        params={"state": "open", "direction": "asc", "per_page": 2, "page": 1},
    )
    assert page1_asc.status_code == 200
    assert [i["number"] for i in page1_asc.json()] == [1, 2]

    filtered = await client.get(
        "/github/repos/acme/support/issues",
        params={"labels": "billing"},
    )
    assert [i["number"] for i in filtered.json()] == [4, 2]

    comment = await client.post(
        "/github/repos/acme/support/issues/2/comments",
        json={"body": "Investigating refund request."},
        headers=auth,
    )
    assert comment.status_code == 201
    comment_id = comment.json()["id"]
    assert comment.json()["user"]["login"] == "triage-bot"

    fetched_comment = await client.get(f"/github/repos/acme/support/issues/comments/{comment_id}")
    assert fetched_comment.status_code == 200
    assert fetched_comment.json()["body"] == "Investigating refund request."

    patched = await client.patch(
        "/github/repos/acme/support/issues/2",
        json={"state": "closed", "labels": ["billing", "resolved"]},
        headers=auth,
    )
    assert patched.status_code == 200
    assert patched.json()["state"] == "closed"
    assert patched.json()["closed_at"] is not None
    assert patched.json()["comments"] == 1
    assert [lbl["name"] for lbl in patched.json()["labels"]] == ["billing", "resolved"]

    removed = await client.delete(
        "/github/repos/acme/support/issues/2/labels/resolved",
        headers=auth,
    )
    assert removed.status_code == 200
    assert [lbl["name"] for lbl in removed.json()] == ["billing"]

    by_comments = await client.get(
        "/github/repos/acme/support/issues",
        params={"state": "all", "sort": "comments", "direction": "desc"},
    )
    assert by_comments.status_code == 200
    assert by_comments.json()[0]["number"] == 2

    post_updated = await client.post(
        "/github/repos/acme/support/issues/2",
        json={"title": "Issue #2 via POST"},
        headers=auth,
    )
    assert post_updated.status_code == 200
    assert post_updated.json()["title"] == "Issue #2 via POST"
    assert 'rel="deprecation"' in post_updated.headers["Link"]

    invalid_token = await client.get(
        "/github/repos/acme/support",
        headers={"Authorization": "Bearer definitely-not-a-valid-token"},
    )
    assert invalid_token.status_code == 401
    assert invalid_token.json()["status"] == "401"

    invalid_title = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "   "},
        headers=auth,
    )
    assert invalid_title.status_code == 422

    missing_title = await client.post(
        "/github/repos/acme/support/issues",
        json={"body": "missing"},
        headers=auth,
    )
    assert missing_title.status_code == 422
    assert missing_title.json()["message"] == 'Invalid request.\n\n"title" wasn\'t supplied.'
    assert missing_title.json()["status"] == "422"

    bad_label_del = await client.delete(
        "/github/repos/acme/support/labels/does-not-exist",
        headers=auth,
    )
    assert bad_label_del.status_code == 404


async def test_github_pr_state_machine_reviews_and_pagination(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:maintainer"}

    same_branch = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "Invalid PR", "head": "main", "base": "main"},
        headers=auth,
    )
    assert same_branch.status_code == 422

    issue = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Track PR numbering"},
        headers=auth,
    )
    assert issue.json()["number"] == 1

    draft_pr = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "Draft PR", "head": "feat/draft", "base": "main", "draft": True},
        headers=auth,
    )
    assert draft_pr.status_code == 201
    assert draft_pr.json()["number"] == 2
    assert draft_pr.json()["draft"] is True

    draft_merge = await client.put(
        "/github/repos/acme/support/pulls/2/merge",
        headers=auth,
    )
    assert draft_merge.status_code == 405
    assert "draft" in draft_merge.json()["message"].lower()

    closed_pr = await client.patch(
        "/github/repos/acme/support/pulls/2",
        json={"state": "closed"},
        headers=auth,
    )
    assert closed_pr.status_code == 200
    assert closed_pr.json()["state"] == "closed"

    closed_merge = await client.put(
        "/github/repos/acme/support/pulls/2/merge",
        headers=auth,
    )
    assert closed_merge.status_code == 405
    assert "not mergeable" in closed_merge.json()["message"].lower()

    ready_pr = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "Ready PR", "head": "fix/refund-cap", "base": "main"},
        headers=auth,
    )
    assert ready_pr.status_code == 201
    pr_num = ready_pr.json()["number"]
    assert pr_num == 3

    pr_page1 = await client.get(
        "/github/repos/acme/support/pulls",
        params={"state": "all", "per_page": 1, "page": 1},
    )
    assert pr_page1.status_code == 200
    assert [p["number"] for p in pr_page1.json()] == [2]
    assert 'rel="next"' in pr_page1.headers["Link"]
    assert 'rel="last"' in pr_page1.headers["Link"]

    # PRs are included in GET /issues with a "pull_request" summary object.
    issues_with_prs = await client.get(
        "/github/repos/acme/support/issues",
        params={"state": "all"},
    )
    assert issues_with_prs.status_code == 200
    pr_items = [item for item in issues_with_prs.json() if "pull_request" in item]
    assert {item["number"] for item in pr_items} == {2, 3}

    bad_review = await client.post(
        f"/github/repos/acme/support/pulls/{pr_num}/reviews",
        json={"event": "BOGUS", "body": "Invalid"},
        headers=auth,
    )
    assert bad_review.status_code == 422

    reviewer_auth = {"Authorization": "Bearer actor:reviewer"}
    req_changes = await client.post(
        f"/github/repos/acme/support/pulls/{pr_num}/reviews",
        json={"event": "REQUEST_CHANGES", "body": "Add cap test."},
        headers=reviewer_auth,
    )
    assert req_changes.status_code == 200
    assert req_changes.json()["state"] == "CHANGES_REQUESTED"

    # Author cannot approve their own pull request.
    self_approve = await client.post(
        f"/github/repos/acme/support/pulls/{pr_num}/reviews",
        json={"event": "APPROVE", "body": "Self LGTM"},
        headers=auth,
    )
    assert self_approve.status_code == 422
    assert self_approve.json()["message"] == "Unprocessable Entity"
    assert self_approve.json()["status"] == "422"

    approved = await client.post(
        f"/github/repos/acme/support/pulls/{pr_num}/reviews",
        json={"event": "APPROVE", "body": "LGTM"},
        headers=reviewer_auth,
    )
    assert approved.status_code == 200
    assert approved.json()["state"] == "APPROVED"

    reviews_list = await client.get(f"/github/repos/acme/support/pulls/{pr_num}/reviews")
    assert [r["state"] for r in reviews_list.json()] == ["CHANGES_REQUESTED", "APPROVED"]

    merged = await client.put(
        f"/github/repos/acme/support/pulls/{pr_num}/merge",
        json={"commit_title": "Merge refund cap fix"},
        headers=auth,
    )
    assert merged.status_code == 200
    assert merged.json()["merged"] is True
    assert len(merged.json()["sha"]) == 40
    assert merged.json()["message"] == "Merge refund cap fix"

    double_merge = await client.put(
        f"/github/repos/acme/support/pulls/{pr_num}/merge",
        headers=auth,
    )
    assert double_merge.status_code == 405
    assert "already merged" in double_merge.json()["message"].lower()

    reopen_merged = await client.patch(
        f"/github/repos/acme/support/pulls/{pr_num}",
        json={"state": "open"},
        headers=auth,
    )
    assert reopen_merged.status_code == 422
    assert "cannot reopen" in reopen_merged.json()["message"].lower()


async def test_github_invalid_int_params_return_github_envelopes(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:maintainer"}

    bad_query = await client.get(
        "/github/repos/acme/support/issues",
        params={"per_page": "false"},
        headers=auth,
    )
    assert bad_query.status_code == 422
    body = bad_query.json()
    assert "detail" not in body
    assert body["status"] == "422"
    assert "message" in body and "documentation_url" in body and "errors" in body

    bad_issue_path = await client.get(
        "/github/repos/acme/support/issues/not-a-number",
        headers=auth,
    )
    assert bad_issue_path.status_code == 404
    assert bad_issue_path.json()["message"] == "Not Found"
    assert bad_issue_path.json()["status"] == "404"

    bad_pr_patch = await client.patch(
        "/github/repos/acme/support/pulls/not-a-number",
        json={"title": "ignored"},
        headers=auth,
    )
    assert bad_pr_patch.status_code == 422
    assert "detail" not in bad_pr_patch.json()
    assert bad_pr_patch.json()["status"] == "422"


async def test_github_update_issue_validation_rejects_bad_types(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:maintainer"}

    created = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Original title", "body": "Original body", "assignee": "alice"},
        headers=auth,
    )
    assert created.status_code == 201
    issue_num = created.json()["number"]

    bad_payloads: list[dict[str, object]] = [
        {"title": None},
        {"title": "   "},
        {"title": 123},
        {"body": ["bad"]},
        {"assignee": ["a"]},
        {"assignee": {"login": "x"}},
        {"state": None},
        {"state": 1},
        {"labels": [123]},
    ]
    for payload in bad_payloads:
        resp = await client.patch(
            f"/github/repos/acme/support/issues/{issue_num}",
            json=payload,
            headers=auth,
        )
        assert resp.status_code == 422, f"{payload} -> {resp.status_code}: {resp.text}"
        assert resp.json()["status"] == "422"

    # Original fields must remain untouched (no coercion to "None").
    fetched = await client.get(f"/github/repos/acme/support/issues/{issue_num}")
    assert fetched.status_code == 200
    assert fetched.json()["title"] == "Original title"
    assert fetched.json()["body"] == "Original body"
    assert fetched.json()["assignee"]["login"] == "alice"

    # Explicit null clears body to "" and assignee to None.
    cleared = await client.patch(
        f"/github/repos/acme/support/issues/{issue_num}",
        json={"body": None, "assignee": None},
        headers=auth,
    )
    assert cleared.status_code == 200
    assert cleared.json()["body"] == ""
    assert cleared.json()["assignee"] is None


async def test_github_issue_lock_lifecycle(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:maintainer"}
    created = await client.post(
        "/github/repos/acme/support/issues", json={"title": "Lockable issue"}, headers=auth
    )
    assert created.status_code == 201
    number = created.json()["number"]
    path = f"/github/repos/acme/support/issues/{number}"
    assert created.json()["locked"] is False
    assert created.json()["active_lock_reason"] is None

    for reason in ("off-topic", "too heated", "resolved", "spam"):
        locked = await client.put(f"{path}/lock", json={"lock_reason": reason}, headers=auth)
        assert locked.status_code == 204
        assert not locked.content
        fetched = (await client.get(path)).json()
        assert fetched["locked"] is True
        assert fetched["active_lock_reason"] == reason

    for invalid in ("other", [], 1, None):
        bad = await client.put(f"{path}/lock", json={"lock_reason": invalid}, headers=auth)
        assert bad.status_code == 422
        assert bad.json()["errors"][0]["field"] == "lock_reason"
    assert (await client.get(path)).json()["active_lock_reason"] == "spam"

    locked = await client.put(f"{path}/lock", headers=auth)
    assert locked.status_code == 204
    assert (await client.get(path)).json()["active_lock_reason"] is None
    row = github_env.conn.execute(
        "SELECT locked, active_lock_reason FROM github_issues WHERE number = ?", (number,)
    ).fetchone()
    assert tuple(row) == (1, None)

    for _ in range(2):
        unlocked = await client.delete(f"{path}/lock", headers=auth)
        assert unlocked.status_code == 204
        assert not unlocked.content
    fetched = (await client.get(path)).json()
    assert fetched["locked"] is False
    assert fetched["active_lock_reason"] is None
    assert (await client.put(f"{path}/lock")).status_code == 401
    assert (await client.delete(f"{path}/lock")).status_code == 401
    missing = "/github/repos/acme/support/issues/999999/lock"
    assert (await client.put(missing, headers=auth)).status_code == 404
    assert (await client.delete(missing, headers=auth)).status_code == 404


async def test_github_issue_multi_assignees(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:maintainer"}
    issues_path = "/github/repos/acme/support/issues"
    created = await client.post(
        issues_path,
        json={"title": "Multiple reviewers", "assignee": "legacy", "assignees": ["alice", "bob"]},
        headers=auth,
    )
    assert created.status_code == 201
    assert created.json()["assignee"]["login"] == "alice"
    assert [assignee["login"] for assignee in created.json()["assignees"]] == ["alice", "bob"]
    number = created.json()["number"]
    path = f"{issues_path}/{number}"

    for invalid in (None, "alice", [42], ["alice", None], [{"login": "bob"}]):
        bad_create = await client.post(
            issues_path, json={"title": "Invalid", "assignees": invalid}, headers=auth
        )
        assert bad_create.status_code == 422
        bad_update = await client.patch(path, json={"assignees": invalid}, headers=auth)
        assert bad_update.status_code == 422
    fetched = (await client.get(path)).json()
    assert [assignee["login"] for assignee in fetched["assignees"]] == ["alice", "bob"]

    patched = await client.patch(path, json={"assignees": ["carol", "dave"]}, headers=auth)
    assert patched.status_code == 200
    assert patched.json()["assignee"]["login"] == "carol"
    assert [assignee["login"] for assignee in patched.json()["assignees"]] == ["carol", "dave"]
    renamed = await client.patch(path, json={"title": "Renamed"}, headers=auth)
    assert [assignee["login"] for assignee in renamed.json()["assignees"]] == ["carol", "dave"]

    legacy = await client.patch(path, json={"assignee": "erin"}, headers=auth)
    assert [assignee["login"] for assignee in legacy.json()["assignees"]] == ["erin"]
    cleared = await client.patch(path, json={"assignees": []}, headers=auth)
    assert cleared.json()["assignee"] is None
    assert cleared.json()["assignees"] == []
    fetched = (await client.get(path)).json()
    assert fetched["assignee"] is None
    assert fetched["assignees"] == []


async def test_github_issue_assignees_lock_and_milestone_coexist(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:maintainer"}
    repo = "/github/repos/acme/support"
    milestone = await client.post(f"{repo}/milestones", json={"title": "Release"}, headers=auth)
    assert milestone.status_code == 201
    milestone_number = milestone.json()["number"]
    created = await client.post(
        f"{repo}/issues",
        json={"title": "Coexist", "assignees": ["alice", "bob"], "milestone": milestone_number},
        headers=auth,
    )
    assert created.status_code == 201
    assert created.json()["milestone"]["number"] == milestone_number
    assert [a["login"] for a in created.json()["assignees"]] == ["alice", "bob"]
    path = f"{repo}/issues/{created.json()['number']}"

    assert (
        await client.put(f"{path}/lock", json={"lock_reason": "resolved"}, headers=auth)
    ).status_code == 204
    patched = await client.patch(path, json={"assignees": ["bob", "carol"]}, headers=auth)
    assert patched.status_code == 200
    assert patched.json()["milestone"]["number"] == milestone_number
    assert patched.json()["locked"] is True
    assert patched.json()["active_lock_reason"] == "resolved"
    assert [a["login"] for a in patched.json()["assignees"]] == ["bob", "carol"]

    cleared = await client.patch(path, json={"milestone": None}, headers=auth)
    assert cleared.status_code == 200
    assert cleared.json()["milestone"] is None
    assert [a["login"] for a in cleared.json()["assignees"]] == ["bob", "carol"]
    assert cleared.json()["locked"] is True
    assert (await client.delete(f"{path}/lock", headers=auth)).status_code == 204
    final = (await client.get(path)).json()
    assert final["locked"] is False
    assert final["active_lock_reason"] is None
    assert final["milestone"] is None
    assert [a["login"] for a in final["assignees"]] == ["bob", "carol"]


async def test_github_issue_closed_by_and_state_reason_lifecycle(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    creator_auth = {"Authorization": "Bearer actor:alice"}
    closer_auth = {"Authorization": "Bearer actor:triage-lead"}

    created = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Track close metadata", "body": "Lifecycle test"},
        headers=creator_auth,
    )
    assert created.status_code == 201
    issue_num = created.json()["number"]
    assert created.json()["closed_by"] is None
    assert created.json()["state_reason"] is None

    closed = await client.patch(
        f"/github/repos/acme/support/issues/{issue_num}",
        json={"state": "closed"},
        headers=closer_auth,
    )
    assert closed.status_code == 200
    assert closed.json()["state_reason"] == "completed"
    assert closed.json()["closed_by"] is not None
    assert closed.json()["closed_by"]["login"] == "triage-lead"
    assert "node_id" in closed.json()["closed_by"]
    assert "avatar_url" in closed.json()["closed_by"]

    bad_reason = await client.patch(
        f"/github/repos/acme/support/issues/{issue_num}",
        json={"state_reason": "bogus_reason"},
        headers=closer_auth,
    )
    assert bad_reason.status_code == 422

    reopened = await client.patch(
        f"/github/repos/acme/support/issues/{issue_num}",
        json={"state": "open"},
        headers=creator_auth,
    )
    assert reopened.status_code == 200
    assert reopened.json()["closed_by"] is None
    assert reopened.json()["state_reason"] == "reopened"

    closed_not_planned = await client.post(
        f"/github/repos/acme/support/issues/{issue_num}",
        json={"state": "closed", "state_reason": "not_planned"},
        headers=closer_auth,
    )
    assert closed_not_planned.status_code == 200
    assert closed_not_planned.json()["closed_by"]["login"] == "triage-lead"
    assert closed_not_planned.json()["state_reason"] == "not_planned"


def test_github_legacy_db_migrates_issue_columns() -> None:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    try:
        conn.executescript(
            """
            CREATE TABLE github_repos (
                id INTEGER PRIMARY KEY,
                owner TEXT NOT NULL,
                name TEXT NOT NULL,
                full_name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                private INTEGER NOT NULL DEFAULT 0,
                default_branch TEXT NOT NULL DEFAULT 'main',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE github_issues (
                id INTEGER PRIMARY KEY,
                repo_id INTEGER NOT NULL REFERENCES github_repos (id) ON DELETE CASCADE,
                number INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'open',
                author TEXT NOT NULL,
                assignee TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                closed_at TEXT,
                UNIQUE (repo_id, number)
            );
            """
        )
        conn.execute(
            "INSERT INTO github_repos (id, owner, name, full_name, created_at, updated_at) "
            "VALUES (1, 'acme', 'support', 'acme/support', '2027-01-01', '2027-01-01')"
        )
        conn.execute(
            "INSERT INTO github_issues (repo_id, number, title, author, assignee, "
            "created_at, updated_at) VALUES (1, 1, 'Legacy', 'alice', 'bob', "
            "'2027-01-01', '2027-01-01')"
        )
        twin = GitHubTwin()
        twin.initialize(conn, None)
        twin.initialize(conn, None)
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(github_issues)").fetchall()}
        assert {
            "closed_by",
            "state_reason",
            "locked",
            "active_lock_reason",
            "assignees_json",
        } <= cols
        row = conn.execute("SELECT * FROM github_issues WHERE number = 1").fetchone()
        assert row["locked"] == 0
        assert row["active_lock_reason"] is None
        assert issue_assignee_logins(row) == ["bob"]
    finally:
        conn.close()


async def test_github_pr_review_self_and_body_rules(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    author_auth = {"Authorization": "Bearer actor:contributor"}
    reviewer_auth = {"Authorization": "Bearer actor:reviewer"}

    pr = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "Review rule test PR", "head": "feat/review-rules", "base": "main"},
        headers=author_auth,
    )
    assert pr.status_code == 201
    pr_num = pr.json()["number"]

    # Author cannot request changes on their own PR.
    self_changes = await client.post(
        f"/github/repos/acme/support/pulls/{pr_num}/reviews",
        json={"event": "REQUEST_CHANGES", "body": "Needs work"},
        headers=author_auth,
    )
    assert self_changes.status_code == 422
    assert self_changes.json()["errors"] == ["Can not request changes on your own pull request"]

    # Author CAN comment on their own PR with a non-empty body.
    self_comment = await client.post(
        f"/github/repos/acme/support/pulls/{pr_num}/reviews",
        json={"event": "COMMENT", "body": "Self note on tradeoff."},
        headers=author_auth,
    )
    assert self_comment.status_code == 200
    assert self_comment.json()["state"] == "COMMENTED"

    # Blank or missing body is rejected for REQUEST_CHANGES and COMMENT.
    for event in ("REQUEST_CHANGES", "COMMENT"):
        for payload in ({"event": event}, {"event": event, "body": "   "}):
            blank = await client.post(
                f"/github/repos/acme/support/pulls/{pr_num}/reviews",
                json=payload,
                headers=reviewer_auth,
            )
            assert blank.status_code == 422, f"{event} {payload} -> {blank.status_code}"
            assert blank.json()["errors"] == ["Body cannot be blank"]

    # Blank body remains allowed for APPROVE.
    blank_approve = await client.post(
        f"/github/repos/acme/support/pulls/{pr_num}/reviews",
        json={"event": "APPROVE", "body": "   "},
        headers=reviewer_auth,
    )
    assert blank_approve.status_code == 200
    assert blank_approve.json()["state"] == "APPROVED"


async def _open_pr(client: AsyncClient, title: str) -> str:
    """Open a PR as `contributor` and return its REST path."""
    resp = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": title, "head": "feat/reviews"},
        headers={"Authorization": "Bearer actor:contributor"},
    )
    assert resp.status_code == 201
    return f"/github/repos/acme/support/pulls/{resp.json()['number']}"


async def test_github_review_inline_comments_are_listed_apart_from_reviews(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:reviewer"}
    pr_path = await _open_pr(client, "Inline comments")

    review = await client.post(
        f"{pr_path}/reviews",
        json={
            "event": "APPROVE",
            "body": "Two small things.",
            "comments": [
                {"body": "Rename this.", "path": "src/app.py", "line": 12},
                {"body": "[x] looks done", "path": "src/app.py", "position": 3},
            ],
        },
        headers=auth,
    )
    assert review.status_code == 200
    review_id = review.json()["id"]

    # A standalone comment gets its own COMMENTED review with an empty body.
    standalone = await client.post(
        f"{pr_path}/comments",
        json={"body": "One more.", "path": "README.md", "line": 1},
        headers=auth,
    )
    assert standalone.status_code == 201

    comments = (await client.get(f"{pr_path}/comments")).json()
    assert [(c["body"], c["path"], c["line"], c["position"]) for c in comments] == [
        ("Rename this.", "src/app.py", 12, None),
        ("[x] looks done", "src/app.py", None, 3),
        ("One more.", "README.md", 1, None),
    ]
    assert comments[2] == standalone.json()
    assert [c["pull_request_review_id"] for c in comments[:2]] == [review_id, review_id]
    assert {c["user"]["login"] for c in comments} == {"reviewer"}
    assert (await client.get(pr_path)).json()["review_comments"] == 3

    reviews = (await client.get(f"{pr_path}/reviews")).json()
    assert [(r["id"], r["state"], r["body"]) for r in reviews] == [
        (review_id, "APPROVED", "Two small things."),
        (comments[2]["pull_request_review_id"], "COMMENTED", ""),
    ]


async def test_github_review_text_stays_out_of_issue_comments(
    github_env: GitHubClientEnv,
) -> None:
    """Checked against api.github.com: neither review bodies nor inline comments show up there."""
    client = github_env.client
    pr_path = await _open_pr(client, "No mirroring")
    review = await client.post(
        f"{pr_path}/reviews",
        json={"event": "COMMENT", "body": "Summary", "comments": [{"body": "Inline"}]},
        headers={"Authorization": "Bearer actor:reviewer"},
    )
    assert review.status_code == 200

    issue_comments = await client.get(f"{pr_path.replace('/pulls/', '/issues/')}/comments")
    assert issue_comments.status_code == 200
    assert issue_comments.json() == []
    assert [c["body"] for c in (await client.get(f"{pr_path}/comments")).json()] == ["Inline"]


@pytest.mark.parametrize(
    ("comments", "field", "code"),
    [
        ("nope", "comments", "invalid"),
        (["nope"], "comments", "invalid"),
        ([{"path": "a.py"}], "body", "missing_field"),
        ([{"body": "  "}], "body", "invalid"),
        ([{"body": 5}], "body", "invalid"),
        ([{"body": "x", "path": ""}], "path", "invalid"),
        ([{"body": "x", "line": "12"}], "line", "invalid"),
        ([{"body": "x", "line": True}], "line", "invalid"),
        ([{"body": "x", "line": 0}], "line", "invalid"),
        ([{"body": "x", "position": 2**63}], "position", "invalid"),
    ],
)
async def test_github_review_with_a_bad_inline_comment_saves_nothing(
    github_env: GitHubClientEnv, comments: object, field: str, code: str
) -> None:
    client = github_env.client
    pr_path = await _open_pr(client, "Bad inline comment")
    if isinstance(comments, list):
        comments = [{"body": "This one is fine."}, *comments]

    resp = await client.post(
        f"{pr_path}/reviews",
        json={"event": "COMMENT", "body": "Summary", "comments": comments},
        headers={"Authorization": "Bearer actor:reviewer"},
    )
    assert resp.status_code == 422
    assert resp.json()["errors"] == [
        {"resource": "PullRequestReviewComment", "field": field, "code": code}
    ]
    assert (await client.get(f"{pr_path}/reviews")).json() == []
    assert (await client.get(f"{pr_path}/comments")).json() == []


async def test_github_single_review_lookup_and_dismissal(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:reviewer"}
    pr_path = await _open_pr(client, "Dismissals")
    other_pr_path = await _open_pr(client, "Another PR")

    for event, state in (("APPROVE", "APPROVED"), ("REQUEST_CHANGES", "CHANGES_REQUESTED")):
        created = await client.post(
            f"{pr_path}/reviews", json={"event": event, "body": "Reasons"}, headers=auth
        )
        review = created.json()
        review_url = f"{pr_path}/reviews/{review['id']}"
        assert review["state"] == state
        fetched = await client.get(review_url)
        assert fetched.status_code == 200
        assert fetched.json() == review

        # Nothing below may change the review until a valid dismissal is sent.
        dismissal = {"message": "Out of date"}
        assert (await client.put(f"{review_url}/dismissals", json=dismissal)).status_code == 401
        for body, code in (({}, "missing_field"), ({"message": " "}, "invalid")):
            bad = await client.put(f"{review_url}/dismissals", json=body, headers=auth)
            assert bad.status_code == 422
            assert bad.json()["errors"] == [
                {"resource": "PullRequestReview", "field": "message", "code": code}
            ]
        for missing in (
            f"{other_pr_path}/reviews/{review['id']}",
            f"{pr_path}/reviews/9999",
            f"{pr_path}/reviews/abc",
            f"/github/repos/acme/support/pulls/9999/reviews/{review['id']}",
        ):
            assert (await client.get(missing)).status_code == 404
            gone = await client.put(f"{missing}/dismissals", json=dismissal, headers=auth)
            assert gone.status_code == 404
        assert (await client.get(review_url)).json() == review

        dismissed = await client.put(f"{review_url}/dismissals", json=dismissal, headers=auth)
        assert dismissed.status_code == 200
        assert dismissed.json() == {**review, "state": "DISMISSED"}
        assert (await client.get(review_url)).json()["state"] == "DISMISSED"

        again = await client.put(f"{review_url}/dismissals", json=dismissal, headers=auth)
        assert again.status_code == 422
        assert again.json()["errors"] == ["Can not dismiss a dismissed pull request review"]

    comment = await client.post(
        f"{pr_path}/reviews", json={"event": "COMMENT", "body": "Note"}, headers=auth
    )
    refused = await client.put(
        f"{pr_path}/reviews/{comment.json()['id']}/dismissals", json=dismissal, headers=auth
    )
    assert refused.status_code == 422
    assert refused.json()["errors"] == ["Can not dismiss a commented pull request review"]


async def test_github_pr_accessible_via_issue_endpoints(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:maintainer"}

    pr = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "PR via issue API", "body": "Initial PR body", "head": "feat/x"},
        headers=auth,
    )
    assert pr.status_code == 201
    pr_num = pr.json()["number"]

    as_issue = await client.get(f"/github/repos/acme/support/issues/{pr_num}")
    assert as_issue.status_code == 200
    assert as_issue.json()["title"] == "PR via issue API"
    assert as_issue.json()["state"] == "open"
    assert "pull_request" in as_issue.json()

    patched = await client.patch(
        f"/github/repos/acme/support/issues/{pr_num}",
        json={"title": "Renamed via PATCH /issues", "state": "closed"},
        headers=auth,
    )
    assert patched.status_code == 200
    assert patched.json()["title"] == "Renamed via PATCH /issues"
    assert patched.json()["state"] == "closed"
    assert "pull_request" in patched.json()

    pr_check = await client.get(f"/github/repos/acme/support/pulls/{pr_num}")
    assert pr_check.status_code == 200
    assert pr_check.json()["title"] == "Renamed via PATCH /issues"
    assert pr_check.json()["state"] == "closed"

    post_updated = await client.post(
        f"/github/repos/acme/support/issues/{pr_num}",
        json={"body": "Updated via POST /issues", "state": "open"},
        headers=auth,
    )
    assert post_updated.status_code == 200
    assert post_updated.json()["body"] == "Updated via POST /issues"
    assert post_updated.json()["state"] == "open"
    assert 'rel="deprecation"' in post_updated.headers["Link"]

    labels = await client.get(f"/github/repos/acme/support/issues/{pr_num}/labels")
    assert labels.status_code == 200
    assert labels.json() == []

    comments = await client.get(f"/github/repos/acme/support/issues/{pr_num}/comments")
    assert comments.status_code == 200
    assert comments.json() == []

    merged = await client.put(f"/github/repos/acme/support/pulls/{pr_num}/merge", headers=auth)
    assert merged.status_code == 200

    reopen_merged = await client.patch(
        f"/github/repos/acme/support/issues/{pr_num}",
        json={"state": "open"},
        headers=auth,
    )
    assert reopen_merged.status_code == 422

    # Missing issue/PR numbers still return 404 everywhere.
    for path in (
        "/github/repos/acme/support/issues/999999",
        "/github/repos/acme/support/issues/999999/labels",
        "/github/repos/acme/support/issues/999999/comments",
    ):
        missing = await client.get(path)
        assert missing.status_code == 404, path
    missing_patch = await client.patch(
        "/github/repos/acme/support/issues/999999",
        json={"title": "nope"},
        headers=auth,
    )
    assert missing_patch.status_code == 404


async def test_github_malformed_and_non_object_json_status_consistency(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {
        "Authorization": "Bearer actor:maintainer",
        "Content-Type": "application/json",
    }

    issue = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "JSON parsing test"},
        headers=auth,
    )
    assert issue.status_code == 201
    issue_num = issue.json()["number"]

    pr = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "PR JSON parsing test", "head": "feat/json"},
        headers=auth,
    )
    assert pr.status_code == 201
    pr_num = pr.json()["number"]

    endpoints = [
        ("POST", "/github/repos/acme/support/labels"),
        ("POST", "/github/repos/acme/support/issues"),
        ("PATCH", f"/github/repos/acme/support/issues/{issue_num}"),
        ("POST", f"/github/repos/acme/support/issues/{issue_num}/comments"),
        ("POST", "/github/repos/acme/support/pulls"),
        ("PATCH", f"/github/repos/acme/support/pulls/{pr_num}"),
    ]

    for method, path in endpoints:
        bad_syntax = await client.request(method, path, content=b"{bad json", headers=auth)
        assert bad_syntax.status_code == 400, f"{method} {path} -> {bad_syntax.status_code}"
        assert bad_syntax.json()["message"] == "Problems parsing JSON"
        assert bad_syntax.json()["status"] == "400"

        non_obj = await client.request(method, path, json=["not-an-object"], headers=auth)
        assert non_obj.status_code == 422, f"{method} {path} -> {non_obj.status_code}"
        assert non_obj.json()["status"] == "422"


async def test_label_color_validation_and_patch_endpoint(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "Bearer actor:triage-bot"}

    for bad_color in ["not-hex", "12345", "1234567", "gggggg", "#12345", "#zzzzzz", ""]:
        resp = await client.post(
            "/github/repos/acme/support/labels",
            json={"name": "bad-color", "color": bad_color},
            headers=auth,
        )
        assert resp.status_code == 422, bad_color
        body = resp.json()
        assert body["status"] == "422"
        assert body["errors"] == [{"resource": "Label", "field": "color", "code": "invalid"}]

    ok = await client.post(
        "/github/repos/acme/support/labels",
        json={"name": "hex-ok", "color": "#A1B2C3", "description": "Six hex digits"},
        headers=auth,
    )
    assert ok.status_code == 201
    assert ok.json()["color"] == "a1b2c3"
    assert ok.json()["description"] == "Six hex digits"

    patched = await client.patch(
        "/github/repos/acme/support/labels/billing",
        json={"new_name": "invoices", "color": "#00FF00", "description": "Money owed"},
        headers=auth,
    )
    assert patched.status_code == 200
    patched_body = patched.json()
    assert patched_body["name"] == "invoices"
    assert patched_body["color"] == "00ff00"
    assert patched_body["description"] == "Money owed"
    assert patched_body["url"].endswith("/labels/invoices")

    duplicate = await client.patch(
        "/github/repos/acme/support/labels/invoices",
        json={"new_name": "bug"},
        headers=auth,
    )
    assert duplicate.status_code == 422
    assert duplicate.json()["errors"] == [
        {"resource": "Label", "field": "new_name", "code": "already_exists"}
    ]

    missing = await client.patch(
        "/github/repos/acme/support/labels/does-not-exist",
        json={"color": "ffffff"},
        headers=auth,
    )
    assert missing.status_code == 404

    bad_patch_color = await client.patch(
        "/github/repos/acme/support/labels/bug",
        json={"color": "blue"},
        headers=auth,
    )
    assert bad_patch_color.status_code == 422
    assert bad_patch_color.json()["errors"] == [
        {"resource": "Label", "field": "color", "code": "invalid"}
    ]

    cleared = await client.patch(
        "/github/repos/acme/support/labels/bug",
        json={"description": None},
        headers=auth,
    )
    assert cleared.status_code == 200
    assert cleared.json()["description"] is None

    renamed_slash = await client.patch(
        "/github/repos/acme/support/labels/hex-ok",
        json={"new_name": "type/bug"},
        headers=auth,
    )
    assert renamed_slash.status_code == 200
    assert renamed_slash.json()["url"].endswith("/labels/type%2Fbug")

    patched_slash = await client.patch(
        "/github/repos/acme/support/labels/type%2Fbug",
        json={"color": "0000ff", "description": "Slashed label"},
        headers=auth,
    )
    assert patched_slash.status_code == 200
    assert patched_slash.json()["name"] == "type/bug"
    assert patched_slash.json()["color"] == "0000ff"
    assert patched_slash.json()["description"] == "Slashed label"


async def test_github_pr_issue_writes_without_shadow_issue(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "token actor:triage-bot"}
    conn = github_env.conn

    created = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "PR with issue-style writes", "head": "feat/pr-writes"},
        headers=auth,
    )
    assert created.status_code == 201
    pr_num = int(created.json()["number"])
    issues_before = int(conn.execute("SELECT COUNT(*) FROM github_issues").fetchone()[0])

    added = await client.post(
        f"/github/repos/acme/support/issues/{pr_num}/labels",
        json={"labels": ["billing"]},
        headers=auth,
    )
    assert added.status_code == 200
    assert [label["name"] for label in added.json()] == ["billing"]

    fetched = await client.get(f"/github/repos/acme/support/issues/{pr_num}/labels")
    assert fetched.status_code == 200
    assert [label["name"] for label in fetched.json()] == ["billing"]

    replaced = await client.put(
        f"/github/repos/acme/support/issues/{pr_num}/labels",
        json={"labels": ["bug", "billing"]},
        headers=auth,
    )
    assert replaced.status_code == 200
    assert [label["name"] for label in replaced.json()] == ["billing", "bug"]

    removed = await client.delete(
        f"/github/repos/acme/support/issues/{pr_num}/labels/billing",
        headers=auth,
    )
    assert removed.status_code == 200
    assert [label["name"] for label in removed.json()] == ["bug"]

    comment = await client.post(
        f"/github/repos/acme/support/issues/{pr_num}/comments",
        json={"body": "Looks good to me"},
        headers=auth,
    )
    assert comment.status_code == 201
    assert comment.json()["body"] == "Looks good to me"

    listed = await client.get(f"/github/repos/acme/support/issues/{pr_num}/comments")
    assert listed.status_code == 200
    assert [item["body"] for item in listed.json()] == ["Looks good to me"]

    # The issue view carries the PR's own labels and comment count.
    as_issue = await client.get(f"/github/repos/acme/support/issues/{pr_num}")
    assert as_issue.status_code == 200
    assert [label["name"] for label in as_issue.json()["labels"]] == ["bug"]
    assert as_issue.json()["comments"] == 1

    # GET /issues?labels= now includes labeled PRs with accurate counts.
    filtered = await client.get("/github/repos/acme/support/issues", params={"labels": "bug"})
    assert filtered.status_code == 200
    matched = next(item for item in filtered.json() if item["number"] == pr_num)
    assert matched["comments"] == 1
    assert [label["name"] for label in matched["labels"]] == ["bug"]

    unlabeled = await client.get("/github/repos/acme/support/issues", params={"labels": "billing"})
    assert pr_num not in [item["number"] for item in unlabeled.json()]

    pr_view = await client.get(f"/github/repos/acme/support/pulls/{pr_num}")
    assert pr_view.status_code == 200
    assert pr_view.json()["comments"] == 1
    assert [label["name"] for label in pr_view.json()["labels"]] == ["bug"]

    # PUT with an empty list clears the labels; a label name that does not exist is a 404.
    cleared = await client.put(
        f"/github/repos/acme/support/issues/{pr_num}/labels",
        json={"labels": []},
        headers=auth,
    )
    assert cleared.status_code == 200
    assert cleared.json() == []
    unknown_label = await client.delete(
        f"/github/repos/acme/support/issues/{pr_num}/labels/does-not-exist",
        headers=auth,
    )
    assert unknown_label.status_code == 404

    blank_comment = await client.post(
        f"/github/repos/acme/support/issues/{pr_num}/comments",
        json={"body": "   "},
        headers=auth,
    )
    assert blank_comment.status_code == 422

    # No shadow issue row was created for the PR.
    issues_after = int(conn.execute("SELECT COUNT(*) FROM github_issues").fetchone()[0])
    assert issues_after == issues_before

    missing = await client.post(
        "/github/repos/acme/support/issues/999999/labels",
        json={"labels": ["bug"]},
        headers=auth,
    )
    assert missing.status_code == 404


async def test_github_pr_comment_ids_share_the_issue_comment_counter(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "token actor:triage-bot"}

    issue = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Issue with a comment"},
        headers=auth,
    )
    assert issue.status_code == 201
    issue_num = int(issue.json()["number"])
    issue_comment = await client.post(
        f"/github/repos/acme/support/issues/{issue_num}/comments",
        json={"body": "On the issue"},
        headers=auth,
    )
    assert issue_comment.status_code == 201

    pr = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "PR with a comment", "head": "feat/comment-ids"},
        headers=auth,
    )
    assert pr.status_code == 201
    pr_num = int(pr.json()["number"])
    pr_comment = await client.post(
        f"/github/repos/acme/support/issues/{pr_num}/comments",
        json={"body": "On the pull request"},
        headers=auth,
    )
    assert pr_comment.status_code == 201

    # One counter across both tables: the ids differ and each one resolves to its own comment.
    assert pr_comment.json()["id"] != issue_comment.json()["id"]

    fetched_issue = await client.get(
        f"/github/repos/acme/support/issues/comments/{issue_comment.json()['id']}"
    )
    assert fetched_issue.status_code == 200
    assert fetched_issue.json()["body"] == "On the issue"

    fetched_pr = await client.get(
        f"/github/repos/acme/support/issues/comments/{pr_comment.json()['id']}"
    )
    assert fetched_pr.status_code == 200
    assert fetched_pr.json()["body"] == "On the pull request"
    assert fetched_pr.json()["issue_url"].endswith(f"/issues/{pr_num}")


async def test_github_issue_comment_edit_and_delete(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "token actor:triage-bot"}

    created = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Comment edits"},
        headers=auth,
    )
    issue_num = int(created.json()["number"])
    comment = await client.post(
        f"/github/repos/acme/support/issues/{issue_num}/comments",
        json={"body": "First draft"},
        headers=auth,
    )
    assert comment.status_code == 201
    comment_id = int(comment.json()["id"])

    patched = await client.patch(
        f"/github/repos/acme/support/issues/comments/{comment_id}",
        json={"body": "Second draft"},
        headers=auth,
    )
    assert patched.status_code == 200
    assert patched.json()["body"] == "Second draft"
    assert patched.json()["id"] == comment_id
    assert patched.json()["updated_at"] >= patched.json()["created_at"]

    blank = await client.patch(
        f"/github/repos/acme/support/issues/comments/{comment_id}",
        json={"body": "   "},
        headers=auth,
    )
    assert blank.status_code == 422

    unauthenticated = await client.patch(
        f"/github/repos/acme/support/issues/comments/{comment_id}",
        json={"body": "no auth"},
    )
    assert unauthenticated.status_code == 401

    # Another repo cannot see or touch this comment.
    other_repo = await client.get(
        f"/github/repos/acme/internal/issues/comments/{comment_id}", headers=auth
    )
    assert other_repo.status_code == 404
    other_patch = await client.patch(
        f"/github/repos/acme/internal/issues/comments/{comment_id}",
        json={"body": "nope"},
        headers=auth,
    )
    assert other_patch.status_code == 404

    deleted = await client.delete(
        f"/github/repos/acme/support/issues/comments/{comment_id}", headers=auth
    )
    assert deleted.status_code == 204
    gone = await client.get(f"/github/repos/acme/support/issues/comments/{comment_id}")
    assert gone.status_code == 404
    missing_delete = await client.delete(
        f"/github/repos/acme/support/issues/comments/{comment_id}", headers=auth
    )
    assert missing_delete.status_code == 404


async def test_github_milestones_crud_and_issue_attachment(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "token actor:triage-bot"}

    created = await client.post(
        "/github/repos/acme/support/milestones",
        json={"title": "v1.0", "description": "First release", "due_on": "2027-02-01T00:00:00Z"},
        headers=auth,
    )
    assert created.status_code == 201
    milestone = created.json()
    assert milestone["number"] == 1
    assert milestone["title"] == "v1.0"
    assert milestone["state"] == "open"
    assert milestone["open_issues"] == 0

    second = await client.post(
        "/github/repos/acme/support/milestones", json={"title": "v1.1"}, headers=auth
    )
    assert second.status_code == 201
    assert second.json()["number"] == 2

    bad_state = await client.post(
        "/github/repos/acme/support/milestones",
        json={"title": "bad", "state": "nope"},
        headers=auth,
    )
    assert bad_state.status_code == 422
    missing_title = await client.post(
        "/github/repos/acme/support/milestones", json={}, headers=auth
    )
    assert missing_title.status_code == 422

    # Attaching a milestone to an issue, then clearing it again.
    issue = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Milestoned issue", "milestone": 1},
        headers=auth,
    )
    assert issue.status_code == 201
    assert issue.json()["milestone"]["number"] == 1
    issue_num = int(issue.json()["number"])

    refreshed = await client.get("/github/repos/acme/support/milestones/1")
    assert refreshed.json()["open_issues"] == 1

    unknown_milestone = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Bad milestone", "milestone": 99},
        headers=auth,
    )
    assert unknown_milestone.status_code == 422

    cleared = await client.patch(
        f"/github/repos/acme/support/issues/{issue_num}",
        json={"milestone": None},
        headers=auth,
    )
    assert cleared.status_code == 200
    assert cleared.json()["milestone"] is None

    # State filtering and closing a milestone.
    closed = await client.patch(
        "/github/repos/acme/support/milestones/2", json={"state": "closed"}, headers=auth
    )
    assert closed.status_code == 200
    assert closed.json()["state"] == "closed"
    assert closed.json()["closed_at"] is not None

    open_only = await client.get("/github/repos/acme/support/milestones", params={"state": "open"})
    assert [m["number"] for m in open_only.json()] == [1]
    closed_only = await client.get(
        "/github/repos/acme/support/milestones", params={"state": "closed"}
    )
    assert [m["number"] for m in closed_only.json()] == [2]
    everything = await client.get("/github/repos/acme/support/milestones", params={"state": "all"})
    assert [m["number"] for m in everything.json()] == [1, 2]

    # Deleting a milestone clears the issue references and returns 204.
    reattached = await client.patch(
        f"/github/repos/acme/support/issues/{issue_num}",
        json={"milestone": 1},
        headers=auth,
    )
    assert reattached.json()["milestone"]["number"] == 1

    deleted = await client.delete("/github/repos/acme/support/milestones/1", headers=auth)
    assert deleted.status_code == 204
    gone = await client.get("/github/repos/acme/support/milestones/1")
    assert gone.status_code == 404
    after_delete = await client.get(f"/github/repos/acme/support/issues/{issue_num}")
    assert after_delete.json()["milestone"] is None
    assert (
        await client.delete("/github/repos/acme/support/milestones/1", headers=auth)
    ).status_code == 404


async def test_github_pr_comment_edits_and_id_monotonicity(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "token actor:triage-bot"}

    pr = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "PR comment edits", "head": "feat/pr-comment-edits"},
        headers=auth,
    )
    pr_num = int(pr.json()["number"])
    created = await client.post(
        f"/github/repos/acme/support/issues/{pr_num}/comments",
        json={"body": "First pass"},
        headers=auth,
    )
    assert created.status_code == 201
    comment_id = int(created.json()["id"])

    patched = await client.patch(
        f"/github/repos/acme/support/issues/comments/{comment_id}",
        json={"body": "Second pass"},
        headers=auth,
    )
    assert patched.status_code == 200
    assert patched.json()["body"] == "Second pass"
    assert patched.json()["issue_url"].endswith(f"/issues/{pr_num}")

    non_string = await client.patch(
        f"/github/repos/acme/support/issues/comments/{comment_id}",
        json={"body": 7},
        headers=auth,
    )
    assert non_string.status_code == 422

    unauthenticated = await client.delete(
        f"/github/repos/acme/support/issues/comments/{comment_id}"
    )
    assert unauthenticated.status_code == 401
    cross_repo = await client.delete(
        f"/github/repos/acme/internal/issues/comments/{comment_id}", headers=auth
    )
    assert cross_repo.status_code == 404

    deleted = await client.delete(
        f"/github/repos/acme/support/issues/comments/{comment_id}", headers=auth
    )
    assert deleted.status_code == 204
    assert deleted.headers["X-GitHub-Api-Version"] == "2022-11-28"

    # Deleting the newest comment must not hand its id to the next one.
    fresh = await client.post(
        f"/github/repos/acme/support/issues/{pr_num}/comments",
        json={"body": "After the delete"},
        headers=auth,
    )
    assert fresh.status_code == 201
    assert int(fresh.json()["id"]) > comment_id


async def test_github_milestone_sorting_pagination_and_reopen(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "token actor:triage-bot"}

    dated_late = await client.post(
        "/github/repos/acme/support/milestones",
        json={"title": "late", "due_on": "2027-03-01T00:00:00Z"},
        headers=auth,
    )
    dated_early = await client.post(
        "/github/repos/acme/support/milestones",
        json={"title": "early", "due_on": "2027-02-01T00:00:00Z"},
        headers=auth,
    )
    undated = await client.post(
        "/github/repos/acme/support/milestones", json={"title": "undated"}, headers=auth
    )
    assert dated_late.status_code == dated_early.status_code == undated.status_code == 201

    ascending = await client.get("/github/repos/acme/support/milestones")
    assert [m["title"] for m in ascending.json()] == ["early", "late", "undated"]

    descending = await client.get(
        "/github/repos/acme/support/milestones", params={"direction": "desc"}
    )
    # Undated milestones stay last in both directions.
    assert [m["title"] for m in descending.json()] == ["late", "early", "undated"]

    by_completeness = await client.get(
        "/github/repos/acme/support/milestones", params={"sort": "completeness"}
    )
    assert [m["title"] for m in by_completeness.json()] == ["late", "early", "undated"]

    page_one = await client.get(
        "/github/repos/acme/support/milestones", params={"per_page": 2, "page": 1}
    )
    assert len(page_one.json()) == 2
    assert 'rel="next"' in page_one.headers["Link"]
    page_two = await client.get(
        "/github/repos/acme/support/milestones", params={"per_page": 2, "page": 2}
    )
    assert len(page_two.json()) == 1

    # Closed counts, then reopening clears closed_at.
    closed = await client.patch(
        "/github/repos/acme/support/milestones/1", json={"state": "closed"}, headers=auth
    )
    assert closed.status_code == 200
    assert closed.json()["closed_at"] is not None
    reopened = await client.patch(
        "/github/repos/acme/support/milestones/1", json={"state": "open"}, headers=auth
    )
    assert reopened.status_code == 200
    assert reopened.json()["closed_at"] is None
    assert reopened.json()["state"] == "open"

    issue = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Closes into milestone", "milestone": 1},
        headers=auth,
    )
    assert issue.status_code == 201
    await client.patch(
        f"/github/repos/acme/support/issues/{issue.json()['number']}",
        json={"state": "closed"},
        headers=auth,
    )
    counts = await client.get("/github/repos/acme/support/milestones/1")
    assert counts.json()["open_issues"] == 0
    assert counts.json()["closed_issues"] == 1

    for bad in (True, "1"):
        invalid = await client.post(
            "/github/repos/acme/support/issues",
            json={"title": "bad milestone", "milestone": bad},
            headers=auth,
        )
        assert invalid.status_code == 422, bad


async def test_github_stale_db_migrates_pr_review_dismissed_check() -> None:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    try:
        conn.executescript(
            """
            CREATE TABLE github_repos (
                id INTEGER PRIMARY KEY,
                owner TEXT NOT NULL,
                name TEXT NOT NULL,
                full_name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                private INTEGER NOT NULL DEFAULT 0,
                default_branch TEXT NOT NULL DEFAULT 'main',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE github_issues (
                id INTEGER PRIMARY KEY,
                repo_id INTEGER NOT NULL REFERENCES github_repos (id) ON DELETE CASCADE,
                number INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
                author TEXT NOT NULL,
                assignee TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                closed_at TEXT,
                UNIQUE (repo_id, number)
            );
            CREATE TABLE github_pull_requests (
                id INTEGER PRIMARY KEY,
                repo_id INTEGER NOT NULL REFERENCES github_repos (id) ON DELETE CASCADE,
                number INTEGER NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed')),
                head_branch TEXT NOT NULL,
                base_branch TEXT NOT NULL DEFAULT 'main',
                author TEXT NOT NULL,
                draft INTEGER NOT NULL DEFAULT 0,
                merged INTEGER NOT NULL DEFAULT 0,
                merged_at TEXT,
                merge_commit_sha TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (repo_id, number)
            );
            CREATE TABLE github_pr_reviews (
                id INTEGER PRIMARY KEY,
                pr_id INTEGER NOT NULL REFERENCES github_pull_requests (id) ON DELETE CASCADE,
                author TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('APPROVED', 'CHANGES_REQUESTED', 'COMMENTED')),
                body TEXT NOT NULL DEFAULT '',
                submitted_at TEXT NOT NULL
            );
            INSERT INTO github_repos
                (id, owner, name, full_name, description, private, default_branch,
                 created_at, updated_at)
            VALUES (1, 'acme', 'support', 'acme/support', '', 0, 'main',
                    '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z');
            INSERT INTO github_pull_requests
                (id, repo_id, number, title, body, state, head_branch, base_branch, author,
                 draft, merged, created_at, updated_at)
            VALUES (1, 1, 5, 'Legacy PR', '', 'open', 'fix/legacy', 'main', 'contributor',
                    0, 0, '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z');
            INSERT INTO github_pr_reviews (id, pr_id, author, state, body, submitted_at)
            VALUES (10, 1, 'reviewer', 'APPROVED', 'Looks good', '2026-12-01T01:00:00Z');
            """
        )
        twin = GitHubTwin()
        twin.initialize(conn, None)

        # Inline comments attached to the migrated review must stay intact after dismissal.
        conn.execute(
            "INSERT INTO github_pr_review_comments "
            "(review_id, path, line, position, body, created_at, updated_at) "
            "VALUES (10, 'src/app.py', 4, NULL, 'Nit on line 4', "
            "'2026-12-01T01:00:00Z', '2026-12-01T01:00:00Z')"
        )
        conn.commit()

        app = FastAPI()
        app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            auth = {"Authorization": "Bearer actor:maintainer"}
            dismissed = await client.put(
                "/github/repos/acme/support/pulls/5/reviews/10/dismissals",
                json={"message": "Outdated after force push"},
                headers=auth,
            )
            assert dismissed.status_code == 200
            assert dismissed.json()["state"] == "DISMISSED"

            comments = await client.get("/github/repos/acme/support/pulls/5/comments")
            assert comments.status_code == 200
            assert [c["body"] for c in comments.json()] == ["Nit on line 4"]
    finally:
        conn.close()


async def test_github_delete_slashed_label_routes(github_env: GitHubClientEnv) -> None:
    client = github_env.client
    auth = {"Authorization": "token actor:triage-bot"}

    created_label = await client.post(
        "/github/repos/acme/support/labels",
        json={"name": "type/bug", "color": "d73a4a"},
        headers=auth,
    )
    assert created_label.status_code == 201

    issue = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Issue with slashed label", "labels": ["type/bug"]},
        headers=auth,
    )
    assert issue.status_code == 201
    issue_num = int(issue.json()["number"])

    pr = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "PR with slashed label", "head": "fix/slashed-label"},
        headers=auth,
    )
    assert pr.status_code == 201
    pr_num = int(pr.json()["number"])
    pr_labeled = await client.post(
        f"/github/repos/acme/support/issues/{pr_num}/labels",
        json={"labels": ["type/bug"]},
        headers=auth,
    )
    assert pr_labeled.status_code == 200

    rm_issue = await client.delete(
        f"/github/repos/acme/support/issues/{issue_num}/labels/type%2Fbug",
        headers=auth,
    )
    assert rm_issue.status_code == 200
    assert rm_issue.json() == []

    rm_pr = await client.delete(
        f"/github/repos/acme/support/issues/{pr_num}/labels/type%2Fbug",
        headers=auth,
    )
    assert rm_pr.status_code == 200
    assert rm_pr.json() == []

    deleted = await client.delete(
        "/github/repos/acme/support/labels/type%2Fbug",
        headers=auth,
    )
    assert deleted.status_code == 204


async def test_github_milestone_completeness_sort_and_pr_counts_and_comment_validation(
    github_env: GitHubClientEnv,
) -> None:
    client = github_env.client
    auth = {"Authorization": "token actor:triage-bot"}

    # Create three milestones: #1 -> 0% (0/3), #2 -> 100% (2/2), #3 -> 50% (1/2).
    for title in ("zero-pct", "full-pct", "half-pct"):
        resp = await client.post(
            "/github/repos/acme/support/milestones",
            json={"title": title},
            headers=auth,
        )
        assert resp.status_code == 201

    for _ in range(3):
        await client.post(
            "/github/repos/acme/support/issues",
            json={"title": "open-0", "milestone": 1},
            headers=auth,
        )
    for _ in range(2):
        created = await client.post(
            "/github/repos/acme/support/issues",
            json={"title": "closed-100", "milestone": 2},
            headers=auth,
        )
        await client.patch(
            f"/github/repos/acme/support/issues/{created.json()['number']}",
            json={"state": "closed"},
            headers=auth,
        )
    half_open = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "open-50", "milestone": 3},
        headers=auth,
    )
    half_closed = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "closed-50", "milestone": 3},
        headers=auth,
    )
    await client.patch(
        f"/github/repos/acme/support/issues/{half_closed.json()['number']}",
        json={"state": "closed"},
        headers=auth,
    )
    assert half_open.status_code == 201

    asc = await client.get(
        "/github/repos/acme/support/milestones",
        params={"sort": "completeness", "direction": "asc"},
    )
    assert [m["title"] for m in asc.json()] == ["zero-pct", "half-pct", "full-pct"]

    desc = await client.get(
        "/github/repos/acme/support/milestones",
        params={"sort": "completeness", "direction": "desc"},
    )
    assert [m["title"] for m in desc.json()] == ["full-pct", "half-pct", "zero-pct"]

    # PR head/base repo objects report live open_issues_count (4 open issues + 1 open PR = 5).
    pr = await client.post(
        "/github/repos/acme/support/pulls",
        json={"title": "Count check PR", "head": "feat/counts"},
        headers=auth,
    )
    assert pr.status_code == 201
    pr_num = int(pr.json()["number"])
    repo_count = (await client.get("/github/repos/acme/support")).json()["open_issues_count"]
    pr_body = (await client.get(f"/github/repos/acme/support/pulls/{pr_num}")).json()
    assert repo_count == 5
    assert pr_body["head"]["repo"]["open_issues_count"] == repo_count
    assert pr_body["base"]["repo"]["open_issues_count"] == repo_count

    # Standalone PR comments reject invalid body/path/line types and out-of-range ints with 422.
    for bad_payload in (
        {"body": 123},
        {"body": "ok", "path": ["a"]},
        {"body": "ok", "line": True},
        {"body": "ok", "line": 0},
        {"body": "ok", "line": -1},
        {"body": "ok", "line": 2**64},
    ):
        resp = await client.post(
            f"/github/repos/acme/support/pulls/{pr_num}/comments",
            json=bad_payload,
            headers=auth,
        )
        assert resp.status_code == 422, bad_payload
