"""Offline smoke coverage for the standalone GitHub triage example."""

from __future__ import annotations

import json
import runpy
from pathlib import Path

import httpx
import pytest

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "github_triage_bot.py"


@pytest.mark.asyncio
async def test_triage_mock_transport(capsys: pytest.CaptureFixture[str]) -> None:
    example = runpy.run_path(str(EXAMPLE))
    triage = example["triage"]
    label, comment = example["LABEL"], example["COMMENT"]
    repo = "/github/repos/acme/support"
    labels = [{"name": "billing"}]
    comments = [{"body": "Existing comment"}]
    snapshots = 0
    writes: list[str] = []
    pages: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal snapshots
        path = request.url.path
        if path == "/_veritwin/snapshots":
            assert request.method == "POST"
            snapshots += 1
            return httpx.Response(201, json={"snapshot_id": f"snap_{snapshots}"})
        if path == f"{repo}/issues":
            assert request.url.params["state"] == "open"
            page = int(request.url.params["page"])
            pages.append(page)
            batch = {
                1: [{"number": 43, "title": "Second", "labels": []}],
                2: [{"number": 42, "title": "First", "labels": labels}],
            }.get(page, [])
            return httpx.Response(200, json=batch)
        if path == f"{repo}/issues/42/labels":
            assert json.loads(request.content) == {"labels": [label]}
            labels.append({"name": label})
            writes.append("label")
            return httpx.Response(200, json=labels)
        if path == f"{repo}/issues/42/comments":
            if request.method == "GET":
                page = int(request.url.params["page"])
                return httpx.Response(200, json=comments[page - 1 : page])
            assert json.loads(request.content) == {"body": comment}
            comments.append({"body": comment})
            writes.append("comment")
            return httpx.Response(201, json=comments[-1])
        if path == "/_veritwin/diff":
            assert request.method == "GET"
            assert request.url.params["from_snapshot"] == f"snap_{snapshots - 1}"
            assert request.url.params["to_snapshot"] == f"snap_{snapshots}"
            added = [{"table": "github_issue_comments", "after": {"body": comment}}]
            return httpx.Response(
                200, json={"added": added if snapshots == 2 else [], "modified": [], "deleted": []}
            )
        assert path == "/_veritwin/snapshots/snap_3/restore"
        assert request.method == "POST"
        writes.append("restore")
        return httpx.Response(200, json={"snapshot_id": "snap_3"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="http://testserver"
    ) as client:
        first = await triage(client, per_page=1)
        second = await triage(client, per_page=1, reset=True)

    assert pages == [1, 2, 3, 1, 2, 3]
    assert writes == ["label", "comment", "restore"]
    assert first["added"][0]["after"]["body"] == comment
    assert second["added"] == []
    output = capsys.readouterr().out
    assert "github_issue_comments" in output
    assert "Restored snapshot: snap_3" in output


@pytest.mark.asyncio
async def test_triage_real_runtime(tmp_path: Path) -> None:
    from veritwin.server import ServerConfig, VeriTwinRuntime, create_app

    example = runpy.run_path(str(EXAMPLE))
    runtime = VeriTwinRuntime(
        ServerConfig(
            db_path=tmp_path / "state.db",
            store_dir=tmp_path / "snapshots",
            twins=("github",),
            use_default_seeds=True,
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(runtime=runtime)),
            base_url="http://testserver",
        ) as client:
            first = await example["triage"](client, per_page=1, reset=True)
            assert {row["table"] for row in first["added"]} >= {
                "github_issue_labels",
                "github_issue_comments",
            }
            issue = await client.get("/github/repos/acme/support/issues/42")
            issue.raise_for_status()
            assert example["LABEL"] not in {row["name"] for row in issue.json()["labels"]}
            comments = await client.get("/github/repos/acme/support/issues/42/comments")
            comments.raise_for_status()
            assert example["COMMENT"] not in {row["body"] for row in comments.json()}
            await example["triage"](client, per_page=1)
            repeated = await example["triage"](client, per_page=1)
            assert not repeated["added"]
            assert not repeated["modified"]
            assert not repeated["deleted"]
    finally:
        runtime.close()
