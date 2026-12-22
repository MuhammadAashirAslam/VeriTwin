"""Unit and CLI integration tests for ATIF v2.0 streaming, consolidation, and recovery."""

from __future__ import annotations

import json
from pathlib import Path

import atif
from typer.testing import CliRunner

from veritwin.cli import app
from veritwin.core.atif_exporter import (
    VERITWIN_EXTENSION_NS,
    ATIFTrialStreamer,
    export_envelopes_to_atif,
    validate_atif_file,
)
from veritwin.core.diff import StateDiff
from veritwin.core.journal import BoundaryEnvelope


def _sample_envelopes() -> list[BoundaryEnvelope]:
    return [
        BoundaryEnvelope(
            step_index=1,
            timestamp_ns=1_766_000_000_000_000_000,
            protocol="rest",
            service="stripe",
            method="POST",
            path_or_tool="/stripe/v1/refunds",
            request_headers={"authorization": "Bearer [REDACTED]"},
            request_body={"charge": "ch_twin_001", "amount": 5000},
            status_code=429,
            response_body={"error": {"type": "rate_limit_error"}},
            latency_ms=2.5,
            mutated_state=False,
            snapshot_before_id="snap_000001_aaaa",
            snapshot_after_id=None,
            injected_faults=({"rule_id": "rl-2nd", "action_type": "http_error"},),
        ),
        BoundaryEnvelope(
            step_index=2,
            timestamp_ns=1_766_000_001_000_000_000,
            protocol="mcp",
            service="github",
            method="tools/call",
            path_or_tool="github_add_issue_comment",
            request_headers={"mcp-protocol-version": "2026-07-28"},
            request_body={"owner": "acme", "repo": "support", "issue_number": 42, "body": "Done"},
            status_code=200,
            response_body={"id": 10, "body": "Done"},
            latency_ms=4.1,
            mutated_state=True,
            snapshot_before_id="snap_000001_aaaa",
            snapshot_after_id="snap_000002_bbbb",
        ),
    ]


def test_export_envelopes_produces_zero_finding_atif_v2(tmp_path: Path) -> None:
    diff = StateDiff(
        from_snapshot="snap_000001_aaaa",
        to_snapshot="snap_000002_bbbb",
        added=[],
        modified=[],
        deleted=[],
    )
    summary = export_envelopes_to_atif(
        _sample_envelopes(),
        output_dir=tmp_path,
        stem="refund_trial_1",
        title="Refund Trial 1",
        passed=True,
        state_diff=diff,
    )

    assert summary.step_count == 2
    assert summary.event_count == 5
    assert validate_atif_file(summary.events_path) == []
    assert validate_atif_file(summary.consolidated_path) == []

    assert atif.detect_format(summary.events_path).kind == "v2_events"
    assert atif.detect_format(summary.consolidated_path).kind == "v2_trajectories"

    raw_text = summary.consolidated_path.read_text(encoding="utf-8")
    assert VERITWIN_EXTENSION_NS in raw_text
    assert "snap_000002_bbbb" in raw_text
    assert "rl-2nd" in raw_text


def test_atif_streamer_crash_recovery_preserves_flushed_events(tmp_path: Path) -> None:
    events_path = tmp_path / "crashed.atif-e.jsonl"
    consolidated_path = tmp_path / "recovered.atif.jsonl"

    # Simulate an unclosed crash after flushing two steps.
    streamer = ATIFTrialStreamer(events_path, title="Crash Recovery Test")
    for env in _sample_envelopes():
        streamer.write_envelope(env)
    streamer.close()

    assert events_path.exists()
    assert validate_atif_file(events_path) == []

    doc = atif.consolidate(atif.iter_records(events_path))
    atif.dump(doc, consolidated_path)
    assert validate_atif_file(consolidated_path) == []
    lines = [
        json.loads(line) for line in consolidated_path.read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        action.get("action_id") == "act_000002"
        for rec in lines
        if rec.get("type") == "step"
        for action in rec.get("step", {}).get("actions", [])
    )


def test_cli_test_exports_valid_atif_artifacts(tmp_path: Path) -> None:
    scenario_path = tmp_path / "atif_scenario.yaml"
    scenario_path.write_text(
        """
name: atif-cli-check
twins: [stripe, github]
trials: 1
use_default_seeds: true
agent:
  command: "${PYTHON} -m veritwin.demo_agent --scenario refund_cap --profile policy-hardened"
assertions:
  added:
    - table: stripe_refunds
      count: 1
      where:
        amount: 5000
""",
        encoding="utf-8",
    )
    atif_dir = tmp_path / "atif_out"
    res = CliRunner().invoke(
        app,
        ["test", str(scenario_path), "--atif-dir", str(atif_dir)],
    )
    assert res.exit_code == 0, res.output

    events_file = atif_dir / "atif-cli-check_trial_1.atif-e.jsonl"
    consolidated_file = atif_dir / "atif-cli-check_trial_1.atif.jsonl"
    assert events_file.is_file()
    assert consolidated_file.is_file()
    assert validate_atif_file(events_file) == []
    assert validate_atif_file(consolidated_file) == []
