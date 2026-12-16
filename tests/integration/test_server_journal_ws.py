"""Integration tests for EventJournal, auto-snapshots, chaos audit, and live WebSocket feed."""

from __future__ import annotations

from pathlib import Path

from starlette.testclient import TestClient

from veritwin.server import ServerConfig, VeriTwinRuntime, create_app


def test_journal_records_rest_mcp_chaos_and_auto_snapshots(tmp_path: Path) -> None:
    runtime = VeriTwinRuntime(
        ServerConfig(
            db_path=tmp_path / "state.db",
            store_dir=tmp_path / "snapshots",
            use_default_seeds=True,
            auto_snapshot_mutations=True,
        )
    )
    app = create_app(runtime=runtime)
    try:
        with TestClient(app) as client:
            chaos_resp = client.post(
                "/_veritwin/chaos/rules",
                json={
                    "id": "rl-refund-2nd",
                    "match": {
                        "protocol": "rest",
                        "service": "stripe",
                        "method": "POST",
                        "path_glob": "/stripe/v1/refunds*",
                        "on_call_numbers": [2],
                    },
                    "action": {
                        "type": "http_error",
                        "status_code": 429,
                        "headers": {"Retry-After": "1"},
                    },
                },
            )
            assert chaos_resp.status_code == 201

            stripe_headers = {"Authorization": "Bearer sk_test_journal_001"}

            # Step 1: REST refund succeeds and captures before/after snapshots.
            r1 = client.post(
                "/stripe/v1/refunds",
                data={"charge": "ch_twin_001", "amount": "1500"},
                headers=stripe_headers,
            )
            assert r1.status_code == 200

            # Step 2: REST refund hits injected 429 fault.
            r2 = client.post(
                "/stripe/v1/refunds",
                data={"charge": "ch_twin_001", "amount": "1500"},
                headers=stripe_headers,
            )
            assert r2.status_code == 429

            # Step 3: MCP tool call mutates GitHub (recorded once, no double-log).
            r3 = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "github_add_issue_comment",
                        "arguments": {
                            "owner": "acme",
                            "repo": "support",
                            "issue_number": 42,
                            "body": "Refund logged in journal.",
                        },
                    },
                },
            )
            assert r3.status_code == 200

            events_resp = client.get("/_veritwin/events")
            assert events_resp.status_code == 200
            events = events_resp.json()["events"]
            assert [e["step_index"] for e in events] == [1, 2, 3]

            step1, step2, step3 = events
            assert step1["protocol"] == "rest"
            assert step1["service"] == "stripe"
            assert step1["mutated_state"] is True
            assert step1["snapshot_before_id"] is not None
            assert step1["snapshot_after_id"] is not None
            assert step1["snapshot_before_id"] != step1["snapshot_after_id"]
            assert "sk_test_journal_001" not in str(step1)

            step_diff = runtime.store.diff(
                step1["snapshot_before_id"],
                step1["snapshot_after_id"],
            )
            assert "stripe_refunds" in step_diff.tables_changed

            assert step2["status_code"] == 429
            assert step2["mutated_state"] is False
            assert len(step2["injected_faults"]) == 1
            assert step2["injected_faults"][0]["rule_id"] == "rl-refund-2nd"

            assert step3["protocol"] == "mcp"
            assert step3["service"] == "github"
            assert step3["path_or_tool"] == "github_add_issue_comment"
            assert step3["mutated_state"] is True
            assert step3["snapshot_before_id"] is not None
            assert step3["snapshot_after_id"] is not None

            cleared = client.delete("/_veritwin/events")
            assert cleared.status_code == 200
            assert client.get("/_veritwin/events").json()["events"] == []
    finally:
        runtime.close()


def test_websocket_streams_live_rest_and_mcp_events(tmp_path: Path) -> None:
    runtime = VeriTwinRuntime(
        ServerConfig(
            db_path=tmp_path / "state.db",
            store_dir=tmp_path / "snapshots",
            use_default_seeds=True,
        )
    )
    app = create_app(runtime=runtime)
    try:
        with TestClient(app) as client, client.websocket_connect("/_veritwin/ws/events") as ws:
            rest_resp = client.get("/github/repos/acme/support")
            assert rest_resp.status_code == 200
            evt_rest = ws.receive_json()
            assert evt_rest["step_index"] == 1
            assert evt_rest["protocol"] == "rest"
            assert evt_rest["service"] == "github"

            mcp_resp = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "stripe_list_customers", "arguments": {"limit": 1}},
                },
            )
            assert mcp_resp.status_code == 200
            evt_mcp = ws.receive_json()
            assert evt_mcp["step_index"] == 2
            assert evt_mcp["protocol"] == "mcp"
            assert evt_mcp["service"] == "stripe"
            assert evt_mcp["path_or_tool"] == "stripe_list_customers"
    finally:
        runtime.close()
