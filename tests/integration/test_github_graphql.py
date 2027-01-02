"""Integration tests for the GitHubTwin GraphQL endpoint."""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins.github import GitHubTwin
from veritwin.twins.github import twin as twin_module

AUTH = {"Authorization": "Bearer actor:alice"}
REPO = "/github/repos/acme/support"


class Env:
    def __init__(self, client: AsyncClient, conn: sqlite3.Connection, twin: GitHubTwin) -> None:
        self.client = client
        self.conn = conn
        self._tools = {tool.name: tool for tool in twin.mcp_tools()}

    async def post(self, query: str, variables: dict[str, Any] | None = None) -> Response:
        body = {"query": query, "variables": variables}
        return await self.client.post("/github/graphql", json=body, headers=AUTH)

    async def run(self, query: str, **variables: Any) -> dict[str, Any]:
        response = await self.post(query, variables)
        assert response.status_code == 200, response.text
        return response.json()

    async def data(self, query: str, **variables: Any) -> dict[str, Any]:
        payload = await self.run(query, **variables)
        assert "errors" not in payload, payload
        return payload["data"]

    async def rest(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self.client.request(method, f"{REPO}{path}", headers=AUTH, **kwargs)
        assert response.is_success, response.text
        return response.json()

    async def mcp(self, name: str, **args: Any) -> dict[str, Any]:
        result = await self._tools[name].handler(self.conn, args)
        return dict(result)


@pytest.fixture
async def env() -> AsyncIterator[Env]:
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
            "labels": [{"repo": "acme/support", "name": "bug", "color": "d73a4a"}],
        },
    )
    app = FastAPI()
    app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)
    # A handler that raises must fail the test instead of turning into a 500.
    transport = ASGITransport(app=app, raise_app_exceptions=True)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        env = Env(client, conn, twin)
        await env.rest("POST", "/issues", json={"title": "First", "body": "Hi", "labels": ["bug"]})
        await env.rest("POST", "/issues", json={"title": "Second", "assignee": "bob"})
        await env.rest("PUT", "/contents/README.md", json=_content("v1\n"))
        await env.rest("POST", "/pulls", json={"title": "Fix", "head": "fix", "base": "main"})
        try:
            yield env
        finally:
            conn.close()


def _content(text: str) -> dict[str, str]:
    return {"message": "edit", "content": base64.b64encode(text.encode()).decode()}


def _in_repo(selection: str) -> str:
    return f'{{ repository(owner: "acme", name: "support") {{ {selection} }} }}'


async def test_token_is_always_required(env: Env) -> None:
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "Basic ghp_x"}):
        response = await env.client.post(
            "/github/graphql", json={"query": "{ viewer { login } }"}, headers=headers
        )
        assert response.status_code == 401
        assert response.json()["status"] == "401"


async def test_viewer_and_repository_match_rest(env: Env) -> None:
    data = await env.data(
        """
        query Repo($owner: String!, $name: String!) {
          viewer { login }
          repository(owner: $owner, name: $name) {
            __typename id databaseId nameWithOwner description isPrivate url
            owner { __typename login id }
            defaultBranchRef { name target { __typename oid ... on Commit { url } } }
            missing: ref(qualifiedName: "refs/heads/nope") { name }
          }
        }
        """,
        owner="acme",
        name="support",
    )
    repo = await env.rest("GET", "")
    pull = await env.rest("GET", "/pulls/3")
    oid = pull["base"]["sha"]
    assert data == {
        "viewer": {"login": "alice"},
        "repository": {
            "__typename": "Repository",
            "id": repo["node_id"],
            "databaseId": repo["id"],
            "nameWithOwner": "acme/support",
            "description": "Support tracker",
            "isPrivate": False,
            "url": repo["html_url"],
            "owner": {"__typename": "User", "login": "acme", "id": repo["owner"]["node_id"]},
            "defaultBranchRef": {
                "name": "main",
                "target": {
                    "__typename": "Commit",
                    "oid": oid,
                    "url": f"https://github.com/acme/support/commit/{oid}",
                },
            },
            "missing": None,
        },
    }


