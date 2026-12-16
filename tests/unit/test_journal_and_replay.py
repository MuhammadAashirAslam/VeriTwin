"""Unit tests for EventJournal, BoundaryEnvelope, and EnvelopeTape replay utilities."""

from __future__ import annotations

from pathlib import Path

import pytest

from veritwin.core.journal import BoundaryEnvelope, EventJournal
from veritwin.core.replay import EnvelopeTape, ReplayPlan


def test_journal_redacts_secrets_and_roundtrips_jsonl(tmp_path: Path) -> None:
    journal = EventJournal()
    evt1 = journal.record(
        protocol="rest",
        service="stripe",
        method="POST",
        path_or_tool="/stripe/v1/refunds",
        request_headers={
            "Authorization": "Bearer sk_test_secret_123",
            "Content-Type": "text/plain",
        },
        request_body="charge=ch_1&amount=5000",
        status_code=200,
        response_body={"id": "re_1", "amount": 5000},
        latency_ms=3.4567,
        mutated_state=True,
        snapshot_before_id="snap_001",
        snapshot_after_id="snap_002",
        injected_faults=({"rule_id": "r1", "action_type": "latency_ms"},),
    )
    assert evt1.step_index == 1
    assert evt1.request_headers["authorization"] == "Bearer [REDACTED]"
    assert "sk_test_secret_123" not in str(evt1.to_dict())

    journal.record(
        protocol="mcp",
        service="github",
        method="tools/call",
        path_or_tool="github_add_issue_comment",
        request_body={"owner": "acme", "repo": "support", "issue_number": 42, "body": "Done"},
        status_code=200,
        response_body={"id": 1},
        latency_ms=1.2,
        mutated_state=True,
        snapshot_before_id="snap_002",
        snapshot_after_id="snap_003",
    )

    assert len(journal.list_events(service="stripe")) == 1
    assert len(journal.list_events(protocol="mcp")) == 1
    assert len(journal.list_events(since_step=1)) == 1

    jsonl_path = tmp_path / "envelopes.jsonl"
    assert journal.export_jsonl(jsonl_path) == 2

    loaded = EventJournal.load_jsonl(jsonl_path)
    assert len(loaded) == 2
    assert loaded[0] == evt1
    assert BoundaryEnvelope.from_dict(evt1.to_dict()) == evt1


def test_envelope_tape_split_and_cut_snapshot_resolution(tmp_path: Path) -> None:
    journal = EventJournal()
    for step_idx, (before, after) in enumerate(
        [("snap_0", None), ("snap_0", "snap_1"), ("snap_1", "snap_2")],
        start=1,
    ):
        journal.record(
            protocol="rest",
            service="stripe",
            method="GET" if step_idx == 1 else "POST",
            path_or_tool=f"/stripe/step/{step_idx}",
            status_code=200,
            latency_ms=1.0,
            mutated_state=step_idx > 1,
            snapshot_before_id=before,
            snapshot_after_id=after,
        )

    tape = EnvelopeTape(journal.list_events())
    assert len(tape) == 3

    prefix, suffix = tape.split_at(2)
    assert [e.step_index for e in prefix] == [1]
    assert [e.step_index for e in suffix] == [2, 3]
    assert tape.snapshot_id_for_cut(2) == "snap_0"
    assert tape.snapshot_id_for_cut(3) == "snap_1"
    assert tape.snapshot_id_for_cut(4) == "snap_2"
    assert tape.lookup_recorded(2).path_or_tool == "/stripe/step/2"

    with pytest.raises(KeyError):
        tape.lookup_recorded(99)
    with pytest.raises(ValueError, match="cut_step"):
        tape.split_at(0)
    with pytest.raises(ValueError, match="cut_step"):
        ReplayPlan(trace_path=tmp_path / "trace.jsonl", cut_step=0)

    out_path = tmp_path / "tape.jsonl"
    assert tape.to_jsonl(out_path) == 3
    reloaded = EnvelopeTape.from_jsonl(out_path)
    assert len(reloaded) == 3


def test_journal_subscriber_fanout_and_clear() -> None:
    journal = EventJournal()
    queue = journal.subscribe(maxsize=2)

    journal.record(
        protocol="rest",
        service="github",
        method="GET",
        path_or_tool="/github/repos/acme/support",
        status_code=200,
        latency_ms=0.5,
        mutated_state=False,
    )
    journal.record(
        protocol="rest",
        service="github",
        method="GET",
        path_or_tool="/github/repos/acme/backend",
        status_code=200,
        latency_ms=0.6,
        mutated_state=False,
    )
    journal.record(
        protocol="mcp",
        service="stripe",
        method="tools/call",
        path_or_tool="stripe_list_customers",
        status_code=200,
        latency_ms=0.7,
        mutated_state=False,
    )

    # Queue kept newest two events without blocking when full.
    first = queue.get_nowait()
    second = queue.get_nowait()
    assert first["step_index"] == 2
    assert second["step_index"] == 3

    journal.unsubscribe(queue)
    journal.clear()
    assert journal.list_events() == []
