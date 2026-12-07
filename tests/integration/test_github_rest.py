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
    assert [i["number"] for i in page1.json()] == [1, 2]
    assert 'rel="next"' in page1.headers["Link"]
    assert 'rel="last"' in page1.headers["Link"]

    filtered = await client.get(
        "/github/repos/acme/support/issues",
        params={"labels": "billing"},
    )
    assert [i["number"] for i in filtered.json()] == [2, 4]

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

    invalid_title = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "   "},
        headers=auth,
    )
    assert invalid_title.status_code == 422

    bad_label_del = await client.delete(
        "/github/repos/acme/support/labels/does-not-exist",
        headers=auth,
    )
    assert bad_label_del.status_code == 404