async def test_issue_and_pull_request_match_rest(env: Env) -> None:
    await env.rest("PATCH", "/issues/2", json={"state": "closed", "state_reason": "not_planned"})
    data = await env.data(
        _in_repo(
            """
            first: issue(number: 1) {
              ...Shared state stateReason labels(first: 5) { nodes { id name color url } }
            }
            second: issue(number: 2) {
              ...Shared state stateReason closedAt assignees(first: 5) { nodes { login } }
            }
            pullRequest(number: 3) {
              id number title state isDraft merged headRefName baseRefName headRefOid baseRefOid
            }
            """
        )
        + " fragment Shared on Issue { id number title body closed author { login } url }"
    )
    one, two = await env.rest("GET", "/issues/1"), await env.rest("GET", "/issues/2")
    pull = await env.rest("GET", "/pulls/3")
    label = one["labels"][0]
    assert data["repository"] == {
        "first": {
            "id": one["node_id"],
            "number": 1,
            "title": "First",
            "body": "Hi",
            "closed": False,
            "author": {"login": "alice"},
            "url": one["html_url"],
            "state": "OPEN",
            "stateReason": None,
            "labels": {
                "nodes": [
                    {
                        "id": label["node_id"],
                        "name": "bug",
                        "color": "d73a4a",
                        "url": "https://github.com/acme/support/labels/bug",
                    }
                ]
            },
        },
        "second": {
            "id": two["node_id"],
            "number": 2,
            "title": "Second",
            "body": "",
            "closed": True,
            "author": {"login": "alice"},
            "url": two["html_url"],
            "state": "CLOSED",
            "stateReason": "NOT_PLANNED",
            "closedAt": two["closed_at"],
            "assignees": {"nodes": [{"login": "bob"}]},
        },
        "pullRequest": {
            "id": pull["node_id"],
            "number": 3,
            "title": "Fix",
            "state": "OPEN",
            "isDraft": False,
            "merged": False,
            "headRefName": "fix",
            "baseRefName": "main",
            "headRefOid": pull["head"]["sha"],
            "baseRefOid": pull["base"]["sha"],
        },
    }


async def test_issue_or_pull_request_picks_the_type(env: Env) -> None:
    query = _in_repo(
        """
        issueOrPullRequest(number: %d) {
          __typename ... on Issue { title } ... on PullRequest { headRefName }
        }
        """
    )
    issue = await env.data(query % 1)
    assert issue["repository"]["issueOrPullRequest"] == {"__typename": "Issue", "title": "First"}
    pull = await env.data(query % 3)
    assert pull["repository"]["issueOrPullRequest"] == {
        "__typename": "PullRequest",
        "headRefName": "fix",
    }


async def test_pagination_walks_every_issue_once(env: Env) -> None:
    for number in range(3, 7):
        await env.rest("POST", "/issues", json={"title": f"Issue {number}"})
    query = """
        query($after: String, $before: String, $first: Int, $last: Int) {
          repository(owner: "acme", name: "support") {
            issues(first: $first, last: $last, after: $after, before: $before) {
              totalCount edges { cursor node { number } }
              pageInfo { hasNextPage hasPreviousPage startCursor endCursor }
            }
          }
        }
        """
    seen: list[int] = []
    cursor = None
    while True:
        page = (await env.data(query, first=4, after=cursor))["repository"]["issues"]
        seen += [edge["node"]["number"] for edge in page["edges"]]
        assert page["totalCount"] == 6
        assert page["pageInfo"]["hasPreviousPage"] == (cursor is not None)
        cursor = page["pageInfo"]["endCursor"]
        assert cursor == page["edges"][-1]["cursor"]
        if not page["pageInfo"]["hasNextPage"]:
            break
    assert seen == [1, 2, 4, 5, 6, 7]  # Number 3 is the pull request.

    back = (await env.data(query, last=2, before=cursor))["repository"]["issues"]
    assert [edge["node"]["number"] for edge in back["edges"]] == [5, 6]
    bad = await env.run(query, first=1, after="nope")
    assert bad["data"] == {"repository": None}
    assert bad["errors"][0]["path"] == ["repository", "issues"]


