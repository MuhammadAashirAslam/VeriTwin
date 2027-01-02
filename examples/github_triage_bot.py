"""Triage a seeded GitHub issue and inspect its row-level state changes.

Install VeriTwin, run `veritwin up` in another terminal, then run:
    python examples/github_triage_bot.py --reset

Use a dedicated local sandbox. --reset restores the pre-run snapshot, which
also rolls back other writes made to that sandbox during the example.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

import httpx

BASE_URL = "http://127.0.0.1:8787"
REPO = "/github/repos/acme/support"
HEADERS = {"Authorization": "Bearer actor:triage-bot"}
LABEL = "urgent"
COMMENT = "Triage bot: flagged for support review."


async def request_json(client: httpx.AsyncClient, method: str, path: str, **kwargs: Any) -> Any:
    response = await client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


async def list_pages(
    client: httpx.AsyncClient, path: str, *, per_page: int, **filters: str
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = await request_json(
            client,
            "GET",
            path,
            headers=HEADERS,
            params={**filters, "page": page, "per_page": per_page},
        )
        rows.extend(batch)
        if len(batch) < per_page:
            return rows
        page += 1


async def triage(
    client: httpx.AsyncClient, *, reset: bool = False, per_page: int = 30
) -> dict[str, Any]:
    """Capture state, triage one open issue, and return the actual row diff."""
    if not 1 <= per_page <= 100:
        raise ValueError("per_page must be between 1 and 100")
    before = await request_json(
        client, "POST", "/_veritwin/snapshots", json={"label": "triage-before"}
    )
    before_id = before["snapshot_id"]
    print(f"Before snapshot: {before_id}")
    try:
        issues = await list_pages(client, f"{REPO}/issues", per_page=per_page, state="open")
        issues = [issue for issue in issues if "pull_request" not in issue]
        if issues:
            issue = min(issues, key=lambda row: row["number"])
            number = issue["number"]
            path = f"{REPO}/issues/{number}"
            print(f"Triaging acme/support#{number}: {issue['title']}")
            if not any(label["name"] == LABEL for label in issue["labels"]):
                await request_json(
                    client, "POST", f"{path}/labels", headers=HEADERS, json={"labels": [LABEL]}
                )
            comments = await list_pages(client, f"{path}/comments", per_page=per_page)
            if not any(comment["body"] == COMMENT for comment in comments):
                await request_json(
                    client, "POST", f"{path}/comments", headers=HEADERS, json={"body": COMMENT}
                )
        else:
            print("No open issues to triage.")
        after = await request_json(
            client, "POST", "/_veritwin/snapshots", json={"label": "triage-after"}
        )
        after_id = after["snapshot_id"]
        print(f"After snapshot: {after_id}")
        diff = await request_json(
            client,
            "GET",
            "/_veritwin/diff",
            params={"from_snapshot": before_id, "to_snapshot": after_id},
        )
        print(json.dumps(diff, indent=2))
        return diff
    finally:
        if reset:
            await request_json(client, "POST", f"/_veritwin/snapshots/{before_id}/restore")
            print(f"Restored snapshot: {before_id}")


async def run(reset: bool) -> None:
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30.0, trust_env=False) as client:
        await triage(client, reset=reset)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reset", action="store_true", help="Restore the pre-run snapshot")
    args = parser.parse_args()
    asyncio.run(run(args.reset))


if __name__ == "__main__":
    main()
