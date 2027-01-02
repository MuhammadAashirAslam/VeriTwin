"""Stateful GitHub SaaS twin implementation."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.twins.github.models import (
    DEFAULT_ACTOR,
    GITHUB_DOCS_URL,
    GitHubAPIError,
    branch_head_sha,
    build_link_header,
    compute_blob_sha,
    github_headers,
    issue_assignee_logins,
    normalize_repo_path,
    resolve_github_actor,
    serialize_comment,
    serialize_issue,
    serialize_label,
    serialize_milestone,
    serialize_pr_as_issue,
    serialize_pr_comment,
    serialize_pull_request,
    serialize_repo,
    serialize_repo_file,
    serialize_review,
    utc_now_iso,
)

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")
_ISSUE_UPDATE_DEPRECATION_LINK = (
    '<https://docs.github.com/rest/issues/issues#update-an-issue>; rel="deprecation"'
)
_MAX_DIFF_POSITION = 2**31 - 1
_VALID_STATE_REASONS: frozenset[str] = frozenset(
    {"completed", "not_planned", "reopened", "duplicate"}
)


def _ensure_github_pr_reviews_dismissed_check(conn: sqlite3.Connection) -> None:
    """Rebuild legacy github_pr_reviews tables whose CHECK constraint omits DISMISSED."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'github_pr_reviews'"
    ).fetchone()
    if row is None or row[0] is None or "'DISMISSED'" in str(row[0]):
        return

    fk_row = conn.execute("PRAGMA foreign_keys").fetchone()
    fk_enabled = bool(fk_row[0]) if fk_row is not None else True
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN")
        conn.execute(
            "CREATE TABLE github_pr_reviews_migrated ("
            "id INTEGER PRIMARY KEY, "
            "pr_id INTEGER NOT NULL REFERENCES github_pull_requests (id) ON DELETE CASCADE, "
            "author TEXT NOT NULL, "
            "state TEXT NOT NULL CHECK "
            "(state IN ('APPROVED', 'CHANGES_REQUESTED', 'COMMENTED', 'DISMISSED')), "
            "body TEXT NOT NULL DEFAULT '', "
            "submitted_at TEXT NOT NULL"
            ")"
        )
        conn.execute(
            "INSERT INTO github_pr_reviews_migrated (id, pr_id, author, state, body, submitted_at) "
            "SELECT id, pr_id, author, state, body, submitted_at FROM github_pr_reviews"
        )
        conn.execute("DROP TABLE github_pr_reviews")
        conn.execute("ALTER TABLE github_pr_reviews_migrated RENAME TO github_pr_reviews")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_github_pr_reviews_pr ON github_pr_reviews (pr_id)"
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON" if fk_enabled else "PRAGMA foreign_keys = OFF")


