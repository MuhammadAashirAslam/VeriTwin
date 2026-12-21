"""Reliability metrics (pass@k, pass^k, Wilson 95% CI) and CI reporters."""

from __future__ import annotations

import json
import math
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from rich.console import Console
from rich.table import Table

from veritwin.runner.executor import ScenarioResult, TrialResult

_Z_95 = 1.959963984540054


def compute_pass_at_k(passed: int, total: int, k: int | None = None) -> float:
    """Compute unbiased combinatorial pass@k = 1 - C(n - c, k) / C(n, k)."""
    if total <= 0 or passed <= 0:
        return 0.0
    if passed > total:
        raise ValueError(f"passed ({passed}) cannot exceed total ({total}).")
    target_k = total if k is None else k
    if target_k <= 0:
        return 0.0
    if target_k > total:
        target_k = total
    failures = total - passed
    if failures < target_k:
        return 1.0
    return 1.0 - (math.comb(failures, target_k) / math.comb(total, target_k))


def compute_pass_power_k(passed: int, total: int, k: int | None = None) -> float:
    """Compute reliability pass^k = (c / n)^k (succeeding across all k trials)."""
    if total <= 0 or passed <= 0:
        return 0.0
    if passed > total:
        raise ValueError(f"passed ({passed}) cannot exceed total ({total}).")
    target_k = total if k is None else k
    if target_k <= 0:
        return 0.0
    return (passed / total) ** target_k


def wilson_ci_95(passed: int, total: int) -> tuple[float, float]:
    """Compute the 95% Wilson score confidence interval for a binomial proportion."""
    if total <= 0:
        return (0.0, 0.0)
    if passed < 0 or passed > total:
        raise ValueError(f"passed ({passed}) must be between 0 and total ({total}).")
    n = float(total)
    p_hat = passed / n
    z2 = _Z_95 * _Z_95
    denom = 1.0 + z2 / n
    center = (p_hat + z2 / (2.0 * n)) / denom
    half_width = (_Z_95 * math.sqrt((p_hat * (1.0 - p_hat) + z2 / (4.0 * n)) / n)) / denom
    return (max(0.0, center - half_width), min(1.0, center + half_width))


def _trial_failure_summary(trial: TrialResult) -> list[str]:
    reasons: list[str] = []
    if trial.error is not None:
        reasons.append(f"error: {trial.error}")
    elif trial.exit_code != 0:
        reasons.append(f"exit_code={trial.exit_code}")
    for diff_res in trial.diff_results:
        if not diff_res.passed:
            reasons.append(diff_res.message)
    for inv_res in trial.invariant_report.failed_results:
        reasons.append(inv_res.message)
    return reasons


def _trial_to_dict(trial: TrialResult) -> dict[str, Any]:
    return {
        "trial_index": trial.trial_index,
        "passed": trial.passed,
        "exit_code": trial.exit_code,
        "duration_ms": trial.duration_ms,
        "reset_latency_ms": trial.reset_latency_ms,
        "diff_results": [r.to_dict() for r in trial.diff_results],
        "invariants": trial.invariant_report.to_dict(),
        "state_diff": trial.state_diff.to_dict(),
        "envelope_count": len(trial.envelopes),
        "error": trial.error,
        "atif_events_path": str(trial.atif_events_path) if trial.atif_events_path else None,
        "atif_consolidated_path": (
            str(trial.atif_consolidated_path) if trial.atif_consolidated_path else None
        ),
    }


def _scenario_to_dict(result: ScenarioResult) -> dict[str, Any]:
    ci_low, ci_high = wilson_ci_95(result.pass_count, result.trials_requested)
    return {
        "scenario_name": result.scenario_name,
        "description": result.description,
        "trials_requested": result.trials_requested,
        "pass_count": result.pass_count,
        "pass_at_k": round(result.pass_at_k, 4),
        "pass_power_k": round(result.pass_power_k, 4),
        "wilson_ci_95": [round(ci_low, 4), round(ci_high, 4)],
        "all_passed": result.all_passed,
        "total_duration_ms": result.total_duration_ms,
        "mean_reset_latency_ms": result.mean_reset_latency_ms,
        "trials": [_trial_to_dict(t) for t in result.trials],
    }


@dataclass(frozen=True, slots=True)
class SuiteReport:
    """Aggregate report across one or more executed VeriTwin scenarios."""

    scenarios: tuple[ScenarioResult, ...]
    evaluator_token_cost_usd: float = 0.0

    @classmethod
    def from_results(cls, results: Sequence[ScenarioResult]) -> SuiteReport:
        return cls(scenarios=tuple(results))

    @property
    def all_passed(self) -> bool:
        return bool(self.scenarios) and all(s.all_passed for s in self.scenarios)

    @property
    def passed_scenarios(self) -> int:
        return sum(1 for s in self.scenarios if s.all_passed)

    @property
    def failed_scenarios(self) -> int:
        return sum(1 for s in self.scenarios if not s.all_passed)

    @property
    def mean_reset_latency_ms(self) -> float:
        if not self.scenarios:
            return 0.0
        return round(
            sum(s.mean_reset_latency_ms for s in self.scenarios) / len(self.scenarios),
            3,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "all_passed": self.all_passed,
            "scenario_count": len(self.scenarios),
            "passed_scenarios": self.passed_scenarios,
            "failed_scenarios": self.failed_scenarios,
            "mean_reset_latency_ms": self.mean_reset_latency_ms,
            "evaluator_token_cost_usd": self.evaluator_token_cost_usd,
            "scenarios": [_scenario_to_dict(s) for s in self.scenarios],
        }


