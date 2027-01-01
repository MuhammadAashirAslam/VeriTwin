"""Integration tests for GitHub twin wire depth: contents, trees, raw, labels, PR mirroring."""

from __future__ import annotations

import base64
import hashlib
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins._conformance.suite import assert_twin_conforms
from veritwin.twins.github import GitHubTwin
from veritwin.twins.github.seeds import get_github_seed


@dataclass(frozen=True, slots=True)
class GitHubDepthEnv:
    twin: GitHubTwin
    client: AsyncClient
    conn: sqlite3.Connection


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _git_blob_sha(text: str) -> str:
    raw = text.encode("utf-8")
    return hashlib.sha1(f"blob {len(raw)}\0".encode("ascii") + raw).hexdigest()


@pytest.fixture
async def depth_env() -> AsyncIterator[GitHubDepthEnv]:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    seed = get_github_seed()
    seed["repos"].append(
        {
            "owner": "acme",
            "name": "private-ops",
            "description": "Private runbooks",
            "private": True,
            "default_branch": "main",
        }
    )
    seed["files"].append(
        {
            "repo": "acme/private-ops",
            "branch": "main",
            "path": "secrets/checklist.md",
            "content": "Rotate keys quarterly.\n",
        }
    )
    # Add an issue matching backend PR #10 to verify review/comment mirroring.
    seed["issues"].append(
        {
            "repo": "acme/backend",
            "number": 10,
            "title": "Mirrored tracking issue for PR #10",
            "body": "Tracks review comments.",
            "state": "open",
            "author": "maintainer",
            "labels": ["bug"],
        }
    )

    twin = GitHubTwin()
    twin.initialize(conn, seed)

    app = FastAPI(title="VeriTwin GitHub Depth Test")
    app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        try:
            yield GitHubDepthEnv(twin=twin, client=client, conn=conn)
        finally:
            conn.close()


def test_github_depth_conformance_and_tables() -> None:
    report = assert_twin_conforms(GitHubTwin(), fixture=get_github_seed())
    assert report.twin_name == "github"
    assert "github_repo_files" in report.tables_verified
    assert report.tool_count == 15
    assert "plugin_isolation" in report.checks_passed
    assert "seed_integrity" in report.checks_passed