def _ensure_github_issue_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add newer github_issues columns for pre-existing SQLite databases."""
    existing_cols = {
        str(col_row[1]) for col_row in conn.execute("PRAGMA table_info(github_issues)").fetchall()
    }
    altered = False
    if "closed_by" not in existing_cols:
        conn.execute("ALTER TABLE github_issues ADD COLUMN closed_by TEXT")
        altered = True
    if "state_reason" not in existing_cols:
        conn.execute("ALTER TABLE github_issues ADD COLUMN state_reason TEXT")
        altered = True
    if "assignees_json" not in existing_cols:
        conn.execute("ALTER TABLE github_issues ADD COLUMN assignees_json TEXT")
        altered = True
    if "locked" not in existing_cols:
        conn.execute("ALTER TABLE github_issues ADD COLUMN locked INTEGER NOT NULL DEFAULT 0")
        altered = True
    if "active_lock_reason" not in existing_cols:
        conn.execute("ALTER TABLE github_issues ADD COLUMN active_lock_reason TEXT")
        altered = True
    if "milestone_number" not in existing_cols:
        conn.execute("ALTER TABLE github_issues ADD COLUMN milestone_number INTEGER")
        altered = True
    if altered:
        conn.commit()


GITHUB_TABLES: tuple[str, ...] = (
    "github_repos",
    "github_labels",
    "github_issues",
    "github_issue_labels",
    "github_issue_comments",
    "github_milestones",
    "github_pull_requests",
    "github_pr_labels",
    "github_pr_issue_comments",
    "github_pr_reviews",
    "github_pr_review_comments",
    "github_repo_files",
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
        raise GitHubAPIError(400, "Problems parsing JSON") from exc
    if not isinstance(decoded, dict):
        raise GitHubAPIError(422, "Invalid request.\n\nBody should be a JSON object.")
    return decoded


async def _parse_labels_payload(request: Request) -> list[str]:
    """Parse GitHub issue label payloads accepting either {'labels': [...]} or [...]."""
    raw = await request.body()
    if not raw or not raw.strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Issue", "field": "labels", "code": "missing_field"}],
        )
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubAPIError(400, "Problems parsing JSON") from exc
    if isinstance(decoded, list):
        return [str(item) for item in decoded]
    if isinstance(decoded, dict) and isinstance(decoded.get("labels"), list):
        return [str(item) for item in decoded["labels"]]
    raise GitHubAPIError(
        422,
        "Validation Failed",
        errors=[{"resource": "Issue", "field": "labels", "code": "invalid"}],
    )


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


def _count_open_issues(conn: sqlite3.Connection, repo_id: int) -> int:
    """Count unique open issue and pull request numbers for a repository."""
    row = conn.execute(
        "SELECT COUNT(*) FROM ("
        "SELECT number FROM github_issues WHERE repo_id = ? AND state = 'open' "
        "UNION "
        "SELECT number FROM github_pull_requests WHERE repo_id = ? AND state = 'open'"
        ")",
        (repo_id, repo_id),
    ).fetchone()
    return int(row[0])


def _find_issue(conn: sqlite3.Connection, repo_id: int, issue_number: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM github_issues WHERE repo_id = ? AND number = ?",
        (repo_id, issue_number),
    ).fetchone()


def _find_pr(conn: sqlite3.Connection, repo_id: int, pull_number: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM github_pull_requests WHERE repo_id = ? AND number = ?",
        (repo_id, pull_number),
    ).fetchone()


def _pr_summary_obj(repo_full_name: str, pr_row: sqlite3.Row) -> dict[str, Any]:
    pr_num = int(pr_row["number"])
    return {
        "url": f"https://api.github.com/repos/{repo_full_name}/pulls/{pr_num}",
        "html_url": f"https://github.com/{repo_full_name}/pull/{pr_num}",
        "diff_url": f"https://github.com/{repo_full_name}/pull/{pr_num}.diff",
        "patch_url": f"https://github.com/{repo_full_name}/pull/{pr_num}.patch",
        "merged_at": pr_row["merged_at"],
    }


def _require_issue(conn: sqlite3.Connection, repo_id: int, issue_number: int) -> sqlite3.Row:
    row = _find_issue(conn, repo_id, issue_number)
    if row is None:
        raise GitHubAPIError(404, "Not Found")
    return row


def _serialize_issue_or_pr_row(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    issue_number: int,
) -> dict[str, Any]:
    repo_id = int(repo_row["id"])
    repo_full_name = str(repo_row["full_name"])
    issue_row = _find_issue(conn, repo_id, issue_number)
    pr_row = _find_pr(conn, repo_id, issue_number)
    if issue_row is not None:
        payload = _serialize_issue_row(conn, issue_row, repo_full_name)
        if pr_row is not None:
            payload["pull_request"] = _pr_summary_obj(repo_full_name, pr_row)
        return payload
    if pr_row is not None:
        return _serialize_pr_as_issue_row(conn, pr_row, repo_full_name)
    raise GitHubAPIError(404, "Not Found")


def _update_pr_as_issue_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    pr_row: sqlite3.Row,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if "assignee" in payload:
        raw_assignee = payload["assignee"]
        if raw_assignee is not None and not isinstance(raw_assignee, str):
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "assignee", "code": "invalid"}],
            )
    if "labels" in payload:
        _extract_label_names(payload["labels"], resource="Issue")
    pull_number = int(pr_row["number"])
    _update_pr_record(conn, repo_row, pull_number, payload)
    updated_pr = _require_pr(conn, int(repo_row["id"]), pull_number)
    return _serialize_pr_as_issue_row(conn, updated_pr, str(repo_row["full_name"]))


def _fetch_issue_labels(
    conn: sqlite3.Connection,
    issue_id: int,
    *,
    repo_full_name: str = "",
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT l.* FROM github_labels l "
        "JOIN github_issue_labels il ON il.label_id = l.id "
        "WHERE il.issue_id = ? ORDER BY l.name ASC",
        (issue_id,),
    ).fetchall()
    return [serialize_label(r, repo_full_name=repo_full_name) for r in rows]


def _fetch_pr_labels(
    conn: sqlite3.Connection,
    pr_id: int,
    *,
    repo_full_name: str = "",
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT l.* FROM github_labels l "
        "JOIN github_pr_labels pl ON pl.label_id = l.id "
        "WHERE pl.pr_id = ? ORDER BY l.name ASC",
        (pr_id,),
    ).fetchall()
    return [serialize_label(r, repo_full_name=repo_full_name) for r in rows]


def _next_comment_id(conn: sqlite3.Connection) -> int:
    """Allocate the next comment id from the counter shared by issues and pull requests.

    The high-water mark is persisted in ``_vt_github_comment_seq`` so deleting the newest comment
    cannot hand its id to the next one; ``_vt_`` tables are ignored by snapshots and diffs.
    """
    row = conn.execute("SELECT next_id FROM _vt_github_comment_seq WHERE id = 1").fetchone()
    if row is None:
        max_row = conn.execute(
            "SELECT MAX(id) FROM ("
            "SELECT MAX(id) AS id FROM github_issue_comments "
            "UNION ALL "
            "SELECT MAX(id) AS id FROM github_pr_issue_comments"
            ")"
        ).fetchone()
        next_id = int(max_row[0] or 0) + 1
        conn.execute(
            "INSERT INTO _vt_github_comment_seq (id, next_id) VALUES (1, ?)", (next_id + 1,)
        )
        return next_id
    next_id = int(row[0])
    conn.execute("UPDATE _vt_github_comment_seq SET next_id = ? WHERE id = 1", (next_id + 1,))
    return next_id


def _comment_rows(conn: sqlite3.Connection, repo_id: int, number: int) -> list[sqlite3.Row]:
    """Return the comments of an issue, or of the pull request with that number."""
    issue_row = _find_issue(conn, repo_id, number)
    if issue_row is not None:
        return conn.execute(
            "SELECT * FROM github_issue_comments WHERE issue_id = ? ORDER BY id ASC",
            (int(issue_row["id"]),),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM github_pr_issue_comments WHERE pr_id = ? ORDER BY id ASC",
        (int(_require_pr(conn, repo_id, number)["id"]),),
    ).fetchall()


def _branch_head_sha(conn: sqlite3.Connection, repo_row: sqlite3.Row, branch: str) -> str:
    rows = conn.execute(
        "SELECT path, sha FROM github_repo_files WHERE repo_id = ? AND branch = ? ORDER BY path",
        (int(repo_row["id"]), branch),
    ).fetchall()
    files = [(str(row["path"]), str(row["sha"])) for row in rows]
    return branch_head_sha(str(repo_row["full_name"]), branch, files)


def _pr_issue_comments_count(conn: sqlite3.Connection, pr_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM github_pr_issue_comments WHERE pr_id = ?",
            (pr_id,),
        ).fetchone()[0]
    )


def _serialize_pr_as_issue_row(
    conn: sqlite3.Connection,
    pr_row: sqlite3.Row,
    repo_full_name: str,
) -> dict[str, Any]:
    pr_id = int(pr_row["id"])
    return serialize_pr_as_issue(
        pr_row,
        repo_full_name=repo_full_name,
        labels=_fetch_pr_labels(conn, pr_id, repo_full_name=repo_full_name),
        comments_count=_pr_issue_comments_count(conn, pr_id),
    )


def _find_milestone(
    conn: sqlite3.Connection, repo_id: int, milestone_number: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM github_milestones WHERE repo_id = ? AND number = ?",
        (repo_id, milestone_number),
    ).fetchone()


def _require_milestone(
    conn: sqlite3.Connection, repo_id: int, milestone_number: int
) -> sqlite3.Row:
    row = _find_milestone(conn, repo_id, milestone_number)
    if row is None:
        raise GitHubAPIError(404, "Not Found")
    return row


def _serialize_milestone_row(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    milestone_row: sqlite3.Row,
) -> dict[str, Any]:
    repo_id = int(repo_row["id"])
    number = int(milestone_row["number"])
    open_issues = int(
        conn.execute(
            "SELECT COUNT(*) FROM github_issues "
            "WHERE repo_id = ? AND milestone_number = ? AND state = 'open'",
            (repo_id, number),
        ).fetchone()[0]
    )
    closed_issues = int(
        conn.execute(
            "SELECT COUNT(*) FROM github_issues "
            "WHERE repo_id = ? AND milestone_number = ? AND state = 'closed'",
            (repo_id, number),
        ).fetchone()[0]
    )
    return serialize_milestone(
        milestone_row,
        repo_full_name=str(repo_row["full_name"]),
        open_issues=open_issues,
        closed_issues=closed_issues,
    )


def _parse_milestone_payload(payload: dict[str, Any]) -> int | None:
    """Validate the optional ``milestone`` field of an issue create/update payload."""
    if "milestone" not in payload:
        return None
    raw = payload["milestone"]
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Issue", "field": "milestone", "code": "invalid"}],
        )
    return int(raw)


def _serialize_issue_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    repo_full_name: str,
) -> dict[str, Any]:
    issue_id = int(row["id"])
    labels = _fetch_issue_labels(conn, issue_id, repo_full_name=repo_full_name)
    count = int(
        conn.execute(
            "SELECT COUNT(*) FROM github_issue_comments WHERE issue_id = ?",
            (issue_id,),
        ).fetchone()[0]
    )
    milestone_obj: dict[str, Any] | None = None
    row_keys = row.keys()
    milestone_number = row["milestone_number"] if "milestone_number" in row_keys else None
    if milestone_number is not None:
        repo_row = conn.execute(
            "SELECT * FROM github_repos WHERE id = ?", (int(row["repo_id"]),)
        ).fetchone()
        if repo_row is not None:
            milestone_row = _find_milestone(conn, int(row["repo_id"]), int(milestone_number))
            if milestone_row is not None:
                milestone_obj = _serialize_milestone_row(conn, repo_row, milestone_row)
    return serialize_issue(
        row,
        repo_full_name=repo_full_name,
        labels=labels,
        comments_count=count,
        milestone=milestone_obj,
    )


def _serialize_pr_row(
    conn: sqlite3.Connection,
    pr_row: sqlite3.Row,
    repo_row: sqlite3.Row,
) -> dict[str, Any]:
    repo_id = int(repo_row["id"])
    repo_full_name = str(repo_row["full_name"])
    pr_id = int(pr_row["id"])
    pr_number = int(pr_row["number"])
    comments_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM github_issue_comments c "
            "JOIN github_issues i ON i.id = c.issue_id "
            "WHERE i.repo_id = ? AND i.number = ?",
            (repo_id, pr_number),
        ).fetchone()[0]
    ) + _pr_issue_comments_count(conn, pr_id)
    review_comments_count = int(
        conn.execute(
            "SELECT COUNT(*) FROM github_pr_review_comments c "
            "JOIN github_pr_reviews r ON r.id = c.review_id WHERE r.pr_id = ?",
            (pr_id,),
        ).fetchone()[0]
    )
    return serialize_pull_request(
        pr_row,
        repo_full_name=repo_full_name,
        repo_payload=serialize_repo(
            repo_row,
            open_issues_count=_count_open_issues(conn, repo_id),
        ),
        labels=_fetch_pr_labels(conn, pr_id, repo_full_name=repo_full_name),
        comments_count=comments_count,
        review_comments_count=review_comments_count,
        head_sha=_branch_head_sha(conn, repo_row, str(pr_row["head_branch"])),
        base_sha=_branch_head_sha(conn, repo_row, str(pr_row["base_branch"])),
    )


def _normalize_label_color(raw_color: Any, *, allow_none: bool = True) -> str:
    if raw_color is None:
        if allow_none:
            return "ededed"
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Label", "field": "color", "code": "invalid"}],
        )
    if not isinstance(raw_color, str):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Label", "field": "color", "code": "invalid"}],
        )
    value = raw_color[1:] if raw_color.startswith("#") else raw_color
    if len(value) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in value):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Label", "field": "color", "code": "invalid"}],
        )
    return value.lower()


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


def _attach_pr_labels(conn: sqlite3.Connection, repo_id: int, pr_id: int, names: list[str]) -> None:
    for raw_name in names:
        label_name = str(raw_name).strip()
        if not label_name:
            continue
        label_row = _ensure_label(conn, repo_id, label_name)
        conn.execute(
            "INSERT OR IGNORE INTO github_pr_labels (pr_id, label_id) VALUES (?, ?)",
            (pr_id, int(label_row["id"])),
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


def _extract_label_names(raw_labels: Any, *, resource: str = "Issue") -> list[str]:
    if not isinstance(raw_labels, list):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": resource, "field": "labels", "code": "invalid"}],
        )
    names: list[str] = []
    for item in raw_labels:
        if isinstance(item, str):
            stripped = item.strip()
            if stripped:
                names.append(stripped)
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            stripped = item["name"].strip()
            if stripped:
                names.append(stripped)
        else:
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": resource, "field": "labels", "code": "invalid"}],
            )
    return names


def _issue_assignee_names(payload: dict[str, Any], default: list[str]) -> list[str]:
    raw_assignee = payload.get("assignee")
    if raw_assignee is not None and not isinstance(raw_assignee, str):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Issue", "field": "assignee", "code": "invalid"}],
        )
    if "assignees" in payload:
        raw_names = payload["assignees"]
        if not isinstance(raw_names, list) or any(
            not isinstance(name, str) or not name.strip() for name in raw_names
        ):
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "assignees", "code": "invalid"}],
            )
        return list(dict.fromkeys(str(name).strip() for name in raw_names))
    if "assignee" in payload:
        return (
            [raw_assignee.strip()] if isinstance(raw_assignee, str) and raw_assignee.strip() else []
        )
    return default


def _create_issue_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if "title" not in payload or payload.get("title") is None:
        raise GitHubAPIError(422, 'Invalid request.\n\n"title" wasn\'t supplied.')
    raw_title = payload.get("title")
    if not isinstance(raw_title, str) or not raw_title.strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Issue", "field": "title", "code": "missing_field"}],
        )
    raw_body = payload.get("body")
    if raw_body is not None and not isinstance(raw_body, str):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Issue", "field": "body", "code": "invalid"}],
        )
    assignees = _issue_assignee_names(payload, [])
    label_names: list[str] | None = None
    if "labels" in payload and payload["labels"] is not None:
        label_names = _extract_label_names(payload["labels"], resource="Issue")
    repo_id = int(repo_row["id"])
    milestone_number = _parse_milestone_payload(payload)
    if milestone_number is not None and _find_milestone(conn, repo_id, milestone_number) is None:
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Issue", "field": "milestone", "code": "invalid"}],
        )
    number = _next_issue_or_pr_number(conn, repo_id)
    now = utc_now_iso()
    cursor = conn.execute(
        "INSERT INTO github_issues "
        "(repo_id, number, title, body, state, author, assignee, assignees_json, "
        "created_at, updated_at, closed_at, closed_by, state_reason, milestone_number) "
        "VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, NULL, NULL, NULL, ?)",
        (
            repo_id,
            number,
            raw_title.strip(),
            raw_body if raw_body is not None else "",
            actor,
            assignees[0] if assignees else None,
            json.dumps(assignees),
            now,
            now,
            milestone_number,
        ),
    )
    issue_id = int(cursor.lastrowid or 0)
    if label_names:
        _attach_labels(conn, repo_id, issue_id, label_names)
    row = conn.execute("SELECT * FROM github_issues WHERE id = ?", (issue_id,)).fetchone()
    return _serialize_issue_row(conn, row, str(repo_row["full_name"]))


def _update_issue_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    issue_number: int,
    payload: dict[str, Any],
    *,
    actor: str = DEFAULT_ACTOR,
) -> dict[str, Any]:
    repo_id = int(repo_row["id"])
    row = _find_issue(conn, repo_id, issue_number)
    if row is None:
        pr_row = _find_pr(conn, repo_id, issue_number)
        if pr_row is not None:
            return _update_pr_as_issue_record(conn, repo_row, pr_row, payload)
        raise GitHubAPIError(404, "Not Found")
    issue_id = int(row["id"])

    if "title" in payload:
        raw_title = payload["title"]
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "title", "code": "invalid"}],
            )
        title = raw_title.strip()
    else:
        title = str(row["title"])

    if "body" in payload:
        raw_body = payload["body"]
        if raw_body is None:
            body = ""
        elif isinstance(raw_body, str):
            body = raw_body
        else:
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "body", "code": "invalid"}],
            )
    else:
        body = str(row["body"])

    assignees = _issue_assignee_names(payload, issue_assignee_logins(row))

    payload_reason: str | None = None
    if "state_reason" in payload:
        raw_reason = payload["state_reason"]
        if raw_reason is None:
            payload_reason = None
        elif isinstance(raw_reason, str) and raw_reason in _VALID_STATE_REASONS:
            payload_reason = raw_reason
        else:
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "state_reason", "code": "invalid"}],
            )

    prev_state = str(row["state"])
    state = prev_state
    closed_at = row["closed_at"]
    row_keys = row.keys()
    closed_by: str | None = row["closed_by"] if "closed_by" in row_keys else None
    state_reason: str | None = row["state_reason"] if "state_reason" in row_keys else None
    now = utc_now_iso()

    if "state" in payload:
        raw_state = payload["state"]
        if not isinstance(raw_state, str):
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "state", "code": "invalid"}],
            )
        new_state = raw_state.lower()
        if new_state not in {"open", "closed"}:
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "state", "code": "invalid"}],
            )
        state = new_state
        if new_state == "closed":
            closed_at = now
            closed_by = actor
            if "state_reason" in payload and payload_reason is not None:
                state_reason = payload_reason
            else:
                state_reason = (
                    str(state_reason) if (prev_state == "closed" and state_reason) else "completed"
                )
        else:
            closed_at = None
            closed_by = None
            if prev_state == "closed":
                state_reason = (
                    payload_reason
                    if ("state_reason" in payload and payload_reason is not None)
                    else "reopened"
                )
            elif "state_reason" in payload:
                state_reason = payload_reason
    elif "state_reason" in payload:
        state_reason = payload_reason

    label_names: list[str] | None = None
    if "labels" in payload:
        label_names = _extract_label_names(payload["labels"], resource="Issue")

    row_keys = row.keys()
    milestone_number: int | None = (
        row["milestone_number"] if "milestone_number" in row_keys else None
    )
    if "milestone" in payload:
        milestone_number = _parse_milestone_payload(payload)
        if (
            milestone_number is not None
            and _find_milestone(conn, repo_id, milestone_number) is None
        ):
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Issue", "field": "milestone", "code": "invalid"}],
            )

    conn.execute(
        "UPDATE github_issues "
        "SET title = ?, body = ?, state = ?, assignee = ?, assignees_json = ?, updated_at = ?, "
        "closed_at = ?, closed_by = ?, state_reason = ?, milestone_number = ? "
        "WHERE id = ?",
        (
            title,
            body,
            state,
            assignees[0] if assignees else None,
            json.dumps(assignees),
            now,
            closed_at,
            closed_by,
            state_reason,
            milestone_number,
            issue_id,
        ),
    )

    if label_names is not None:
        conn.execute("DELETE FROM github_issue_labels WHERE issue_id = ?", (issue_id,))
        _attach_labels(conn, repo_id, issue_id, label_names)

    updated = conn.execute("SELECT * FROM github_issues WHERE id = ?", (issue_id,)).fetchone()
    return _serialize_issue_row(conn, updated, str(repo_row["full_name"]))


def _require_comment_body(payload: dict[str, Any]) -> str:
    if "body" not in payload or payload.get("body") is None:
        raise GitHubAPIError(422, 'Invalid request.\n\n"body" wasn\'t supplied.')
    raw_body = payload.get("body")
    if not isinstance(raw_body, str) or not raw_body.strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "IssueComment", "field": "body", "code": "missing_field"}],
        )
    return raw_body


def _create_issue_comment_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    issue_number: int,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_body = _require_comment_body(payload)
    repo_id = int(repo_row["id"])
    issue_row = _require_issue(conn, repo_id, issue_number)
    issue_id = int(issue_row["id"])
    now = utc_now_iso()
    comment_id = _next_comment_id(conn)
    conn.execute(
        "INSERT INTO github_issue_comments (id, issue_id, author, body, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (comment_id, issue_id, actor, raw_body, now, now),
    )
    conn.execute("UPDATE github_issues SET updated_at = ? WHERE id = ?", (now, issue_id))
    comment_row = conn.execute(
        "SELECT * FROM github_issue_comments WHERE id = ?",
        (comment_id,),
    ).fetchone()
    return serialize_comment(
        comment_row,
        repo_full_name=str(repo_row["full_name"]),
        issue_number=issue_number,
    )


def _find_comment_row(
    conn: sqlite3.Connection,
    repo_id: int,
    comment_id: int,
) -> tuple[str, sqlite3.Row] | None:
    """Find an issue-style comment on an issue or on a pull request."""
    row = conn.execute(
        "SELECT c.*, i.number AS issue_number FROM github_issue_comments c "
        "JOIN github_issues i ON i.id = c.issue_id "
        "WHERE c.id = ? AND i.repo_id = ?",
        (comment_id, repo_id),
    ).fetchone()
    if row is not None:
        return "issue", row
    row = conn.execute(
        "SELECT c.*, p.number AS issue_number FROM github_pr_issue_comments c "
        "JOIN github_pull_requests p ON p.id = c.pr_id "
        "WHERE c.id = ? AND p.repo_id = ?",
        (comment_id, repo_id),
    ).fetchone()
    if row is not None:
        return "pr", row
    return None


def _create_pr_issue_comment_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    pr_row: sqlite3.Row,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_body = _require_comment_body(payload)
    pr_id = int(pr_row["id"])
    now = utc_now_iso()
    comment_id = _next_comment_id(conn)
    conn.execute(
        "INSERT INTO github_pr_issue_comments (id, pr_id, author, body, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (comment_id, pr_id, actor, raw_body, now, now),
    )
    conn.execute("UPDATE github_pull_requests SET updated_at = ? WHERE id = ?", (now, pr_id))
    comment_row = conn.execute(
        "SELECT * FROM github_pr_issue_comments WHERE id = ?",
        (comment_id,),
    ).fetchone()
    return serialize_comment(
        comment_row,
        repo_full_name=str(repo_row["full_name"]),
        issue_number=int(pr_row["number"]),
    )


def _add_comment_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    number: int,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Comment on an issue, or on the pull request with that number."""
    repo_id = int(repo_row["id"])
    if _find_issue(conn, repo_id, number) is not None:
        return _create_issue_comment_record(conn, repo_row, number, actor, payload)
    pr_row = _find_pr(conn, repo_id, number)
    if pr_row is None:
        raise GitHubAPIError(404, "Not Found")
    return _create_pr_issue_comment_record(conn, repo_row, pr_row, actor, payload)


