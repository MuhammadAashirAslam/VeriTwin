"""A small GitHub GraphQL endpoint backed by the same tables as the REST routes.

A request is checked against the schema below as a whole before anything runs,
so a mistake anywhere in it cannot leave a mutation half applied.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from veritwin.twins.github.graphql_language import (
    MAX_DEPTH,
    Directive,
    Document,
    EnumValue,
    FieldNode,
    Fragment,
    FragmentSpread,
    GraphQLError,
    Operation,
    Selection,
    Variable,
    VariableDefinition,
    parse,
)
from veritwin.twins.github.models import (
    GitHubAPIError,
    github_headers,
    normalize_repo_path,
    resolve_github_actor,
    serialize_comment,
    serialize_label,
    serialize_repo,
    serialize_user,
)
from veritwin.twins.github.repository import (
    _add_comment_record,
    _branch_head_sha,
    _comment_rows,
    _find_issue,
    _find_pr,
    _put_contents_record,
    _require_repo,
    _serialize_issue_row,
    _serialize_pr_row,
)

# Fragments can make a short query expand to a huge one.
_MAX_FIELDS = 5000
_MAX_PAGE = 100


type _AddComment = Callable[
    [sqlite3.Connection, sqlite3.Row, int, str, dict[str, Any]], dict[str, Any]
]


@dataclass(frozen=True, slots=True)
class _Context:
    conn: sqlite3.Connection
    actor: str
    add_comment: _AddComment = _add_comment_record


@dataclass(frozen=True, slots=True)
class _Object:
    """A value of a GraphQL object type. ``data`` is the matching REST payload."""

    type: str
    data: dict[str, Any]
    repo: sqlite3.Row | None = None


type _Args = dict[str, Any]
type _Resolver = Callable[[_Context, _Object, _Args], Any]


@dataclass(frozen=True, slots=True)
class _Field:
    type: str
    resolve: _Resolver
    args: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Plan:
    """A checked field: its final arguments, and what to select per result type."""

    key: str
    name: str
    type: str
    resolve: _Resolver
    args: _Args
    children: dict[str, list[_Plan]] | None
    pos: int
    problem: tuple[str, str | None] | None


# --- Resolvers ---------------------------------------------------------------


def _get(key: str, type_: str) -> _Field:
    return _Field(type_, lambda _ctx, obj, _args: obj.data[key])


def _user(key: str, type_: str) -> _Field:
    def resolve(_ctx: _Context, obj: _Object, _args: _Args) -> _Object:
        return _Object("User", obj.data[key])

    return _Field(type_, resolve)


def _repo_row(obj: _Object) -> sqlite3.Row:
    if obj.repo is None:
        raise TypeError(f"{obj.type} object was built without its repository")
    return obj.repo


def _repository(row: sqlite3.Row) -> _Object:
    return _Object("Repository", serialize_repo(row), row)


def _issue(ctx: _Context, repo: sqlite3.Row, row: sqlite3.Row) -> _Object:
    return _Object("Issue", _serialize_issue_row(ctx.conn, row, str(repo["full_name"])), repo)


def _pull_request(ctx: _Context, repo: sqlite3.Row, row: sqlite3.Row) -> _Object:
    return _Object("PullRequest", _serialize_pr_row(ctx.conn, row, repo), repo)


def _commit(repo: sqlite3.Row, oid: str) -> _Object:
    url = f"https://github.com/{repo['full_name']}/commit/{oid}"
    return _Object("Commit", {"oid": oid, "url": url}, repo)


def _ref(ctx: _Context, repo: sqlite3.Row, branch: str) -> _Object | None:
    """Return a branch, or None when the twin has no trace of it."""
    repo_id = int(repo["id"])
    known = (
        branch == str(repo["default_branch"])
        or ctx.conn.execute(
            "SELECT 1 FROM github_repo_files WHERE repo_id = ?1 AND branch = ?2 "
            "UNION ALL SELECT 1 FROM github_pull_requests "
            "WHERE repo_id = ?1 AND (head_branch = ?2 OR base_branch = ?2) LIMIT 1",
            (repo_id, branch),
        ).fetchone()
    )
    if not known:
        return None
    oid = _branch_head_sha(ctx.conn, repo, branch)
    return _Object("Ref", {"name": branch, "prefix": "refs/heads/", "oid": oid}, repo)


def _not_found(message: str) -> GraphQLError:
    return GraphQLError(message, error_type="NOT_FOUND")


def _resolve_repository(ctx: _Context, _obj: _Object, args: _Args) -> _Object:
    return _require_repository(ctx, args["owner"], args["name"])


def _require_repository(ctx: _Context, owner: str, name: str) -> _Object:
    try:
        return _repository(_require_repo(ctx.conn, owner, name))
    except GitHubAPIError as exc:
        raise _not_found(
            f"Could not resolve to a Repository with the name '{owner}/{name}'."
        ) from exc


def _find_subject(ctx: _Context, repo: sqlite3.Row, number: int, kinds: str) -> _Object | None:
    # A number that has both rows is a pull request, as in the REST issue payload.
    pr_row = _find_pr(ctx.conn, int(repo["id"]), number)
    if pr_row is not None:
        return _pull_request(ctx, repo, pr_row) if "PullRequest" in kinds else None
    issue_row = _find_issue(ctx.conn, int(repo["id"]), number)
    if issue_row is not None and "Issue" in kinds:
        return _issue(ctx, repo, issue_row)
    return None


def _by_number(kinds: str, label: str) -> _Field:
    def resolve(ctx: _Context, obj: _Object, args: _Args) -> _Object:
        number = args["number"]
        found = _find_subject(ctx, _repo_row(obj), number, kinds)
        if found is None:
            raise _not_found(f"Could not resolve to {label} with the number of {number}.")
        return found

    return _Field(kinds, resolve, {"number": "Int!"})


def _resolve_ref(ctx: _Context, obj: _Object, args: _Args) -> _Object | None:
    name = args["qualifiedName"].removeprefix("refs/heads/")
    return _ref(ctx, _repo_row(obj), name)


# --- Connections ---------------------------------------------------------------

_PAGE_ARGS = {"first": "Int", "last": "Int", "after": "String", "before": "String"}


def _cursor(item_id: int) -> str:
    return base64.b64encode(f"cursor:{item_id}".encode("ascii")).decode("ascii")


def _cursor_index(ids: list[int], cursor: str) -> int:
    for index, item_id in enumerate(ids):
        if _cursor(item_id) == cursor:
            return index
    raise GraphQLError(
        f"`{cursor}` does not appear to be a valid cursor.", error_type="INVALID_CURSOR_ARGUMENTS"
    )


def _connection(
    node_type: str,
    rows: Sequence[sqlite3.Row | dict[str, Any]],
    args: _Args,
    build: Callable[[Any], _Object],
) -> _Object:
    """Cut one page out of ``rows`` and serialize only the rows on it."""
    ids = [int(row["id"]) for row in rows]
    start, end = 0, len(rows)
    if args.get("after") is not None:
        start = _cursor_index(ids, args["after"]) + 1
    if args.get("before") is not None:
        end = max(start, _cursor_index(ids, args["before"]))
    if args.get("first") is not None:
        end = min(end, start + args["first"])
    if args.get("last") is not None:
        start = max(start, end - args["last"])
    nodes = [build(row) for row in rows[start:end]]
    edges = [
        _Object(f"{node_type}Edge", {"cursor": _cursor(item_id), "node": node})
        for item_id, node in zip(ids[start:end], nodes, strict=True)
    ]
    page_info = {
        "hasNextPage": end < len(rows),
        "hasPreviousPage": start > 0,
        "startCursor": edges[0].data["cursor"] if edges else None,
        "endCursor": edges[-1].data["cursor"] if edges else None,
    }
    return _Object(
        f"{node_type}Connection",
        {
            "nodes": nodes,
            "edges": edges,
            "pageInfo": _Object("PageInfo", page_info),
            "totalCount": len(rows),
        },
    )


def _ordered(rows: list[sqlite3.Row], order: dict[str, Any] | None) -> list[sqlite3.Row]:
    if order is None:
        return rows
    column = {"CREATED_AT": "created_at", "UPDATED_AT": "updated_at"}[order["field"]]
    return sorted(
        rows, key=lambda r: (str(r[column]), int(r["number"])), reverse=order["direction"] == "DESC"
    )


def _with_labels(
    ctx: _Context, repo_id: int, rows: list[sqlite3.Row], names: list[str] | None, join: str
) -> list[sqlite3.Row]:
    """Keep rows that carry at least one of ``names``, which is how GraphQL filters."""
    if names is None:
        return rows
    wanted = {name.lower() for name in names if name is not None}
    found = {
        int(row[0])
        for row in ctx.conn.execute(
            f"SELECT j.{join}_id, l.name FROM github_{join}_labels j "
            "JOIN github_labels l ON l.id = j.label_id WHERE l.repo_id = ?",
            (repo_id,),
        )
        if str(row[1]).lower() in wanted
    }
    return [row for row in rows if int(row["id"]) in found]


def _resolve_issues(ctx: _Context, obj: _Object, args: _Args) -> _Object:
    repo = _repo_row(obj)
    rows = ctx.conn.execute(
        "SELECT * FROM github_issues WHERE repo_id = ?1 AND number NOT IN "
        "(SELECT number FROM github_pull_requests WHERE repo_id = ?1) ORDER BY number",
        (int(repo["id"]),),
    ).fetchall()
    if args.get("states") is not None:
        rows = [row for row in rows if str(row["state"]).upper() in args["states"]]
    rows = _with_labels(ctx, int(repo["id"]), rows, args.get("labels"), "issue")
    rows = _ordered(rows, args.get("orderBy"))
    return _connection("Issue", rows, args, lambda row: _issue(ctx, repo, row))


def _pr_state(data: dict[str, Any] | sqlite3.Row) -> str:
    return "MERGED" if data["merged"] else str(data["state"]).upper()


def _resolve_pull_requests(ctx: _Context, obj: _Object, args: _Args) -> _Object:
    repo = _repo_row(obj)
    rows = ctx.conn.execute(
        "SELECT * FROM github_pull_requests WHERE repo_id = ? ORDER BY number", (int(repo["id"]),)
    ).fetchall()
    if args.get("states") is not None:
        rows = [row for row in rows if _pr_state(row) in args["states"]]
    for arg, column in (("headRefName", "head_branch"), ("baseRefName", "base_branch")):
        if args.get(arg) is not None:
            rows = [row for row in rows if str(row[column]) == args[arg]]
    rows = _with_labels(ctx, int(repo["id"]), rows, args.get("labels"), "pr")
    rows = _ordered(rows, args.get("orderBy"))
    return _connection("PullRequest", rows, args, lambda row: _pull_request(ctx, repo, row))


def _label(data: dict[str, Any]) -> _Object:
    # REST only has the API address of a label, GraphQL only its web page.
    url = str(data["url"]).replace("https://api.github.com/repos/", "https://github.com/", 1)
    return _Object("Label", {**data, "url": url})


def _resolve_repo_labels(ctx: _Context, obj: _Object, args: _Args) -> _Object:
    repo = _repo_row(obj)
    rows = ctx.conn.execute(
        "SELECT * FROM github_labels WHERE repo_id = ? ORDER BY name", (int(repo["id"]),)
    ).fetchall()
    name = str(repo["full_name"])
    return _connection(
        "Label", rows, args, lambda row: _label(serialize_label(row, repo_full_name=name))
    )


def _resolve_labels(_ctx: _Context, obj: _Object, args: _Args) -> _Object:
    return _connection("Label", obj.data["labels"], args, _label)


def _resolve_assignees(_ctx: _Context, obj: _Object, args: _Args) -> _Object:
    return _connection("User", obj.data["assignees"], args, lambda item: _Object("User", item))


def _resolve_comments(ctx: _Context, obj: _Object, args: _Args) -> _Object:
    repo = _repo_row(obj)
    number = int(obj.data["number"])
    rows = _comment_rows(ctx.conn, int(repo["id"]), number)
    name = str(repo["full_name"])
    return _connection(
        "IssueComment",
        rows,
        args,
        lambda row: _Object(
            "IssueComment", serialize_comment(row, repo_full_name=name, issue_number=number)
        ),
    )


# --- Mutations -----------------------------------------------------------------


def _resolve_subject(ctx: _Context, node_id: str) -> _Object:
    missing = _not_found(f"Could not resolve to a node with the global id of '{node_id}'.")
    try:
        decoded = base64.b64decode(node_id.encode("ascii"), validate=True).decode("ascii")
    except (UnicodeError, binascii.Error) as exc:
        raise missing from exc
    match = re.fullmatch(r"(I|PR)_([0-9]{1,18})", decoded)
    if match is None:
        raise missing
    table = "github_issues" if match.group(1) == "I" else "github_pull_requests"
    row = ctx.conn.execute(
        f"SELECT repo_id, number FROM {table} WHERE id = ?", (int(match.group(2)),)
    ).fetchone()
    if row is None:
        raise missing
    repo = ctx.conn.execute(
        "SELECT * FROM github_repos WHERE id = ?", (int(row["repo_id"]),)
    ).fetchone()
    subject = _find_subject(ctx, repo, int(row["number"]), "IssueOrPullRequest")
    if subject is None:
        raise missing
    return subject


def _add_comment(ctx: _Context, _obj: _Object, args: _Args) -> _Object:
    data = args["input"]
    subject = _resolve_subject(ctx, data["subjectId"])
    if not data["body"].strip():
        raise GraphQLError("Body cannot be blank", error_type="UNPROCESSABLE")
    repo = _repo_row(subject)
    number = int(subject.data["number"])
    comment = ctx.add_comment(ctx.conn, repo, number, ctx.actor, {"body": data["body"]})
    edge = {"cursor": _cursor(int(comment["id"])), "node": _Object("IssueComment", comment)}
    return _Object(
        "AddCommentPayload",
        {
            "clientMutationId": data.get("clientMutationId"),
            "commentEdge": _Object("IssueCommentEdge", edge),
            "subject": _find_subject(ctx, repo, number, "IssueOrPullRequest"),
        },
    )


def _create_commit_on_branch(ctx: _Context, _obj: _Object, args: _Args) -> _Object:
    data = args["input"]
    target = data["branch"]
    owner, _, name = target["repositoryNameWithOwner"].partition("/")
    repo = _repo_row(_require_repository(ctx, owner, name))
    branch = target["branchName"].removeprefix("refs/heads/")
    ref = _ref(ctx, repo, branch)
    if ref is None:
        raise _not_found(f"Could not resolve to a Ref with the name '{branch}'.")
    if data["expectedHeadOid"] != ref.data["oid"]:
        raise GraphQLError(
            f'Expected branch to point to "{data["expectedHeadOid"]}" but it did not. '
            "Pull and try again.",
            error_type="STALE_DATA",
        )
    headline = data["message"]["headline"]
    if not headline.strip():
        raise GraphQLError("A commit message headline is required", error_type="UNPROCESSABLE")

    changes = data.get("fileChanges") or {}
    additions = [item for item in changes.get("additions") or [] if item is not None]
    deletions = [item for item in changes.get("deletions") or [] if item is not None]
    paths = [normalize_repo_path(item["path"]) for item in [*deletions, *additions]]
    if len(set(paths)) != len(paths):
        raise GraphQLError("A path may appear only once in fileChanges", error_type="UNPROCESSABLE")
    for path in paths[: len(deletions)]:
        deleted = ctx.conn.execute(
            "DELETE FROM github_repo_files WHERE repo_id = ? AND branch = ? AND path = ?",
            (int(repo["id"]), branch, path),
        )
        if deleted.rowcount == 0:
            raise _not_found(f"A file with the path '{path}' does not exist on '{branch}'.")
    for item in additions:
        payload = {"message": headline, "content": item["contents"], "branch": branch}
        _put_contents_record(ctx.conn, repo, item["path"], payload)

    oid = _branch_head_sha(ctx.conn, repo, branch)
    return _Object(
        "CreateCommitOnBranchPayload",
        {
            "clientMutationId": data.get("clientMutationId"),
            "commit": _commit(repo, oid),
            "ref": _Object("Ref", {**ref.data, "oid": oid}, repo),
        },
    )


# --- Schema --------------------------------------------------------------------

_SCALARS = {"Base64String", "Boolean", "Float", "GitObjectID", "ID", "Int", "String"}
_ENUMS = {
    "IssueOrderField": {"CREATED_AT", "UPDATED_AT"},
    "IssueState": {"OPEN", "CLOSED"},
    "OrderDirection": {"ASC", "DESC"},
    "PullRequestState": {"OPEN", "CLOSED", "MERGED"},
}
_INPUTS: dict[str, dict[str, str]] = {
    "AddCommentInput": {"subjectId": "ID!", "body": "String!", "clientMutationId": "String"},
    "CommitMessage": {"headline": "String!", "body": "String"},
    "CommittableBranch": {"repositoryNameWithOwner": "String!", "branchName": "String!"},
    "CreateCommitOnBranchInput": {
        "branch": "CommittableBranch!",
        "message": "CommitMessage!",
        "expectedHeadOid": "GitObjectID!",
        "fileChanges": "FileChanges",
        "clientMutationId": "String",
    },
    "FileAddition": {"path": "String!", "contents": "Base64String!"},
    "FileChanges": {"additions": "[FileAddition!]", "deletions": "[FileDeletion!]"},
    "FileDeletion": {"path": "String!"},
    "IssueOrder": {"field": "IssueOrderField!", "direction": "OrderDirection!"},
}
_USER = {
    "id": _get("node_id", "ID!"),
    "login": _get("login", "String!"),
    "url": _get("html_url", "String!"),
    "avatarUrl": _get("avatar_url", "String!"),
}
_SUBJECT = {
    "id": _get("node_id", "ID!"),
    "databaseId": _get("id", "Int"),
    "number": _get("number", "Int!"),
    "title": _get("title", "String!"),
    "body": _get("body", "String!"),
    "url": _get("html_url", "String!"),
    "closed": _Field("Boolean!", lambda _ctx, obj, _args: obj.data["state"] == "closed"),
    "createdAt": _get("created_at", "String!"),
    "updatedAt": _get("updated_at", "String!"),
    "closedAt": _get("closed_at", "String"),
    "author": _user("user", "Actor"),
    "repository": _Field("Repository!", lambda _ctx, obj, _args: _repository(_repo_row(obj))),
    "labels": _Field("LabelConnection", _resolve_labels, _PAGE_ARGS),
    "assignees": _Field("UserConnection!", _resolve_assignees, _PAGE_ARGS),
    "comments": _Field("IssueCommentConnection!", _resolve_comments, _PAGE_ARGS),
}
_OBJECTS: dict[str, dict[str, _Field]] = {
    "Query": {
        "viewer": _Field(
            "User!", lambda ctx, _obj, _args: _Object("User", serialize_user(ctx.actor))
        ),
        "repository": _Field(
            "Repository", _resolve_repository, {"owner": "String!", "name": "String!"}
        ),
    },
    "Mutation": {
        "addComment": _Field("AddCommentPayload", _add_comment, {"input": "AddCommentInput!"}),
        "createCommitOnBranch": _Field(
            "CreateCommitOnBranchPayload",
            _create_commit_on_branch,
            {"input": "CreateCommitOnBranchInput!"},
        ),
    },
    "User": {**_USER, "databaseId": _get("id", "Int")},
    "Repository": {
        "id": _get("node_id", "ID!"),
        "databaseId": _get("id", "Int"),
        "name": _get("name", "String!"),
        "nameWithOwner": _get("full_name", "String!"),
        "owner": _user("owner", "RepositoryOwner!"),
        "description": _get("description", "String"),
        "url": _get("html_url", "String!"),
        "isPrivate": _get("private", "Boolean!"),
        "createdAt": _get("created_at", "String!"),
        "updatedAt": _get("updated_at", "String!"),
        "defaultBranchRef": _Field(
            "Ref",
            lambda ctx, obj, _args: _ref(ctx, _repo_row(obj), obj.data["default_branch"]),
        ),
        "ref": _Field("Ref", _resolve_ref, {"qualifiedName": "String!"}),
        "issue": _by_number("Issue", "an Issue"),
        "pullRequest": _by_number("PullRequest", "a PullRequest"),
        "issueOrPullRequest": _by_number("IssueOrPullRequest", "an issue or pull request"),
        "labels": _Field("LabelConnection", _resolve_repo_labels, _PAGE_ARGS),
        "issues": _Field(
            "IssueConnection!",
            _resolve_issues,
            {
                **_PAGE_ARGS,
                "states": "[IssueState!]",
                "labels": "[String!]",
                "orderBy": "IssueOrder",
            },
        ),
        "pullRequests": _Field(
            "PullRequestConnection!",
            _resolve_pull_requests,
            {
                **_PAGE_ARGS,
                "states": "[PullRequestState!]",
                "labels": "[String!]",
                "headRefName": "String",
                "baseRefName": "String",
                "orderBy": "IssueOrder",
            },
        ),
    },
    "Issue": {
        **_SUBJECT,
        "state": _Field("IssueState!", lambda _ctx, obj, _args: obj.data["state"].upper()),
        "stateReason": _Field(
            "String", lambda _ctx, obj, _args: (obj.data["state_reason"] or "").upper() or None
        ),
    },
    "PullRequest": {
        **_SUBJECT,
        "state": _Field("PullRequestState!", lambda _ctx, obj, _args: _pr_state(obj.data)),
        "isDraft": _get("draft", "Boolean!"),
        "merged": _get("merged", "Boolean!"),
        "mergedAt": _get("merged_at", "String"),
        "headRefName": _Field("String!", lambda _ctx, obj, _args: obj.data["head"]["ref"]),
        "headRefOid": _Field("GitObjectID!", lambda _ctx, obj, _args: obj.data["head"]["sha"]),
        "baseRefName": _Field("String!", lambda _ctx, obj, _args: obj.data["base"]["ref"]),
        "baseRefOid": _Field("GitObjectID!", lambda _ctx, obj, _args: obj.data["base"]["sha"]),
    },
    "IssueComment": {
        "id": _get("node_id", "ID!"),
        "databaseId": _get("id", "Int"),
        "body": _get("body", "String!"),
        "url": _get("html_url", "String!"),
        "createdAt": _get("created_at", "String!"),
        "updatedAt": _get("updated_at", "String!"),
        "author": _user("user", "Actor"),
    },
    "Label": {
        "id": _get("node_id", "ID!"),
        "name": _get("name", "String!"),
        "color": _get("color", "String!"),
        "description": _get("description", "String"),
        "url": _get("url", "String!"),
    },
    "Ref": {
        "name": _get("name", "String!"),
        "prefix": _get("prefix", "String!"),
        "target": _Field(
            "GitObject", lambda _ctx, obj, _args: _commit(_repo_row(obj), obj.data["oid"])
        ),
    },
    "Commit": {"oid": _get("oid", "GitObjectID!"), "url": _get("url", "String!")},
    "PageInfo": {
        "hasNextPage": _get("hasNextPage", "Boolean!"),
        "hasPreviousPage": _get("hasPreviousPage", "Boolean!"),
        "startCursor": _get("startCursor", "String"),
        "endCursor": _get("endCursor", "String"),
    },
    "AddCommentPayload": {
        "clientMutationId": _get("clientMutationId", "String"),
        "commentEdge": _get("commentEdge", "IssueCommentEdge"),
        "subject": _get("subject", "Node"),
    },
    "CreateCommitOnBranchPayload": {
        "clientMutationId": _get("clientMutationId", "String"),
        "commit": _get("commit", "Commit"),
        "ref": _get("ref", "Ref"),
    },
}
for _node in ("Issue", "IssueComment", "Label", "PullRequest", "User"):
    _OBJECTS[f"{_node}Edge"] = {
        "cursor": _get("cursor", "String!"),
        "node": _get("node", _node),
    }
    _OBJECTS[f"{_node}Connection"] = {
        "nodes": _get("nodes", f"[{_node}]"),
        "edges": _get("edges", f"[{_node}Edge]"),
        "pageInfo": _get("pageInfo", "PageInfo!"),
        "totalCount": _get("totalCount", "Int!"),
    }

# Interfaces and unions: the types they stand for here, and the fields they share.
_ABSTRACT: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {
    "Actor": (("User",), frozenset({"login", "url", "avatarUrl"})),
    "GitObject": (("Commit",), frozenset({"oid"})),
    "IssueOrPullRequest": (("Issue", "PullRequest"), frozenset()),
    "Node": (("Issue", "PullRequest"), frozenset({"id"})),
    "RepositoryOwner": (("User",), frozenset({"id", "login", "url", "avatarUrl"})),
}


def _named(type_: str) -> str:
    return type_.strip("[]!")


def _possible(type_: str) -> tuple[str, ...]:
    return _ABSTRACT[type_][0] if type_ in _ABSTRACT else (type_,)


# --- Checking --------------------------------------------------------------------


def _usable(given: str, wanted: str) -> bool:
    """Whether a variable of type ``given`` may be used where ``wanted`` is expected."""
    if wanted.endswith("!"):
        return given.endswith("!") and _usable(given[:-1], wanted[:-1])
    given = given.removesuffix("!")
    if wanted.startswith("[") and given.startswith("["):
        return _usable(given[1:-1], wanted[1:-1])
    return given == wanted


class _Checker:
    """Turn the chosen operation into plans, or raise the first mistake found."""

    def __init__(self, document: Document, operation: Operation, variables: dict[str, Any]) -> None:
        self._fragments = document.fragments
        self._operation = operation
        self._types: dict[str, str] = {}
        self._values: dict[str, Any] = {}
        self._used_variables: set[str] = set()
        self._used_fragments: set[str] = set()
        self._open_fragments: list[str] = []
        self._fields = 0
        for definition in operation.variables:
            self._declare(definition, variables)

    def plans(self) -> list[_Plan]:
        root = self._operation.kind.capitalize()
        if root not in _OBJECTS:
            raise GraphQLError(
                f"Schema is not configured for {self._operation.kind}s", pos=self._operation.pos
            )
        plans = self._select(root, root, [self._operation.selections], 1)
        for definition in self._operation.variables:
            if definition.name not in self._used_variables:
                raise GraphQLError(
                    f"Variable ${definition.name} is declared but not used", pos=definition.pos
                )
        for fragment in self._fragments.values():
            if fragment.name not in self._used_fragments:
                raise GraphQLError(
                    f"Fragment {fragment.name} was defined, but not used", pos=fragment.pos
                )
        return plans

    def _declare(self, definition: VariableDefinition, variables: dict[str, Any]) -> None:
        name, type_, pos = definition.name, definition.type, definition.pos
        if name in self._types:
            raise GraphQLError(f"There can only be one variable named ${name}", pos=pos)
        if _named(type_) not in _SCALARS | _ENUMS.keys() | _INPUTS.keys():
            raise GraphQLError(f"{_named(type_)} isn't a defined input type (on ${name})", pos=pos)
        self._types[name] = type_
        where = f"Variable ${name} of type {type_}"
        if name in variables:
            self._values[name] = self._coerce(type_, variables[name], where, pos, literal=False)
        elif definition.has_default:
            self._values[name] = self._coerce(type_, definition.default, where, pos)
            # A default fills in for a missing value, so the variable is never absent.
            if definition.default is not None and not type_.endswith("!"):
                self._types[name] = f"{type_}!"
        elif type_.endswith("!"):
            raise GraphQLError(f"{where} was provided invalid value", pos=pos)

    def _coerce(self, type_: str, value: Any, where: str, pos: int, *, literal: bool = True) -> Any:
        if isinstance(value, Variable):
            return self._variable(type_, value.name, where, pos)
        problem = GraphQLError(f"{where} has an invalid value. Expected type '{type_}'.", pos=pos)
        if type_.endswith("!"):
            if value is None:
                raise problem
            type_ = type_[:-1]
        if value is None:
            return None
        if type_.startswith("["):
            items = value if isinstance(value, list) else [value]
            return [self._coerce(type_[1:-1], item, where, pos, literal=literal) for item in items]
        if type_ in _INPUTS:
            if not isinstance(value, dict):
                raise problem
            return self._coerce_all(_INPUTS[type_], value, type_, pos, literal=literal)
        quoted = isinstance(value, str) and not isinstance(value, EnumValue)
        if type_ in _ENUMS:
            # JSON has no bare words, so an enum arrives as a string there.
            if isinstance(value, str) and value in _ENUMS[type_] and quoted != literal:
                return str(value)
            raise problem
        whole = isinstance(value, int) and not isinstance(value, bool)
        match type_:
            case "Boolean":
                valid = isinstance(value, bool)
            case "Int":
                valid = whole and -(2**31) <= int(value) < 2**31
            case "Float":
                valid = whole or (isinstance(value, float) and math.isfinite(value))
            case "ID":
                valid = quoted or whole
                value = str(value)
            case _:
                valid = quoted
        if not valid:
            raise problem
        return value

    def _coerce_all(
        self,
        expected: dict[str, str],
        given: dict[str, Any],
        owner: str,
        pos: int,
        *,
        literal: bool = True,
    ) -> dict[str, Any]:
        for name in given:
            if name not in expected:
                raise GraphQLError(f"{owner} doesn't accept argument '{name}'", pos=pos)
        result: dict[str, Any] = {}
        for name, type_ in expected.items():
            where = f"Argument '{name}' on {owner}"
            absent = name not in given
            if not absent and isinstance(value := given[name], Variable):
                # This also checks the type, which matters even without a value.
                self._variable(type_, value.name, where, pos)
                absent = value.name not in self._values
            if not absent:
                result[name] = self._coerce(type_, given[name], where, pos, literal=literal)
            elif type_.endswith("!"):
                raise GraphQLError(f"{owner} is missing required arguments: {name}", pos=pos)
        return result

    def _variable(self, type_: str, name: str, where: str, pos: int) -> Any:
        if name not in self._types:
            raise GraphQLError(f"Variable ${name} is used but not declared", pos=pos)
        if not _usable(self._types[name], type_):
            raise GraphQLError(
                f"Type mismatch on variable ${name}: {where} ({self._types[name]} / {type_})",
                pos=pos,
            )
        self._used_variables.add(name)
        return self._values.get(name)

    def _included(self, directives: list[Directive]) -> bool:
        included = True
        for directive in directives:
            if directive.name not in {"include", "skip"}:
                raise GraphQLError(f"Directive @{directive.name} is not defined", pos=directive.pos)
            args = self._coerce_all(
                {"if": "Boolean!"}, directive.args, f"@{directive.name}", directive.pos
            )
            included = included and args["if"] == (directive.name == "include")
        return included

    def _select(
        self, static: str, concrete: str, selections: list[list[Selection]], depth: int
    ) -> list[_Plan]:
        """Plan what to read from a ``concrete`` object in a place typed ``static``."""
        groups: dict[str, list[FieldNode]] = {}
        for selection_set in selections:
            self._collect(static, concrete, selection_set, groups, depth)
        return [self._plan(concrete, nodes, depth) for nodes in groups.values()]

    def _collect(
        self,
        static: str,
        concrete: str,
        selections: list[Selection],
        groups: dict[str, list[FieldNode]],
        depth: int,
    ) -> None:
        if depth > MAX_DEPTH:
            raise GraphQLError(f"Query is nested more than {MAX_DEPTH} levels deep")
        for selection in selections:
            self._fields += 1
            if self._fields > _MAX_FIELDS:
                raise GraphQLError(f"Query selects more than {_MAX_FIELDS} fields")
            included = self._included(selection.directives)
            if isinstance(selection, FieldNode):
                self._check_field_exists(static, selection)
                if included:
                    groups.setdefault(selection.key, []).append(selection)
                else:
                    self._plan(concrete, [selection], depth)
                continue
            # Something left out is still checked, as GitHub does.
            target = groups if included else {}
            if isinstance(selection, FragmentSpread):
                fragment = self._fragment(selection)
                self._open_fragments.append(fragment.name)
                self._enter_type(
                    static,
                    concrete,
                    fragment.on_type,
                    fragment.selections,
                    target,
                    depth,
                    selection,
                )
                self._open_fragments.pop()
            else:
                self._enter_type(
                    static,
                    concrete,
                    selection.on_type or static,
                    selection.selections,
                    target,
                    depth,
                    selection,
                )
            if not included:
                for nodes in target.values():
                    self._plan(concrete, nodes, depth)

    def _fragment(self, spread: FragmentSpread) -> Fragment:
        fragment = self._fragments.get(spread.name)
        if fragment is None:
            raise GraphQLError(f"Fragment {spread.name} was used, but not defined", pos=spread.pos)
        if spread.name in self._open_fragments:
            raise GraphQLError(f"Fragment {spread.name} contains an infinite loop", pos=spread.pos)
        self._used_fragments.add(spread.name)
        return fragment

    def _enter_type(
        self,
        static: str,
        concrete: str,
        on_type: str,
        selections: list[Selection],
        groups: dict[str, list[FieldNode]],
        depth: int,
        source: Selection,
    ) -> None:
        if on_type not in _OBJECTS and on_type not in _ABSTRACT:
            raise GraphQLError(f"No such type {on_type}, so it can't be a fragment", pos=source.pos)
        if not set(_possible(on_type)) & set(_possible(static)):
            raise GraphQLError(
                f"Fragment on {on_type} can't be spread inside {static}", pos=source.pos
            )
        if concrete in _possible(on_type):
            self._collect(on_type, concrete, selections, groups, depth + 1)

    def _check_field_exists(self, static: str, node: FieldNode) -> None:
        names = _ABSTRACT[static][1] if static in _ABSTRACT else _OBJECTS[static].keys()
        if node.name not in names and node.name != "__typename":
            raise GraphQLError(
                f"Field '{node.name}' doesn't exist on type '{static}'", pos=node.pos
            )

    def _plan(self, concrete: str, nodes: list[FieldNode], depth: int) -> _Plan:
        first = nodes[0]
        for node in nodes[1:]:
            if (node.name, node.args) != (first.name, first.args):
                raise GraphQLError(
                    f"Field '{node.key}' is selected twice with different fields or arguments",
                    pos=node.pos,
                )
        if first.name == "__typename":
            definition = _Field("String!", lambda _ctx, obj, _args: obj.type)
        else:
            definition = _OBJECTS[concrete][first.name]
        owner = f"Field '{first.name}'"
        args = self._coerce_all(definition.args, first.args, owner, first.pos)
        type_name = _named(definition.type)
        selections = [node.selections for node in nodes if node.selections is not None]
        children: dict[str, list[_Plan]] | None = None
        problem = None
        if type_name in _SCALARS or type_name in _ENUMS:
            if selections:
                raise GraphQLError(
                    f"Selections can't be made on scalars ({owner} returns {type_name})",
                    pos=first.pos,
                )
        elif len(selections) < len(nodes):
            raise GraphQLError(
                f"Field must have selections ({owner} returns {type_name})", pos=first.pos
            )
        else:
            children = {
                possible: self._select(type_name, possible, selections, depth + 1)
                for possible in _possible(type_name)
            }
            if type_name.endswith("Connection"):
                read = {child.name for child in children[type_name]}
                problem = self._page_problem(first.name, args, read)
        return _Plan(
            first.key,
            first.name,
            definition.type,
            definition.resolve,
            args,
            children,
            first.pos,
            problem,
        )

    def _page_problem(
        self, name: str, args: _Args, read: set[str]
    ) -> tuple[str, str | None] | None:
        """Return the message and type of a paging mistake, which GitHub reports as it runs."""
        sizes = {key: args[key] for key in ("first", "last") if args.get(key) is not None}
        if len(sizes) == 2:
            return (
                f"Passing both `first` and `last` to paginate the `{name}` connection "
                "is not supported.",
                None,
            )
        for key, size in sizes.items():
            if size < 0:
                return (
                    f"`{key}` on the `{name}` connection cannot be less than zero.",
                    "INVALID_PAGINATION",
                )
            if size > _MAX_PAGE:
                return (
                    f"Requesting {size} records on the `{name}` connection exceeds the "
                    f"`{key}` limit of {_MAX_PAGE} records.",
                    "EXCESSIVE_PAGINATION",
                )
        if not sizes and read - {"totalCount", "__typename"}:
            return (
                "You must provide a `first` or `last` value to properly paginate the "
                f"`{name}` connection.",
                "MISSING_PAGINATION_BOUNDARIES",
            )
        return None


# --- Running ---------------------------------------------------------------------

_ERROR_TYPES = {404: "NOT_FOUND", 409: "STALE_DATA"}


class _Runner:
    def __init__(self, ctx: _Context, *, mutation: bool) -> None:
        self._ctx = ctx
        self._mutation = mutation
        self.errors: list[GraphQLError] = []

    def run(self, plans: list[_Plan]) -> dict[str, Any] | None:
        root = _Object("Mutation" if self._mutation else "Query", {})
        try:
            return self._object(root, plans, [])
        except GraphQLError as exc:
            self.errors.append(exc)
            return None

    def _object(self, obj: _Object, plans: list[_Plan], path: list[str | int]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for plan in plans:
            here = [*path, plan.key]
            try:
                value = self._resolve(plan, obj, atomic=self._mutation and not path)
                result[plan.key] = self._complete(plan, value, here)
            except GraphQLError as exc:
                if exc.path is None:
                    exc.path, exc.pos = here, plan.pos
                # A field that can't be null passes the error on to its parent.
                if plan.type.endswith("!"):
                    raise
                self.errors.append(exc)
                result[plan.key] = None
        return result

    def _resolve(self, plan: _Plan, obj: _Object, *, atomic: bool) -> Any:
        if plan.problem is not None:
            message, error_type = plan.problem
            raise GraphQLError(message, error_type=error_type)
        conn = self._ctx.conn
        if atomic:
            conn.execute("SAVEPOINT github_graphql")
        try:
            value = plan.resolve(self._ctx, obj, plan.args)
        except Exception as exc:
            if atomic:
                conn.execute("ROLLBACK TO github_graphql")
                conn.execute("RELEASE github_graphql")
            if isinstance(exc, GitHubAPIError):
                error_type = _ERROR_TYPES.get(exc.status_code, "UNPROCESSABLE")
                raise GraphQLError(exc.message, error_type=error_type) from exc
            raise
        if atomic:
            conn.execute("RELEASE github_graphql")
        return value

    def _complete(self, plan: _Plan, value: Any, path: list[str | int]) -> Any:
        if value is None or plan.children is None:
            return value
        if isinstance(value, list):
            return [
                self._object(item, plan.children[item.type], [*path, index])
                for index, item in enumerate(value)
            ]
        return self._object(value, plan.children[value.type], path)


def _choose_operation(document: Document, name: str | None) -> Operation:
    operations = document.operations
    if not operations:
        raise GraphQLError("No operation was given")
    names = [operation.name for operation in operations]
    if len(operations) > 1 and (None in names or len(set(names)) < len(names)):
        raise GraphQLError("Every operation needs its own name when there is more than one")
    if name:
        for operation in operations:
            if operation.name == name:
                return operation
        raise GraphQLError(f'No operation named "{name}"')
    if len(operations) > 1:
        raise GraphQLError("An operation name is required")
    return operations[0]


def execute(
    conn: sqlite3.Connection,
    actor: str,
    payload: dict[str, Any],
    *,
    add_comment: _AddComment = _add_comment_record,
) -> dict[str, Any]:
    """Answer one decoded GraphQL request with a ``data`` / ``errors`` envelope."""
    source = payload.get("query")
    if not isinstance(source, str) or not source.strip():
        return _failed("A query attribute must be specified and must be a string.")
    variables = payload.get("variables")
    if variables is None:
        variables = {}
    if not isinstance(variables, dict):
        return _failed("Variables must be a JSON object.")
    name = payload.get("operationName")
    if name is not None and not isinstance(name, str):
        return _failed("The operationName must be a string.")
    try:
        document = parse(source)
        operation = _choose_operation(document, name)
        plans = _Checker(document, operation, variables).plans()
    except GraphQLError as exc:
        return {"errors": [exc.to_dict(source)]}

    mutation = operation.kind == "mutation"
    runner = _Runner(_Context(conn, actor, add_comment), mutation=mutation)
    response: dict[str, Any] = {"data": runner.run(plans)}
    if mutation:
        conn.commit()
    if runner.errors:
        response["errors"] = [error.to_dict(source) for error in runner.errors]
    return response


def _failed(message: str) -> dict[str, Any]:
    return {"errors": [{"message": message}]}


def _decode_body(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
        # Unpaired surrogates and NaN/Infinity cannot be encoded as valid HTTP JSON.
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        # GitHub answers unreadable JSON as if the query were missing.
        return {}
    if not isinstance(payload, dict):
        raise GitHubAPIError(400, "Body should be a JSON object")
    return payload


async def handle(
    request: Request,
    get_conn: Callable[[], sqlite3.Connection],
    *,
    add_comment: _AddComment = _add_comment_record,
) -> JSONResponse:
    """Serve ``POST /graphql``. Unlike REST, GitHub wants a token for every query."""
    status = 200
    try:
        actor = resolve_github_actor(request.headers.get("authorization"), required=True)
        payload = _decode_body(await request.body())
        content = execute(get_conn(), actor, payload, add_comment=add_comment)
    except GitHubAPIError as exc:
        status = exc.status_code
        content = exc.to_envelope()
    return JSONResponse(content=content, status_code=status, headers=github_headers())