async def test_contents_put_get_conflict_and_directory_listing(depth_env: GitHubDepthEnv) -> None:
    client = depth_env.client
    auth = {"Authorization": "Bearer actor:docs-bot"}

    # Seeded root directory listing and nested file read.
    root_listing = await client.get("/github/repos/acme/support/contents")
    assert root_listing.status_code == 200
    root_entries = {e["name"]: e["type"] for e in root_listing.json()}
    assert root_entries == {"README.md": "file", "config": "dir", "docs": "dir"}

    seeded_file = await client.get("/github/repos/acme/support/contents/docs/refund-policy.md")
    assert seeded_file.status_code == 200
    body = seeded_file.json()
    assert body["type"] == "file"
    assert body["encoding"] == "base64"
    decoded = base64.b64decode(body["content"]).decode("utf-8")
    assert "Refund Policy" in decoded

    # Nested multi-segment PUT creates a new file (201) with Git blob SHA-1.
    v1_text = "# Runbook v1\n\nStep 1: Verify charge.\n"
    put_v1 = await client.put(
        "/github/repos/acme/support/contents/docs/guides/runbook.md",
        json={"message": "Add runbook", "content": _b64(v1_text)},
        headers=auth,
    )
    assert put_v1.status_code == 201
    v1_sha = _git_blob_sha(v1_text)
    assert put_v1.json()["content"]["sha"] == v1_sha
    assert put_v1.json()["content"]["path"] == "docs/guides/runbook.md"
    assert len(put_v1.json()["commit"]["sha"]) == 40
    assert put_v1.json()["commit"]["message"] == "Add runbook"

    # GET back with outer slashes stripped.
    get_v1 = await client.get("/github/repos/acme/support/contents//docs/guides/runbook.md/")
    assert get_v1.status_code == 200
    assert get_v1.json()["sha"] == v1_sha
    assert base64.b64decode(get_v1.json()["content"]).decode("utf-8") == v1_text

    # SHA mismatch returns 409 Conflict.
    v2_text = "# Runbook v2\n\nStep 2: Reuse idempotency key.\n"
    conflict = await client.put(
        "/github/repos/acme/support/contents/docs/guides/runbook.md",
        json={"message": "Update runbook", "content": _b64(v2_text), "sha": "0" * 40},
        headers=auth,
    )
    assert conflict.status_code == 409
    assert "does not match" in conflict.json()["message"]

    # Matching SHA updates file (200).
    put_v2 = await client.put(
        "/github/repos/acme/support/contents/docs/guides/runbook.md",
        json={"message": "Update runbook", "content": _b64(v2_text), "sha": v1_sha},
        headers=auth,
    )
    assert put_v2.status_code == 200
    assert put_v2.json()["content"]["sha"] == _git_blob_sha(v2_text)

    # Directory listing at docs/ now includes both guides dir and refund-policy.md file.
    docs_listing = await client.get("/github/repos/acme/support/contents/docs")
    assert docs_listing.status_code == 200
    docs_entries = {e["name"]: e["type"] for e in docs_listing.json()}
    assert docs_entries == {"guides": "dir", "refund-policy.md": "file"}

    # Invalid base64 & missing file & traversal errors.
    bad_b64 = await client.put(
        "/github/repos/acme/support/contents/docs/bad.txt",
        json={"message": "Bad b64", "content": "not!base64!"},
        headers=auth,
    )
    assert bad_b64.status_code == 422

    missing = await client.get("/github/repos/acme/support/contents/does/not/exist.md")
    assert missing.status_code == 404

    traversal = await client.get("/github/repos/acme/support/contents/docs/..%2Fsecret.md")
    assert traversal.status_code == 400


async def test_git_trees_recursive_and_slash_branch(depth_env: GitHubDepthEnv) -> None:
    client = depth_env.client
    auth = {"Authorization": "Bearer actor:dev"}

    top_tree = await client.get("/github/repos/acme/support/git/trees/main")
    assert top_tree.status_code == 200
    assert top_tree.json()["truncated"] is False
    top_entries = {e["path"]: e["type"] for e in top_tree.json()["tree"]}
    assert top_entries == {"README.md": "blob", "config": "tree", "docs": "tree"}

    rec_tree = await client.get("/github/repos/acme/support/git/trees/main?recursive=1")
    assert rec_tree.status_code == 200
    rec_paths = [e["path"] for e in rec_tree.json()["tree"]]
    assert rec_paths == ["README.md", "config/limits.yaml", "docs/refund-policy.md"]
    assert all(e["type"] == "blob" and e["mode"] == "100644" for e in rec_tree.json()["tree"])

    # Branch name containing a slash.
    create_resp = await client.put(
        "/github/repos/acme/support/contents/guides/alpha.md",
        json={
            "message": "Add alpha guide",
            "content": _b64("alpha\n"),
            "branch": "feature/docs-v2",
        },
        headers=auth,
    )
    assert create_resp.status_code == 201

    slash_tree = await client.get(
        "/github/repos/acme/support/git/trees/feature/docs-v2?recursive=1"
    )
    assert slash_tree.status_code == 200
    assert [e["path"] for e in slash_tree.json()["tree"]] == ["guides/alpha.md"]

    missing_branch = await client.get("/github/repos/acme/support/git/trees/no-such-branch")
    assert missing_branch.status_code == 404