def _validate_milestone_state(raw: Any) -> str:
    if not isinstance(raw, str) or raw.lower() not in {"open", "closed"}:
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Milestone", "field": "state", "code": "invalid"}],
        )
    return raw.lower()


def _create_milestone_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_title = payload.get("title")
    if not isinstance(raw_title, str) or not raw_title.strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Milestone", "field": "title", "code": "missing_field"}],
        )
    raw_description = payload.get("description")
    if raw_description is not None and not isinstance(raw_description, str):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Milestone", "field": "description", "code": "invalid"}],
        )
    raw_due_on = payload.get("due_on")
    if raw_due_on is not None and not isinstance(raw_due_on, str):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "Milestone", "field": "due_on", "code": "invalid"}],
        )
    state = "open"
    if "state" in payload and payload["state"] is not None:
        state = _validate_milestone_state(payload["state"])
    repo_id = int(repo_row["id"])
    row = conn.execute(
        "SELECT MAX(number) FROM github_milestones WHERE repo_id = ?", (repo_id,)
    ).fetchone()
    number = int(row[0] or 0) + 1
    now = utc_now_iso()
    cursor = conn.execute(
        "INSERT INTO github_milestones "
        "(repo_id, number, title, description, creator, state, due_on, "
        "created_at, updated_at, closed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            repo_id,
            number,
            raw_title.strip(),
            raw_description if raw_description is not None else "",
            actor,
            state,
            raw_due_on,
            now,
            now,
            now if state == "closed" else None,
        ),
    )
    milestone_row = conn.execute(
        "SELECT * FROM github_milestones WHERE id = ?", (int(cursor.lastrowid or 0),)
    ).fetchone()
    return _serialize_milestone_row(conn, repo_row, milestone_row)


def _update_milestone_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    milestone_number: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    repo_id = int(repo_row["id"])
    row = _require_milestone(conn, repo_id, milestone_number)
    title = str(row["title"])
    if "title" in payload:
        raw_title = payload["title"]
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Milestone", "field": "title", "code": "invalid"}],
            )
        title = raw_title.strip()
    description = str(row["description"])
    if "description" in payload:
        raw_description = payload["description"]
        if raw_description is None:
            description = ""
        elif isinstance(raw_description, str):
            description = raw_description
        else:
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Milestone", "field": "description", "code": "invalid"}],
            )
    due_on = row["due_on"]
    if "due_on" in payload:
        raw_due_on = payload["due_on"]
        if raw_due_on is not None and not isinstance(raw_due_on, str):
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "Milestone", "field": "due_on", "code": "invalid"}],
            )
        due_on = raw_due_on
    state = str(row["state"])
    closed_at = row["closed_at"]
    now = utc_now_iso()
    if "state" in payload and payload["state"] is not None:
        new_state = _validate_milestone_state(payload["state"])
        if new_state != state:
            state = new_state
            closed_at = now if new_state == "closed" else None
    conn.execute(
        "UPDATE github_milestones "
        "SET title = ?, description = ?, state = ?, due_on = ?, updated_at = ?, closed_at = ? "
        "WHERE id = ?",
        (title, description, state, due_on, now, closed_at, int(row["id"])),
    )
    updated = conn.execute(
        "SELECT * FROM github_milestones WHERE id = ?", (int(row["id"]),)
    ).fetchone()
    return _serialize_milestone_row(conn, repo_row, updated)


def _parse_int_query(raw: str, field: str) -> int:
    stripped = raw.strip()
    digits = stripped[1:] if stripped.startswith(("+", "-")) else stripped
    if not digits.isascii() or not digits.isdigit():
        raise GitHubAPIError(
            422,
            f"Validation Failed: {field} must be an integer.",
            errors=[{"resource": "Query", "field": field, "code": "invalid"}],
        )
    return int(stripped)