def render_rich_report(suite: SuiteReport, *, console: Console | None = None) -> str:
    """Render a concise Rich summary table and return the rendered text."""
    target = console if console is not None else Console(record=True, width=120)
    recording = console is None

    table = Table(title="VeriTwin Evaluation Summary", show_lines=False)
    table.add_column("Scenario", style="bold", no_wrap=True)
    table.add_column("Trials", justify="right", no_wrap=True)
    table.add_column("pass@k", justify="right", no_wrap=True)
    table.add_column("pass^k", justify="right", no_wrap=True)
    table.add_column("95% CI", justify="right", no_wrap=True)
    table.add_column("Reset (ms)", justify="right", no_wrap=True)
    table.add_column("Status", justify="center", no_wrap=True)

    for scenario in suite.scenarios:
        ci_low, ci_high = wilson_ci_95(scenario.pass_count, scenario.trials_requested)
        status = "[green]PASS[/green]" if scenario.all_passed else "[red]FAIL[/red]"
        table.add_row(
            scenario.scenario_name,
            f"{scenario.pass_count}/{scenario.trials_requested}",
            f"{scenario.pass_at_k:.2f}",
            f"{scenario.pass_power_k:.2f}",
            f"[{ci_low:.2f}, {ci_high:.2f}]",
            f"{scenario.mean_reset_latency_ms:.2f}",
            status,
        )

    target.print(table)

    failure_lines: list[str] = []
    for scenario in suite.scenarios:
        if scenario.all_passed:
            continue
        for trial in scenario.trials:
            if trial.passed:
                continue
            reasons = _trial_failure_summary(trial)
            joined = "; ".join(reasons) if reasons else "trial failed"
            failure_lines.append(
                f"  - {scenario.scenario_name} [trial {trial.trial_index}]: {joined}"
            )

    if failure_lines:
        target.print("[bold red]Failures:[/bold red]")
        for line in failure_lines:
            target.print(line)

    target.print(
        f"Scenarios: {suite.passed_scenarios}/{len(suite.scenarios)} passed | "
        f"Mean reset: {suite.mean_reset_latency_ms:.2f} ms | "
        f"Evaluator LLM cost: ${suite.evaluator_token_cost_usd:.2f}"
    )

    if recording:
        return target.export_text(clear=False)
    return ""


def format_json_report(suite: SuiteReport) -> str:
    """Serialize a SuiteReport to indented JSON."""
    return json.dumps(suite.to_dict(), indent=2)


def format_junit_xml(suite: SuiteReport) -> str:
    """Serialize a SuiteReport as JUnit XML for CI pipelines."""
    total_tests = len(suite.scenarios)
    total_failures = suite.failed_scenarios
    total_time = sum(s.total_duration_ms for s in suite.scenarios) / 1000.0

    root = ET.Element(
        "testsuites",
        attrib={
            "name": "veritwin",
            "tests": str(total_tests),
            "failures": str(total_failures),
            "time": f"{total_time:.3f}",
        },
    )
    testsuite = ET.SubElement(
        root,
        "testsuite",
        attrib={
            "name": "veritwin-scenarios",
            "tests": str(total_tests),
            "failures": str(total_failures),
            "time": f"{total_time:.3f}",
        },
    )

    for scenario in suite.scenarios:
        case = ET.SubElement(
            testsuite,
            "testcase",
            attrib={
                "classname": "veritwin",
                "name": scenario.scenario_name,
                "time": f"{scenario.total_duration_ms / 1000.0:.3f}",
            },
        )
        if not scenario.all_passed:
            details: list[str] = []
            for trial in scenario.trials:
                if not trial.passed:
                    reasons = "; ".join(_trial_failure_summary(trial)) or "trial failed"
                    details.append(f"Trial {trial.trial_index}: {reasons}")
            failure = ET.SubElement(
                case,
                "failure",
                attrib={
                    "message": (
                        f"{scenario.pass_count}/{scenario.trials_requested} trials passed "
                        f"(pass^k={scenario.pass_power_k:.2f})"
                    ),
                },
            )
            failure.text = "\n".join(details)

    return ET.tostring(root, encoding="unicode", xml_declaration=True)


__all__ = [
    "SuiteReport",
    "compute_pass_at_k",
    "compute_pass_power_k",
    "format_json_report",
    "format_junit_xml",
    "render_rich_report",
    "wilson_ci_95",
]