async def test_raw_file_endpoint_auth_and_content(depth_env: GitHubDepthEnv) -> None:
    client = depth_env.client
    auth = {"Authorization": "token actor:ops"}

    pub_raw = await client.get("/github/raw/acme/support/main/docs/refund-policy.md")
    assert pub_raw.status_code == 200
    assert pub_raw.headers["content-type"].startswith("text/plain")
    assert "Refund Policy" in pub_raw.text

    priv_unauth = await client.get("/github/raw/acme/private-ops/main/secrets/checklist.md")
    assert priv_unauth.status_code == 404

    priv_bad_auth = await client.get(
        "/github/raw/acme/private-ops/main/secrets/checklist.md",
        headers={"Authorization": "Basic bogus"},
    )
    assert priv_bad_auth.status_code == 401

    priv_auth = await client.get(
        "/github/raw/acme/private-ops/main/secrets/checklist.md",
        headers=auth,
    )
    assert priv_auth.status_code == 200
    assert priv_auth.text == "Rotate keys quarterly.\n"

    missing_raw = await client.get("/github/raw/acme/support/main/missing.txt")
    assert missing_raw.status_code == 404


async def test_issue_labels_get_post_put_delete(depth_env: GitHubDepthEnv) -> None:
    client = depth_env.client
    auth = {"Authorization": "Bearer actor:triage"}

    initial = await client.get("/github/repos/acme/support/issues/42/labels")
    assert initial.status_code == 200
    assert [lbl["name"] for lbl in initial.json()] == ["billing", "refund"]

    # POST object form auto-creates missing label.
    added_obj = await client.post(
        "/github/repos/acme/support/issues/42/labels",
        json={"labels": ["triaged"]},
        headers=auth,
    )
    assert added_obj.status_code == 200
    assert [lbl["name"] for lbl in added_obj.json()] == ["billing", "refund", "triaged"]

    # POST list form also supported.
    added_list = await client.post(
        "/github/repos/acme/support/issues/42/labels",
        json=["needs-info"],
        headers=auth,
    )
    assert added_list.status_code == 200
    assert [lbl["name"] for lbl in added_list.json()] == [
        "billing",
        "needs-info",
        "refund",
        "triaged",
    ]

    # PUT replaces labels.
    replaced = await client.put(
        "/github/repos/acme/support/issues/42/labels",
        json={"labels": ["verified", "billing"]},
        headers=auth,
    )
    assert replaced.status_code == 200
    assert [lbl["name"] for lbl in replaced.json()] == ["billing", "verified"]

    # DELETE removes one label and returns remaining.
    deleted = await client.delete(
        "/github/repos/acme/support/issues/42/labels/billing",
        headers=auth,
    )
    assert deleted.status_code == 200
    assert [lbl["name"] for lbl in deleted.json()] == ["verified"]


