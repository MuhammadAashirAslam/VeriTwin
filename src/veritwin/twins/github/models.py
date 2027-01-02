"""GitHub REST v3 wire helpers, auth validation, Link pagination, and serializers."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

GITHUB_API_VERSION = "2022-11-28"
GITHUB_DOCS_URL = "https://docs.github.com/rest"
DEFAULT_ACTOR = "veritwin-bot"
_VALID_TOKEN_PREFIXES: tuple[str, ...] = (
    "ghp_",
    "github_pat_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
)


class GitHubAPIError(Exception):
    """Structured error matching GitHub REST v3 error responses."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        errors: list[Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.errors = errors

    def to_envelope(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "message": self.message,
            "documentation_url": GITHUB_DOCS_URL,
            "status": str(self.status_code),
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
    """Validate Bearer/token Authorization headers and derive a logical actor login.

    Accepted local token formats (all require a non-empty, whitespace-free body):
    - ``actor:<login>``: authenticates as ``<login>`` for multi-actor tests.
    - ``ghp_*``, ``github_pat_*``, ``gho_*``, ``ghu_*``, ``ghs_*``, ``ghr_*``:
      recognized GitHub token prefixes, mapped to ``DEFAULT_ACTOR``.

    Any other token value is rejected with HTTP 401 ``Bad credentials``.
    """
    if not authorization or not authorization.strip():
        if required:
            raise GitHubAPIError(401, "Requires authentication")
        return DEFAULT_ACTOR

    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() not in {"bearer", "token"} or not parts[1].strip():
        raise GitHubAPIError(401, "Bad credentials")

    token = parts[1].strip()
    if any(ch.isspace() for ch in token):
        raise GitHubAPIError(401, "Bad credentials")

    if token.startswith("actor:"):
        actor = token.removeprefix("actor:")
        if actor:
            return actor
        raise GitHubAPIError(401, "Bad credentials")

    for prefix in _VALID_TOKEN_PREFIXES:
        if token.startswith(prefix) and len(token) > len(prefix):
            return DEFAULT_ACTOR

    raise GitHubAPIError(401, "Bad credentials")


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


def _stable_user_id(login: str) -> int:
    digest = hashlib.sha256(login.lower().encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % 1_000_000_000 + 1


def _node_id(prefix: str, numeric_id: int) -> str:
    return base64.b64encode(f"{prefix}_{numeric_id}".encode("ascii")).decode("ascii")


def _branch_sha(repo_full_name: str, branch: str) -> str:
    return hashlib.sha1(f"ref {repo_full_name}:{branch}".encode()).hexdigest()


def branch_head_sha(repo_full_name: str, branch: str, files: list[tuple[str, str]]) -> str:
    """Return a commit id for a branch that changes with the (path, sha) pairs on it."""
    if not files:
        return _branch_sha(repo_full_name, branch)
    listing = "".join(f"\0{path}\0{sha}" for path, sha in files)
    return hashlib.sha1(f"ref {repo_full_name}:{branch}{listing}".encode()).hexdigest()


def _reactions_obj(url: str) -> dict[str, Any]:
    return {
        "url": url,
        "total_count": 0,
        "+1": 0,
        "-1": 0,
        "laugh": 0,
        "hooray": 0,
        "confused": 0,
        "heart": 0,
        "rocket": 0,
        "eyes": 0,
    }


def _user_obj(login: str) -> dict[str, Any]:
    user_id = _stable_user_id(login)
    encoded_login = quote(login, safe="")
    api_base = f"https://api.github.com/users/{encoded_login}"
    return {
        "login": login,
        "id": user_id,
        "node_id": _node_id("U", user_id),
        "avatar_url": f"https://avatars.githubusercontent.com/u/{user_id}?v=4",
        "gravatar_id": "",
        "url": api_base,
        "html_url": f"https://github.com/{encoded_login}",
        "followers_url": f"{api_base}/followers",
        "following_url": f"{api_base}/following{{/other_user}}",
        "gists_url": f"{api_base}/gists{{/gist_id}}",
        "starred_url": f"{api_base}/starred{{/owner}}{{/repo}}",
        "subscriptions_url": f"{api_base}/subscriptions",
        "organizations_url": f"{api_base}/orgs",
        "repos_url": f"{api_base}/repos",
        "events_url": f"{api_base}/events{{/privacy}}",
        "received_events_url": f"{api_base}/received_events",
        "type": "User",
        "user_view_type": "public",
        "site_admin": False,
    }


def serialize_user(login: str) -> dict[str, Any]:
    """Return the GitHub REST Simple User JSON for a login."""
    return _user_obj(login)


def _build_repo_payload(
    *,
    repo_id: int,
    owner: str,
    name: str,
    full_name: str,
    description: str | None,
    private: bool,
    default_branch: str,
    created_at: str,
    updated_at: str,
    open_issues_count: int = 0,
) -> dict[str, Any]:
    api_base = f"https://api.github.com/repos/{full_name}"
    html_url = f"https://github.com/{full_name}"
    return {
        "id": repo_id,
        "node_id": _node_id("R", repo_id),
        "name": name,
        "full_name": full_name,
        "private": private,
        "owner": _user_obj(owner),
        "html_url": html_url,
        "description": description if description else None,
        "fork": False,
        "url": api_base,
        "archive_url": f"{api_base}/{{archive_format}}{{/ref}}",
        "assignees_url": f"{api_base}/assignees{{/user}}",
        "blobs_url": f"{api_base}/git/blobs{{/sha}}",
        "branches_url": f"{api_base}/branches{{/branch}}",
        "collaborators_url": f"{api_base}/collaborators{{/collaborator}}",
        "comments_url": f"{api_base}/comments{{/number}}",
        "commits_url": f"{api_base}/commits{{/sha}}",
        "compare_url": f"{api_base}/compare/{{base}}...{{head}}",
        "contents_url": f"{api_base}/contents/{{+path}}",
        "contributors_url": f"{api_base}/contributors",
        "deployments_url": f"{api_base}/deployments",
        "downloads_url": f"{api_base}/downloads",
        "events_url": f"{api_base}/events",
        "forks_url": f"{api_base}/forks",
        "git_commits_url": f"{api_base}/git/commits{{/sha}}",
        "git_refs_url": f"{api_base}/git/refs{{/sha}}",
        "git_tags_url": f"{api_base}/git/tags{{/sha}}",
        "hooks_url": f"{api_base}/hooks",
        "issue_comment_url": f"{api_base}/issues/comments{{/number}}",
        "issue_events_url": f"{api_base}/issues/events{{/number}}",
        "issues_url": f"{api_base}/issues{{/number}}",
        "keys_url": f"{api_base}/keys{{/key_id}}",
        "labels_url": f"{api_base}/labels{{/name}}",
        "languages_url": f"{api_base}/languages",
        "merges_url": f"{api_base}/merges",
        "milestones_url": f"{api_base}/milestones{{/number}}",
        "notifications_url": f"{api_base}/notifications{{?since,all,participating}}",
        "pulls_url": f"{api_base}/pulls{{/number}}",
        "releases_url": f"{api_base}/releases{{/id}}",
        "stargazers_url": f"{api_base}/stargazers",
        "statuses_url": f"{api_base}/statuses/{{sha}}",
        "subscribers_url": f"{api_base}/subscribers",
        "subscription_url": f"{api_base}/subscription",
        "tags_url": f"{api_base}/tags",
        "teams_url": f"{api_base}/teams",
        "trees_url": f"{api_base}/git/trees{{/sha}}",
        "created_at": created_at,
        "updated_at": updated_at,
        "pushed_at": updated_at,
        "git_url": f"git://github.com/{full_name}.git",
        "ssh_url": f"git@github.com:{full_name}.git",
        "clone_url": f"{html_url}.git",
        "svn_url": html_url,
        "homepage": None,
        "size": 0,
        "stargazers_count": 0,
        "watchers_count": 0,
        "language": None,
        "has_issues": True,
        "has_projects": True,
        "has_downloads": True,
        "has_wiki": True,
        "has_pages": False,
        "has_discussions": False,
        "has_pull_requests": True,
        "allow_auto_merge": False,
        "allow_forking": not private,
        "allow_merge_commit": True,
        "allow_rebase_merge": True,
        "allow_squash_merge": True,
        "allow_update_branch": False,
        "delete_branch_on_merge": False,
        "is_template": False,
        "web_commit_signoff_required": False,
        "merge_commit_message": "PR_TITLE",
        "merge_commit_title": "MERGE_MESSAGE",
        "squash_merge_commit_message": "COMMIT_MESSAGES",
        "squash_merge_commit_title": "COMMIT_OR_PR_TITLE",
        "use_squash_pr_title_as_default": False,
        "pull_request_creation_policy": "all",
        "topics": [],
        "permissions": {
            "admin": False,
            "maintain": False,
            "pull": True,
            "push": False,
            "triage": False,
        },
        "network_count": 1,
        "subscribers_count": 0,
        "forks_count": 0,
        "mirror_url": None,
        "archived": False,
        "disabled": False,
        "open_issues_count": open_issues_count,
        "license": None,
        "forks": 0,
        "open_issues": open_issues_count,
        "watchers": 0,
        "default_branch": default_branch,
        "visibility": "private" if private else "public",
    }


def serialize_repo(row: sqlite3.Row, *, open_issues_count: int = 0) -> dict[str, Any]:
    """Convert a github_repos row to GitHub REST Repository JSON."""
    raw_desc = row["description"]
    desc = str(raw_desc) if raw_desc is not None and str(raw_desc) else None
    return _build_repo_payload(
        repo_id=int(row["id"]),
        owner=str(row["owner"]),
        name=str(row["name"]),
        full_name=str(row["full_name"]),
        description=desc,
        private=bool(row["private"]),
        default_branch=str(row["default_branch"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        open_issues_count=open_issues_count,
    )


def serialize_label(row: sqlite3.Row, *, repo_full_name: str = "") -> dict[str, Any]:
    """Convert a github_labels row to GitHub REST Label JSON."""
    label_id = int(row["id"])
    name = str(row["name"])
    encoded_name = quote(name, safe="")
    raw_desc = row["description"]
    description = str(raw_desc) if raw_desc is not None and str(raw_desc) else None
    url = (
        f"https://api.github.com/repos/{repo_full_name}/labels/{encoded_name}"
        if repo_full_name
        else f"https://api.github.com/labels/{encoded_name}"
    )
    return {
        "id": label_id,
        "node_id": _node_id("LA", label_id),
        "url": url,
        "name": name,
        "description": description,
        "color": str(row["color"]),
        "default": False,
        "archived_at": None,
        "archived_by": None,
    }


def serialize_comment(
    row: sqlite3.Row, *, repo_full_name: str, issue_number: int
) -> dict[str, Any]:
    """Convert a github_issue_comments row to GitHub REST Comment JSON."""
    comment_id = int(row["id"])
    comment_url = f"https://api.github.com/repos/{repo_full_name}/issues/comments/{comment_id}"
    return {
        "id": comment_id,
        "node_id": _node_id("IC", comment_id),
        "url": comment_url,
        "html_url": (
            f"https://github.com/{repo_full_name}/issues/{issue_number}#issuecomment-{comment_id}"
        ),
        "issue_url": f"https://api.github.com/repos/{repo_full_name}/issues/{issue_number}",
        "body": str(row["body"]),
        "user": _user_obj(str(row["author"])),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "author_association": "OWNER",
        "performed_via_github_app": None,
        "reactions": _reactions_obj(f"{comment_url}/reactions"),
    }


def issue_assignee_logins(row: sqlite3.Row) -> list[str]:
    """Read the ordered assignees, including legacy rows with only a single login."""
    row_keys = row.keys()
    if "assignees_json" in row_keys and row["assignees_json"] is not None:
        return list(json.loads(row["assignees_json"]))
    legacy = row["assignee"]
    return [str(legacy)] if legacy is not None else []


def serialize_milestone(
    row: sqlite3.Row,
    *,
    repo_full_name: str,
    open_issues: int = 0,
    closed_issues: int = 0,
) -> dict[str, Any]:
    """Convert a github_milestones row to GitHub REST Milestone JSON."""
    milestone_id = int(row["id"])
    number = int(row["number"])
    repo_url = f"https://api.github.com/repos/{repo_full_name}"
    milestone_url = f"{repo_url}/milestones/{number}"
    return {
        "url": milestone_url,
        "html_url": f"https://github.com/{repo_full_name}/milestone/{number}",
        "labels_url": f"{milestone_url}/labels",
        "id": milestone_id,
        "node_id": _node_id("MI", milestone_id),
        "number": number,
        "title": str(row["title"]),
        "description": str(row["description"]) or None,
        "creator": _user_obj(str(row["creator"])),
        "open_issues": open_issues,
        "closed_issues": closed_issues,
        "state": str(row["state"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "due_on": row["due_on"],
        "closed_at": row["closed_at"],
    }


def serialize_issue(
    row: sqlite3.Row,
    *,
    repo_full_name: str,
    labels: list[dict[str, Any]],
    comments_count: int,
    milestone: dict[str, Any] | None = None,
    pull_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Convert a github_issues row to GitHub REST Issue JSON."""
    issue_id = int(row["id"])
    number = int(row["number"])
    state = str(row["state"])
    assignees = [_user_obj(login) for login in issue_assignee_logins(row)]
    assignee_obj = assignees[0] if assignees else None
    repo_url = f"https://api.github.com/repos/{repo_full_name}"
    issue_url = f"{repo_url}/issues/{number}"
    row_keys = row.keys()
    closed_by_raw = row["closed_by"] if "closed_by" in row_keys else None
    state_reason_raw = (
        row["state_reason"]
        if "state_reason" in row_keys
        else ("completed" if state == "closed" else None)
    )
    payload: dict[str, Any] = {
        "id": issue_id,
        "node_id": _node_id("I", issue_id),
        "url": issue_url,
        "repository_url": repo_url,
        "labels_url": f"{issue_url}/labels{{/name}}",
        "comments_url": f"{issue_url}/comments",
        "events_url": f"{issue_url}/events",
        "html_url": f"https://github.com/{repo_full_name}/issues/{number}",
        "number": number,
        "state": state,
        "title": str(row["title"]),
        "body": str(row["body"]),
        "user": _user_obj(str(row["author"])),
        "labels": labels,
        "assignee": assignee_obj,
        "assignees": assignees,
        "milestone": milestone,
        "locked": bool(row["locked"]) if "locked" in row_keys else False,
        "active_lock_reason": row["active_lock_reason"]
        if "active_lock_reason" in row_keys
        else None,
        "comments": comments_count,
        "author_association": "OWNER",
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "closed_at": row["closed_at"],
        "closed_by": _user_obj(str(closed_by_raw)) if closed_by_raw else None,
        "state_reason": str(state_reason_raw) if state_reason_raw is not None else None,
        "timeline_url": f"{issue_url}/timeline",
        "performed_via_github_app": None,
        "reactions": _reactions_obj(f"{issue_url}/reactions"),
    }
    if pull_request is not None:
        payload["pull_request"] = pull_request
    return payload


def serialize_pr_as_issue(
    row: sqlite3.Row,
    *,
    repo_full_name: str,
    labels: list[dict[str, Any]] | None = None,
    comments_count: int = 0,
) -> dict[str, Any]:
    """Convert a github_pull_requests row into GitHub's /issues list item shape."""
    pr_id = int(row["id"])
    number = int(row["number"])
    state = str(row["state"])
    merged_at = row["merged_at"]
    closed_at = (
        merged_at if merged_at is not None else (row["updated_at"] if state == "closed" else None)
    )
    repo_url = f"https://api.github.com/repos/{repo_full_name}"
    issue_url = f"{repo_url}/issues/{number}"
    html_url = f"https://github.com/{repo_full_name}/pull/{number}"
    return {
        "id": pr_id,
        "node_id": _node_id("PR", pr_id),
        "url": issue_url,
        "repository_url": repo_url,
        "labels_url": f"{issue_url}/labels{{/name}}",
        "comments_url": f"{issue_url}/comments",
        "events_url": f"{issue_url}/events",
        "html_url": html_url,
        "number": number,
        "state": state,
        "title": str(row["title"]),
        "body": str(row["body"]),
        "user": _user_obj(str(row["author"])),
        "labels": labels if labels is not None else [],
        "assignee": None,
        "assignees": [],
        "milestone": None,
        "locked": False,
        "active_lock_reason": None,
        "comments": comments_count,
        "author_association": "OWNER",
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "closed_at": closed_at,
        "closed_by": None,
        "state_reason": None,
        "draft": bool(row["draft"]),
        "pull_request": {
            "url": f"{repo_url}/pulls/{number}",
            "html_url": html_url,
            "diff_url": f"{html_url}.diff",
            "patch_url": f"{html_url}.patch",
            "merged_at": merged_at,
        },
        "timeline_url": f"{issue_url}/timeline",
        "performed_via_github_app": None,
        "reactions": _reactions_obj(f"{issue_url}/reactions"),
    }


def serialize_pull_request(
    row: sqlite3.Row,
    *,
    repo_full_name: str,
    repo_payload: dict[str, Any] | None = None,
    labels: list[dict[str, Any]] | None = None,
    comments_count: int = 0,
    review_comments_count: int = 0,
    head_sha: str | None = None,
    base_sha: str | None = None,
) -> dict[str, Any]:
    """Convert a github_pull_requests row to GitHub REST Pull Request JSON."""
    pr_id = int(row["id"])
    number = int(row["number"])
    state = str(row["state"])
    draft = bool(row["draft"])
    merged = bool(row["merged"])
    merged_at = row["merged_at"]
    updated_at = str(row["updated_at"])
    closed_at = merged_at if merged_at is not None else (updated_at if state == "closed" else None)

    owner, name = (
        repo_full_name.split("/", 1) if "/" in repo_full_name else ("owner", repo_full_name)
    )
    repo_obj = (
        repo_payload
        if repo_payload is not None
        else _build_repo_payload(
            repo_id=int(row["repo_id"]),
            owner=owner,
            name=name,
            full_name=repo_full_name,
            description=None,
            private=False,
            default_branch=str(row["base_branch"]),
            created_at=str(row["created_at"]),
            updated_at=updated_at,
        )
    )
    owner_obj = repo_obj["owner"]
    head_ref = str(row["head_branch"])
    base_ref = str(row["base_branch"])

    repo_api = f"https://api.github.com/repos/{repo_full_name}"
    pr_url = f"{repo_api}/pulls/{number}"
    issue_url = f"{repo_api}/issues/{number}"
    html_url = f"https://github.com/{repo_full_name}/pull/{number}"
    head_sha = head_sha or _branch_sha(repo_full_name, head_ref)
    base_sha = base_sha or _branch_sha(repo_full_name, base_ref)
    comments_url = f"{issue_url}/comments"
    review_comments_url = f"{pr_url}/comments"
    review_comment_url = f"{repo_api}/pulls/comments{{/number}}"
    commits_url = f"{pr_url}/commits"
    statuses_url = f"{repo_api}/statuses/{head_sha}"

    return {
        "url": pr_url,
        "id": pr_id,
        "node_id": _node_id("PR", pr_id),
        "html_url": html_url,
        "diff_url": f"{html_url}.diff",
        "patch_url": f"{html_url}.patch",
        "issue_url": issue_url,
        "commits_url": commits_url,
        "review_comments_url": review_comments_url,
        "review_comment_url": review_comment_url,
        "comments_url": comments_url,
        "statuses_url": statuses_url,
        "number": number,
        "state": state,
        "locked": False,
        "title": str(row["title"]),
        "user": _user_obj(str(row["author"])),
        "body": str(row["body"]),
        "labels": labels if labels is not None else [],
        "milestone": None,
        "created_at": str(row["created_at"]),
        "updated_at": updated_at,
        "closed_at": closed_at,
        "merged_at": merged_at,
        "merge_commit_sha": row["merge_commit_sha"],
        "assignee": None,
        "assignees": [],
        "requested_reviewers": [],
        "requested_teams": [],
        "head": {
            "label": f"{owner}:{head_ref}",
            "ref": head_ref,
            "sha": head_sha,
            "user": owner_obj,
            "repo": repo_obj,
        },
        "base": {
            "label": f"{owner}:{base_ref}",
            "ref": base_ref,
            "sha": base_sha,
            "user": owner_obj,
            "repo": repo_obj,
        },
        "_links": {
            "self": {"href": pr_url},
            "html": {"href": html_url},
            "issue": {"href": issue_url},
            "comments": {"href": comments_url},
            "review_comments": {"href": review_comments_url},
            "review_comment": {"href": review_comment_url},
            "commits": {"href": commits_url},
            "statuses": {"href": statuses_url},
        },
        "author_association": "OWNER",
        "auto_merge": None,
        "draft": draft,
        "merged": merged,
        "mergeable": True if state == "open" else None,
        "mergeable_state": "draft" if draft else ("clean" if state == "open" else "unknown"),
        "merged_by": None,
        "comments": comments_count,
        "review_comments": review_comments_count,
        "maintainer_can_modify": False,
        "commits": 1,
        "additions": 0,
        "deletions": 0,
        "changed_files": 0,
    }


def compute_blob_sha(raw: bytes) -> str:
    """Compute the deterministic Git blob SHA-1 hash for raw file bytes."""
    header = f"blob {len(raw)}\0".encode("ascii")
    return hashlib.sha1(header + raw).hexdigest()


def normalize_repo_path(path: str, *, allow_empty: bool = False) -> str:
    """Strip outer slashes and reject path traversal or null-byte segments."""
    if "\x00" in path:
        raise GitHubAPIError(400, "Invalid path: null byte is not allowed.")
    cleaned = path.strip().strip("/")
    if not cleaned:
        if allow_empty:
            return ""
        raise GitHubAPIError(400, "Invalid path: path must not be empty.")
    segments = cleaned.split("/")
    if any(seg == ".." for seg in segments):
        raise GitHubAPIError(400, "Invalid path: directory traversal is not allowed.")
    normalized = "/".join(seg for seg in segments if seg and seg != ".")
    if not normalized:
        if allow_empty:
            return ""
        raise GitHubAPIError(400, "Invalid path: path must not be empty.")
    return normalized


def serialize_repo_file(
    row: sqlite3.Row,
    *,
    repo_full_name: str,
    branch: str,
    include_content: bool = True,
) -> dict[str, Any]:
    """Convert a github_repo_files row to GitHub REST Repository Content JSON."""
    path = str(row["path"])
    content_text = str(row["content_text"])
    raw = content_text.encode("utf-8")
    payload: dict[str, Any] = {
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "sha": str(row["sha"]),
        "size": len(raw),
        "type": "file",
        "download_url": f"https://raw.githubusercontent.com/{repo_full_name}/{branch}/{path}",
        "html_url": f"https://github.com/{repo_full_name}/blob/{branch}/{path}",
    }
    if include_content:
        payload["encoding"] = "base64"
        payload["content"] = base64.b64encode(raw).decode("ascii")
    return payload


def serialize_pr_comment(
    row: sqlite3.Row,
    *,
    repo_full_name: str,
    pr_number: int,
) -> dict[str, Any]:
    """Convert a github_pr_review_comments row (joined with its review's author) to REST JSON."""
    comment_id = int(row["id"])
    return {
        "id": comment_id,
        "pull_request_review_id": int(row["review_id"]),
        "body": str(row["body"]),
        "path": row["path"],
        "line": row["line"],
        "position": row["position"],
        "user": _user_obj(str(row["author"])),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "pull_request_url": f"https://api.github.com/repos/{repo_full_name}/pulls/{pr_number}",
        "html_url": (
            f"https://github.com/{repo_full_name}/pull/{pr_number}#discussion_r{comment_id}"
        ),
    }


def serialize_review(
    row: sqlite3.Row,
    *,
    repo_full_name: str,
    pr_number: int,
    commit_id: str | None = None,
) -> dict[str, Any]:
    """Convert a github_pr_reviews row to GitHub REST Pull Request Review JSON."""
    review_id = int(row["id"])
    pull_request_url = f"https://api.github.com/repos/{repo_full_name}/pulls/{pr_number}"
    html_url = f"https://github.com/{repo_full_name}/pull/{pr_number}#pullrequestreview-{review_id}"
    return {
        "id": review_id,
        "node_id": _node_id("PRR", review_id),
        "user": _user_obj(str(row["author"])),
        "state": str(row["state"]),
        "body": str(row["body"]),
        "commit_id": commit_id
        if commit_id is not None
        else _branch_sha(repo_full_name, f"pr-{pr_number}"),
        "author_association": "OWNER",
        "submitted_at": str(row["submitted_at"]),
        "pull_request_url": pull_request_url,
        "html_url": html_url,
        "_links": {
            "html": {"href": html_url},
            "pull_request": {"href": pull_request_url},
        },
    }


__all__ = [
    "DEFAULT_ACTOR",
    "GITHUB_API_VERSION",
    "GITHUB_DOCS_URL",
    "GitHubAPIError",
    "branch_head_sha",
    "build_link_header",
    "compute_blob_sha",
    "github_headers",
    "issue_assignee_logins",
    "normalize_repo_path",
    "resolve_github_actor",
    "serialize_comment",
    "serialize_issue",
    "serialize_label",
    "serialize_milestone",
    "serialize_pr_as_issue",
    "serialize_pr_comment",
    "serialize_pull_request",
    "serialize_repo",
    "serialize_repo_file",
    "serialize_review",
    "serialize_user",
    "utc_now_iso",
]
