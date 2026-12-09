"""Stateful GitHub SaaS twin implementation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.twins.github.models import (
    DEFAULT_ACTOR,
    GitHubAPIError,
    build_link_header,
    github_headers,
    resolve_github_actor,
    serialize_comment,
    serialize_issue,
    serialize_label,
    serialize_pull_request,
    serialize_repo,
    serialize_review,
    utc_now_iso,
)

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")

GITHUB_TABLES: tuple[str, ...] = (
    "github_repos",
    "github_labels",
    "github_issues",
    "github_issue_labels",
    "github_issue_comments",
    "github_pull_requests",
    "github_pr_reviews",
)


def _json_response(
    payload: Any,
    *,
    status_code: int = 200,
    link: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        content=payload,
        status_code=status_code,
        headers=github_headers(link=link),
    )


def _error_response(err: GitHubAPIError) -> JSONResponse:
    return JSONResponse(
        content=err.to_envelope(),
        status_code=err.status_code,
        headers=github_headers(),
    )


async def _parse_json_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubAPIError(400, f"Problems parsing JSON: {exc}") from exc
    if not isinstance(decoded, dict):
        raise GitHubAPIError(400, "Request body should be a JSON object.")
    return decoded


def _next_issue_or_pr_number(conn: sqlite3.Connection, repo_id: int) -> int:
    issue_max = conn.execute(
        "SELECT COALESCE(MAX(number), 0) FROM github_issues WHERE repo_id = ?",
        (repo_id,),
    ).fetchone()[0]
    pr_max = conn.execute(
        "SELECT COALESCE(MAX(number), 0) FROM github_pull_requests WHERE repo_id = ?",
        (repo_id,),
    ).fetchone()[0]
    return max(int(issue_max), int(pr_max)) + 1


def _require_repo(
    conn: sqlite3.Connection,
    owner: str,
    repo: str,
    *,
    authorized: bool = True,
) -> sqlite3.Row:
    full_name = f"{owner}/{repo}"
    row = conn.execute(
        "SELECT * FROM github_repos WHERE LOWER(full_name) = LOWER(?)",
        (full_name,),
    ).fetchone()
    if row is None:
        raise GitHubAPIError(404, "Not Found")
    if bool(row["private"]) and not authorized:
        raise GitHubAPIError(404, "Not Found")
    return row


def _require_issue(conn: sqlite3.Connection, repo_id: int, issue_number: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM github_issues WHERE repo_id = ? AND number = ?",
        (repo_id, issue_number),
    ).fetchone()
    if row is None:
        raise GitHubAPIError(404, "Not Found")
    return row


def _fetch_issue_labels(conn: sqlite3.Connection, issue_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT l.* FROM github_labels l "
        "JOIN github_issue_labels il ON il.label_id = l.id "
        "WHERE il.issue_id = ? ORDER BY l.name ASC",
        (issue_id,),
    ).fetchall()
    return [serialize_label(r) for r in rows]


def _serialize_issue_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    repo_full_name: str,
) -> dict[str, Any]:
    issue_id = int(row["id"])
    labels = _fetch_issue_labels(conn, issue_id)
    count = int(
        conn.execute(
            "SELECT COUNT(*) FROM github_issue_comments WHERE issue_id = ?",
            (issue_id,),
        ).fetchone()[0]
    )
    return serialize_issue(row, repo_full_name=repo_full_name, labels=labels, comments_count=count)


def _ensure_label(
    conn: sqlite3.Connection,
    repo_id: int,
    name: str,
    *,
    color: str = "ededed",
    description: str = "",
) -> sqlite3.Row:
    existing = conn.execute(
        "SELECT * FROM github_labels WHERE repo_id = ? AND name = ?",
        (repo_id, name),
    ).fetchone()
    if existing is not None:
        return existing
    cursor = conn.execute(
        "INSERT INTO github_labels (repo_id, name, color, description) VALUES (?, ?, ?, ?)",
        (repo_id, name, color, description),
    )
    return conn.execute(
        "SELECT * FROM github_labels WHERE id = ?",
        (cursor.lastrowid,),
    ).fetchone()


def _attach_labels(conn: sqlite3.Connection, repo_id: int, issue_id: int, names: list[str]) -> None:
    for raw_name in names:
        label_name = str(raw_name).strip()
        if not label_name:
            continue
        label_row = _ensure_label(conn, repo_id, label_name)
        conn.execute(
            "INSERT OR IGNORE INTO github_issue_labels (issue_id, label_id) VALUES (?, ?)",
            (issue_id, int(label_row["id"])),
        )


def _create_repo_record(
    conn: sqlite3.Connection,
    owner: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_name = payload.get("name")
    if not raw_name or not str(raw_name).strip():
        raise GitHubAPIError(
            422,
            "Repository creation failed.",
            errors=[{"resource": "Repository", "field": "name", "code": "missing_field"}],
        )
    name = str(raw_name).strip()
    full_name = f"{owner}/{name}"
    existing = conn.execute(
        "SELECT 1 FROM github_repos WHERE LOWER(full_name) = LOWER(?)",
        (full_name,),
    ).fetchone()
    if existing is not None:
        raise GitHubAPIError(
            422,
            "Repository creation failed.",
            errors=[{"resource": "Repository", "field": "name", "code": "already_exists"}],
        )

    now = utc_now_iso()
    cursor = conn.execute(
        "INSERT INTO github_repos "
        "(owner, name, full_name, description, private, default_branch, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            owner,
            name,
            full_name,
            str(payload.get("description", "")),
            1 if payload.get("private", False) else 0,
            str(payload.get("default_branch", "main")),
            now,
            now,
        ),
    )
    row = conn.execute("SELECT * FROM github_repos WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return serialize_repo(row)


def _create_issue_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_title = payload.get("title")
    if not raw_title or not str(raw_title).strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Issue", "field": "title", "code": "missing_field"}],
        )
    repo_id = int(repo_row["id"])
    number = _next_issue_or_pr_number(conn, repo_id)
    now = utc_now_iso()
    assignee = payload.get("assignee")
    cursor = conn.execute(
        "INSERT INTO github_issues "
        "(repo_id, number, title, body, state, author, assignee, "
        "created_at, updated_at, closed_at) "
        "VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, NULL)",
        (
            repo_id,
            number,
            str(raw_title).strip(),
            str(payload.get("body", "")),
            actor,
            str(assignee) if assignee is not None else None,
            now,
            now,
        ),
    )
    issue_id = int(cursor.lastrowid or 0)
    labels = payload.get("labels")
    if isinstance(labels, list):
        _attach_labels(conn, repo_id, issue_id, [str(item) for item in labels])
    row = conn.execute("SELECT * FROM github_issues WHERE id = ?", (issue_id,)).fetchone()
    return _serialize_issue_row(conn, row, str(repo_row["full_name"]))


def _update_issue_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    issue_number: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    repo_id = int(repo_row["id"])
    row = _require_issue(conn, repo_id, issue_number)
    issue_id = int(row["id"])

    title = str(payload["title"]).strip() if "title" in payload else str(row["title"])
    body = str(payload["body"]) if "body" in payload else str(row["body"])
    assignee = payload["assignee"] if "assignee" in payload else row["assignee"]
    state = str(row["state"])
    closed_at = row["closed_at"]
    now = utc_now_iso()

    if "state" in payload:
        new_state = str(payload["state"]).lower()
        if new_state not in {"open", "closed"}:
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "state", "code": "invalid"}],
            )
        state = new_state
        closed_at = now if new_state == "closed" else None

    conn.execute(
        "UPDATE github_issues "
        "SET title = ?, body = ?, state = ?, assignee = ?, updated_at = ?, closed_at = ? "
        "WHERE id = ?",
        (title, body, state, assignee, now, closed_at, issue_id),
    )

    if "labels" in payload:
        raw_labels = payload["labels"]
        if not isinstance(raw_labels, list):
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "labels", "code": "invalid"}],
            )
        conn.execute("DELETE FROM github_issue_labels WHERE issue_id = ?", (issue_id,))
        _attach_labels(conn, repo_id, issue_id, [str(item) for item in raw_labels])

    updated = conn.execute("SELECT * FROM github_issues WHERE id = ?", (issue_id,)).fetchone()
    return _serialize_issue_row(conn, updated, str(repo_row["full_name"]))


def _create_issue_comment_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    issue_number: int,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_body = payload.get("body")
    if raw_body is None or not str(raw_body).strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "IssueComment", "field": "body", "code": "missing_field"}],
        )
    repo_id = int(repo_row["id"])
    issue_row = _require_issue(conn, repo_id, issue_number)
    issue_id = int(issue_row["id"])
    now = utc_now_iso()
    cursor = conn.execute(
        "INSERT INTO github_issue_comments (issue_id, author, body, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (issue_id, actor, str(raw_body), now, now),
    )
    conn.execute("UPDATE github_issues SET updated_at = ? WHERE id = ?", (now, issue_id))
    comment_row = conn.execute(
        "SELECT * FROM github_issue_comments WHERE id = ?",
        (cursor.lastrowid,),
    ).fetchone()
    return serialize_comment(
        comment_row,
        repo_full_name=str(repo_row["full_name"]),
        issue_number=issue_number,
    )


def _validate_pagination(page: int, per_page: int) -> tuple[int, int]:
    if page < 1:
        raise GitHubAPIError(422, "Validation Failed: page must be >= 1.")
    if per_page < 1 or per_page > 100:
        raise GitHubAPIError(422, "Validation Failed: per_page must be between 1 and 100.")
    return page, per_page


_REVIEW_EVENT_MAP: dict[str, str] = {
    "APPROVE": "APPROVED",
    "REQUEST_CHANGES": "CHANGES_REQUESTED",
    "COMMENT": "COMMENTED",
}


def _require_pr(conn: sqlite3.Connection, repo_id: int, pull_number: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM github_pull_requests WHERE repo_id = ? AND number = ?",
        (repo_id, pull_number),
    ).fetchone()
    if row is None:
        raise GitHubAPIError(404, "Not Found")
    return row


def _create_pr_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_title = payload.get("title")
    raw_head = payload.get("head") or payload.get("head_branch")
    raw_base = payload.get("base") or payload.get("base_branch") or repo_row["default_branch"]

    if not raw_title or not str(raw_title).strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequest", "field": "title", "code": "missing_field"}],
        )
    if not raw_head or not str(raw_head).strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequest", "field": "head", "code": "missing_field"}],
        )
    head_branch = str(raw_head).strip()
    base_branch = str(raw_base).strip()
    if head_branch == base_branch:
        raise GitHubAPIError(
            422,
            "Validation Failed: head and base branches must differ.",
            errors=[{"resource": "PullRequest", "field": "head", "code": "invalid"}],
        )

    repo_id = int(repo_row["id"])
    number = _next_issue_or_pr_number(conn, repo_id)
    now = utc_now_iso()
    cursor = conn.execute(
        "INSERT INTO github_pull_requests "
        "(repo_id, number, title, body, state, head_branch, base_branch, author, "
        "draft, merged, merged_at, merge_commit_sha, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, 0, NULL, NULL, ?, ?)",
        (
            repo_id,
            number,
            str(raw_title).strip(),
            str(payload.get("body", "")),
            head_branch,
            base_branch,
            actor,
            1 if payload.get("draft", False) else 0,
            now,
            now,
        ),
    )
    row = conn.execute(
        "SELECT * FROM github_pull_requests WHERE id = ?",
        (cursor.lastrowid,),
    ).fetchone()
    return serialize_pull_request(row, repo_full_name=str(repo_row["full_name"]))


def _update_pr_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    pull_number: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    repo_id = int(repo_row["id"])
    row = _require_pr(conn, repo_id, pull_number)
    pr_id = int(row["id"])

    title = str(payload["title"]).strip() if "title" in payload else str(row["title"])
    body = str(payload["body"]) if "body" in payload else str(row["body"])
    draft = int(bool(payload["draft"])) if "draft" in payload else int(row["draft"])
    state = str(row["state"])

    if "state" in payload:
        new_state = str(payload["state"]).lower()
        if new_state not in {"open", "closed"}:
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "PullRequest", "field": "state", "code": "invalid"}],
            )
        if new_state == "open" and bool(row["merged"]):
            raise GitHubAPIError(
                422,
                "Validation Failed: cannot reopen a merged pull request.",
                errors=[{"resource": "PullRequest", "field": "state", "code": "invalid"}],
            )
        state = new_state

    now = utc_now_iso()
    conn.execute(
        "UPDATE github_pull_requests "
        "SET title = ?, body = ?, state = ?, draft = ?, updated_at = ? "
        "WHERE id = ?",
        (title, body, state, draft, now, pr_id),
    )
    updated = conn.execute("SELECT * FROM github_pull_requests WHERE id = ?", (pr_id,)).fetchone()
    return serialize_pull_request(updated, repo_full_name=str(repo_row["full_name"]))


def _merge_pr_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    pull_number: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    repo_id = int(repo_row["id"])
    row = _require_pr(conn, repo_id, pull_number)
    if bool(row["merged"]):
        raise GitHubAPIError(405, "Pull Request is already merged")
    if str(row["state"]) != "open":
        raise GitHubAPIError(405, "Pull Request is not mergeable")
    if bool(row["draft"]):
        raise GitHubAPIError(405, "Pull Request is still a draft")

    repo_full_name = str(repo_row["full_name"])
    now = utc_now_iso()
    seed_material = f"{repo_full_name}#{pull_number}:{row['head_branch']}->{row['base_branch']}"
    commit_sha = hashlib.sha256(seed_material.encode("utf-8")).hexdigest()[:40]

    conn.execute(
        "UPDATE github_pull_requests "
        "SET state = 'closed', merged = 1, merged_at = ?, merge_commit_sha = ?, updated_at = ? "
        "WHERE id = ?",
        (now, commit_sha, now, int(row["id"])),
    )
    commit_message = str(payload.get("commit_title") or "Pull Request successfully merged")
    return {
        "sha": commit_sha,
        "merged": True,
        "message": commit_message,
    }


def _create_pr_review_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    pull_number: int,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_event = str(payload.get("event", "COMMENT")).strip().upper()
    review_state = _REVIEW_EVENT_MAP.get(raw_event)
    if review_state is None:
        raise GitHubAPIError(
            422,
            f"Validation Failed: unsupported review event {raw_event!r}.",
            errors=[{"resource": "PullRequestReview", "field": "event", "code": "invalid"}],
        )

    pr_row = _require_pr(conn, int(repo_row["id"]), pull_number)
    now = utc_now_iso()
    cursor = conn.execute(
        "INSERT INTO github_pr_reviews (pr_id, author, state, body, submitted_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (int(pr_row["id"]), actor, review_state, str(payload.get("body", "")), now),
    )
    review_row = conn.execute(
        "SELECT * FROM github_pr_reviews WHERE id = ?",
        (cursor.lastrowid,),
    ).fetchone()
    return serialize_review(
        review_row,
        repo_full_name=str(repo_row["full_name"]),
        pr_number=pull_number,
    )


def _resolve_repo_by_full_name(conn: sqlite3.Connection, full_name: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM github_repos WHERE LOWER(full_name) = LOWER(?)",
        (full_name,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Repository {full_name!r} referenced in seed fixture was not found.")
    return row


class GitHubTwin(BaseTwin):
    """Stateful GitHub REST v3 and MCP twin backed by relational SQLite tables."""

    @property
    def meta(self) -> TwinMeta:
        return TwinMeta(
            name="github",
            version="2022-11-28",
            mount_prefix="/github",
            tables=GITHUB_TABLES,
            description="Stateful GitHub Repos, Issues, Comments & PRs twin (REST + MCP).",
            tags=("vcs", "issues", "code", "saas"),
        )

    def schema_sql(self) -> str:
        return _SCHEMA_PATH.read_text(encoding="utf-8")

    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        now = utc_now_iso()

        for repo in fixture.get("repos", []):
            owner = str(repo["owner"])
            name = str(repo["name"])
            full_name = str(repo.get("full_name", f"{owner}/{name}"))
            conn.execute(
                "INSERT INTO github_repos "
                "(owner, name, full_name, description, private, default_branch, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    owner,
                    name,
                    full_name,
                    str(repo.get("description", "")),
                    1 if repo.get("private", False) else 0,
                    str(repo.get("default_branch", "main")),
                    str(repo.get("created_at", now)),
                    str(repo.get("updated_at", now)),
                ),
            )

        for label in fixture.get("labels", []):
            repo_row = _resolve_repo_by_full_name(conn, str(label["repo"]))
            conn.execute(
                "INSERT INTO github_labels (repo_id, name, color, description) VALUES (?, ?, ?, ?)",
                (
                    int(repo_row["id"]),
                    str(label["name"]),
                    str(label.get("color", "ededed")),
                    str(label.get("description", "")),
                ),
            )

        for issue in fixture.get("issues", []):
            repo_row = _resolve_repo_by_full_name(conn, str(issue["repo"]))
            repo_id = int(repo_row["id"])
            number = int(issue.get("number") or _next_issue_or_pr_number(conn, repo_id))
            state = str(issue.get("state", "open")).lower()
            created_at = str(issue.get("created_at", now))
            closed_at = issue.get("closed_at") if state == "closed" else None
            cursor = conn.execute(
                "INSERT INTO github_issues "
                "(repo_id, number, title, body, state, author, assignee, "
                "created_at, updated_at, closed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    repo_id,
                    number,
                    str(issue["title"]),
                    str(issue.get("body", "")),
                    state,
                    str(issue.get("author", DEFAULT_ACTOR)),
                    issue.get("assignee"),
                    created_at,
                    str(issue.get("updated_at", created_at)),
                    closed_at,
                ),
            )
            issue_id = int(cursor.lastrowid or 0)
            label_names = issue.get("labels", [])
            if isinstance(label_names, list) and label_names:
                _attach_labels(conn, repo_id, issue_id, [str(name) for name in label_names])

        for comment in fixture.get("comments", []):
            repo_row = _resolve_repo_by_full_name(conn, str(comment["repo"]))
            issue_row = _require_issue(conn, int(repo_row["id"]), int(comment["issue_number"]))
            created_at = str(comment.get("created_at", now))
            conn.execute(
                "INSERT INTO github_issue_comments "
                "(issue_id, author, body, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (
                    int(issue_row["id"]),
                    str(comment.get("author", DEFAULT_ACTOR)),
                    str(comment["body"]),
                    created_at,
                    str(comment.get("updated_at", created_at)),
                ),
            )

        for pr in fixture.get("pull_requests", []):
            repo_row = _resolve_repo_by_full_name(conn, str(pr["repo"]))
            repo_id = int(repo_row["id"])
            number = int(pr.get("number") or _next_issue_or_pr_number(conn, repo_id))
            created_at = str(pr.get("created_at", now))
            merged = 1 if pr.get("merged", False) else 0
            conn.execute(
                "INSERT INTO github_pull_requests "
                "(repo_id, number, title, body, state, head_branch, base_branch, author, "
                "draft, merged, merged_at, merge_commit_sha, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    repo_id,
                    number,
                    str(pr["title"]),
                    str(pr.get("body", "")),
                    str(pr.get("state", "open")).lower(),
                    str(pr["head_branch"]),
                    str(pr.get("base_branch", "main")),
                    str(pr.get("author", DEFAULT_ACTOR)),
                    1 if pr.get("draft", False) else 0,
                    merged,
                    pr.get("merged_at"),
                    pr.get("merge_commit_sha"),
                    created_at,
                    str(pr.get("updated_at", created_at)),
                ),
            )

        for review in fixture.get("reviews", []):
            repo_row = _resolve_repo_by_full_name(conn, str(review["repo"]))
            pr_row = conn.execute(
                "SELECT id FROM github_pull_requests WHERE repo_id = ? AND number = ?",
                (int(repo_row["id"]), int(review["pr_number"])),
            ).fetchone()
            if pr_row is None:
                raise ValueError(
                    f"Pull request #{review['pr_number']} in {review['repo']!r} not found."
                )
            conn.execute(
                "INSERT INTO github_pr_reviews (pr_id, author, state, body, submitted_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    int(pr_row["id"]),
                    str(review.get("author", DEFAULT_ACTOR)),
                    str(review["state"]).upper(),
                    str(review.get("body", "")),
                    str(review.get("submitted_at", now)),
                ),
            )

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        router = APIRouter(tags=["github"])

        @router.post("/user/repos")
        async def create_user_repo(request: Request) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_obj = _create_repo_record(conn, actor, payload)
                conn.commit()
                return _json_response(repo_obj, status_code=201)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/users/{owner}/repos")
        async def list_user_repos(
            owner: str,
            request: Request,
            page: int = 1,
            per_page: int = 30,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                page, per_page = _validate_pagination(page, per_page)
                conn = get_conn()
                if authorized:
                    rows = conn.execute(
                        "SELECT * FROM github_repos WHERE LOWER(owner) = LOWER(?) ORDER BY id ASC",
                        (owner,),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM github_repos "
                        "WHERE LOWER(owner) = LOWER(?) AND private = 0 ORDER BY id ASC",
                        (owner,),
                    ).fetchall()
                total = len(rows)
                start = (page - 1) * per_page
                page_rows = rows[start : start + per_page]
                link = build_link_header(
                    str(request.url).split("?", 1)[0],
                    {},
                    page=page,
                    per_page=per_page,
                    total_count=total,
                )
                return _json_response([serialize_repo(r) for r in page_rows], link=link)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}")
        async def get_repo(owner: str, repo: str, request: Request) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                repo_row = _require_repo(get_conn(), owner, repo, authorized=authorized)
                return _json_response(serialize_repo(repo_row))
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/labels")
        async def list_labels(owner: str, repo: str, request: Request) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                rows = conn.execute(
                    "SELECT * FROM github_labels WHERE repo_id = ? ORDER BY name ASC",
                    (int(repo_row["id"]),),
                ).fetchall()
                return _json_response([serialize_label(r) for r in rows])
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/labels")
        async def create_label(owner: str, repo: str, request: Request) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                raw_name = payload.get("name")
                if not raw_name or not str(raw_name).strip():
                    raise GitHubAPIError(
                        422,
                        "Validation Failed",
                        errors=[{"resource": "Label", "field": "name", "code": "missing_field"}],
                    )
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                repo_id = int(repo_row["id"])
                name = str(raw_name).strip()
                existing = conn.execute(
                    "SELECT 1 FROM github_labels WHERE repo_id = ? AND name = ?",
                    (repo_id, name),
                ).fetchone()
                if existing is not None:
                    raise GitHubAPIError(
                        422,
                        "Validation Failed",
                        errors=[{"resource": "Label", "field": "name", "code": "already_exists"}],
                    )
                cursor = conn.execute(
                    "INSERT INTO github_labels (repo_id, name, color, description) "
                    "VALUES (?, ?, ?, ?)",
                    (
                        repo_id,
                        name,
                        str(payload.get("color", "ededed")).lstrip("#"),
                        str(payload.get("description", "")),
                    ),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM github_labels WHERE id = ?",
                    (cursor.lastrowid,),
                ).fetchone()
                return _json_response(serialize_label(row), status_code=201)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.delete("/repos/{owner}/{repo}/labels/{name}")
        async def delete_label(owner: str, repo: str, name: str, request: Request) -> Response:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                cursor = conn.execute(
                    "DELETE FROM github_labels WHERE repo_id = ? AND name = ?",
                    (int(repo_row["id"]), name),
                )
                if cursor.rowcount == 0:
                    raise GitHubAPIError(404, "Not Found")
                conn.commit()
                return Response(status_code=204, headers=github_headers())
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/issues")
        async def list_issues(
            owner: str,
            repo: str,
            request: Request,
            state: str = "open",
            labels: str | None = None,
            page: int = 1,
            per_page: int = 30,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                page, per_page = _validate_pagination(page, per_page)
                state_filter = state.lower()
                if state_filter not in {"open", "closed", "all"}:
                    raise GitHubAPIError(422, "Validation Failed: invalid state filter.")

                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                repo_id = int(repo_row["id"])
                clauses = ["i.repo_id = ?"]
                values: list[Any] = [repo_id]
                if state_filter != "all":
                    clauses.append("i.state = ?")
                    values.append(state_filter)

                required_labels = [lbl.strip() for lbl in (labels or "").split(",") if lbl.strip()]
                for lbl in required_labels:
                    clauses.append(
                        "EXISTS ("
                        "SELECT 1 FROM github_issue_labels il "
                        "JOIN github_labels l ON l.id = il.label_id "
                        "WHERE il.issue_id = i.id AND l.name = ?"
                        ")"
                    )
                    values.append(lbl)

                where_sql = " AND ".join(clauses)
                rows = conn.execute(
                    f"SELECT i.* FROM github_issues i WHERE {where_sql} ORDER BY i.number ASC",
                    values,
                ).fetchall()
                total = len(rows)
                start = (page - 1) * per_page
                page_rows = rows[start : start + per_page]

                query_params: dict[str, Any] = {"state": state_filter}
                if required_labels:
                    query_params["labels"] = ",".join(required_labels)
                link = build_link_header(
                    str(request.url).split("?", 1)[0],
                    query_params,
                    page=page,
                    per_page=per_page,
                    total_count=total,
                )
                repo_full_name = str(repo_row["full_name"])
                return _json_response(
                    [_serialize_issue_row(conn, r, repo_full_name) for r in page_rows],
                    link=link,
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/issues")
        async def create_issue(owner: str, repo: str, request: Request) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                issue_obj = _create_issue_record(conn, repo_row, actor, payload)
                conn.commit()
                return _json_response(issue_obj, status_code=201)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/issues/comments/{comment_id}")
        async def get_issue_comment(
            owner: str,
            repo: str,
            comment_id: int,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                row = conn.execute(
                    "SELECT c.*, i.number AS issue_number FROM github_issue_comments c "
                    "JOIN github_issues i ON i.id = c.issue_id "
                    "WHERE c.id = ? AND i.repo_id = ?",
                    (comment_id, int(repo_row["id"])),
                ).fetchone()
                if row is None:
                    raise GitHubAPIError(404, "Not Found")
                return _json_response(
                    serialize_comment(
                        row,
                        repo_full_name=str(repo_row["full_name"]),
                        issue_number=int(row["issue_number"]),
                    )
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/issues/{issue_number}")
        async def get_issue(
            owner: str,
            repo: str,
            issue_number: int,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                issue_row = _require_issue(conn, int(repo_row["id"]), issue_number)
                return _json_response(
                    _serialize_issue_row(conn, issue_row, str(repo_row["full_name"]))
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.patch("/repos/{owner}/{repo}/issues/{issue_number}")
        async def update_issue(
            owner: str,
            repo: str,
            issue_number: int,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                issue_obj = _update_issue_record(conn, repo_row, issue_number, payload)
                conn.commit()
                return _json_response(issue_obj)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/issues/{issue_number}/labels")
        async def add_issue_labels(
            owner: str,
            repo: str,
            issue_number: int,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                labels = payload.get("labels")
                if not isinstance(labels, list):
                    raise GitHubAPIError(
                        422,
                        "Validation Failed",
                        errors=[{"resource": "Issue", "field": "labels", "code": "invalid"}],
                    )
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                repo_id = int(repo_row["id"])
                issue_row = _require_issue(conn, repo_id, issue_number)
                issue_id = int(issue_row["id"])
                _attach_labels(conn, repo_id, issue_id, [str(name) for name in labels])
                conn.commit()
                return _json_response(_fetch_issue_labels(conn, issue_id))
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.delete("/repos/{owner}/{repo}/issues/{issue_number}/labels/{name}")
        async def remove_issue_label(
            owner: str,
            repo: str,
            issue_number: int,
            name: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                repo_id = int(repo_row["id"])
                issue_row = _require_issue(conn, repo_id, issue_number)
                issue_id = int(issue_row["id"])
                label_row = conn.execute(
                    "SELECT id FROM github_labels WHERE repo_id = ? AND name = ?",
                    (repo_id, name),
                ).fetchone()
                if label_row is None:
                    raise GitHubAPIError(404, "Label does not exist")
                conn.execute(
                    "DELETE FROM github_issue_labels WHERE issue_id = ? AND label_id = ?",
                    (issue_id, int(label_row["id"])),
                )
                conn.commit()
                return _json_response(_fetch_issue_labels(conn, issue_id))
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/issues/{issue_number}/comments")
        async def list_issue_comments(
            owner: str,
            repo: str,
            issue_number: int,
            request: Request,
            page: int = 1,
            per_page: int = 30,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                page, per_page = _validate_pagination(page, per_page)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                issue_row = _require_issue(conn, int(repo_row["id"]), issue_number)
                rows = conn.execute(
                    "SELECT * FROM github_issue_comments WHERE issue_id = ? ORDER BY id ASC",
                    (int(issue_row["id"]),),
                ).fetchall()
                total = len(rows)
                start = (page - 1) * per_page
                page_rows = rows[start : start + per_page]
                link = build_link_header(
                    str(request.url).split("?", 1)[0],
                    {},
                    page=page,
                    per_page=per_page,
                    total_count=total,
                )
                repo_full_name = str(repo_row["full_name"])
                return _json_response(
                    [
                        serialize_comment(
                            r, repo_full_name=repo_full_name, issue_number=issue_number
                        )
                        for r in page_rows
                    ],
                    link=link,
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/issues/{issue_number}/comments")
        async def create_issue_comment(
            owner: str,
            repo: str,
            issue_number: int,
            request: Request,
        ) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                comment_obj = _create_issue_comment_record(
                    conn, repo_row, issue_number, actor, payload
                )
                conn.commit()
                return _json_response(comment_obj, status_code=201)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/pulls")
        async def list_pull_requests(
            owner: str,
            repo: str,
            request: Request,
            state: str = "open",
            head: str | None = None,
            base: str | None = None,
            page: int = 1,
            per_page: int = 30,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                page, per_page = _validate_pagination(page, per_page)
                state_filter = state.lower()
                if state_filter not in {"open", "closed", "all"}:
                    raise GitHubAPIError(422, "Validation Failed: invalid state filter.")

                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                clauses = ["repo_id = ?"]
                values: list[Any] = [int(repo_row["id"])]
                if state_filter != "all":
                    clauses.append("state = ?")
                    values.append(state_filter)
                if head is not None:
                    head_ref = head.split(":", 1)[-1]
                    clauses.append("head_branch = ?")
                    values.append(head_ref)
                if base is not None:
                    clauses.append("base_branch = ?")
                    values.append(base)

                where_sql = " AND ".join(clauses)
                rows = conn.execute(
                    f"SELECT * FROM github_pull_requests WHERE {where_sql} ORDER BY number ASC",
                    values,
                ).fetchall()
                total = len(rows)
                start = (page - 1) * per_page
                page_rows = rows[start : start + per_page]

                query_params: dict[str, Any] = {"state": state_filter}
                if head is not None:
                    query_params["head"] = head
                if base is not None:
                    query_params["base"] = base
                link = build_link_header(
                    str(request.url).split("?", 1)[0],
                    query_params,
                    page=page,
                    per_page=per_page,
                    total_count=total,
                )
                repo_full_name = str(repo_row["full_name"])
                return _json_response(
                    [serialize_pull_request(r, repo_full_name=repo_full_name) for r in page_rows],
                    link=link,
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/pulls")
        async def create_pull_request(owner: str, repo: str, request: Request) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                pr_obj = _create_pr_record(conn, repo_row, actor, payload)
                conn.commit()
                return _json_response(pr_obj, status_code=201)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/pulls/{pull_number}")
        async def get_pull_request(
            owner: str,
            repo: str,
            pull_number: int,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                pr_row = _require_pr(conn, int(repo_row["id"]), pull_number)
                return _json_response(
                    serialize_pull_request(pr_row, repo_full_name=str(repo_row["full_name"]))
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.patch("/repos/{owner}/{repo}/pulls/{pull_number}")
        async def update_pull_request(
            owner: str,
            repo: str,
            pull_number: int,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                pr_obj = _update_pr_record(conn, repo_row, pull_number, payload)
                conn.commit()
                return _json_response(pr_obj)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.put("/repos/{owner}/{repo}/pulls/{pull_number}/merge")
        async def merge_pull_request(
            owner: str,
            repo: str,
            pull_number: int,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                result = _merge_pr_record(conn, repo_row, pull_number, payload)
                conn.commit()
                return _json_response(result)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/pulls/{pull_number}/reviews")
        async def list_pr_reviews(
            owner: str,
            repo: str,
            pull_number: int,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                pr_row = _require_pr(conn, int(repo_row["id"]), pull_number)
                rows = conn.execute(
                    "SELECT * FROM github_pr_reviews WHERE pr_id = ? ORDER BY id ASC",
                    (int(pr_row["id"]),),
                ).fetchall()
                repo_full_name = str(repo_row["full_name"])
                return _json_response(
                    [
                        serialize_review(r, repo_full_name=repo_full_name, pr_number=pull_number)
                        for r in rows
                    ]
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/pulls/{pull_number}/reviews")
        async def create_pr_review(
            owner: str,
            repo: str,
            pull_number: int,
            request: Request,
        ) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                review_obj = _create_pr_review_record(conn, repo_row, pull_number, actor, payload)
                conn.commit()
                return _json_response(review_obj)
            except GitHubAPIError as exc:
                return _error_response(exc)

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        async def list_repos(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            owner = args.get("owner")
            if owner is not None:
                rows = conn.execute(
                    "SELECT * FROM github_repos WHERE LOWER(owner) = LOWER(?) ORDER BY id ASC",
                    (str(owner),),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM github_repos ORDER BY id ASC").fetchall()
            return {"repos": [serialize_repo(r) for r in rows]}

        async def list_issues(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            state_filter = str(args.get("state", "open")).lower()
            if state_filter == "all":
                rows = conn.execute(
                    "SELECT * FROM github_issues WHERE repo_id = ? ORDER BY number ASC",
                    (int(repo_row["id"]),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM github_issues WHERE repo_id = ? AND state = ? "
                    "ORDER BY number ASC",
                    (int(repo_row["id"]), state_filter),
                ).fetchall()
            full_name = str(repo_row["full_name"])
            return {"issues": [_serialize_issue_row(conn, r, full_name) for r in rows]}

        async def get_issue(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            issue_row = _require_issue(conn, int(repo_row["id"]), int(args["issue_number"]))
            return _serialize_issue_row(conn, issue_row, str(repo_row["full_name"]))

        async def create_issue(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            actor = str(args.get("author", DEFAULT_ACTOR))
            issue_obj = _create_issue_record(conn, repo_row, actor, args)
            conn.commit()
            return issue_obj

        async def update_issue(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            issue_obj = _update_issue_record(conn, repo_row, int(args["issue_number"]), args)
            conn.commit()
            return issue_obj

        async def add_issue_comment(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            actor = str(args.get("author", DEFAULT_ACTOR))
            comment_obj = _create_issue_comment_record(
                conn, repo_row, int(args["issue_number"]), actor, args
            )
            conn.commit()
            return comment_obj

        async def list_issue_comments(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            issue_number = int(args["issue_number"])
            issue_row = _require_issue(conn, int(repo_row["id"]), issue_number)
            rows = conn.execute(
                "SELECT * FROM github_issue_comments WHERE issue_id = ? ORDER BY id ASC",
                (int(issue_row["id"]),),
            ).fetchall()
            full_name = str(repo_row["full_name"])
            return {
                "comments": [
                    serialize_comment(r, repo_full_name=full_name, issue_number=issue_number)
                    for r in rows
                ]
            }

        async def list_pull_requests(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            state_filter = str(args.get("state", "open")).lower()
            if state_filter == "all":
                rows = conn.execute(
                    "SELECT * FROM github_pull_requests WHERE repo_id = ? ORDER BY number ASC",
                    (int(repo_row["id"]),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM github_pull_requests WHERE repo_id = ? AND state = ? "
                    "ORDER BY number ASC",
                    (int(repo_row["id"]), state_filter),
                ).fetchall()
            full_name = str(repo_row["full_name"])
            return {
                "pull_requests": [serialize_pull_request(r, repo_full_name=full_name) for r in rows]
            }

        async def create_pull_request(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            actor = str(args.get("author", DEFAULT_ACTOR))
            pr_obj = _create_pr_record(conn, repo_row, actor, args)
            conn.commit()
            return pr_obj

        async def submit_pr_review(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            actor = str(args.get("author", DEFAULT_ACTOR))
            review_obj = _create_pr_review_record(
                conn, repo_row, int(args["pull_number"]), actor, args
            )
            conn.commit()
            return review_obj

        async def merge_pull_request(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            result = _merge_pr_record(conn, repo_row, int(args["pull_number"]), args)
            conn.commit()
            return result

        return [
            MCPToolSpec(
                name="github_list_repos",
                description="List GitHub repositories, optionally filtered by owner.",
                input_schema={
                    "type": "object",
                    "properties": {"owner": {"type": "string"}},
                },
                handler=list_repos,
            ),
            MCPToolSpec(
                name="github_list_issues",
                description="List issues in a GitHub repository.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "state": {"type": "string", "enum": ["open", "closed", "all"]},
                    },
                    "required": ["owner", "repo"],
                },
                handler=list_issues,
            ),
            MCPToolSpec(
                name="github_get_issue",
                description="Retrieve a single GitHub issue by repository and issue number.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "issue_number": {"type": "integer"},
                    },
                    "required": ["owner", "repo", "issue_number"],
                },
                handler=get_issue,
            ),
            MCPToolSpec(
                name="github_create_issue",
                description="Create a new GitHub issue with optional body and labels.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "labels": {"type": "array", "items": {"type": "string"}},
                        "assignee": {"type": "string"},
                    },
                    "required": ["owner", "repo", "title"],
                },
                handler=create_issue,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="github_update_issue",
                description="Update title, body, state, assignee, or labels on a GitHub issue.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "issue_number": {"type": "integer"},
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "state": {"type": "string", "enum": ["open", "closed"]},
                        "labels": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["owner", "repo", "issue_number"],
                },
                handler=update_issue,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="github_add_issue_comment",
                description="Post a comment on an existing GitHub issue.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "issue_number": {"type": "integer"},
                        "body": {"type": "string"},
                    },
                    "required": ["owner", "repo", "issue_number", "body"],
                },
                handler=add_issue_comment,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="github_list_issue_comments",
                description="List all comments on a GitHub issue in chronological order.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "issue_number": {"type": "integer"},
                    },
                    "required": ["owner", "repo", "issue_number"],
                },
                handler=list_issue_comments,
            ),
            MCPToolSpec(
                name="github_list_pull_requests",
                description="List pull requests in a GitHub repository.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "state": {"type": "string", "enum": ["open", "closed", "all"]},
                    },
                    "required": ["owner", "repo"],
                },
                handler=list_pull_requests,
            ),
            MCPToolSpec(
                name="github_create_pull_request",
                description="Open a new pull request in a GitHub repository.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "title": {"type": "string"},
                        "head": {"type": "string"},
                        "base": {"type": "string"},
                        "body": {"type": "string"},
                        "draft": {"type": "boolean"},
                    },
                    "required": ["owner", "repo", "title", "head"],
                },
                handler=create_pull_request,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="github_submit_pr_review",
                description="Submit an APPROVE, REQUEST_CHANGES, or COMMENT review on a PR.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "pull_number": {"type": "integer"},
                        "event": {
                            "type": "string",
                            "enum": ["APPROVE", "REQUEST_CHANGES", "COMMENT"],
                        },
                        "body": {"type": "string"},
                    },
                    "required": ["owner", "repo", "pull_number"],
                },
                handler=submit_pr_review,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="github_merge_pull_request",
                description="Merge an open, non-draft pull request in a GitHub repository.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "pull_number": {"type": "integer"},
                        "commit_title": {"type": "string"},
                    },
                    "required": ["owner", "repo", "pull_number"],
                },
                handler=merge_pull_request,
                mutates_state=True,
                requires_elicitation=True,
            ),
        ]


def create_twin() -> GitHubTwin:
    """Factory used by TwinRegistry discovery."""
    return GitHubTwin()


__all__ = ["GITHUB_TABLES", "GitHubTwin", "create_twin"]
