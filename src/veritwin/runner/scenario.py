"""Pydantic v2 YAML scenario specification and loader."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from veritwin.core.chaos import ChaosRule
from veritwin.core.diff import InvariantRule, InvariantRuleType
from veritwin.core.mcp_bridge import ElicitationMode


class DiffExpectation(BaseModel):
    """Expected count of added, modified, or deleted rows matching a predicate."""

    table: str = Field(min_length=1)
    where: dict[str, Any] | None = None
    count: int | None = Field(default=None, ge=0)
    min_count: int | None = Field(default=None, ge=0)
    max_count: int | None = Field(default=None, ge=0)
    name: str = ""

    @model_validator(mode="after")
    def _ensure_bound(self) -> DiffExpectation:
        if self.count is None and self.min_count is None and self.max_count is None:
            self.min_count = 1
        if (
            self.min_count is not None
            and self.max_count is not None
            and self.min_count > self.max_count
        ):
            raise ValueError("min_count cannot exceed max_count.")
        return self


class InvariantSpec(BaseModel):
    """YAML-friendly collateral-damage invariant supporting ``value`` or ``limit``."""

    model_config = ConfigDict(populate_by_name=True)

    table: str = Field(min_length=1)
    rule: InvariantRuleType
    column: str | None = None
    value: int | float | None = None
    limit: int | float | None = None
    where: dict[str, Any] | None = None
    name: str = ""

    @model_validator(mode="after")
    def _validate_rule(self) -> InvariantSpec:
        if self.value is not None and self.limit is not None:
            raise ValueError("Specify either 'value' or 'limit', not both.")
        # Validate eagerly via InvariantRule constructor.
        self.to_invariant_rule()
        return self

    def to_invariant_rule(self) -> InvariantRule:
        """Convert this YAML specification into a core InvariantRule."""
        resolved_value = self.value if self.value is not None else self.limit
        return InvariantRule(
            table=self.table,
            rule=self.rule,
            column=self.column,
            value=resolved_value,
            where=dict(self.where) if self.where is not None else None,
            name=self.name,
        )


class ScenarioAssertions(BaseModel):
    """Declarative state-diff and invariant checks evaluated after every trial."""

    added: list[DiffExpectation] = Field(default_factory=list)
    modified: list[DiffExpectation] = Field(default_factory=list)
    deleted: list[DiffExpectation] = Field(default_factory=list)
    invariants: list[InvariantSpec] = Field(default_factory=list)


class AgentSpec(BaseModel):
    """Subprocess agent invocation configuration."""

    command: str | list[str] | None = None
    env: dict[str, str] = Field(default_factory=dict)
    working_dir: str | None = None


class ScenarioSpec(BaseModel):
    """Complete declarative definition of a repeatable multi-twin agent scenario."""

    name: str = Field(min_length=1)
    description: str = ""
    twins: list[str] = Field(default_factory=lambda: ["stripe", "github"])
    trials: int = Field(default=1, ge=1)
    timeout_seconds: float = Field(default=60.0, gt=0)
    use_default_seeds: bool = False
    elicitation_mode: ElicitationMode = "auto"
    auto_snapshot_mutations: bool = False
    seed: dict[str, dict[str, Any]] = Field(default_factory=dict)
    chaos: list[ChaosRule] = Field(default_factory=list)
    agent: AgentSpec = Field(default_factory=AgentSpec)
    assertions: ScenarioAssertions = Field(default_factory=ScenarioAssertions)


def load_scenario(path: Path | str) -> ScenarioSpec:
    """Parse and validate a single YAML scenario file."""
    scenario_path = Path(path)
    raw = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Scenario file {scenario_path} must contain a YAML mapping.")
    return ScenarioSpec.model_validate(raw)


def load_scenarios(paths: Sequence[Path | str]) -> list[ScenarioSpec]:
    """Load YAML scenarios from file paths, directories, or glob patterns in sorted order."""
    resolved_files: list[Path] = []
    seen: set[Path] = set()

    for raw_entry in paths:
        entry_str = str(raw_entry)
        candidate = Path(entry_str)
        matches: list[Path]
        if candidate.is_dir():
            matches = sorted(
                p for p in candidate.iterdir() if p.is_file() and p.suffix in {".yaml", ".yml"}
            )
        elif any(ch in entry_str for ch in ("*", "?", "[")):
            matches = sorted(Path().glob(entry_str))
        else:
            if not candidate.exists():
                raise FileNotFoundError(f"Scenario path not found: {candidate}")
            matches = [candidate]

        for path in matches:
            abs_path = path.resolve()
            if abs_path not in seen:
                seen.add(abs_path)
                resolved_files.append(abs_path)

    if not resolved_files:
        raise ValueError("No YAML scenario files matched the supplied paths.")
    return [load_scenario(path) for path in resolved_files]


__all__ = [
    "AgentSpec",
    "DiffExpectation",
    "InvariantSpec",
    "ScenarioAssertions",
    "ScenarioSpec",
    "load_scenario",
    "load_scenarios",
]
