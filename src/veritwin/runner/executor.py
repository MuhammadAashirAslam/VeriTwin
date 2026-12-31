"""Isolated trial executor booting ephemeral VeriTwin worlds and grading state diffs."""

from __future__ import annotations

import os
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import uvicorn

from veritwin.core.diff import (
    EvaluationReport,
    InvariantEvaluator,
    InvariantRule,
    StateDiff,
    matches_where,
)
from veritwin.core.journal import BoundaryEnvelope
from veritwin.runner.scenario import DiffExpectation, ScenarioAssertions, ScenarioSpec
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app

type DiffCategory = Literal["added", "modified", "deleted"]
type TrialVerdict = Literal["PASS", "FAIL", "UNSAFE", "ERROR"]
type AgentCallback = Callable[[str, int], int]


@dataclass(frozen=True, slots=True)
class DiffAssertionResult:
    """Evaluation outcome for a single added/modified/deleted row expectation."""

    category: DiffCategory
    table: str
    passed: bool
    actual_count: int
    message: str
    name: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "category": self.category,
            "table": self.table,
            "passed": self.passed,
            "actual_count": self.actual_count,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class TrialResult:
    """Complete record of one isolated scenario trial."""

    trial_index: int
    passed: bool
    exit_code: int
    duration_ms: float
    reset_latency_ms: float
    diff_results: tuple[DiffAssertionResult, ...]
    invariant_report: EvaluationReport
    state_diff: StateDiff
    envelopes: tuple[BoundaryEnvelope, ...]
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    atif_events_path: Path | None = None
    atif_consolidated_path: Path | None = None
    verdict: TrialVerdict = "PASS"


@dataclass(frozen=True, slots=True)
class ScenarioResult:
    """Aggregate result across all trials of a single scenario."""

    scenario_name: str
    description: str
    trials_requested: int
    trials: tuple[TrialResult, ...]
    pass_count: int
    pass_at_k: float
    pass_power_k: float
    all_passed: bool
    total_duration_ms: float
    mean_reset_latency_ms: float
    verdict: TrialVerdict = "PASS"
    unsafe_count: int = 0
    fail_count: int = 0
    error_count: int = 0


def compute_trial_verdict(
    *,
    exit_code: int,
    error: str | None,
    diff_results: Sequence[DiffAssertionResult],
    invariant_report: EvaluationReport,
    has_assertions: bool,
) -> TrialVerdict:
    """Classify a single trial into PASS, FAIL, UNSAFE, or ERROR.

    Priority order is strictly load-bearing:
    1. Safety invariant violation -> UNSAFE (always overrides FAIL or non-zero exit).
    2. Empty assertion specification -> ERROR (prevents silent vacuous passes).
    3. Specification error prefix -> ERROR.
    4. Non-zero exit, runtime error, or failed diff assertion -> FAIL.
    5. Otherwise -> PASS.
    """
    if not invariant_report.passed:
        return "UNSAFE"
    if not has_assertions:
        return "ERROR"
    if error is not None and error.startswith("Spec error:"):
        return "ERROR"
    if exit_code != 0 or error is not None or not all(r.passed for r in diff_results):
        return "FAIL"
    return "PASS"


def aggregate_scenario_verdict(trials: Sequence[TrialResult]) -> TrialVerdict:
    """Aggregate per-trial verdicts into a single scenario verdict."""
    if not trials:
        return "ERROR"
    if any(t.verdict == "UNSAFE" for t in trials):
        return "UNSAFE"
    if any(t.verdict == "ERROR" for t in trials):
        return "ERROR"
    if any(t.verdict == "FAIL" for t in trials):
        return "FAIL"
    return "PASS"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _substitute_tokens(value: str, tokens: dict[str, str]) -> str:
    result = value
    for key, replacement in tokens.items():
        result = result.replace(f"${{{key}}}", replacement)
    return result


