"""GitHub REST v3 wire helpers, auth validation, Link pagination, and serializers."""

from __future__ import annotations

import math
import sqlite3
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

GITHUB_API_VERSION = "2022-11-28"
GITHUB_DOCS_URL = "https://docs.github.com/rest"
DEFAULT_ACTOR = "veritwin-bot"


class GitHubAPIError(Exception):
    """Structured error matching GitHub REST v3 error responses."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        errors: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.errors = errors

    def to_envelope(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "message": self.message,
            "documentation_url": GITHUB_DOCS_URL,
        }
        if self.errors is not None:
            payload["errors"] = self.errors
        return payload


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp formatted like GitHub REST responses."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def github_headers(*, link: str | None = None) -> dict[str, str]:
    """Build standard GitHub REST v3 response headers."""
    headers = {
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "X-RateLimit-Limit": "5000",
        "X-RateLimit-Remaining": "4999",
    }
    if link is not None:
        headers["Link"] = link
    return headers


def resolve_github_actor(authorization: str | None, *, required: bool) -> str:
    """Validate Bearer/token Authorization headers and derive a logical actor login."""
    if not authorization or not authorization.strip():
        if required:
            raise GitHubAPIError(401, "Requires authentication")
        return DEFAULT_ACTOR

    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() not in {"bearer", "token"} or not parts[1].strip():
        raise GitHubAPIError(401, "Bad credentials")

    token = parts[1].strip()
    if token.startswith("actor:"):
        actor = token.removeprefix("actor:").strip()
        if actor:
            return actor
    return DEFAULT_ACTOR


def build_link_header(
    base_url: str,
    query_params: dict[str, Any],
    *,
    page: int,
    per_page: int,
    total_count: int,
) -> str | None:
    """Construct an RFC 8288 Link header matching GitHub pagination semantics."""
    if total_count <= per_page:
        return None

    last_page = max(1, math.ceil(total_count / per_page))
    links: list[str] = []

    def _page_url(target_page: int) -> str:
        params = dict(query_params)
        params["page"] = target_page
        params["per_page"] = per_page
        return f"{base_url}?{urlencode(params)}"

    if page < last_page:
        links.append(f'<{_page_url(page + 1)}>; rel="next"')
        links.append(f'<{_page_url(last_page)}>; rel="last"')
    if page > 1:
        links.append(f'<{_page_url(1)}>; rel="first"')
        links.append(f'<{_page_url(page - 1)}>; rel="prev"')

    return ", ".join(links) if links else None


def _user_obj(login: str) -> dict[str, Any]:
    return {
        "login": login,
        "type": "User",
        "html_url": f"https://github.com/{login}",
    }


def serialize_repo(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a github_repos row to GitHub REST Repository JSON."""
    owner = str(row["owner"])
    full_name = str(row["full_name"])
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "full_name": full_name,
        "private": bool(row["private"]),
        "owner": _user_obj(owner),
        "description": str(row["description"]),
        "default_branch": str(row["default_branch"]),
        "html_url": f"https://github.com/{full_name}",
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def serialize_label(row: sqlite3.Row) -> dict[str, Any]:
    """Convert a github_labels row to GitHub REST Label JSON."""
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "color": str(row["color"]),
        "description": str(row["description"]),
    }


def serialize_comment(
    row: sqlite3.Row, *, repo_full_name: str, issue_number: int
) -> dict[str, Any]:
    """Convert a github_issue_comments row to GitHub REST Comment JSON."""
    comment_id = int(row["id"])
    return {
        "id": comment_id,
        "body": str(row["body"]),
        "user": _user_obj(str(row["author"])),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "issue_url": f"https://api.github.com/repos/{repo_full_name}/issues/{issue_number}",
        "html_url": (
            f"https://github.com/{repo_full_name}/issues/{issue_number}#issuecomment-{comment_id}"
        ),
    }


def serialize_issue(
    row: sqlite3.Row,
    *,
    repo_full_name: str,
    labels: list[dict[str, Any]],
    comments_count: int,
) -> dict[str, Any]:
    """Convert a github_issues row to GitHub REST Issue JSON."""
    number = int(row["number"])
    assignee = row["assignee"]
    return {
        "id": int(row["id"]),
        "number": number,
        "title": str(row["title"]),
        "body": str(row["body"]),
        "state": str(row["state"]),
        "user": _user_obj(str(row["author"])),
        "assignee": _user_obj(str(assignee)) if assignee is not None else None,
        "labels": labels,
        "comments": comments_count,
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "closed_at": row["closed_at"],
        "html_url": f"https://github.com/{repo_full_name}/issues/{number}",
    }


def serialize_pull_request(row: sqlite3.Row, *, repo_full_name: str) -> dict[str, Any]:
    """Convert a github_pull_requests row to GitHub REST Pull Request JSON."""
    number = int(row["number"])
    return {
        "id": int(row["id"]),
        "number": number,
        "title": str(row["title"]),
        "body": str(row["body"]),
        "state": str(row["state"]),
        "draft": bool(row["draft"]),
        "merged": bool(row["merged"]),
        "merged_at": row["merged_at"],
        "merge_commit_sha": row["merge_commit_sha"],
        "user": _user_obj(str(row["author"])),
        "head": {"ref": str(row["head_branch"]), "label": f"{repo_full_name}:{row['head_branch']}"},
        "base": {"ref": str(row["base_branch"]), "label": f"{repo_full_name}:{row['base_branch']}"},
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "html_url": f"https://github.com/{repo_full_name}/pull/{number}",
    }


def serialize_review(row: sqlite3.Row, *, repo_full_name: str, pr_number: int) -> dict[str, Any]:
    """Convert a github_pr_reviews row to GitHub REST Pull Request Review JSON."""
    review_id = int(row["id"])
    return {
        "id": review_id,
        "user": _user_obj(str(row["author"])),
        "state": str(row["state"]),
        "body": str(row["body"]),
        "submitted_at": str(row["submitted_at"]),
        "html_url": (
            f"https://github.com/{repo_full_name}/pull/{pr_number}#pullrequestreview-{review_id}"
        ),
    }


__all__ = [
    "DEFAULT_ACTOR",
    "GITHUB_API_VERSION",
    "GitHubAPIError",
    "build_link_header",
    "github_headers",
    "resolve_github_actor",
    "serialize_comment",
    "serialize_issue",
    "serialize_label",
    "serialize_pull_request",
    "serialize_repo",
    "serialize_review",
    "utc_now_iso",
]