async def test_filters_and_order(env: Env) -> None:
    await env.rest("PATCH", "/issues/2", json={"state": "closed"})
    await env.rest("POST", "/pulls", json={"title": "Other", "head": "other", "base": "main"})
    await env.rest("PUT", "/pulls/3/merge")
    env.conn.execute("UPDATE github_issues SET created_at = '2020-01-01T00:00:00Z' WHERE number=2")
    data = await env.data(
        _in_repo(
            """
            open: issues(first: 9, states: OPEN) { nodes { number } }
            both: issues(first: 9, states: [OPEN, CLOSED]) { nodes { number } }
            bugs: issues(first: 9, labels: ["BUG"]) { nodes { number } }
            none: issues(first: 9, labels: []) { totalCount }
            oldest: issues(first: 1, orderBy: {field: CREATED_AT, direction: ASC}) {
              nodes { number }
            }
            merged: pullRequests(first: 9, states: [MERGED]) { nodes { number state } }
            other: pullRequests(first: 9, headRefName: "other") { nodes { number } }
            total: pullRequests { totalCount }
            """
        )
    )
    assert data["repository"] == {
        "open": {"nodes": [{"number": 1}]},
        "both": {"nodes": [{"number": 1}, {"number": 2}]},
        "bugs": {"nodes": [{"number": 1}]},
        "none": {"totalCount": 0},
        "oldest": {"nodes": [{"number": 2}]},
        "merged": {"nodes": [{"number": 3, "state": "MERGED"}]},
        "other": {"nodes": [{"number": 4}]},
        "total": {"totalCount": 2},
    }


ADD_COMMENT = """
    mutation($input: AddCommentInput!) {
      addComment(input: $input) {
        clientMutationId
        commentEdge { node { id databaseId body author { login } url } }
        subject { id ... on Issue { comments { totalCount } } }
      }
    }
"""


async def test_add_comment_is_visible_through_rest_and_mcp(env: Env) -> None:
    issue = await env.rest("GET", "/issues/1")
    result = await env.data(
        ADD_COMMENT,
        input={"subjectId": issue["node_id"], "body": "From GraphQL", "clientMutationId": "m1"},
    )
    (comment,) = await env.rest("GET", "/issues/1/comments")
    assert result["addComment"] == {
        "clientMutationId": "m1",
        "commentEdge": {
            "node": {
                "id": comment["node_id"],
                "databaseId": comment["id"],
                "body": "From GraphQL",
                "author": {"login": "alice"},
                "url": comment["html_url"],
            }
        },
        "subject": {"id": issue["node_id"], "comments": {"totalCount": 1}},
    }
    target = {"owner": "acme", "repo": "support", "issue_number": 1}
    listed = await env.mcp("github_list_issue_comments", **target)
    assert [item["body"] for item in listed["comments"]] == ["From GraphQL"]

    await env.mcp("github_add_issue_comment", **target, body="From MCP")
    await env.rest("POST", "/issues/1/comments", json={"body": "From REST"})
    query = _in_repo("issue(number: 1) { comments(last: 2) { nodes { body } } }")
    nodes = (await env.data(query))["repository"]["issue"]["comments"]["nodes"]
    assert nodes == [{"body": "From MCP"}, {"body": "From REST"}]