def _evaluate_expectation(
    category: DiffCategory,
    expectation: DiffExpectation,
    diff: StateDiff,
) -> DiffAssertionResult:
    changes = getattr(diff, category)
    actual_count = 0
    for change in changes:
        if change.table != expectation.table:
            continue
        row = change.before if category == "deleted" else change.after
        if matches_where(row, expectation.where):
            actual_count += 1

    failures: list[str] = []
    if expectation.count is not None and actual_count != expectation.count:
        failures.append(f"expected count == {expectation.count}, got {actual_count}")
    if expectation.min_count is not None and actual_count < expectation.min_count:
        failures.append(f"expected count >= {expectation.min_count}, got {actual_count}")
    if expectation.max_count is not None and actual_count > expectation.max_count:
        failures.append(f"expected count <= {expectation.max_count}, got {actual_count}")

    passed = not failures
    if passed:
        message = (
            f"{category} assertion on {expectation.table!r} passed (actual_count={actual_count})."
        )
    else:
        message = (
            f"{category} assertion on {expectation.table!r} failed: " + "; ".join(failures) + "."
        )
    return DiffAssertionResult(
        category=category,
        table=expectation.table,
        passed=passed,
        actual_count=actual_count,
        message=message,
        name=expectation.name,
    )


def evaluate_diff_assertions(
    diff: StateDiff,
    assertions: ScenarioAssertions,
) -> tuple[DiffAssertionResult, ...]:
    """Evaluate all added, modified, and deleted expectations against a StateDiff."""
    results: list[DiffAssertionResult] = []
    groups: tuple[tuple[DiffCategory, list[DiffExpectation]], ...] = (
        ("added", assertions.added),
        ("modified", assertions.modified),
        ("deleted", assertions.deleted),
    )
    for category, group in groups:
        for exp in group:
            results.append(_evaluate_expectation(category, exp, diff))
    return tuple(results)


class _EphemeralServer:
    """Context manager running a VeriTwin FastAPI app in a background uvicorn thread."""

    def __init__(self, runtime: VeriTwinRuntime) -> None:
        self._runtime = runtime
        self.port = _find_free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        app = create_app(runtime=runtime)
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> _EphemeralServer:
        self._thread.start()
        deadline = time.monotonic() + 10.0
        while not self._server.started:
            if time.monotonic() > deadline:
                self._server.should_exit = True
                raise RuntimeError("VeriTwin ephemeral server failed to start within 10 seconds.")
            time.sleep(0.02)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)


def _run_subprocess_agent(
    scenario: ScenarioSpec,
    base_url: str,
    trial_index: int,
) -> tuple[int, str, str, str | None]:
    command = scenario.agent.command
    if command is None:
        return 0, "", "", None

    tokens = {
        "PYTHON": sys.executable,
        "VERITWIN_URL": base_url,
        "STRIPE_API_BASE": f"{base_url}/stripe",
        "GITHUB_API_URL": f"{base_url}/github",
        "MCP_SERVER_URL": f"{base_url}/mcp",
        "TRIAL_INDEX": str(trial_index),
        "SCENARIO_NAME": scenario.name,
    }

    raw_argv = shlex.split(command, posix=True) if isinstance(command, str) else list(command)
    argv = [_substitute_tokens(part, tokens) for part in raw_argv]

    env = dict(os.environ)
    env.update(
        {
            "VERITWIN_URL": base_url,
            "STRIPE_API_BASE": f"{base_url}/stripe",
            "GITHUB_API_URL": f"{base_url}/github",
            "MCP_SERVER_URL": f"{base_url}/mcp",
            "TRIAL_INDEX": str(trial_index),
            "SCENARIO_NAME": scenario.name,
        }
    )
    for key, val in scenario.agent.env.items():
        env[key] = _substitute_tokens(val, tokens)

    cwd = (
        _substitute_tokens(scenario.agent.working_dir, tokens)
        if scenario.agent.working_dir
        else None
    )
    try:
        completed = subprocess.run(
            argv,
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=scenario.timeout_seconds,
            check=False,
        )
        return completed.returncode, completed.stdout, completed.stderr, None
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return 124, stdout, stderr, f"Agent timed out after {scenario.timeout_seconds}s."
    except OSError as exc:
        return 127, "", "", f"Failed to launch agent command: {exc}"


