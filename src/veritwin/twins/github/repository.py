"""Database lookups, record writes and row serialization for the GitHub twin.

Shared by the REST routes in ``twin.py`` and the resolvers in ``graphql.py``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import sqlite3
from typing import Any

from veritwin.twins.github.models import (
    GitHubAPIError,
    branch_head_sha,
    compute_blob_sha,
    normalize_repo_path,
    serialize_comment,
    serialize_issue,
    serialize_label,
    serialize_milestone,
    serialize_pull_request,
    serialize_repo,
    serialize_repo_file,
    utc_now_iso,
)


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


def _require_issue(conn: sqlite3.Connection, repo_id: int, issue_number: int) -> sqlite3.Row:
    row = _find_issue(conn, repo_id, issue_number)
    if row is None:
        raise GitHubAPIError(404, "Not Found")
    return row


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


def _find_milestone(
    conn: sqlite3.Connection, repo_id: int, milestone_number: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM github_milestones WHERE repo_id = ? AND number = ?",
        (repo_id, milestone_number),
    ).fetchone()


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


def _require_pr(conn: sqlite3.Connection, repo_id: int, pull_number: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM github_pull_requests WHERE repo_id = ? AND number = ?",
        (repo_id, pull_number),
    ).fetchone()
    if row is None:
        raise GitHubAPIError(404, "Not Found")
    return row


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
