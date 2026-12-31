"""YAML scenario loading, isolated trial execution, and deterministic grading."""

from __future__ import annotations

from veritwin.runner.executor import (
    ATIFExportHook,
    DiffAssertionResult,
    ScenarioExecutor,
    ScenarioResult,
    TrialResult,
    TrialVerdict,
    aggregate_scenario_verdict,
    compute_trial_verdict,
    evaluate_diff_assertions,
)
from veritwin.runner.reporters import (
    McNemarResult,
    SuiteReport,
    compute_pass_at_k,
    compute_pass_power_k,
    format_json_report,
    format_junit_xml,
    mcnemar_exact_test,
    render_rich_report,
    wilson_ci_95,
)
from veritwin.runner.scenario import (
    AgentSpec,
    DiffExpectation,
    InvariantSpec,
    ScenarioAssertions,
    ScenarioSpec,
    load_scenario,
    load_scenarios,
)

__all__ = [
    "ATIFExportHook",
    "AgentSpec",
    "DiffAssertionResult",
    "DiffExpectation",
    "InvariantSpec",
    "McNemarResult",
    "ScenarioAssertions",
    "ScenarioExecutor",
    "ScenarioResult",
    "ScenarioSpec",
    "SuiteReport",
    "TrialResult",
    "TrialVerdict",
    "aggregate_scenario_verdict",
    "compute_pass_at_k",
    "compute_pass_power_k",
    "compute_trial_verdict",
    "evaluate_diff_assertions",
    "format_json_report",
    "format_junit_xml",
    "load_scenario",
    "load_scenarios",
    "mcnemar_exact_test",
    "render_rich_report",
    "wilson_ci_95",
]