def _parse_int_path(
    raw: str,
    *,
    error_status: int = 404,
    resource: str = "Resource",
    field: str = "id",
) -> int:
    stripped = raw.strip()
    if not stripped.isascii() or not stripped.isdigit():
        if error_status == 404:
            raise GitHubAPIError(404, "Not Found")
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": resource, "field": field, "code": "invalid"}],
        )
    value = int(stripped)
    if value <= 0:
        if error_status == 404:
            raise GitHubAPIError(404, "Not Found")
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": resource, "field": field, "code": "invalid"}],
        )
    return value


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
    raw_head = payload.get("head") if "head" in payload else payload.get("head_branch")
    raw_base = (
        payload.get("base")
        if "base" in payload
        else payload.get("base_branch", repo_row["default_branch"])
    )
    if raw_base is None:
        raw_base = repo_row["default_branch"]

    if not isinstance(raw_title, str) or not raw_title.strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequest", "field": "title", "code": "missing_field"}],
        )
    if not isinstance(raw_head, str) or not raw_head.strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequest", "field": "head", "code": "missing_field"}],
        )
    if not isinstance(raw_base, str) or not raw_base.strip():
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequest", "field": "base", "code": "invalid"}],
        )
    raw_body = payload.get("body")
    if raw_body is not None and not isinstance(raw_body, str):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequest", "field": "body", "code": "invalid"}],
        )
    raw_draft = payload.get("draft", False)
    if not isinstance(raw_draft, bool):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequest", "field": "draft", "code": "invalid"}],
        )
    head_branch = raw_head.strip()
    base_branch = raw_base.strip()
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
            raw_title.strip(),
            raw_body if raw_body is not None else "",
            head_branch,
            base_branch,
            actor,
            1 if raw_draft else 0,
            now,
            now,
        ),
    )
    row = conn.execute(
        "SELECT * FROM github_pull_requests WHERE id = ?",
        (cursor.lastrowid,),
    ).fetchone()
    return _serialize_pr_row(conn, row, repo_row)


def _update_pr_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    pull_number: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    repo_id = int(repo_row["id"])
    row = _require_pr(conn, repo_id, pull_number)
    pr_id = int(row["id"])

    if "title" in payload:
        if not isinstance(payload["title"], str) or not payload["title"].strip():
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "PullRequest", "field": "title", "code": "invalid"}],
            )
        title = payload["title"].strip()
    else:
        title = str(row["title"])

    if "body" in payload:
        if payload["body"] is not None and not isinstance(payload["body"], str):
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "PullRequest", "field": "body", "code": "invalid"}],
            )
        body = payload["body"] if payload["body"] is not None else ""
    else:
        body = str(row["body"])

    if "draft" in payload:
        if not isinstance(payload["draft"], bool):
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "PullRequest", "field": "draft", "code": "invalid"}],
            )
        draft = int(payload["draft"])
    else:
        draft = int(row["draft"])
    state = str(row["state"])

    if "state" in payload:
        if not isinstance(payload["state"], str):
            raise GitHubAPIError(
                422,
                "Validation Failed",
                errors=[{"resource": "PullRequest", "field": "state", "code": "invalid"}],
            )
        new_state = payload["state"].lower()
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
    return _serialize_pr_row(conn, updated, repo_row)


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


def _mirror_comment_to_issue_if_exists(
    conn: sqlite3.Connection,
    repo_id: int,
    number: int,
    actor: str,
    body: str,
    now: str,
) -> None:
    """Mirror a non-empty PR review or comment onto a matching issue number if present.

    GitHub never does this: review bodies and inline comments stay out of
    `GET /issues/{number}/comments`. It only happens here when a fixture seeds an
    issue with the same number as the PR, which GitHub's shared numbering rules out.
    """
    if not body.strip():
        return
    issue_row = conn.execute(
        "SELECT id FROM github_issues WHERE repo_id = ? AND number = ?",
        (repo_id, number),
    ).fetchone()
    if issue_row is None:
        return
    issue_id = int(issue_row["id"])
    conn.execute(
        "INSERT INTO github_issue_comments (id, issue_id, author, body, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (_next_comment_id(conn), issue_id, actor, body, now, now),
    )
    conn.execute("UPDATE github_issues SET updated_at = ? WHERE id = ?", (now, issue_id))


def _require_review(conn: sqlite3.Connection, pr_id: int, review_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM github_pr_reviews WHERE id = ? AND pr_id = ?",
        (review_id, pr_id),
    ).fetchone()
    if row is None:
        raise GitHubAPIError(404, "Not Found")
    return row


def _review_comment_error(field: str, code: str) -> GitHubAPIError:
    return GitHubAPIError(
        422,
        "Validation Failed",
        errors=[{"resource": "PullRequestReviewComment", "field": field, "code": code}],
    )


def _parse_inline_comments(raw_comments: Any) -> list[dict[str, Any]]:
    """Validate the `comments` array of a review before anything is written."""
    if raw_comments is None:
        return []
    if not isinstance(raw_comments, list):
        raise _review_comment_error("comments", "invalid")

    parsed: list[dict[str, Any]] = []
    for entry in raw_comments:
        if not isinstance(entry, dict):
            raise _review_comment_error("comments", "invalid")
        body = entry.get("body")
        if body is None:
            raise _review_comment_error("body", "missing_field")
        if not isinstance(body, str) or not body.strip():
            raise _review_comment_error("body", "invalid")
        path = entry.get("path")
        if path is not None and (not isinstance(path, str) or not path.strip()):
            raise _review_comment_error("path", "invalid")
        for field in ("line", "position"):
            value = entry.get(field)
            # bool is an int subclass, so `true` would otherwise be stored as line 1.
            if value is not None and (
                type(value) is not int or not 1 <= value <= _MAX_DIFF_POSITION
            ):
                raise _review_comment_error(field, "invalid")
        parsed.append(
            {
                "body": body,
                "path": path.strip() if path is not None else None,
                "line": entry.get("line"),
                "position": entry.get("position"),
            }
        )
    return parsed


def _insert_review_comment(
    conn: sqlite3.Connection,
    review_id: int,
    comment: dict[str, Any],
    now: str,
) -> None:
    conn.execute(
        "INSERT INTO github_pr_review_comments "
        "(review_id, path, line, position, body, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            review_id,
            comment["path"],
            comment["line"],
            comment["position"],
            comment["body"],
            now,
            now,
        ),
    )


def _create_pr_review_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    pull_number: int,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_event_val = payload.get("event", "COMMENT")
    if not isinstance(raw_event_val, str):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequestReview", "field": "event", "code": "invalid"}],
        )
    raw_event = raw_event_val.strip().upper()
    review_state = _REVIEW_EVENT_MAP.get(raw_event)
    if review_state is None:
        raise GitHubAPIError(
            422,
            f"Validation Failed: unsupported review event {raw_event!r}.",
            errors=[{"resource": "PullRequestReview", "field": "event", "code": "invalid"}],
        )

    raw_body = payload.get("body")
    if raw_body is not None and not isinstance(raw_body, str):
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequestReview", "field": "body", "code": "invalid"}],
        )
    body = raw_body if raw_body is not None else ""
    inline_comments = _parse_inline_comments(payload.get("comments"))

    repo_id = int(repo_row["id"])
    pr_row = _require_pr(conn, repo_id, pull_number)
    is_self = actor.lower() == str(pr_row["author"]).lower()
    if review_state == "APPROVED" and is_self:
        raise GitHubAPIError(
            422,
            "Unprocessable Entity",
            errors=["Can not approve your own pull request"],
        )
    if review_state == "CHANGES_REQUESTED" and is_self:
        raise GitHubAPIError(
            422,
            "Unprocessable Entity",
            errors=["Can not request changes on your own pull request"],
        )

    if (
        review_state in {"CHANGES_REQUESTED", "COMMENTED"}
        and not body.strip()
        and not inline_comments
    ):
        raise GitHubAPIError(
            422,
            "Unprocessable Entity",
            errors=["Body cannot be blank"],
        )

    now = utc_now_iso()
    cursor = conn.execute(
        "INSERT INTO github_pr_reviews (pr_id, author, state, body, submitted_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (int(pr_row["id"]), actor, review_state, body, now),
    )
    review_id = int(cursor.lastrowid or 0)
    for comment in inline_comments:
        _insert_review_comment(conn, review_id, comment, now)
    _mirror_comment_to_issue_if_exists(conn, repo_id, pull_number, actor, body, now)
    return serialize_review(
        _require_review(conn, int(pr_row["id"]), review_id),
        repo_full_name=str(repo_row["full_name"]),
        pr_number=pull_number,
    )


def _dismiss_pr_review_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    pull_number: int,
    review_id: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    pr_id = int(_require_pr(conn, int(repo_row["id"]), pull_number)["id"])
    review_row = _require_review(conn, pr_id, review_id)

    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        code = "missing_field" if message is None else "invalid"
        raise GitHubAPIError(
            422,
            "Validation Failed",
            errors=[{"resource": "PullRequestReview", "field": "message", "code": code}],
        )
    state = str(review_row["state"])
    if state not in {"APPROVED", "CHANGES_REQUESTED"}:
        raise GitHubAPIError(
            422,
            "Unprocessable Entity",
            errors=[f"Can not dismiss a {state.lower()} pull request review"],
        )

    # The message is not part of a review: GitHub only shows it in the PR timeline.
    conn.execute("UPDATE github_pr_reviews SET state = 'DISMISSED' WHERE id = ?", (review_id,))
    return serialize_review(
        _require_review(conn, pr_id, review_id),
        repo_full_name=str(repo_row["full_name"]),
        pr_number=pull_number,
    )


def _pr_comment_rows(conn: sqlite3.Connection, pr_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT c.*, r.author FROM github_pr_review_comments c "
        "JOIN github_pr_reviews r ON r.id = c.review_id "
        "WHERE r.pr_id = ? ORDER BY c.id ASC",
        (pr_id,),
    ).fetchall()


def _create_pr_comment_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    pull_number: int,
    actor: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    raw_body = payload.get("body")
    if raw_body is None:
        raise _review_comment_error("body", "missing_field")
    if not isinstance(raw_body, str) or not raw_body.strip():
        raise _review_comment_error("body", "invalid")
    body = raw_body

    raw_path = payload.get("path")
    path: str | None = None
    if raw_path is not None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise _review_comment_error("path", "invalid")
        path = raw_path.strip()

    raw_line = payload.get("line")
    line: int | None = None
    if raw_line is not None:
        if type(raw_line) is not int or not 1 <= raw_line <= _MAX_DIFF_POSITION:
            raise _review_comment_error("line", "invalid")
        line = raw_line

    repo_id = int(repo_row["id"])
    pr_row = _require_pr(conn, repo_id, pull_number)
    now = utc_now_iso()
    # As on GitHub, a standalone comment belongs to a COMMENTED review with no body.
    cursor = conn.execute(
        "INSERT INTO github_pr_reviews (pr_id, author, state, body, submitted_at) "
        "VALUES (?, ?, 'COMMENTED', '', ?)",
        (int(pr_row["id"]), actor, now),
    )
    comment = {"body": body, "path": path, "line": line, "position": None}
    _insert_review_comment(conn, int(cursor.lastrowid or 0), comment, now)
    _mirror_comment_to_issue_if_exists(conn, repo_id, pull_number, actor, body, now)
    return serialize_pr_comment(
        _pr_comment_rows(conn, int(pr_row["id"]))[-1],
        repo_full_name=str(repo_row["full_name"]),
        pr_number=pull_number,
    )


