"""Cut-point replay contracts and boundary envelope tape utilities."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from veritwin.core.journal import BoundaryEnvelope, EventJournal

type ReplaySource = Literal["recorded", "live"]


@dataclass(frozen=True, slots=True)
class ReplayPlan:
    """Specifies a recorded boundary trace and step index at which to switch live."""

    trace_path: Path
    cut_step: int
    label: str = ""

    def __post_init__(self) -> None:
        if self.cut_step < 1:
            raise ValueError(f"cut_step must be >= 1, got {self.cut_step}.")


@dataclass(frozen=True, slots=True)
class ReplayStepOutcome:
    """Single step emitted during a cut-point replay run."""

    step_index: int
    source: ReplaySource
    envelope: BoundaryEnvelope


@dataclass(frozen=True, slots=True)
class ReplayResult:
    """Summary of recorded prefix steps and live suffix steps across a cut-point replay."""

    cut_step: int
    cut_snapshot_id: str | None
    replayed_steps: tuple[ReplayStepOutcome, ...]
    live_steps: tuple[ReplayStepOutcome, ...]


class EnvelopeTape:
    """Indexed sequence of recorded BoundaryEnvelopes backing cut-point replay."""

    def __init__(self, envelopes: Sequence[BoundaryEnvelope]) -> None:
        ordered = sorted(envelopes, key=lambda evt: evt.step_index)
        self._envelopes: tuple[BoundaryEnvelope, ...] = tuple(ordered)
        self._by_step: dict[int, BoundaryEnvelope] = {
            evt.step_index: evt for evt in self._envelopes
        }

    def __len__(self) -> int:
        return len(self._envelopes)

    @property
    def envelopes(self) -> tuple[BoundaryEnvelope, ...]:
        return self._envelopes

    @classmethod
    def from_jsonl(cls, path: Path) -> EnvelopeTape:
        """Load an EnvelopeTape from an exported BoundaryEnvelope JSONL file."""
        return cls(EventJournal.load_jsonl(path))

    def to_jsonl(self, path: Path) -> int:
        """Persist this tape's envelopes as newline-delimited JSON."""
        journal = EventJournal()
        for evt in self._envelopes:
            journal.record(
                protocol=evt.protocol,
                service=evt.service,
                method=evt.method,
                path_or_tool=evt.path_or_tool,
                request_headers=evt.request_headers,
                request_body=evt.request_body,
                status_code=evt.status_code,
                response_body=evt.response_body,
                latency_ms=evt.latency_ms,
                mutated_state=evt.mutated_state,
                snapshot_before_id=evt.snapshot_before_id,
                snapshot_after_id=evt.snapshot_after_id,
                injected_faults=evt.injected_faults,
                timestamp_ns=evt.timestamp_ns,
            )
        return journal.export_jsonl(path)

    def split_at(self, cut_step: int) -> tuple[list[BoundaryEnvelope], list[BoundaryEnvelope]]:
        """Partition envelopes into ``(step < cut_step, step >= cut_step)``."""
        if cut_step < 1:
            raise ValueError(f"cut_step must be >= 1, got {cut_step}.")
        prefix = [evt for evt in self._envelopes if evt.step_index < cut_step]
        suffix = [evt for evt in self._envelopes if evt.step_index >= cut_step]
        return prefix, suffix

    def snapshot_id_for_cut(self, cut_step: int) -> str | None:
        """Resolve the SQLite snapshot ID representing world state right before ``cut_step``."""
        if cut_step < 1:
            raise ValueError(f"cut_step must be >= 1, got {cut_step}.")
        exact = self._by_step.get(cut_step)
        if exact is not None and exact.snapshot_before_id is not None:
            return exact.snapshot_before_id
        for evt in reversed(self._envelopes):
            if evt.step_index < cut_step:
                if evt.snapshot_after_id is not None:
                    return evt.snapshot_after_id
                if evt.snapshot_before_id is not None:
                    return evt.snapshot_before_id
        return None

    def lookup_recorded(self, step_index: int) -> BoundaryEnvelope:
        """Look up a recorded envelope by its 1-based step index."""
        envelope = self._by_step.get(step_index)
        if envelope is None:
            raise KeyError(f"Recorded envelope not found for step_index={step_index}.")
        return envelope


class ReplayEngine(Protocol):
    """Protocol implemented by cut-point trajectory replay runners."""

    def execute(self, plan: ReplayPlan) -> ReplayResult: ...


__all__ = [
    "EnvelopeTape",
    "ReplayEngine",
    "ReplayPlan",
    "ReplayResult",
    "ReplaySource",
    "ReplayStepOutcome",
]