async def test_add_comment_to_a_pull_request(env: Env) -> None:
    pull = await env.rest("GET", "/pulls/3")
    await env.data(ADD_COMMENT, input={"subjectId": pull["node_id"], "body": "Nice"})
    (comment,) = await env.rest("GET", "/issues/3/comments")
    assert comment["body"] == "Nice"
    query = _in_repo("pullRequest(number: 3) { comments(first: 5) { nodes { id } } }")
    nodes = (await env.data(query))["repository"]["pullRequest"]["comments"]["nodes"]
    assert nodes == [{"id": comment["node_id"]}]


COMMIT = """
    mutation($input: CreateCommitOnBranchInput!) {
      createCommitOnBranch(input: $input) {
        commit { oid url } ref { name target { oid } }
      }
    }
"""


def _commit_input(oid: str, branch: str = "main", **changes: Any) -> dict[str, Any]:
    return {
        "branch": {"repositoryNameWithOwner": "acme/support", "branchName": branch},
        "message": {"headline": "Update docs"},
        "expectedHeadOid": oid,
        "fileChanges": changes,
    }


def _addition(path: str, text: str) -> dict[str, str]:
    return {"path": path, "contents": _content(text)["content"]}


async def _head(env: Env) -> str:
    data = await env.data(_in_repo("defaultBranchRef { target { oid } }"))
    return data["repository"]["defaultBranchRef"]["target"]["oid"]


async def test_commit_changes_files_and_moves_the_branch(env: Env) -> None:
    before = await _head(env)
    result = await env.data(
        COMMIT,
        input=_commit_input(
            before,
            additions=[_addition("docs/a.md", "é\n"), _addition("docs/b.md", "")],
            deletions=[{"path": "README.md"}],
        ),
    )
    commit = result["createCommitOnBranch"]["commit"]
    assert commit["oid"] != before
    assert result["createCommitOnBranch"]["ref"] == {
        "name": "main",
        "target": {"oid": commit["oid"]},
    }
    assert await _head(env) == commit["oid"]
    assert (await env.rest("GET", "/pulls/3"))["base"]["sha"] == commit["oid"]

    raw = await env.client.get("/github/raw/acme/support/main/docs/a.md", headers=AUTH)
    assert raw.text == "é\n"
    assert (await env.rest("GET", "/contents/docs/b.md"))["size"] == 0
    gone = await env.client.get(f"{REPO}/contents/README.md", headers=AUTH)
    assert gone.status_code == 404
    found = await env.mcp("github_get_file_contents", owner="acme", repo="support", path="docs")
    assert "docs/a.md" in json.dumps(found)

    # The returned id is what the next commit has to expect.
    again = _commit_input(commit["oid"], additions=[_addition("docs/a.md", "v2")])
    assert "errors" not in await env.run(COMMIT, input=again)


async def test_commit_is_refused_after_a_rest_write(env: Env) -> None:
    stale = await _head(env)
    sha = (await env.rest("GET", "/contents/README.md"))["sha"]
    await env.rest("PUT", "/contents/README.md", json={**_content("v2\n"), "sha": sha})
    payload = await env.run(
        COMMIT, input=_commit_input(stale, additions=[_addition("README.md", "v3")])
    )
    assert payload["data"] == {"createCommitOnBranch": None}
    assert payload["errors"][0]["type"] == "STALE_DATA"
    raw = await env.client.get("/github/raw/acme/support/main/README.md", headers=AUTH)
    assert raw.text == "v2\n"


@pytest.mark.parametrize(
    ("changes", "error_type"),
    [
        ({"additions": [_addition("new.md", "x")], "deletions": [{"path": "nope"}]}, "NOT_FOUND"),
        (
            {"additions": [_addition("new.md", "x"), {"path": "bad.md", "contents": "%%"}]},
            "UNPROCESSABLE",
        ),
        (
            {"additions": [{"path": "../x", "contents": ""}], "deletions": [{"path": "README.md"}]},
            "UNPROCESSABLE",
        ),
        ({"additions": [_addition("a", "1"), _addition("/a", "2")]}, "UNPROCESSABLE"),
    ],
)
async def test_failed_commit_changes_nothing(
    env: Env, changes: dict[str, Any], error_type: str
) -> None:
    before = await _head(env)
    payload = await env.run(COMMIT, input=_commit_input(before, **changes))
    assert payload["data"] == {"createCommitOnBranch": None}
    assert [error["type"] for error in payload["errors"]] == [error_type]
    assert await _head(env) == before