async def test_label_spaces_patch_and_put_replacement(depth_env: GitHubDepthEnv) -> None:
    client = depth_env.client
    auth = {"Authorization": "Bearer actor:triage"}
    spaced = "good first issue"
    encoded = "good%20first%20issue"
    renamed = "help wanted"
    renamed_encoded = "help%20wanted"

    created = await client.post(
        "/github/repos/acme/support/labels",
        json={"name": spaced, "color": "#00FF00", "description": "Starter"},
        headers=auth,
    )
    assert created.status_code == 201
    assert created.json()["name"] == spaced
    assert created.json()["color"] == "00ff00"
    assert created.json()["url"].endswith(f"/labels/{encoded}")

    listed = await client.get("/github/repos/acme/support/labels")
    assert listed.status_code == 200
    assert spaced in [lbl["name"] for lbl in listed.json()]

    patched = await client.patch(
        f"/github/repos/acme/support/labels/{encoded}",
        json={"new_name": renamed, "description": "Renamed label"},
        headers=auth,
    )
    assert patched.status_code == 200
    assert patched.json()["name"] == renamed
    assert patched.json()["description"] == "Renamed label"
    assert patched.json()["url"].endswith(f"/labels/{renamed_encoded}")

    old_name = await client.get(
        "/github/repos/acme/support/labels",
    )
    assert spaced not in [lbl["name"] for lbl in old_name.json()]
    assert renamed in [lbl["name"] for lbl in old_name.json()]

    cleared = await client.patch(
        f"/github/repos/acme/support/labels/{renamed_encoded}",
        json={"description": None},
        headers=auth,
    )
    assert cleared.status_code == 200
    assert cleared.json()["description"] is None

    # Attach the spaced label to issue #42 and round-trip through URL-encoded paths.
    added = await client.post(
        "/github/repos/acme/support/issues/42/labels",
        json={"labels": [renamed]},
        headers=auth,
    )
    assert added.status_code == 200
    assert renamed in [lbl["name"] for lbl in added.json()]

    renamed_back = await client.patch(
        f"/github/repos/acme/support/labels/{renamed_encoded}",
        json={"new_name": spaced},
        headers=auth,
    )
    assert renamed_back.status_code == 200
    assert renamed_back.json()["name"] == spaced
    issue_labels = await client.get("/github/repos/acme/support/issues/42/labels")
    assert issue_labels.status_code == 200
    spaced_entries = [lbl for lbl in issue_labels.json() if lbl["name"] == spaced]
    assert len(spaced_entries) == 1
    assert spaced_entries[0]["url"].endswith(f"/labels/{encoded}")

    removed = await client.delete(
        f"/github/repos/acme/support/issues/42/labels/{encoded}",
        headers=auth,
    )
    assert removed.status_code == 200
    assert spaced not in [lbl["name"] for lbl in removed.json()]

    # PUT replaces the whole label set on the issue; an empty list clears it.
    replaced = await client.put(
        "/github/repos/acme/support/issues/42/labels",
        json={"labels": [renamed]},
        headers=auth,
    )
    assert replaced.status_code == 200
    assert [lbl["name"] for lbl in replaced.json()] == [renamed]
    cleared_issue = await client.put(
        "/github/repos/acme/support/issues/42/labels",
        json={"labels": []},
        headers=auth,
    )
    assert cleared_issue.status_code == 200
    assert cleared_issue.json() == []

    deleted_repo_label = await client.delete(
        f"/github/repos/acme/support/labels/{renamed_encoded}",
        headers=auth,
    )
    assert deleted_repo_label.status_code == 204


async def test_pr_review_and_comment_mirroring(depth_env: GitHubDepthEnv) -> None:
    client = depth_env.client
    auth = {"Authorization": "Bearer actor:reviewer"}

    # Inline PR comment on PR #10 (matching issue #10 exists).
    comment_resp = await client.post(
        "/github/repos/acme/backend/pulls/10/comments",
        json={"body": "Please double-check retry backoff.", "path": "worker.py", "line": 48},
        headers=auth,
    )
    assert comment_resp.status_code == 201
    comment_data = comment_resp.json()
    assert comment_data["body"] == "Please double-check retry backoff."
    assert comment_data["path"] == "worker.py"
    assert comment_data["line"] == 48

    pr_comments = await client.get("/github/repos/acme/backend/pulls/10/comments")
    assert pr_comments.status_code == 200
    assert len(pr_comments.json()) == 1
    assert pr_comments.json()[0]["path"] == "worker.py"
    assert pr_comments.json()[0]["line"] == 48
    assert pr_comments.json()[0]["body"] == "Please double-check retry backoff."

    # Non-empty review mirrors into issue comments.
    review_resp = await client.post(
        "/github/repos/acme/backend/pulls/10/reviews",
        json={"event": "REQUEST_CHANGES", "body": "Add duplicate key test."},
        headers=auth,
    )
    assert review_resp.status_code == 200

    # Empty review body should NOT be mirrored.
    empty_review = await client.post(
        "/github/repos/acme/backend/pulls/10/reviews",
        json={"event": "APPROVE", "body": "   "},
        headers=auth,
    )
    assert empty_review.status_code == 200

    issue_comments = await client.get("/github/repos/acme/backend/issues/10/comments")
    assert issue_comments.status_code == 200
    bodies = [c["body"] for c in issue_comments.json()]
    assert bodies == ["Please double-check retry backoff.", "Add duplicate key test."]

    # PR #11 has no matching issue #11, so posting succeeds cleanly without mirroring.
    pr11_comment = await client.post(
        "/github/repos/acme/backend/pulls/11/comments",
        json={"body": "Looks good so far."},
        headers=auth,
    )
    assert pr11_comment.status_code == 201