def _get_contents_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    file_path: str,
    ref: str | None = None,
) -> dict[str, Any] | list[dict[str, Any]]:
    repo_id = int(repo_row["id"])
    repo_full_name = str(repo_row["full_name"])
    branch = ref.strip() if ref and ref.strip() else str(repo_row["default_branch"])
    norm_path = normalize_repo_path(file_path, allow_empty=True)

    if norm_path:
        exact_row = conn.execute(
            "SELECT * FROM github_repo_files WHERE repo_id = ? AND branch = ? AND path = ?",
            (repo_id, branch, norm_path),
        ).fetchone()
        if exact_row is not None:
            return serialize_repo_file(
                exact_row,
                repo_full_name=repo_full_name,
                branch=branch,
                include_content=True,
            )

    rows = conn.execute(
        "SELECT * FROM github_repo_files WHERE repo_id = ? AND branch = ? ORDER BY path ASC",
        (repo_id, branch),
    ).fetchall()
    prefix = f"{norm_path}/" if norm_path else ""
    entries: dict[str, dict[str, Any]] = {}
    for row in rows:
        row_path = str(row["path"])
        if prefix and not row_path.startswith(prefix):
            continue
        remainder = row_path[len(prefix) :]
        if not remainder:
            continue
        if "/" in remainder:
            dir_name = remainder.split("/", 1)[0]
            dir_path = f"{prefix}{dir_name}"
            if dir_path not in entries:
                dir_sha = hashlib.sha1(f"tree {branch}:{dir_path}".encode()).hexdigest()
                entries[dir_path] = {
                    "name": dir_name,
                    "path": dir_path,
                    "sha": dir_sha,
                    "size": 0,
                    "type": "dir",
                    "download_url": None,
                    "html_url": f"https://github.com/{repo_full_name}/tree/{branch}/{dir_path}",
                }
        else:
            entries[row_path] = serialize_repo_file(
                row,
                repo_full_name=repo_full_name,
                branch=branch,
                include_content=False,
            )

    if not entries:
        raise GitHubAPIError(404, "Not Found")
    return [entries[key] for key in sorted(entries)]


def _put_contents_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    file_path: str,
    payload: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    norm_path = normalize_repo_path(file_path, allow_empty=False)
    raw_message = payload.get("message")
    if not isinstance(raw_message, str) or not raw_message.strip():
        raise GitHubAPIError(
            422,
            'Invalid request.\n\n"message" wasn\'t supplied.',
            errors=[{"resource": "Content", "field": "message", "code": "missing_field"}],
        )
    message = raw_message.strip()

    raw_content = payload.get("content")
    if not isinstance(raw_content, str):
        raise GitHubAPIError(
            422,
            'Invalid request.\n\n"content" wasn\'t supplied.',
            errors=[{"resource": "Content", "field": "content", "code": "missing_field"}],
        )
    compact_b64 = "".join(raw_content.split())
    try:
        raw_bytes = base64.b64decode(compact_b64.encode("ascii"), validate=True)
        content_text = raw_bytes.decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError, binascii.Error, ValueError) as exc:
        raise GitHubAPIError(
            422,
            f"Validation Failed: content must be valid base64-encoded UTF-8 ({exc}).",
            errors=[{"resource": "Content", "field": "content", "code": "invalid"}],
        ) from exc

    repo_id = int(repo_row["id"])
    repo_full_name = str(repo_row["full_name"])
    raw_branch = payload.get("branch")
    branch = (
        str(raw_branch).strip()
        if raw_branch is not None and str(raw_branch).strip()
        else str(repo_row["default_branch"])
    )

    existing = conn.execute(
        "SELECT * FROM github_repo_files WHERE repo_id = ? AND branch = ? AND path = ?",
        (repo_id, branch, norm_path),
    ).fetchone()

    now = utc_now_iso()
    blob_sha = compute_blob_sha(raw_bytes)
    if existing is not None:
        current_sha = str(existing["sha"])
        provided_sha = payload.get("sha")
        if provided_sha is not None and str(provided_sha) != current_sha:
            raise GitHubAPIError(409, f"{norm_path} does not match {current_sha}")
        conn.execute(
            "UPDATE github_repo_files SET content_text = ?, sha = ?, updated_at = ? WHERE id = ?",
            (content_text, blob_sha, now, int(existing["id"])),
        )
        created = False
    else:
        conn.execute(
            "INSERT INTO github_repo_files (repo_id, branch, path, content_text, sha, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (repo_id, branch, norm_path, content_text, blob_sha, now),
        )
        created = True

    updated_row = conn.execute(
        "SELECT * FROM github_repo_files WHERE repo_id = ? AND branch = ? AND path = ?",
        (repo_id, branch, norm_path),
    ).fetchone()
    commit_sha = hashlib.sha256(
        f"{repo_full_name}:{branch}:{norm_path}:{blob_sha}:{message}".encode()
    ).hexdigest()[:40]
    return created, {
        "content": serialize_repo_file(
            updated_row,
            repo_full_name=repo_full_name,
            branch=branch,
            include_content=False,
        ),
        "commit": {
            "sha": commit_sha,
            "message": message,
        },
    }


