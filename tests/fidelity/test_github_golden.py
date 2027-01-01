"""Offline golden replay test suite comparing GitHubTwin against live GitHub recordings."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from tests.fidelity._comparator import (
    DEFAULT_VALUE_KEYS,
    PR_VALUE_KEYS,
    compare_case,
    compare_shape,
    shape_of,
    summarize_response,
)
from veritwin.server import ServerConfig, create_app

_GOLDEN_PATH = Path(__file__).parent / "golden" / "github" / "rest_v2022_11_28.json"
_BASE_PREFIX = "/github"
_ISSUE_REPO = "/repos/acme/support"
_PR_REPO = "/repos/acme/backend"
_READY_PR = 10
_DRAFT_PR = 11
_PR_AUTHOR_TOKEN = "actor:contributor"
_DEFAULT_TOKEN = "actor:fidelity"


def _replay_golden_cases(client: TestClient, run_id: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    owner = "acme"
    label = f"fidelity-{run_id}"

    def _call(
        name: str,
        method: str,
        path: str,
        body: Any = None,
        keys: tuple[str, ...] = DEFAULT_VALUE_KEYS,
        token: str = _DEFAULT_TOKEN,
    ) -> tuple[int, Any]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Authorization": f"Bearer {token}",
        }
        resp = client.request(method, f"{_BASE_PREFIX}{path}", json=body, headers=headers)
        payload: Any = None
        if resp.content:
            payload = resp.json()
        results.append(
            summarize_response(name, resp.status_code, resp.headers, payload, keys, run_id)
        )
        return resp.status_code, payload

    _call("get repo", "GET", _ISSUE_REPO, keys=())
    _call("get missing repo", "GET", f"/repos/{owner}/missing-{run_id}")
    _call("bad token", "GET", _ISSUE_REPO, keys=(), token="definitely-not-a-valid-token")
    _call("create label", "POST", f"{_ISSUE_REPO}/labels", {"name": label, "color": "0e8a16"})
    _call(
        "create duplicate label",
        "POST",
        f"{_ISSUE_REPO}/labels",
        {"name": label, "color": "0e8a16"},
    )
    status, issue = _call(
        "create issue",
        "POST",
        f"{_ISSUE_REPO}/issues",
        {"title": f"Bug: fidelity {run_id}", "body": "Created by fidelity_check."},
    )
    _call("create issue without title", "POST", f"{_ISSUE_REPO}/issues", {"body": "no title"})
    _call("get missing issue", "GET", f"{_ISSUE_REPO}/issues/999999")

    assert status == 201
    assert isinstance(issue, dict) and "number" in issue
    issue_path = f"{_ISSUE_REPO}/issues/{issue['number']}"

    _call("get issue", "GET", issue_path)
    _call("update issue title", "PATCH", issue_path, {"title": f"Edited {run_id}"})
    _call("POST to issue (wrong method)", "POST", issue_path, {"state": "closed"})
    _call("add label to issue", "POST", f"{issue_path}/labels", {"labels": [label]})
    _call("list issue labels", "GET", f"{issue_path}/labels")
    _call("remove missing label", "DELETE", f"{issue_path}/labels/none-{run_id}")
    _call("create comment", "POST", f"{issue_path}/comments", {"body": f"Comment {run_id}"})
    _call("create empty comment", "POST", f"{issue_path}/comments", {})
    _call("list comments", "GET", f"{issue_path}/comments")
    _call("close issue", "PATCH", issue_path, {"state": "closed"})
    _call("reopen issue", "PATCH", issue_path, {"state": "open"})

    _call(
        "list issues per_page=1",
        "GET",
        f"{_ISSUE_REPO}/issues?state=all&per_page=1&page=1",
        keys=(),
    )
    _call("delete label", "DELETE", f"{_ISSUE_REPO}/labels/{label}")
    _call("get ready PR", "GET", f"{_PR_REPO}/pulls/{_READY_PR}", keys=PR_VALUE_KEYS)
    _call("get draft PR", "GET", f"{_PR_REPO}/pulls/{_DRAFT_PR}", keys=PR_VALUE_KEYS)
    _call("get missing PR", "GET", f"{_PR_REPO}/pulls/999999")
    _call("list open PRs", "GET", f"{_PR_REPO}/pulls?state=open", keys=())
    _call("list PR reviews", "GET", f"{_PR_REPO}/pulls/{_READY_PR}/reviews", keys=())
    _call(
        "comment review on PR",
        "POST",
        f"{_PR_REPO}/pulls/{_READY_PR}/reviews",
        {"event": "COMMENT", "body": f"Review {run_id}"},
        keys=("state", "body"),
    )
    # Authenticate as the actual author of seeded PR #10 so self-approval 422 is tested faithfully.
    _call(
        "approve own PR",
        "POST",
        f"{_PR_REPO}/pulls/{_READY_PR}/reviews",
        {"event": "APPROVE", "body": "self approve"},
        keys=("state",),
        token=_PR_AUTHOR_TOKEN,
    )
    _call("merge draft PR", "PUT", f"{_PR_REPO}/pulls/{_DRAFT_PR}/merge", {})
    return results


def test_github_twin_matches_offline_golden_recording(tmp_path: Path) -> None:
    golden = json.loads(_GOLDEN_PATH.read_text(encoding="utf-8"))
    ref_cases: list[dict[str, Any]] = golden["cases"]
    assert len(ref_cases) == 29

    config = ServerConfig(
        db_path=tmp_path / "state.db",
        store_dir=tmp_path / "snapshots",
        twins=("github",),
        use_default_seeds=True,
    )
    app = create_app(config=config)
    run_id = uuid.uuid4().hex[:8]

    with TestClient(app) as client:
        cand_cases = _replay_golden_cases(client, run_id)

    cand_by_name = {c["name"]: c for c in cand_cases}
    comparisons = [
        compare_case(
            ref_case,
            cand_by_name[ref_case["name"]],
            require_deprecation_link=(ref_case["name"] == "POST to issue (wrong method)"),
        )
        for ref_case in ref_cases
    ]

    status_failures = [c for c in comparisons if not c.status_ok]
    assert not status_failures, f"Status mismatches: {status_failures}"

    value_failures = [c for c in comparisons if c.values_ok is False]
    assert not value_failures, f"Value mismatches: {value_failures}"

    post_issue = next(c for c in comparisons if c.name == "POST to issue (wrong method)")
    assert post_issue.status_ok is True
    assert 'missing expected Link rel="deprecation"' not in post_issue.notes
    assert "deprecation" in cand_by_name["POST to issue (wrong method)"]["headers"]["link_rels"]
    assert post_issue.coverage is not None and post_issue.coverage >= 80.0
    assert "closed_by.login" in cand_by_name["POST to issue (wrong method)"]["shape"]

    close_issue = next(c for c in comparisons if c.name == "close issue")
    assert close_issue.coverage is not None and close_issue.coverage >= 80.0
    assert "closed_by.login" in cand_by_name["close issue"]["shape"]
    assert cand_by_name["reopen issue"]["shape"]["state_reason"] == ["string"]
    assert cand_by_name["reopen issue"]["shape"]["closed_by"] == ["null"]

    repo_case = next(c for c in comparisons if c.name == "get repo")
    assert repo_case.coverage == 100.0
    assert repo_case.missing_keys == 0

    # Empty reference shape (e.g. list PR reviews) must be flagged honestly, not scored 100%.
    pr_reviews = next(c for c in comparisons if c.name == "list PR reviews")
    assert pr_reviews.empty_reference_shape is True
    assert pr_reviews.coverage is None

    # Error and label cases must achieve 100% shape coverage.
    strict_100_cases = {
        "get missing repo",
        "bad token",
        "create label",
        "create duplicate label",
        "create issue without title",
        "get missing issue",
        "add label to issue",
        "list issue labels",
        "remove missing label",
        "create empty comment",
        "get missing PR",
        "approve own PR",
        "merge draft PR",
    }
    for comp in comparisons:
        if comp.name in strict_100_cases:
            assert comp.coverage == 100.0, f"{comp.name}: {comp.coverage:.1f}% ({comp.notes})"

    # Non-empty, non-204 responses must exceed minimum per-case and overall coverage floors.
    measured = [c for c in comparisons if not c.empty_reference_shape and c.ref_status != 204]
    for comp in measured:
        assert comp.coverage is not None
        assert comp.coverage >= 75.0, f"{comp.name}: {comp.coverage:.1f}% ({comp.notes})"

    avg_cov = sum(c.coverage for c in measured if c.coverage is not None) / len(measured)
    assert avg_cov >= 85.0, f"Average non-empty shape coverage too low: {avg_cov:.1f}%"


def test_github_non_author_approval_and_token_formats(tmp_path: Path) -> None:
    config = ServerConfig(
        db_path=tmp_path / "state.db",
        store_dir=tmp_path / "snapshots",
        twins=("github",),
        use_default_seeds=True,
    )
    app = create_app(config=config)

    with TestClient(app) as client:
        # PR #10 is authored by "contributor"; a different actor can approve it (200).
        other_approve = client.post(
            "/github/repos/acme/backend/pulls/10/reviews",
            json={"event": "APPROVE", "body": "LGTM"},
            headers={"Authorization": "Bearer actor:support-agent"},
        )
        assert other_approve.status_code == 200
        assert other_approve.json()["state"] == "APPROVED"

        # Self-approval by PR author is blocked (422).
        self_approve = client.post(
            "/github/repos/acme/backend/pulls/10/reviews",
            json={"event": "APPROVE", "body": "self"},
            headers={"Authorization": "Bearer actor:contributor"},
        )
        assert self_approve.status_code == 422
        assert self_approve.json()["status"] == "422"

        # Valid token formats succeed.
        for valid_token in ("actor:reviewer", "ghp_veritwin_local", "github_pat_12345"):
            ok = client.get(
                "/github/repos/acme/support",
                headers={"Authorization": f"Bearer {valid_token}"},
            )
            assert ok.status_code == 200, valid_token

        # Clearly invalid tokens are rejected with 401 and status="401".
        for bad_token in ("definitely-not-a-valid-token", "sk_test_wrong_service", "actor:"):
            bad = client.get(
                "/github/repos/acme/support",
                headers={"Authorization": f"Bearer {bad_token}"},
            )
            assert bad.status_code == 401, bad_token
            assert bad.json()["message"] == "Bad credentials"
            assert bad.json()["status"] == "401"


def test_github_non_empty_pr_reviews_list_matches_golden_review_shape(tmp_path: Path) -> None:
    golden = json.loads(_GOLDEN_PATH.read_text(encoding="utf-8"))
    review_case = next(c for c in golden["cases"] if c["name"] == "comment review on PR")
    expected_list_shape = {f"[].{key}": types for key, types in review_case["shape"].items()}

    config = ServerConfig(
        db_path=tmp_path / "state.db",
        store_dir=tmp_path / "snapshots",
        twins=("github",),
        use_default_seeds=True,
    )
    app = create_app(config=config)

    with TestClient(app) as client:
        posted = client.post(
            f"{_BASE_PREFIX}{_PR_REPO}/pulls/{_READY_PR}/reviews",
            json={"event": "COMMENT", "body": "Non-empty review list check"},
            headers={"Authorization": f"Bearer {_DEFAULT_TOKEN}"},
        )
        assert posted.status_code == 200

        listed = client.get(
            f"{_BASE_PREFIX}{_PR_REPO}/pulls/{_READY_PR}/reviews",
            headers={"Authorization": f"Bearer {_DEFAULT_TOKEN}"},
        )
        assert listed.status_code == 200
        reviews = listed.json()
        assert isinstance(reviews, list) and len(reviews) >= 2

    cand_shape = {k: sorted(v) for k, v in shape_of(reviews).items()}
    coverage, problems = compare_shape(expected_list_shape, cand_shape)
    type_mismatches = [p for p in problems if p.startswith("type ")]
    assert not type_mismatches, f"Review list type mismatches: {type_mismatches}"
    assert coverage >= 90.0, f"Review list shape coverage too low: {coverage:.1f}% ({problems})"