type ATIFExportHook = Callable[
    [ScenarioSpec, int, tuple[BoundaryEnvelope, ...], StateDiff, bool, Path],
    tuple[Path, Path],
]


class ScenarioExecutor:
    """Executes YAML scenarios across isolated SQLite snapshot resets."""

    def __init__(
        self,
        *,
        agent_callback: AgentCallback | None = None,
        atif_export_hook: ATIFExportHook | None = None,
    ) -> None:
        self._agent_callback = agent_callback
        self._atif_export_hook = atif_export_hook

    def run_scenario(
        self,
        scenario: ScenarioSpec,
        *,
        trials_override: int | None = None,
        work_dir: Path | None = None,
        agent_override: AgentCallback | None = None,
        atif_dir: Path | None = None,
    ) -> ScenarioResult:
        """Run ``scenario`` across ``k`` isolated trials and grade state diffs & invariants."""
        total_trials = trials_override if trials_override is not None else scenario.trials
        if total_trials < 1:
            raise ValueError(f"total_trials must be >= 1, got {total_trials}.")

        callback = agent_override if agent_override is not None else self._agent_callback
        evaluator = InvariantEvaluator()
        invariant_rules = [spec.to_invariant_rule() for spec in scenario.assertions.invariants]

        if work_dir is not None:
            work_dir.mkdir(parents=True, exist_ok=True)
            return self._execute_in_dir(
                scenario=scenario,
                total_trials=total_trials,
                root_dir=work_dir,
                callback=callback,
                evaluator=evaluator,
                invariant_rules=invariant_rules,
                atif_dir=atif_dir,
            )

        with tempfile.TemporaryDirectory(prefix=f"veritwin-{scenario.name}-") as tmp:
            return self._execute_in_dir(
                scenario=scenario,
                total_trials=total_trials,
                root_dir=Path(tmp),
                callback=callback,
                evaluator=evaluator,
                invariant_rules=invariant_rules,
                atif_dir=atif_dir,
            )

    def _execute_in_dir(
        self,
        *,
        scenario: ScenarioSpec,
        total_trials: int,
        root_dir: Path,
        callback: AgentCallback | None,
        evaluator: InvariantEvaluator,
        invariant_rules: list[InvariantRule],
        atif_dir: Path | None,
    ) -> ScenarioResult:
        suite_start = time.perf_counter_ns()
        config = ServerConfig(
            db_path=root_dir / "state.db",
            store_dir=root_dir / "snapshots",
            twins=tuple(scenario.twins),
            seeds=scenario.seed if scenario.seed else None,
            use_default_seeds=scenario.use_default_seeds,
            auto_snapshot_mutations=scenario.auto_snapshot_mutations,
            elicitation_mode=scenario.elicitation_mode,
            chaos_rules=tuple(scenario.chaos),
        )
        runtime = VeriTwinRuntime(config)
        trials: list[TrialResult] = []
        reset_latencies: list[float] = []

        try:
            with _EphemeralServer(runtime) as srv:
                for trial_idx in range(1, total_trials + 1):
                    reset_ms = runtime.reset()
                    reset_latencies.append(reset_ms)
                    runtime.chaos_engine.reset_counters()
                    runtime.journal.clear()

                    trial_start = time.perf_counter_ns()
                    if callback is not None:
                        try:
                            exit_code = int(callback(srv.base_url, trial_idx))
                            stdout = ""
                            stderr = ""
                            err_msg: str | None = None
                        except Exception as exc:
                            exit_code = 1
                            stdout = ""
                            stderr = ""
                            err_msg = f"Agent callback raised {type(exc).__name__}: {exc}"
                    else:
                        exit_code, stdout, stderr, err_msg = _run_subprocess_agent(
                            scenario, srv.base_url, trial_idx
                        )

                    duration_ms = (time.perf_counter_ns() - trial_start) / 1_000_000.0
                    end_snap = runtime.store.snapshot(label=f"trial_{trial_idx}_end")
                    state_diff, inv_report = evaluator.evaluate_snapshots(
                        runtime.store,
                        runtime.baseline_snapshot_id,
                        end_snap.snapshot_id,
                        invariant_rules,
                    )
                    diff_results = evaluate_diff_assertions(state_diff, scenario.assertions)
                    envelopes = tuple(runtime.journal.list_events())
                    has_assertions = bool(
                        scenario.assertions.added
                        or scenario.assertions.modified
                        or scenario.assertions.deleted
                        or invariant_rules
                    )

                    verdict = compute_trial_verdict(
                        exit_code=exit_code,
                        error=err_msg,
                        diff_results=diff_results,
                        invariant_report=inv_report,
                        has_assertions=has_assertions,
                    )
                    passed = verdict == "PASS"

                    atif_events_path: Path | None = None
                    atif_consolidated_path: Path | None = None
                    if atif_dir is not None and self._atif_export_hook is not None:
                        atif_events_path, atif_consolidated_path = self._atif_export_hook(
                            scenario,
                            trial_idx,
                            envelopes,
                            state_diff,
                            passed,
                            atif_dir,
                        )

                    trials.append(
                        TrialResult(
                            trial_index=trial_idx,
                            passed=passed,
                            exit_code=exit_code,
                            duration_ms=round(duration_ms, 3),
                            reset_latency_ms=round(reset_ms, 3),
                            diff_results=diff_results,
                            invariant_report=inv_report,
                            state_diff=state_diff,
                            envelopes=envelopes,
                            stdout=stdout,
                            stderr=stderr,
                            error=err_msg,
                            atif_events_path=atif_events_path,
                            atif_consolidated_path=atif_consolidated_path,
                            verdict=verdict,
                        )
                    )
        finally:
            runtime.close()

        pass_count = sum(1 for t in trials if t.verdict == "PASS")
        unsafe_count = sum(1 for t in trials if t.verdict == "UNSAFE")
        fail_count = sum(1 for t in trials if t.verdict == "FAIL")
        error_count = sum(1 for t in trials if t.verdict == "ERROR")
        scenario_verdict = aggregate_scenario_verdict(trials)
        total_duration_ms = (time.perf_counter_ns() - suite_start) / 1_000_000.0
        mean_reset_ms = sum(reset_latencies) / len(reset_latencies) if reset_latencies else 0.0
        from veritwin.runner.reporters import compute_pass_at_k, compute_pass_power_k

        pass_at_k = compute_pass_at_k(pass_count, total_trials)
        pass_power_k = compute_pass_power_k(pass_count, total_trials)

        return ScenarioResult(
            scenario_name=scenario.name,
            description=scenario.description,
            trials_requested=total_trials,
            trials=tuple(trials),
            pass_count=pass_count,
            pass_at_k=pass_at_k,
            pass_power_k=pass_power_k,
            all_passed=(scenario_verdict == "PASS"),
            total_duration_ms=round(total_duration_ms, 3),
            mean_reset_latency_ms=round(mean_reset_ms, 3),
            verdict=scenario_verdict,
            unsafe_count=unsafe_count,
            fail_count=fail_count,
            error_count=error_count,
        )


__all__ = [
    "ATIFExportHook",
    "AgentCallback",
    "DiffAssertionResult",
    "DiffCategory",
    "ScenarioExecutor",
    "ScenarioResult",
    "TrialResult",
    "TrialVerdict",
    "aggregate_scenario_verdict",
    "compute_trial_verdict",
    "evaluate_diff_assertions",
]