async def test_commit_to_an_unknown_branch(env: Env) -> None:
    payload = await env.run(COMMIT, input=_commit_input("x", branch="nope"))
    assert payload["errors"][0]["type"] == "NOT_FOUND"


async def test_one_failed_mutation_keeps_the_others(env: Env) -> None:
    issue = await env.rest("GET", "/issues/1")
    payload = await env.run(
        """
        mutation($id: ID!) {
          a: addComment(input: {subjectId: $id, body: "one"}) { clientMutationId }
          b: addComment(input: {subjectId: "SV85OTk=", body: "two"}) { clientMutationId }
          c: addComment(input: {subjectId: $id, body: " "}) { clientMutationId }
          d: addComment(input: {subjectId: $id, body: "four"}) { clientMutationId }
        }
        """,
        id=issue["node_id"],
    )
    blank = {"clientMutationId": None}
    assert payload["data"] == {"a": blank, "b": None, "c": None, "d": blank}
    assert [(e["type"], e["path"]) for e in payload["errors"]] == [
        ("NOT_FOUND", ["b"]),
        ("UNPROCESSABLE", ["c"]),
    ]
    comments = await env.rest("GET", "/issues/1/comments")
    assert [comment["body"] for comment in comments] == ["one", "four"]
    assert not env.conn.in_transaction