def _get_tree_record(
    conn: sqlite3.Connection,
    repo_row: sqlite3.Row,
    tree_sha: str,
    *,
    recursive: bool,
) -> dict[str, Any]:
    branch = tree_sha.strip().strip("/")
    if not branch:
        raise GitHubAPIError(404, "Not Found")

    repo_id = int(repo_row["id"])
    rows = conn.execute(
        "SELECT * FROM github_repo_files WHERE repo_id = ? AND branch = ? ORDER BY path ASC",
        (repo_id, branch),
    ).fetchall()
    if not rows and branch != str(repo_row["default_branch"]):
        raise GitHubAPIError(404, "Not Found")

    tree_entries: list[dict[str, Any]] = []
    seen_dirs: set[str] = set()
    for row in rows:
        path = str(row["path"])
        raw_size = len(str(row["content_text"]).encode("utf-8"))
        if recursive or "/" not in path:
            tree_entries.append(
                {
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": str(row["sha"]),
                    "size": raw_size,
                }
            )
        else:
            top_dir = path.split("/", 1)[0]
            if top_dir not in seen_dirs:
                seen_dirs.add(top_dir)
                tree_entries.append(
                    {
                        "path": top_dir,
                        "mode": "040000",
                        "type": "tree",
                        "sha": hashlib.sha1(f"tree {branch}:{top_dir}".encode()).hexdigest(),
                    }
                )

    tree_digest_input = f"{branch}:" + ",".join(
        f"{entry['path']}:{entry['sha']}" for entry in tree_entries
    )
    resolved_sha = hashlib.sha1(tree_digest_input.encode("utf-8")).hexdigest()
    return {
        "sha": resolved_sha,
        "tree": tree_entries,
        "truncated": False,
    }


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

    def initialize(
        self,
        conn: sqlite3.Connection,
        fixture: dict[str, Any] | None = None,
    ) -> None:
        ddl = self.schema_sql()
        if not ddl.strip():
            raise ValueError(f"Twin {self.meta.name!r} returned empty schema_sql().")
        conn.executescript(ddl)
        _ensure_github_issue_columns(conn)
        _ensure_github_pr_reviews_dismissed_check(conn)
        if fixture is not None:
            self.seed(conn, fixture)
            conn.commit()

    def declared_stubs(self) -> tuple[tuple[str, str, str], ...]:
        return (
            (
                "GET",
                "/repos/*/*/actions/secrets",
                "Repository secrets plaintext access is intentionally excluded",
            ),
            (
                "GET",
                "/repos/*/*/actions/runs",
                "GitHub Actions runner logs are out of local twin scope",
            ),
        )

    def absent_paths(self) -> tuple[tuple[str, str, str], ...]:
        return (
            (
                "DELETE",
                "/repos/*/*/issues/*",
                "GitHub REST API does not support deleting issues via DELETE",
            ),
            (
                "*",
                "/v1/*",
                "Non-GitHub API path (did you target Stripe?)",
            ),
            (
                "*",
                "/api/*",
                "Non-GitHub API path",
            ),
        )

    def authenticate_request(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
    ) -> tuple[int, dict[str, Any]] | None:
        auth_value: str | None = None
        for key, value in headers.items():
            if key.lower() == "authorization":
                auth_value = value
                break

        if auth_value is None:
            return None
        if method.upper() == "GET" and path.startswith("/raw/") and not auth_value.strip():
            return None
        try:
            resolve_github_actor(auth_value, required=True)
        except GitHubAPIError:
            return (
                401,
                {
                    "message": "Bad credentials",
                    "documentation_url": GITHUB_DOCS_URL,
                    "status": "401",
                },
            )
        return None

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
            closed_by = issue.get("closed_by") or (
                issue.get("author", DEFAULT_ACTOR) if state == "closed" else None
            )
            state_reason = issue.get("state_reason") or ("completed" if state == "closed" else None)
            cursor = conn.execute(
                "INSERT INTO github_issues "
                "(repo_id, number, title, body, state, author, assignee, "
                "created_at, updated_at, closed_at, closed_by, state_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                    closed_by,
                    state_reason,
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

        for file_item in fixture.get("files", []):
            repo_row = _resolve_repo_by_full_name(conn, str(file_item["repo"]))
            branch = str(file_item.get("branch", repo_row["default_branch"]))
            file_path = normalize_repo_path(str(file_item["path"]))
            content_text = str(file_item.get("content", file_item.get("content_text", "")))
            sha = str(file_item.get("sha") or compute_blob_sha(content_text.encode("utf-8")))
            conn.execute(
                "INSERT OR REPLACE INTO github_repo_files "
                "(repo_id, branch, path, content_text, sha, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    int(repo_row["id"]),
                    branch,
                    file_path,
                    content_text,
                    sha,
                    str(file_item.get("updated_at", now)),
                ),
            )

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        # graphql.py builds on the helpers above, so it can only be imported from here.
        from veritwin.twins.github import graphql

        router = APIRouter(tags=["github"])

        @router.post("/graphql")
        async def graphql_endpoint(request: Request) -> JSONResponse:
            return await graphql.handle(request, get_conn)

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
            page: str = "1",
            per_page: str = "30",
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                page_num, per_page_num = _validate_pagination(
                    _parse_int_query(page, "page"),
                    _parse_int_query(per_page, "per_page"),
                )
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
                start = (page_num - 1) * per_page_num
                page_rows = rows[start : start + per_page_num]
                link = build_link_header(
                    str(request.url).split("?", 1)[0],
                    {},
                    page=page_num,
                    per_page=per_page_num,
                    total_count=total,
                )
                return _json_response(
                    [
                        serialize_repo(
                            row,
                            open_issues_count=_count_open_issues(conn, int(row["id"])),
                        )
                        for row in page_rows
                    ],
                    link=link,
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}")
        async def get_repo(owner: str, repo: str, request: Request) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                return _json_response(
                    serialize_repo(
                        repo_row,
                        open_issues_count=_count_open_issues(conn, int(repo_row["id"])),
                    )
                )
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
                repo_full_name = str(repo_row["full_name"])
                return _json_response(
                    [serialize_label(r, repo_full_name=repo_full_name) for r in rows]
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/labels")
        async def create_label(owner: str, repo: str, request: Request) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                raw_name = payload.get("name")
                if not isinstance(raw_name, str) or not raw_name.strip():
                    raise GitHubAPIError(
                        422,
                        "Validation Failed",
                        errors=[{"resource": "Label", "field": "name", "code": "missing_field"}],
                    )
                color = _normalize_label_color(payload.get("color"))
                raw_description = payload.get("description")
                if raw_description is None:
                    description = ""
                elif isinstance(raw_description, str):
                    description = raw_description
                else:
                    raise GitHubAPIError(
                        422,
                        "Validation Failed",
                        errors=[{"resource": "Label", "field": "description", "code": "invalid"}],
                    )
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                repo_id = int(repo_row["id"])
                name = raw_name.strip()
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
                    (repo_id, name, color, description),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM github_labels WHERE id = ?",
                    (cursor.lastrowid,),
                ).fetchone()
                return _json_response(
                    serialize_label(row, repo_full_name=str(repo_row["full_name"])),
                    status_code=201,
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.patch("/repos/{owner}/{repo}/labels/{name:path}")
        async def update_label(owner: str, repo: str, name: str, request: Request) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                repo_id = int(repo_row["id"])
                existing = conn.execute(
                    "SELECT * FROM github_labels WHERE repo_id = ? AND name = ?",
                    (repo_id, name),
                ).fetchone()
                if existing is None:
                    raise GitHubAPIError(404, "Not Found")
                label_id = int(existing["id"])
                new_name = str(existing["name"])
                if "new_name" in payload and payload["new_name"] is not None:
                    raw_new = payload["new_name"]
                    if not isinstance(raw_new, str) or not raw_new.strip():
                        raise GitHubAPIError(
                            422,
                            "Validation Failed",
                            errors=[{"resource": "Label", "field": "new_name", "code": "invalid"}],
                        )
                    new_name = raw_new.strip()
                    if new_name != str(existing["name"]):
                        duplicate = conn.execute(
                            "SELECT 1 FROM github_labels "
                            "WHERE repo_id = ? AND name = ? AND id != ?",
                            (repo_id, new_name, label_id),
                        ).fetchone()
                        if duplicate is not None:
                            raise GitHubAPIError(
                                422,
                                "Validation Failed",
                                errors=[
                                    {
                                        "resource": "Label",
                                        "field": "new_name",
                                        "code": "already_exists",
                                    }
                                ],
                            )
                color = str(existing["color"])
                if "color" in payload:
                    color = _normalize_label_color(payload["color"], allow_none=False)
                description = str(existing["description"])
                if "description" in payload:
                    raw_description = payload["description"]
                    if raw_description is None:
                        description = ""
                    elif isinstance(raw_description, str):
                        description = raw_description
                    else:
                        raise GitHubAPIError(
                            422,
                            "Validation Failed",
                            errors=[
                                {"resource": "Label", "field": "description", "code": "invalid"}
                            ],
                        )
                conn.execute(
                    "UPDATE github_labels SET name = ?, color = ?, description = ? WHERE id = ?",
                    (new_name, color, description, label_id),
                )
                conn.commit()
                row = conn.execute(
                    "SELECT * FROM github_labels WHERE id = ?",
                    (label_id,),
                ).fetchone()
                return _json_response(
                    serialize_label(row, repo_full_name=str(repo_row["full_name"]))
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.delete("/repos/{owner}/{repo}/labels/{name:path}")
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
            sort: str = "created",
            direction: str = "desc",
            page: str = "1",
            per_page: str = "30",
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                page_num, per_page_num = _validate_pagination(
                    _parse_int_query(page, "page"),
                    _parse_int_query(per_page, "per_page"),
                )
                state_filter = state.lower()
                if state_filter not in {"open", "closed", "all"}:
                    raise GitHubAPIError(422, "Validation Failed: invalid state filter.")
                sort_key = sort.lower()
                if sort_key not in {"created", "updated", "comments"}:
                    raise GitHubAPIError(422, "Validation Failed: invalid sort parameter.")
                dir_key = direction.lower()
                if dir_key not in {"asc", "desc"}:
                    raise GitHubAPIError(422, "Validation Failed: invalid direction parameter.")

                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                repo_id = int(repo_row["id"])
                repo_full_name = str(repo_row["full_name"])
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
                issue_rows = conn.execute(
                    f"SELECT i.* FROM github_issues i WHERE {where_sql} ORDER BY i.number ASC",
                    values,
                ).fetchall()
                items: list[dict[str, Any]] = [
                    _serialize_issue_row(conn, r, repo_full_name) for r in issue_rows
                ]
                by_number: dict[int, dict[str, Any]] = {int(item["number"]): item for item in items}

                pr_clauses = ["repo_id = ?"]
                pr_values: list[Any] = [repo_id]
                if state_filter != "all":
                    pr_clauses.append("state = ?")
                    pr_values.append(state_filter)
                pr_rows = conn.execute(
                    f"SELECT * FROM github_pull_requests WHERE {' AND '.join(pr_clauses)} "
                    "ORDER BY number ASC",
                    pr_values,
                ).fetchall()
                for pr_row in pr_rows:
                    pr_num = int(pr_row["number"])
                    pr_summary = _pr_summary_obj(repo_full_name, pr_row)
                    if pr_num in by_number:
                        by_number[pr_num]["pull_request"] = pr_summary
                        continue
                    pr_item = _serialize_pr_as_issue_row(conn, pr_row, repo_full_name)
                    if required_labels:
                        present = {str(label["name"]) for label in pr_item["labels"]}
                        if any(name not in present for name in required_labels):
                            continue
                    items.append(pr_item)

                reverse = dir_key == "desc"
                if sort_key == "comments":
                    items.sort(
                        key=lambda it: (int(it["comments"]), int(it["number"])), reverse=reverse
                    )
                elif sort_key == "updated":
                    items.sort(
                        key=lambda it: (str(it["updated_at"]), int(it["number"])), reverse=reverse
                    )
                else:
                    items.sort(
                        key=lambda it: (str(it["created_at"]), int(it["number"])), reverse=reverse
                    )

                total = len(items)
                start = (page_num - 1) * per_page_num
                page_items = items[start : start + per_page_num]

                query_params: dict[str, Any] = {"state": state_filter}
                if required_labels:
                    query_params["labels"] = ",".join(required_labels)
                if sort_key != "created":
                    query_params["sort"] = sort_key
                if dir_key != "desc":
                    query_params["direction"] = dir_key
                link = build_link_header(
                    str(request.url).split("?", 1)[0],
                    query_params,
                    page=page_num,
                    per_page=per_page_num,
                    total_count=total,
                )
                return _json_response(page_items, link=link)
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
            comment_id: str,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                comment_num = _parse_int_path(comment_id, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                found = _find_comment_row(conn, int(repo_row["id"]), comment_num)
                if found is None:
                    raise GitHubAPIError(404, "Not Found")
                row = found[1]
                return _json_response(
                    serialize_comment(
                        row,
                        repo_full_name=str(repo_row["full_name"]),
                        issue_number=int(row["issue_number"]),
                    )
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.patch("/repos/{owner}/{repo}/issues/comments/{comment_id}")
        async def update_issue_comment(
            owner: str,
            repo: str,
            comment_id: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                comment_num = _parse_int_path(comment_id, error_status=404)
                payload = await _parse_json_body(request)
                body = _require_comment_body(payload)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                found = _find_comment_row(conn, int(repo_row["id"]), comment_num)
                if found is None:
                    raise GitHubAPIError(404, "Not Found")
                table = (
                    "github_issue_comments" if found[0] == "issue" else "github_pr_issue_comments"
                )
                now = utc_now_iso()
                conn.execute(
                    f"UPDATE {table} SET body = ?, updated_at = ? WHERE id = ?",
                    (body, now, comment_num),
                )
                conn.commit()
                updated = conn.execute(
                    f"SELECT * FROM {table} WHERE id = ?", (comment_num,)
                ).fetchone()
                return _json_response(
                    serialize_comment(
                        updated,
                        repo_full_name=str(repo_row["full_name"]),
                        issue_number=int(found[1]["issue_number"]),
                    )
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.delete("/repos/{owner}/{repo}/issues/comments/{comment_id}")
        async def delete_issue_comment(
            owner: str,
            repo: str,
            comment_id: str,
            request: Request,
        ) -> Response:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                comment_num = _parse_int_path(comment_id, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                found = _find_comment_row(conn, int(repo_row["id"]), comment_num)
                if found is None:
                    raise GitHubAPIError(404, "Not Found")
                table = (
                    "github_issue_comments" if found[0] == "issue" else "github_pr_issue_comments"
                )
                conn.execute(f"DELETE FROM {table} WHERE id = ?", (comment_num,))
                conn.commit()
                return Response(status_code=204, headers=github_headers())
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/milestones")
        async def list_milestones(
            owner: str,
            repo: str,
            request: Request,
            state: str = "open",
            sort: str = "due_on",
            direction: str = "asc",
            page: str = "1",
            per_page: str = "30",
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                page_num, per_page_num = _validate_pagination(
                    _parse_int_query(page, "page"),
                    _parse_int_query(per_page, "per_page"),
                )
                state_filter = state.lower()
                if state_filter not in {"open", "closed", "all"}:
                    raise GitHubAPIError(422, "Validation Failed: invalid state filter.")
                sort_key = sort.lower()
                if sort_key not in {"due_on", "completeness"}:
                    raise GitHubAPIError(422, "Validation Failed: invalid sort parameter.")
                dir_key = direction.lower()
                if dir_key not in {"asc", "desc"}:
                    raise GitHubAPIError(422, "Validation Failed: invalid direction parameter.")
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                repo_id = int(repo_row["id"])
                clauses = ["repo_id = ?"]
                values: list[Any] = [repo_id]
                if state_filter != "all":
                    clauses.append("state = ?")
                    values.append(state_filter)
                rows = conn.execute(
                    f"SELECT * FROM github_milestones WHERE {' AND '.join(clauses)} "
                    "ORDER BY number ASC",
                    values,
                ).fetchall()
                items = [_serialize_milestone_row(conn, repo_row, r) for r in rows]
                reverse = dir_key == "desc"
                if sort_key == "completeness":

                    def _completeness_key(m: dict[str, Any]) -> tuple[float, int]:
                        closed_count = int(m["closed_issues"])
                        total_count = closed_count + int(m["open_issues"])
                        ratio = closed_count / total_count if total_count > 0 else 0.0
                        return (ratio, int(m["number"]))

                    items.sort(key=_completeness_key, reverse=reverse)
                else:
                    dated = [m for m in items if m["due_on"] is not None]
                    undated = [m for m in items if m["due_on"] is None]
                    dated.sort(key=lambda m: (str(m["due_on"]), int(m["number"])), reverse=reverse)
                    undated.sort(key=lambda m: int(m["number"]), reverse=reverse)
                    items = [*dated, *undated]
                total = len(items)
                start = (page_num - 1) * per_page_num
                page_items = items[start : start + per_page_num]
                link = build_link_header(
                    str(request.url).split("?", 1)[0],
                    {"state": state_filter, "sort": sort_key, "direction": dir_key},
                    page=page_num,
                    per_page=per_page_num,
                    total_count=total,
                )
                return _json_response(page_items, link=link)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/milestones")
        async def create_milestone(owner: str, repo: str, request: Request) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                milestone_obj = _create_milestone_record(conn, repo_row, actor, payload)
                conn.commit()
                return _json_response(milestone_obj, status_code=201)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/milestones/{milestone_number}")
        async def get_milestone(
            owner: str,
            repo: str,
            milestone_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                number = _parse_int_path(milestone_number, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                milestone_row = _require_milestone(conn, int(repo_row["id"]), number)
                return _json_response(_serialize_milestone_row(conn, repo_row, milestone_row))
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.patch("/repos/{owner}/{repo}/milestones/{milestone_number}")
        async def update_milestone(
            owner: str,
            repo: str,
            milestone_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                number = _parse_int_path(milestone_number, error_status=404)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                milestone_obj = _update_milestone_record(conn, repo_row, number, payload)
                conn.commit()
                return _json_response(milestone_obj)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.delete("/repos/{owner}/{repo}/milestones/{milestone_number}")
        async def delete_milestone(
            owner: str,
            repo: str,
            milestone_number: str,
            request: Request,
        ) -> Response:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                number = _parse_int_path(milestone_number, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                repo_id = int(repo_row["id"])
                _require_milestone(conn, repo_id, number)
                conn.execute(
                    "UPDATE github_issues SET milestone_number = NULL "
                    "WHERE repo_id = ? AND milestone_number = ?",
                    (repo_id, number),
                )
                conn.execute(
                    "DELETE FROM github_milestones WHERE repo_id = ? AND number = ?",
                    (repo_id, number),
                )
                conn.commit()
                return Response(status_code=204, headers=github_headers())
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/issues/{issue_number}")
        async def get_issue(
            owner: str,
            repo: str,
            issue_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                return _json_response(_serialize_issue_or_pr_row(conn, repo_row, issue_num))
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.patch("/repos/{owner}/{repo}/issues/{issue_number}")
        async def update_issue(
            owner: str,
            repo: str,
            issue_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                issue_obj = _update_issue_record(conn, repo_row, issue_num, payload, actor=actor)
                conn.commit()
                return _json_response(issue_obj)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/issues/{issue_number}")
        async def update_issue_post_alias(
            owner: str,
            repo: str,
            issue_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                issue_obj = _update_issue_record(conn, repo_row, issue_num, payload, actor=actor)
                conn.commit()
                return _json_response(issue_obj, link=_ISSUE_UPDATE_DEPRECATION_LINK)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.put("/repos/{owner}/{repo}/issues/{issue_number}/lock")
        async def lock_issue(
            owner: str, repo: str, issue_number: str, request: Request
        ) -> Response:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                issue_row = _require_issue(conn, int(repo_row["id"]), issue_num)
                reason = payload.get("lock_reason")
                if "lock_reason" in payload and (
                    not isinstance(reason, str)
                    or reason not in {"off-topic", "too heated", "resolved", "spam"}
                ):
                    raise GitHubAPIError(
                        422,
                        "Validation Failed",
                        errors=[{"resource": "Issue", "field": "lock_reason", "code": "invalid"}],
                    )
                conn.execute(
                    "UPDATE github_issues SET locked = 1, active_lock_reason = ?, updated_at = ? "
                    "WHERE id = ?",
                    (reason, utc_now_iso(), int(issue_row["id"])),
                )
                conn.commit()
                return Response(status_code=204, headers=github_headers())
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.delete("/repos/{owner}/{repo}/issues/{issue_number}/lock")
        async def unlock_issue(
            owner: str, repo: str, issue_number: str, request: Request
        ) -> Response:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                issue_row = _require_issue(conn, int(repo_row["id"]), issue_num)
                conn.execute(
                    "UPDATE github_issues SET locked = 0, active_lock_reason = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (utc_now_iso(), int(issue_row["id"])),
                )
                conn.commit()
                return Response(status_code=204, headers=github_headers())
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/issues/{issue_number}/labels")
        async def list_issue_labels(
            owner: str,
            repo: str,
            issue_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                repo_id = int(repo_row["id"])
                issue_row = _find_issue(conn, repo_id, issue_num)
                if issue_row is None:
                    pr_row = _find_pr(conn, repo_id, issue_num)
                    if pr_row is not None:
                        return _json_response(
                            _fetch_pr_labels(
                                conn,
                                int(pr_row["id"]),
                                repo_full_name=str(repo_row["full_name"]),
                            )
                        )
                    raise GitHubAPIError(404, "Not Found")
                return _json_response(
                    _fetch_issue_labels(
                        conn,
                        int(issue_row["id"]),
                        repo_full_name=str(repo_row["full_name"]),
                    )
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/issues/{issue_number}/labels")
        async def add_issue_labels(
            owner: str,
            repo: str,
            issue_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                labels = await _parse_labels_payload(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                repo_id = int(repo_row["id"])
                issue_row = _find_issue(conn, repo_id, issue_num)
                if issue_row is None:
                    pr_row = _find_pr(conn, repo_id, issue_num)
                    if pr_row is None:
                        raise GitHubAPIError(404, "Not Found")
                    pr_id = int(pr_row["id"])
                    _attach_pr_labels(conn, repo_id, pr_id, labels)
                    conn.commit()
                    return _json_response(
                        _fetch_pr_labels(conn, pr_id, repo_full_name=str(repo_row["full_name"]))
                    )
                issue_id = int(issue_row["id"])
                _attach_labels(conn, repo_id, issue_id, labels)
                conn.commit()
                return _json_response(
                    _fetch_issue_labels(conn, issue_id, repo_full_name=str(repo_row["full_name"]))
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.put("/repos/{owner}/{repo}/issues/{issue_number}/labels")
        async def replace_issue_labels(
            owner: str,
            repo: str,
            issue_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                labels = await _parse_labels_payload(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                repo_id = int(repo_row["id"])
                issue_row = _find_issue(conn, repo_id, issue_num)
                if issue_row is None:
                    pr_row = _find_pr(conn, repo_id, issue_num)
                    if pr_row is None:
                        raise GitHubAPIError(404, "Not Found")
                    pr_id = int(pr_row["id"])
                    conn.execute("DELETE FROM github_pr_labels WHERE pr_id = ?", (pr_id,))
                    _attach_pr_labels(conn, repo_id, pr_id, labels)
                    conn.commit()
                    return _json_response(
                        _fetch_pr_labels(conn, pr_id, repo_full_name=str(repo_row["full_name"]))
                    )
                issue_id = int(issue_row["id"])
                conn.execute("DELETE FROM github_issue_labels WHERE issue_id = ?", (issue_id,))
                _attach_labels(conn, repo_id, issue_id, labels)
                conn.commit()
                return _json_response(
                    _fetch_issue_labels(conn, issue_id, repo_full_name=str(repo_row["full_name"]))
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.delete("/repos/{owner}/{repo}/issues/{issue_number}/labels/{name:path}")
        async def remove_issue_label(
            owner: str,
            repo: str,
            issue_number: str,
            name: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                repo_id = int(repo_row["id"])
                issue_row = _find_issue(conn, repo_id, issue_num)
                pr_row = None if issue_row is not None else _find_pr(conn, repo_id, issue_num)
                if issue_row is None and pr_row is None:
                    raise GitHubAPIError(404, "Not Found")
                label_row = conn.execute(
                    "SELECT id FROM github_labels WHERE repo_id = ? AND name = ?",
                    (repo_id, name),
                ).fetchone()
                if label_row is None:
                    raise GitHubAPIError(404, "Label does not exist")
                if issue_row is None:
                    assert pr_row is not None
                    pr_id = int(pr_row["id"])
                    conn.execute(
                        "DELETE FROM github_pr_labels WHERE pr_id = ? AND label_id = ?",
                        (pr_id, int(label_row["id"])),
                    )
                    conn.commit()
                    return _json_response(
                        _fetch_pr_labels(conn, pr_id, repo_full_name=str(repo_row["full_name"]))
                    )
                issue_id = int(issue_row["id"])
                conn.execute(
                    "DELETE FROM github_issue_labels WHERE issue_id = ? AND label_id = ?",
                    (issue_id, int(label_row["id"])),
                )
                conn.commit()
                return _json_response(
                    _fetch_issue_labels(conn, issue_id, repo_full_name=str(repo_row["full_name"]))
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/issues/{issue_number}/comments")
        async def list_issue_comments(
            owner: str,
            repo: str,
            issue_number: str,
            request: Request,
            page: str = "1",
            per_page: str = "30",
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                page_num, per_page_num = _validate_pagination(
                    _parse_int_query(page, "page"),
                    _parse_int_query(per_page, "per_page"),
                )
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                rows = _comment_rows(conn, int(repo_row["id"]), issue_num)
                total = len(rows)
                start = (page_num - 1) * per_page_num
                page_rows = rows[start : start + per_page_num]
                link = build_link_header(
                    str(request.url).split("?", 1)[0],
                    {},
                    page=page_num,
                    per_page=per_page_num,
                    total_count=total,
                )
                repo_full_name = str(repo_row["full_name"])
                return _json_response(
                    [
                        serialize_comment(r, repo_full_name=repo_full_name, issue_number=issue_num)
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
            issue_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                issue_num = _parse_int_path(issue_number, error_status=404)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                comment_obj = _add_comment_record(conn, repo_row, issue_num, actor, payload)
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
            page: str = "1",
            per_page: str = "30",
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                page_num, per_page_num = _validate_pagination(
                    _parse_int_query(page, "page"),
                    _parse_int_query(per_page, "per_page"),
                )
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
                start = (page_num - 1) * per_page_num
                page_rows = rows[start : start + per_page_num]

                query_params: dict[str, Any] = {"state": state_filter}
                if head is not None:
                    query_params["head"] = head
                if base is not None:
                    query_params["base"] = base
                link = build_link_header(
                    str(request.url).split("?", 1)[0],
                    query_params,
                    page=page_num,
                    per_page=per_page_num,
                    total_count=total,
                )
                return _json_response(
                    [_serialize_pr_row(conn, r, repo_row) for r in page_rows],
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
            pull_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                pull_num = _parse_int_path(pull_number, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                pr_row = _require_pr(conn, int(repo_row["id"]), pull_num)
                return _json_response(_serialize_pr_row(conn, pr_row, repo_row))
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.patch("/repos/{owner}/{repo}/pulls/{pull_number}")
        async def update_pull_request(
            owner: str,
            repo: str,
            pull_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                pull_num = _parse_int_path(
                    pull_number,
                    error_status=422,
                    resource="PullRequest",
                    field="pull_number",
                )
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                pr_obj = _update_pr_record(conn, repo_row, pull_num, payload)
                conn.commit()
                return _json_response(pr_obj)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.put("/repos/{owner}/{repo}/pulls/{pull_number}/merge")
        async def merge_pull_request(
            owner: str,
            repo: str,
            pull_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                pull_num = _parse_int_path(pull_number, error_status=404)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                result = _merge_pr_record(conn, repo_row, pull_num, payload)
                conn.commit()
                return _json_response(result)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/pulls/{pull_number}/reviews")
        async def list_pr_reviews(
            owner: str,
            repo: str,
            pull_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                pull_num = _parse_int_path(pull_number, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                pr_row = _require_pr(conn, int(repo_row["id"]), pull_num)
                rows = conn.execute(
                    "SELECT * FROM github_pr_reviews WHERE pr_id = ? ORDER BY id ASC",
                    (int(pr_row["id"]),),
                ).fetchall()
                repo_full_name = str(repo_row["full_name"])
                return _json_response(
                    [
                        serialize_review(r, repo_full_name=repo_full_name, pr_number=pull_num)
                        for r in rows
                    ]
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/pulls/{pull_number}/reviews")
        async def create_pr_review(
            owner: str,
            repo: str,
            pull_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                pull_num = _parse_int_path(pull_number, error_status=404)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                review_obj = _create_pr_review_record(conn, repo_row, pull_num, actor, payload)
                conn.commit()
                return _json_response(review_obj)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/pulls/{pull_number}/reviews/{review_id}")
        async def get_pr_review(
            owner: str,
            repo: str,
            pull_number: str,
            review_id: str,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                pull_num = _parse_int_path(pull_number, error_status=404)
                review_num = _parse_int_path(review_id, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                pr_row = _require_pr(conn, int(repo_row["id"]), pull_num)
                return _json_response(
                    serialize_review(
                        _require_review(conn, int(pr_row["id"]), review_num),
                        repo_full_name=str(repo_row["full_name"]),
                        pr_number=pull_num,
                    )
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.put("/repos/{owner}/{repo}/pulls/{pull_number}/reviews/{review_id}/dismissals")
        async def dismiss_pr_review(
            owner: str,
            repo: str,
            pull_number: str,
            review_id: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                pull_num = _parse_int_path(pull_number, error_status=404)
                review_num = _parse_int_path(review_id, error_status=404)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                review_obj = _dismiss_pr_review_record(
                    conn, repo_row, pull_num, review_num, payload
                )
                conn.commit()
                return _json_response(review_obj)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/pulls/{pull_number}/comments")
        async def list_pr_comments(
            owner: str,
            repo: str,
            pull_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                pull_num = _parse_int_path(pull_number, error_status=404)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                pr_row = _require_pr(conn, int(repo_row["id"]), pull_num)
                rows = _pr_comment_rows(conn, int(pr_row["id"]))
                repo_full_name = str(repo_row["full_name"])
                return _json_response(
                    [
                        serialize_pr_comment(r, repo_full_name=repo_full_name, pr_number=pull_num)
                        for r in rows
                    ]
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.post("/repos/{owner}/{repo}/pulls/{pull_number}/comments")
        async def create_pr_comment(
            owner: str,
            repo: str,
            pull_number: str,
            request: Request,
        ) -> JSONResponse:
            try:
                actor = resolve_github_actor(request.headers.get("authorization"), required=True)
                pull_num = _parse_int_path(pull_number, error_status=404)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                comment_obj = _create_pr_comment_record(conn, repo_row, pull_num, actor, payload)
                conn.commit()
                return _json_response(comment_obj, status_code=201)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/contents")
        async def get_repo_root_contents(
            owner: str,
            repo: str,
            request: Request,
            ref: str | None = None,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                return _json_response(_get_contents_record(conn, repo_row, "", ref))
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/contents/{file_path:path}")
        async def get_repo_contents(
            owner: str,
            repo: str,
            file_path: str,
            request: Request,
            ref: str | None = None,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                return _json_response(_get_contents_record(conn, repo_row, file_path, ref))
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.put("/repos/{owner}/{repo}/contents/{file_path:path}")
        async def put_repo_contents(
            owner: str,
            repo: str,
            file_path: str,
            request: Request,
        ) -> JSONResponse:
            try:
                resolve_github_actor(request.headers.get("authorization"), required=True)
                payload = await _parse_json_body(request)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=True)
                created, result = _put_contents_record(conn, repo_row, file_path, payload)
                conn.commit()
                return _json_response(result, status_code=201 if created else 200)
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/repos/{owner}/{repo}/git/trees/{tree_sha:path}")
        async def get_git_tree(
            owner: str,
            repo: str,
            tree_sha: str,
            request: Request,
            recursive: str | None = None,
        ) -> JSONResponse:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                is_recursive = (recursive or "").strip().lower() in {"1", "true", "yes"}
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                return _json_response(
                    _get_tree_record(conn, repo_row, tree_sha, recursive=is_recursive)
                )
            except GitHubAPIError as exc:
                return _error_response(exc)

        @router.get("/raw/{owner}/{repo}/{ref}/{file_path:path}")
        async def get_raw_file(
            owner: str,
            repo: str,
            ref: str,
            file_path: str,
            request: Request,
        ) -> Response:
            try:
                auth_header = request.headers.get("authorization")
                authorized = bool(auth_header and auth_header.strip())
                if authorized:
                    resolve_github_actor(auth_header, required=True)
                norm_path = normalize_repo_path(file_path, allow_empty=False)
                conn = get_conn()
                repo_row = _require_repo(conn, owner, repo, authorized=authorized)
                row = conn.execute(
                    "SELECT content_text FROM github_repo_files "
                    "WHERE repo_id = ? AND branch = ? AND path = ?",
                    (int(repo_row["id"]), ref, norm_path),
                ).fetchone()
                if row is None:
                    raise GitHubAPIError(404, "Not Found")
                return PlainTextResponse(
                    content=str(row["content_text"]),
                    media_type="text/plain; charset=utf-8",
                    headers=github_headers(),
                )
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
            return _serialize_issue_or_pr_row(conn, repo_row, int(args["issue_number"]))

        async def create_issue(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            actor = str(args.get("author", DEFAULT_ACTOR))
            issue_obj = _create_issue_record(conn, repo_row, actor, args)
            conn.commit()
            return issue_obj

        async def update_issue(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            actor = str(args.get("author", DEFAULT_ACTOR))
            issue_obj = _update_issue_record(
                conn, repo_row, int(args["issue_number"]), args, actor=actor
            )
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
            repo_id = int(repo_row["id"])
            issue_row = _find_issue(conn, repo_id, issue_number)
            if issue_row is None:
                if _find_pr(conn, repo_id, issue_number) is not None:
                    return {"comments": []}
                raise GitHubAPIError(404, "Not Found")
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

        async def get_file_contents(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            ref = str(args["ref"]) if args.get("ref") is not None else None
            result = _get_contents_record(conn, repo_row, str(args.get("path", "")), ref)
            if isinstance(result, list):
                return {"type": "dir", "entries": result}
            return result

        async def put_file_contents(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            _, result = _put_contents_record(conn, repo_row, str(args["path"]), args)
            conn.commit()
            return result

        async def get_tree(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            tree_sha = str(args.get("tree_sha") or repo_row["default_branch"])
            recursive = bool(args.get("recursive", False))
            return _get_tree_record(conn, repo_row, tree_sha, recursive=recursive)

        async def add_issue_labels_tool(
            conn: sqlite3.Connection,
            args: dict[str, Any],
        ) -> dict[str, Any]:
            repo_row = _require_repo(conn, str(args["owner"]), str(args["repo"]), authorized=True)
            repo_id = int(repo_row["id"])
            issue_row = _require_issue(conn, repo_id, int(args["issue_number"]))
            issue_id = int(issue_row["id"])
            label_names = _extract_label_names(args.get("labels"), resource="Issue")
            _attach_labels(conn, repo_id, issue_id, label_names)
            conn.commit()
            return {
                "labels": _fetch_issue_labels(
                    conn, issue_id, repo_full_name=str(repo_row["full_name"])
                )
            }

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
            MCPToolSpec(
                name="github_get_file_contents",
                description="Retrieve a file (base64) or directory listing from a repository.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "path": {"type": "string"},
                        "ref": {"type": "string"},
                    },
                    "required": ["owner", "repo", "path"],
                },
                handler=get_file_contents,
            ),
            MCPToolSpec(
                name="github_put_file_contents",
                description="Create or update a repository file using base64-encoded content.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "path": {"type": "string"},
                        "message": {"type": "string"},
                        "content": {"type": "string"},
                        "branch": {"type": "string"},
                        "sha": {"type": "string"},
                    },
                    "required": ["owner", "repo", "path", "message", "content"],
                },
                handler=put_file_contents,
                mutates_state=True,
            ),
            MCPToolSpec(
                name="github_get_tree",
                description="Retrieve the Git tree (top-level or recursive) for a branch or ref.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "tree_sha": {"type": "string"},
                        "recursive": {"type": "boolean"},
                    },
                    "required": ["owner", "repo"],
                },
                handler=get_tree,
            ),
            MCPToolSpec(
                name="github_add_issue_labels",
                description="Add labels to an issue, auto-creating missing repository labels.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "owner": {"type": "string"},
                        "repo": {"type": "string"},
                        "issue_number": {"type": "integer"},
                        "labels": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["owner", "repo", "issue_number", "labels"],
                },
                handler=add_issue_labels_tool,
                mutates_state=True,
            ),
        ]


def create_twin() -> GitHubTwin:
    """Factory used by TwinRegistry discovery."""
    return GitHubTwin()


__all__ = ["GITHUB_TABLES", "GitHubTwin", "create_twin"]
