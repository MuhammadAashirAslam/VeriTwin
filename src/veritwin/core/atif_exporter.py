"""Crash-safe ATIF v2.0 trajectory event streamer and consolidator."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Self

import atif
from atif.v2.models import (
    ActionEvent,
    AgentMetadataPatch,
    ContentPartEvent,
    SessionPatch,
    StepEvent,
    TrajectoryEvent,
    TrajectoryPatch,
)
from atif.v2.records import EventRecord

from veritwin import __version__
from veritwin.core.diff import StateDiff
from veritwin.core.journal import BoundaryEnvelope

VERITWIN_EXTENSION_NS = "dev.veritwin.sandbox"


def _ns_to_iso_utc(timestamp_ns: int | None = None) -> str:
    if timestamp_ns is None:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    dt = datetime.fromtimestamp(timestamp_ns / 1_000_000_000, tz=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _serialize_arguments(request_body: Any) -> dict[str, Any] | None:
    if request_body is None:
        return None
    if isinstance(request_body, dict):
        return request_body
    return {"raw_body": request_body}


def _serialize_output_text(response_body: Any) -> str:
    if response_body is None:
        return ""
    if isinstance(response_body, str):
        return response_body
    return json.dumps(response_body, default=str)


@dataclass(frozen=True, slots=True)
class ATIFExportSummary:
    """Summary returned after exporting a trial into ATIF v2.0 event & trajectory files."""

    events_path: Path
    consolidated_path: Path
    session_id: str
    trajectory_id: str
    event_count: int
    step_count: int


class ATIFTrialStreamer:
    """Streams flushed ATIF v2.0 events line-by-line to ``.atif-e.jsonl``."""

    def __init__(
        self,
        events_path: Path,
        *,
        title: str,
        agent_name: str = "veritwin-agent",
        agent_version: str = __version__,
        session_id: str | None = None,
        trajectory_id: str | None = None,
    ) -> None:
        self.events_path = events_path
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        self.session_id = session_id or f"vt_sess_{uuid.uuid4().hex[:12]}"
        self.trajectory_id = trajectory_id or f"vt_traj_{uuid.uuid4().hex[:12]}"
        self._event_counter = 0
        self._step_count = 0
        self._finished = False

        now = _utc_now_iso()
        self._writer = atif.EventWriter(
            self.events_path,
            create_time=now,
            auto_seq=True,
            extensions={VERITWIN_EXTENSION_NS: {"veritwin_version": __version__}},
            mode="w",
        )
        self._write_record(
            EventRecord(
                session_id=self.session_id,
                event=TrajectoryEvent(
                    event_id=self._next_event_id(),
                    timestamp=now,
                    session=SessionPatch(title=title),
                ),
            )
        )
        self._write_record(
            EventRecord(
                session_id=self.session_id,
                trajectory_id=self.trajectory_id,
                event=TrajectoryEvent(
                    event_id=self._next_event_id(),
                    timestamp=now,
                    trajectory=TrajectoryPatch(
                        title=title,
                        status="running",
                        agent=AgentMetadataPatch(name=agent_name, version=agent_version),
                    ),
                ),
            )
        )

    @property
    def event_count(self) -> int:
        return self._event_counter

    @property
    def step_count(self) -> int:
        return self._step_count

    def _next_event_id(self) -> str:
        self._event_counter += 1
        return f"ev_{self._event_counter:06d}"

    def _write_record(self, record: EventRecord) -> None:
        self._writer.write(record)

    def write_envelope(self, envelope: BoundaryEnvelope) -> None:
        """Append a single flushed BoundaryEnvelope step to the ATIF v2.0 event stream."""
        start_ts = _ns_to_iso_utc(envelope.timestamp_ns)
        end_ns = envelope.timestamp_ns + max(0, int(envelope.latency_ms * 1_000_000))
        end_ts = _ns_to_iso_utc(end_ns)
        action_name = (
            envelope.path_or_tool
            if envelope.protocol == "mcp"
            else f"{envelope.method} {envelope.path_or_tool}"
        )
        action_ext: dict[str, Any] = {
            "protocol": envelope.protocol,
            "service": envelope.service,
            "method": envelope.method,
            "status_code": envelope.status_code,
            "mutated_state": envelope.mutated_state,
            "latency_ms": envelope.latency_ms,
            "snapshot_before_id": envelope.snapshot_before_id,
            "snapshot_after_id": envelope.snapshot_after_id,
            "injected_faults": [dict(f) for f in envelope.injected_faults],
        }
        action = ActionEvent(
            action_id=f"act_{envelope.step_index:06d}",
            type="tool",
            executor="environment",
            errored=envelope.status_code >= 400,
            name=action_name,
            arguments=_serialize_arguments(envelope.request_body),
            output=[
                ContentPartEvent(
                    type="text",
                    text=_serialize_output_text(envelope.response_body),
                )
            ],
            start_time=start_ts,
            end_time=end_ts,
            extensions={VERITWIN_EXTENSION_NS: action_ext},
        )
        step = StepEvent(
            step_id=envelope.step_index,
            source="agent",
            start_time=start_ts,
            end_time=end_ts,
            actions=[action],
        )
        self._write_record(
            EventRecord(
                session_id=self.session_id,
                trajectory_id=self.trajectory_id,
                event=TrajectoryEvent(
                    event_id=self._next_event_id(),
                    timestamp=end_ts,
                    step=step,
                ),
            )
        )
        self._step_count += 1

    def finish(
        self,
        status: Literal["completed", "failed"] = "completed",
        *,
        state_diff_summary: dict[str, Any] | None = None,
    ) -> None:
        """Emit the closing trajectory patch and close the event writer."""
        if self._finished:
            return
        extensions: dict[str, dict[str, Any]] | None = None
        if state_diff_summary is not None:
            extensions = {VERITWIN_EXTENSION_NS: {"state_diff": state_diff_summary}}
        self._write_record(
            EventRecord(
                session_id=self.session_id,
                trajectory_id=self.trajectory_id,
                event=TrajectoryEvent(
                    event_id=self._next_event_id(),
                    timestamp=_utc_now_iso(),
                    trajectory=TrajectoryPatch(status=status, extensions=extensions),
                ),
            )
        )
        self._finished = True
        self._writer.close()

    def close(self) -> None:
        """Close the underlying stream without emitting a closing patch (e.g. crash test)."""
        self._writer.close()

    def consolidate(self, output_path: Path) -> Path:
        """Consolidate the streamed ``.atif-e.jsonl`` file into ``.atif.jsonl``."""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        document = atif.consolidate(atif.iter_records(self.events_path))
        atif.dump(document, output_path)
        return output_path

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if not self._finished:
            self.finish(status="failed" if exc is not None else "completed")


def export_envelopes_to_atif(
    envelopes: Sequence[BoundaryEnvelope],
    *,
    output_dir: Path,
    stem: str,
    title: str,
    agent_name: str = "veritwin-agent",
    passed: bool = True,
    state_diff: StateDiff | None = None,
) -> ATIFExportSummary:
    """Export recorded BoundaryEnvelopes into validated ATIF v2.0 event & trajectory files."""
    output_dir.mkdir(parents=True, exist_ok=True)
    events_path = output_dir / f"{stem}.atif-e.jsonl"
    consolidated_path = output_dir / f"{stem}.atif.jsonl"

    diff_summary: dict[str, Any] | None = None
    if state_diff is not None:
        diff_summary = {
            "from_snapshot": state_diff.from_snapshot,
            "to_snapshot": state_diff.to_snapshot,
            "added_count": len(state_diff.added),
            "modified_count": len(state_diff.modified),
            "deleted_count": len(state_diff.deleted),
            "tables_changed": list(state_diff.tables_changed),
        }

    streamer = ATIFTrialStreamer(events_path, title=title, agent_name=agent_name)
    for envelope in envelopes:
        streamer.write_envelope(envelope)
    streamer.finish(status="completed" if passed else "failed", state_diff_summary=diff_summary)
    streamer.consolidate(consolidated_path)

    return ATIFExportSummary(
        events_path=events_path,
        consolidated_path=consolidated_path,
        session_id=streamer.session_id,
        trajectory_id=streamer.trajectory_id,
        event_count=streamer.event_count,
        step_count=streamer.step_count,
    )


def validate_atif_file(path: Path) -> list[atif.Finding]:
    """Validate an ATIF v2.0 events or trajectories file and return all findings."""
    return atif.validate(path)


__all__ = [
    "VERITWIN_EXTENSION_NS",
    "ATIFExportSummary",
    "ATIFTrialStreamer",
    "export_envelopes_to_atif",
    "validate_atif_file",
]