async def test_unexpected_error_closes_the_savepoint(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue = await env.rest("GET", "/issues/1")
    real = twin_module._add_comment_record

    def write_then_crash(*args: Any) -> dict[str, Any]:
        comment = real(*args)
        if comment["body"] == "crash":
            raise RuntimeError("boom")
        return comment

    monkeypatch.setattr(twin_module, "_add_comment_record", write_then_crash)
    with pytest.raises(RuntimeError, match="boom"):
        await env.run(
            """
            mutation($id: ID!) {
              a: addComment(input: {subjectId: $id, body: "kept"}) { clientMutationId }
              b: addComment(input: {subjectId: $id, body: "crash"}) { clientMutationId }
            }
            """,
            id=issue["node_id"],
        )
    assert not env.conn.in_transaction
    with pytest.raises(sqlite3.OperationalError, match="no such savepoint"):
        env.conn.execute("RELEASE github_graphql")
    comments = await env.rest("GET", "/issues/1/comments")
    assert [comment["body"] for comment in comments] == ["kept"]


async def test_mistake_anywhere_stops_the_mutation(env: Env) -> None:
    issue = await env.rest("GET", "/issues/1")
    payload = await env.run(
        'mutation($id: ID!) {\n  addComment(input: {subjectId: $id, body: "x"}) { nope }\n}',
        id=issue["node_id"],
    )
    assert payload == {
        "errors": [
            {
                "message": "Field 'nope' doesn't exist on type 'AddCommentPayload'",
                "locations": [{"line": 2, "column": 52}],
            }
        ]
    }
    assert await env.rest("GET", "/issues/1/comments") == []


async def test_missing_objects_are_null_with_an_error(env: Env) -> None:
    payload = await env.run(
        '{ a: repository(owner: "acme", name: "nope") { id } '
        'b: repository(owner: "acme", name: "support") { issue(number: 3) { id } name } }'
    )
    assert payload["data"] == {"a": None, "b": {"issue": None, "name": "support"}}
    assert payload["errors"] == [
        {
            "type": "NOT_FOUND",
            "path": ["a"],
            "locations": [{"line": 1, "column": 3}],
            "message": "Could not resolve to a Repository with the name 'acme/nope'.",
        },
        {
            "type": "NOT_FOUND",
            "path": ["b", "issue"],
            "locations": [{"line": 1, "column": 101}],
            "message": "Could not resolve to an Issue with the number of 3.",
        },
    ]


async def test_language_features(env: Env) -> None:
    data = await env.data(
        r'''
        query Q($yes: Boolean = true, $number: Int!, $n: Int) {
          repository(owner: "ac\u006de", name: """support""") {  # comment, with commas,,
            name @skip(if: $yes)
            nameWithOwner @include(if: $yes)
            ... on Repository @skip(if: false) { issue(number: $number) { number } }
            ... { issue(number: $number) { title } }
            issues(first: 1, last: $n) { totalCount }
          }
        }
        ''',
        number=1,
    )
    assert data["repository"] == {
        "nameWithOwner": "acme/support",
        "issue": {"number": 1, "title": "First"},
        "issues": {"totalCount": 2},
    }


async def test_operation_name_picks_one(env: Env) -> None:
    query = "query A { viewer { login } } query B { viewer { id } }"
    for name, expected in (("A", "data"), (None, "errors"), ("C", "errors")):
        response = await env.client.post(
            "/github/graphql", json={"query": query, "operationName": name}, headers=AUTH
        )
        assert list(response.json()) == [expected]


_DEEP = '{ repository(owner: "a", name: "b") ' * 60
_CHAIN = " ".join(f"fragment F{i} on Query {{ ...F{i + 1} }}" for i in range(2000))
_WIDE = " ".join(f"fragment G{i} on Query {{ ...G{i + 1} ...G{i + 1} }}" for i in range(30))


@pytest.mark.parametrize(
    "query",
    [
        "",
        "{",
        "{ }",
        "{ viewer }",
        "{ viewer { login { x } } }",
        "{ viewer { login } } }",
        "{ viewer(x: 1) { login } }",
        "{ __schema { types { name } } }",
        "{ viewer { ...Nope } }",
        "{ viewer { ...A } } fragment A on User { ...A }",
        "{ viewer { ...A } } fragment A on Issue { id }",
        "{ viewer { ...A } } fragment A on Nope { id }",
        "{ viewer { login } } fragment A on User { id }",
        "{ viewer { a: login a: id } }",
        "{ viewer { login @nope } }",
        "{ viewer { login @include } }",
        "{ viewer { login @skip(if: 1) } }",
        "subscription { viewer { login } }",
        "query($x: Int) { viewer { login } }",
        "query($x: Nope) { viewer { login } }",
        "{ viewer { login @skip(if: $x) } }",
        'query($x: Int = "a") { viewer { login } }',
        "{ repository(owner: 1, name: 2) { id } }",
        '{ repository(owner: "a") { id } }',
        '{ repository(owner: "\\ud800", name: "b") { id } }',
        '{ repository(owner: "\\q", name: "b") { id } }',
        '{ repository(owner: "unfinished) { id } }',
        _in_repo("issue(number: 99999999999) { id }"),
        _in_repo(f"issue(number: {'9' * 5000}) {{ id }}"),
        _in_repo("issue(number: 01) { id }"),
        _in_repo('issues(first: 1, states: "OPEN") { totalCount }'),
        _in_repo("issues(first: 1, states: [[OPEN]]) { totalCount }"),
        _in_repo("issues(first: 1, states: {a: 1}) { totalCount }"),
        _in_repo("issues(first: 1, orderBy: {field: CREATED_AT}) { totalCount }"),
        _in_repo("issueOrPullRequest(number: 1) { title }"),
        _DEEP,
        "{ ...F0 } " + _CHAIN,
        "{ ...G0 } " + _WIDE + " fragment G30 on Query { viewer { login } }",
        "{ viewer { login } } \x00",
        '{ repository(owner: "a", name: "b") { issue(number: 1e500) { id } } }',
    ],
)
async def test_bad_queries_get_errors_only(env: Env, query: str) -> None:
    payload = await env.run(query)
    assert list(payload) == ["errors"]
    assert payload["errors"][0]["message"]


@pytest.mark.parametrize(
    "value", [None, "x", 1.5, True, 2**31, [], {}], ids=lambda value: repr(value)
)
async def test_bad_variable_values(env: Env, value: Any) -> None:
    query = "query($n: Int!) " + _in_repo("issue(number: $n) { id }")
    assert list(await env.run(query, n=value)) == ["errors"]


@pytest.mark.parametrize(
    ("issues", "error_type"),
    [
        ("issues { nodes { id } }", "MISSING_PAGINATION_BOUNDARIES"),
        ("issues(first: 101) { totalCount }", "EXCESSIVE_PAGINATION"),
        ("issues(last: -1) { totalCount }", "INVALID_PAGINATION"),
        ("issues(first: 1, last: 1) { totalCount }", None),
    ],
)
async def test_paging_mistakes(env: Env, issues: str, error_type: str | None) -> None:
    payload = await env.run(_in_repo(issues))
    assert payload["data"] == {"repository": None}
    (error,) = payload["errors"]
    assert error.get("type") == error_type
    assert error["path"] == ["repository", "issues"]


async def test_nested_connections_are_checked_once(env: Env) -> None:
    # Walking a page's fields twice doubles the work at every skipped level.
    inner = "id"
    for _ in range(11):
        inner = f"repository {{ issues {{ totalCount nodes @skip(if: true) {{ {inner} }} }} }}"
    data = await env.data(_in_repo(f"issue(number: 1) {{ {inner} }}"))
    assert data["repository"]["issue"]["repository"]["issues"] == {"totalCount": 2}


async def test_paging_looks_through_aliases_and_fragments(env: Env) -> None:
    fine = await env.data(
        _in_repo("issues { count: totalCount ...C nodes @skip(if: true) { id } }")
        + " fragment C on IssueConnection { totalCount }"
    )
    assert fine["repository"]["issues"] == {"count": 2, "totalCount": 2}
    bad = await env.run(_in_repo("issues { totalCount: nodes { id } }"))
    assert bad["errors"][0]["type"] == "MISSING_PAGINATION_BOUNDARIES"


async def test_variable_types_are_checked(env: Env) -> None:
    query = "query($n: Int) " + _in_repo("issue(number: $n) { id }")
    payload = await env.run(query, n=1)
    assert "Type mismatch on variable $n" in payload["errors"][0]["message"]


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{",
        b"\xff",
        b'{"query": "\\ud800"}',
        b'{"query": ' + b"9" * 5000 + b"}",
        b'{"query": ' + b"[" * 100_000 + b"}",
        b'{"query": "{ viewer { login } }", "variables": {"x": NaN}}',
        b'{"query": "{ viewer { login } }", "variables": {"x": Infinity}}',
    ],
)
async def test_unreadable_bodies_get_errors(env: Env, body: bytes) -> None:
    response = await env.client.post("/github/graphql", content=body, headers=AUTH)
    assert response.status_code == 200
    assert list(response.json()) == ["errors"]


async def test_body_must_be_an_object(env: Env) -> None:
    response = await env.client.post("/github/graphql", content=b"[]", headers=AUTH)
    assert response.status_code == 400


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"query": 1},
        {"query": "{ viewer { login } }", "variables": [1]},
        {"query": "{ viewer { login } }", "variables": []},
        {"query": "{ viewer { login } }", "variables": False},
        {"query": "{ viewer { login } }", "variables": 0},
        {"query": "{ viewer { login } }", "variables": ""},
        {"query": "{ viewer { login } }", "operationName": 1},
    ],
)
async def test_bad_envelopes_get_errors(env: Env, body: dict[str, Any]) -> None:
    response = await env.client.post("/github/graphql", json=body, headers=AUTH)
    assert response.status_code == 200
    assert list(response.json()) == ["errors"]
