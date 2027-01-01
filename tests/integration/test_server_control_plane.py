"""Integration tests for the unified VeriTwin FastAPI server and control plane."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.snapshot import SQLiteSnapshotStore
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app


@dataclass(frozen=True, slots=True)
class ServerEnv:
    runtime: VeriTwinRuntime
    app: FastAPI
    client: AsyncClient


@pytest.fixture
async def server_env(tmp_path: Path) -> AsyncIterator[ServerEnv]:
    config = ServerConfig(
        db_path=tmp_path / "state.db",
        store_dir=tmp_path / "snapshots",
        use_default_seeds=True,
    )
    runtime = VeriTwinRuntime(config)
    app = create_app(runtime=runtime)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        try:
            yield ServerEnv(runtime=runtime, app=app, client=client)
        finally:
            runtime.close()


async def test_health_and_twins_discovery(server_env: ServerEnv) -> None:
    client = server_env.client

    health = await client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["twins"] == ["github", "resend", "slack", "stripe"]
    assert body["active_branch"] == "main"
    assert body["current_snapshot_id"] == server_env.runtime.baseline_snapshot_id

    twins_resp = await client.get("/_veritwin/twins")
    assert twins_resp.status_code == 200
    twins = twins_resp.json()["twins"]
    assert [t["name"] for t in twins] == ["github", "resend", "slack", "stripe"]
    tool_counts = {t["name"]: t["tool_count"] for t in twins}
    assert tool_counts == {"github": 15, "resend": 2, "slack": 1, "stripe": 13}


async def test_cross_twin_snapshot_diff_branches_and_reset(server_env: ServerEnv) -> None:
    client = server_env.client
    stripe_headers = {"Authorization": "Bearer sk_test_ctrl_001"}
    github_headers = {"Authorization": "Bearer actor:agent-bot"}

    before = await client.post("/_veritwin/snapshots", json={"label": "before-mutations"})
    assert before.status_code == 201
    before_id = before.json()["snapshot_id"]

    # Mutate both Stripe and GitHub inside the same unified world.
    cus_resp = await client.post(
        "/stripe/v1/customers",
        data={"email": "new@acme.dev", "name": "New Buyer"},
        headers=stripe_headers,
    )
    assert cus_resp.status_code == 200
    customer_id = cus_resp.json()["id"]

    ch_resp = await client.post(
        "/stripe/v1/charges",
        data={"customer": customer_id, "amount": "4500", "currency": "usd"},
        headers=stripe_headers,
    )
    assert ch_resp.status_code == 200

    issue_resp = await client.post(
        "/github/repos/acme/support/issues",
        json={"title": "Verify charge", "body": f"Customer {customer_id}"},
        headers=github_headers,
    )
    assert issue_resp.status_code == 201
    issue_num = issue_resp.json()["number"]

    comment_resp = await client.post(
        f"/github/repos/acme/support/issues/{issue_num}/comments",
        json={"body": "Charge verified."},
        headers=github_headers,
    )
    assert comment_resp.status_code == 201

    after = await client.post("/_veritwin/snapshots", json={"label": "after-mutations"})
    assert after.status_code == 201
    after_id = after.json()["snapshot_id"]

    diff_resp = await client.get(
        "/_veritwin/diff",
        params={"from_snapshot": before_id, "to_snapshot": after_id},
    )
    assert diff_resp.status_code == 200
    diff_body = diff_resp.json()
    added_tables = {row["table"] for row in diff_body["added"]}
    assert "stripe_customers" in added_tables
    assert "stripe_charges" in added_tables
    assert "github_issues" in added_tables
    assert "github_issue_comments" in added_tables

    filtered = await client.get(
        "/_veritwin/diff",
        params={"from": before_id, "to": after_id, "tables": "stripe_charges"},
    )
    assert filtered.status_code == 200
    assert {row["table"] for row in filtered.json()["added"]} == {"stripe_charges"}

    # Create a branch at the mutated state, verify reset rolls back, then checkout branch.
    branch_resp = await client.post(
        "/_veritwin/branches",
        json={"name": "experiment/mutated", "from_snapshot_id": after_id},
    )
    assert branch_resp.status_code == 201

    dup_branch = await client.post(
        "/_veritwin/branches",
        json={"name": "experiment/mutated"},
    )
    assert dup_branch.status_code == 409

    reset_resp = await client.post("/_veritwin/reset")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["snapshot_id"] == server_env.runtime.baseline_snapshot_id

    missing_cus = await client.get(f"/stripe/v1/customers/{customer_id}", headers=stripe_headers)
    assert missing_cus.status_code == 404

    checkout = await client.post("/_veritwin/branches/experiment/mutated/checkout")
    assert checkout.status_code == 200
    assert checkout.json()["active_branch"] == "experiment/mutated"

    restored_cus = await client.get(f"/stripe/v1/customers/{customer_id}", headers=stripe_headers)
    assert restored_cus.status_code == 200
    assert restored_cus.json()["email"] == "new@acme.dev"


async def test_control_plane_error_status_codes(server_env: ServerEnv) -> None:
    client = server_env.client

    missing_restore = await client.post("/_veritwin/snapshots/snap_missing/restore")
    assert missing_restore.status_code == 404

    missing_params = await client.get("/_veritwin/diff")
    assert missing_params.status_code == 400

    missing_diff = await client.get(
        "/_veritwin/diff",
        params={"from_snapshot": "snap_a", "to_snapshot": "snap_b"},
    )
    assert missing_diff.status_code == 404

    bad_branch = await client.post("/_veritwin/branches", json={"name": "../bad"})
    assert bad_branch.status_code == 400

    missing_checkout = await client.post("/_veritwin/branches/no-such-branch/checkout")
    assert missing_checkout.status_code == 404


async def test_reopen_stale_sqlite_db_creates_missing_stripe_tables_without_reseeding(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "stale_state.db"
    store_dir = tmp_path / "snapshots"
    store = SQLiteSnapshotStore(db_path, store_dir)
    try:
        store.connection.execute(
            """
            CREATE TABLE stripe_customers (
                id TEXT PRIMARY KEY,
                email TEXT,
                name TEXT,
                description TEXT,
                currency TEXT,
                balance INTEGER NOT NULL DEFAULT 0,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created INTEGER NOT NULL,
                deleted INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        store.connection.execute(
            "INSERT INTO stripe_customers "
            "(id, email, name, description, currency, balance, metadata_json, created, deleted) "
            "VALUES ('cus_existing', 'old@acme.dev', 'Existing', NULL, 'usd', 0, '{}', 1700, 0)"
        )
        store.connection.commit()
        store.snapshot(label="initial")
    finally:
        store.close()

    config = ServerConfig(
        db_path=db_path,
        store_dir=store_dir,
        twins=("stripe",),
        use_default_seeds=True,
    )
    app = create_app(config=config)
    headers = {"Authorization": "Bearer sk_test_stale_001"}
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Existing rows must prevent default re-seeding while missing tables are created.
        cus_list = await client.get("/stripe/v1/customers", headers=headers)
        assert cus_list.status_code == 200
        assert [c["id"] for c in cus_list.json()["data"]] == ["cus_existing"]

        prod_resp = await client.post(
            "/stripe/v1/products",
            data={"name": "Migrated Product"},
            headers=headers,
        )
        assert prod_resp.status_code == 200

        pm_missing = await client.get("/stripe/v1/payment_methods/pm_missing", headers=headers)
        assert pm_missing.status_code == 404

        # Resetting to the saved older "initial" snapshot blob must re-apply missing schemas.
        reset_resp = await client.post("/_veritwin/reset")
        assert reset_resp.status_code == 200

        pm_after_reset = await client.get("/stripe/v1/payment_methods/pm_missing", headers=headers)
        assert pm_after_reset.status_code == 404

        prod_after_reset = await client.post(
            "/stripe/v1/products",
            data={"name": "Post-Reset Product"},
            headers=headers,
        )
        assert prod_after_reset.status_code == 200