async def test_new_mcp_tools_visible_via_rest(depth_env: GitHubDepthEnv) -> None:
    tools = {tool.name: tool for tool in depth_env.twin.mcp_tools()}
    expected = {
        "github_get_file_contents",
        "github_put_file_contents",
        "github_get_tree",
        "github_add_issue_labels",
    }
    assert expected.issubset(tools)

    put_res = await tools["github_put_file_contents"].handler(
        depth_env.conn,
        {
            "owner": "acme",
            "repo": "support",
            "path": "docs/mcp-note.md",
            "message": "Write via MCP",
            "content": _b64("Created by MCP tool.\n"),
        },
    )
    assert put_res["content"]["path"] == "docs/mcp-note.md"

    get_res = await tools["github_get_file_contents"].handler(
        depth_env.conn,
        {"owner": "acme", "repo": "support", "path": "docs/mcp-note.md"},
    )
    assert base64.b64decode(get_res["content"]).decode("utf-8") == "Created by MCP tool.\n"

    tree_res = await tools["github_get_tree"].handler(
        depth_env.conn,
        {"owner": "acme", "repo": "support", "tree_sha": "main", "recursive": True},
    )
    assert "docs/mcp-note.md" in [e["path"] for e in tree_res["tree"]]

    label_res = await tools["github_add_issue_labels"].handler(
        depth_env.conn,
        {"owner": "acme", "repo": "support", "issue_number": 43, "labels": ["escalated"]},
    )
    assert "escalated" in [lbl["name"] for lbl in label_res["labels"]]

    # Verify all MCP writes are visible over REST.
    raw_rest = await depth_env.client.get("/github/raw/acme/support/main/docs/mcp-note.md")
    assert raw_rest.status_code == 200
    assert raw_rest.text == "Created by MCP tool.\n"

    labels_rest = await depth_env.client.get("/github/repos/acme/support/issues/43/labels")
    assert labels_rest.status_code == 200
    assert "escalated" in [lbl["name"] for lbl in labels_rest.json()]


def test_github_fidelity_hooks(depth_env: GitHubDepthEnv) -> None:
    twin = depth_env.twin

    stubs = twin.declared_stubs()
    stub_paths = {pattern for _, pattern, _ in stubs}
    assert "/repos/*/*/actions/secrets" in stub_paths
    assert "/repos/*/*/actions/runs" in stub_paths

    absent = twin.absent_paths()
    absent_pairs = {(method, pattern) for method, pattern, _ in absent}
    assert ("DELETE", "/repos/*/*/issues/*") in absent_pairs
    assert ("*", "/v1/*") in absent_pairs
    assert ("*", "/api/*") in absent_pairs

    # Missing Authorization header passes through (lets absent_paths / public routes run).
    assert twin.authenticate_request("DELETE", "/repos/acme/support/issues/42", {}) is None
    assert twin.authenticate_request("GET", "/raw/acme/support/main/README.md", {}) is None

    # Valid Bearer or token auth passes.
    for valid_header in (
        "Bearer ghp_123",
        "Bearer github_pat_abc123",
        "token actor:bot",
    ):
        assert (
            twin.authenticate_request(
                "GET", "/repos/acme/support/actions/secrets", {"Authorization": valid_header}
            )
            is None
        )

    # Empty or invalid Authorization header is rejected with 401 Bad credentials.
    for bad_header in (
        "",
        "   ",
        "Bearer ",
        "Bearer definitely-not-a-valid-token",
        "Basic abc123",
        "token",
    ):
        res = twin.authenticate_request(
            "GET", "/repos/acme/support/actions/secrets", {"Authorization": bad_header}
        )
        assert res is not None
        status, payload = res
        assert status == 401
        assert payload["message"] == "Bad credentials"
        assert payload["status"] == "401"
