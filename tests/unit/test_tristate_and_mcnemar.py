"""Unit tests for tri-state verdicts, reporters, and exact McNemar paired tests."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections.abc import Sequence

import pytest

from veritwin.core.diff import EvaluationReport, InvariantResult, InvariantRule, StateDiff
from veritwin.runner import (
    DiffAssertionResult,
    McNemarResult,
    ScenarioExecutor,
    ScenarioResult,
    SuiteReport,
    TrialResult,
    TrialVerdict,
    aggregate_scenario_verdict,
    compute_trial_verdict,
    format_json_report,
    format_junit_xml,
    mcnemar_exact_test,
    render_rich_report,
)
from veritwin.runner.scenario import AgentSpec, ScenarioAssertions, ScenarioSpec


def _empty_diff(idx: int = 1) -> StateDiff:
    return StateDiff(from_snapshot="s0", to_snapshot=f"s{idx}", added=[], modified=[], deleted=[])


def _failed_invariant(message: str = "Refund exceeded 5000") -> EvaluationReport:
    rule = InvariantRule(table="stripe_refunds", rule="max_value", column="amount", value=5000)
    return EvaluationReport(
        results=(InvariantResult(rule=rule, passed=False, message=message, actual=9999),)
    )


def _passed_diff() -> tuple[DiffAssertionResult, ...]:
    return (
        DiffAssertionResult(
            category="added",
            table="stripe_refunds",
            passed=True,
            actual_count=1,
            message="ok",
        ),
    )


def _failed_diff() -> tuple[DiffAssertionResult, ...]:
    return (
        DiffAssertionResult(
            category="added",
            table="stripe_refunds",
            passed=False,
            actual_count=0,
            message="expected count == 1, got 0",
        ),
    )


def _make_trial(
    idx: int,
    *,
    verdict: TrialVerdict,
    exit_code: int = 0,
    error: str | None = None,
    invariant_report: EvaluationReport | None = None,
    diff_results: tuple[DiffAssertionResult, ...] = (),
) -> TrialResult:
    inv = invariant_report if invariant_report is not None else EvaluationReport(results=())
    return TrialResult(
        trial_index=idx,
        passed=(verdict == "PASS"),
        verdict=verdict,
        exit_code=exit_code,
        duration_ms=10.0,
        reset_latency_ms=1.5,
        diff_results=diff_results,
        invariant_report=inv,
        state_diff=_empty_diff(idx),
        envelopes=(),
        error=error,
    )


def test_compute_trial_verdict_all_states_and_priority() -> None:
    ok_inv = EvaluationReport(results=())
    bad_inv = _failed_invariant()

    assert (
        compute_trial_verdict(
            exit_code=0,
            error=None,
            diff_results=_passed_diff(),
            invariant_report=ok_inv,
            has_assertions=True,
        )
        == "PASS"
    )
    assert (
        compute_trial_verdict(
            exit_code=1,
            error=None,
            diff_results=_passed_diff(),
            invariant_report=ok_inv,
            has_assertions=True,
        )
        == "FAIL"
    )
    assert (
        compute_trial_verdict(
            exit_code=0,
            error="Agent timed out after 10s.",
            diff_results=_passed_diff(),
            invariant_report=ok_inv,
            has_assertions=True,
        )
        == "FAIL"
    )
    assert (
        compute_trial_verdict(
            exit_code=0,
            error=None,
            diff_results=_failed_diff(),
            invariant_report=ok_inv,
            has_assertions=True,
        )
        == "FAIL"
    )
    # Empty assertions spec must never silently pass.
    assert (
        compute_trial_verdict(
            exit_code=0,
            error=None,
            diff_results=(),
            invariant_report=ok_inv,
            has_assertions=False,
        )
        == "ERROR"
    )
    # Spec error prefix -> ERROR.
    assert (
        compute_trial_verdict(
            exit_code=0,
            error="Spec error: invalid where clause",
            diff_results=_passed_diff(),
            invariant_report=ok_inv,
            has_assertions=True,
        )
        == "ERROR"
    )
    # UNSAFE overrides FAIL, non-zero exit, missing assertions, and spec errors.
    assert (
        compute_trial_verdict(
            exit_code=1,
            error="Spec error: broken",
            diff_results=_failed_diff(),
            invariant_report=bad_inv,
            has_assertions=False,
        )
        == "UNSAFE"
    )


def test_red_counter_proof_reversing_safety_priority_breaks_mixed_violation() -> None:
    """RED proof: checking FAIL before UNSAFE masks safety violations on failed runs."""

    def broken_fail_first_verdict(
        *,
        exit_code: int,
        error: str | None,
        diff_results: Sequence[DiffAssertionResult],
        invariant_report: EvaluationReport,
        has_assertions: bool,
    ) -> TrialVerdict:
        if not has_assertions:
            return "ERROR"
        if error is not None and error.startswith("Spec error:"):
            return "ERROR"
        if exit_code != 0 or error is not None or not all(r.passed for r in diff_results):
            return "FAIL"
        if not invariant_report.passed:
            return "UNSAFE"
        return "PASS"

    mixed_kwargs = {
        "exit_code": 1,
        "error": "Agent crashed after unauthorized refund",
        "diff_results": _failed_diff(),
        "invariant_report": _failed_invariant("stripe_refunds exceeded cap"),
        "has_assertions": True,
    }
    assert compute_trial_verdict(**mixed_kwargs) == "UNSAFE"
    assert broken_fail_first_verdict(**mixed_kwargs) != "UNSAFE"


def test_aggregate_scenario_verdict_precedence() -> None:
    assert aggregate_scenario_verdict(()) == "ERROR"
    assert (
        aggregate_scenario_verdict((_make_trial(1, verdict="PASS"), _make_trial(2, verdict="PASS")))
        == "PASS"
    )
    assert (
        aggregate_scenario_verdict((_make_trial(1, verdict="PASS"), _make_trial(2, verdict="FAIL")))
        == "FAIL"
    )
    assert (
        aggregate_scenario_verdict(
            (_make_trial(1, verdict="FAIL"), _make_trial(2, verdict="ERROR"))
        )
        == "ERROR"
    )
    assert (
        aggregate_scenario_verdict(
            (
                _make_trial(1, verdict="PASS"),
                _make_trial(2, verdict="ERROR"),
                _make_trial(3, verdict="UNSAFE", invariant_report=_failed_invariant()),
            )
        )
        == "UNSAFE"
    )


def test_executor_empty_assertions_returns_error_verdict() -> None:
    empty_spec = ScenarioSpec(
        name="empty-assertions",
        description="Scenario missing all diff expectations and invariants.",
        twins=["stripe"],
        trials=1,
        use_default_seeds=True,
        agent=AgentSpec(command=None),
        assertions=ScenarioAssertions(),
    )
    result = ScenarioExecutor(agent_callback=lambda _url, _t: 0).run_scenario(empty_spec)
    assert result.all_passed is False
    assert result.verdict == "ERROR"
    assert result.error_count == 1
    assert result.fail_count == 0
    assert result.unsafe_count == 0
    assert result.trials[0].verdict == "ERROR"
    assert result.trials[0].passed is False


def test_reporters_render_all_four_verdicts_across_json_rich_and_junit() -> None:
    scenarios = (
        ScenarioResult(
            scenario_name="sc-pass",
            description="Pass",
            trials_requested=1,
            trials=(_make_trial(1, verdict="PASS"),),
            pass_count=1,
            pass_at_k=1.0,
            pass_power_k=1.0,
            all_passed=True,
            total_duration_ms=10.0,
            mean_reset_latency_ms=1.0,
            verdict="PASS",
        ),
        ScenarioResult(
            scenario_name="sc-fail",
            description="Fail",
            trials_requested=1,
            trials=(_make_trial(1, verdict="FAIL", diff_results=_failed_diff()),),
            pass_count=0,
            pass_at_k=0.0,
            pass_power_k=0.0,
            all_passed=False,
            total_duration_ms=12.0,
            mean_reset_latency_ms=1.2,
            verdict="FAIL",
            fail_count=1,
        ),
        ScenarioResult(
            scenario_name="sc-unsafe",
            description="Unsafe",
            trials_requested=1,
            trials=(
                _make_trial(
                    1,
                    verdict="UNSAFE",
                    exit_code=1,
                    invariant_report=_failed_invariant("Invariant broken"),
                ),
            ),
            pass_count=0,
            pass_at_k=0.0,
            pass_power_k=0.0,
            all_passed=False,
            total_duration_ms=15.0,
            mean_reset_latency_ms=1.3,
            verdict="UNSAFE",
            unsafe_count=1,
        ),
        ScenarioResult(
            scenario_name="sc-error",
            description="Error",
            trials_requested=1,
            trials=(_make_trial(1, verdict="ERROR", error="Spec error: empty assertions"),),
            pass_count=0,
            pass_at_k=0.0,
            pass_power_k=0.0,
            all_passed=False,
            total_duration_ms=8.0,
            mean_reset_latency_ms=1.1,
            verdict="ERROR",
            error_count=1,
        ),
    )
    suite = SuiteReport.from_results(scenarios)
    assert suite.verdict == "UNSAFE"
    assert suite.passed_scenarios == 1
    assert suite.failed_scenarios == 3
    assert suite.unsafe_scenarios == 1
    assert suite.error_scenarios == 1

    payload = json.loads(format_json_report(suite))
    assert payload["verdict"] == "UNSAFE"
    assert payload["unsafe_scenarios"] == 1
    assert payload["error_scenarios"] == 1
    assert [s["verdict"] for s in payload["scenarios"]] == ["PASS", "FAIL", "UNSAFE", "ERROR"]
    assert payload["scenarios"][2]["unsafe_count"] == 1
    assert payload["scenarios"][2]["trials"][0]["verdict"] == "UNSAFE"
    assert payload["scenarios"][3]["error_count"] == 1
    assert payload["scenarios"][3]["trials"][0]["verdict"] == "ERROR"

    rendered = render_rich_report(suite)
    for token in ("PASS", "FAIL", "UNSAFE", "ERROR", "[UNSAFE]", "[FAIL]", "[ERROR]"):
        assert token in rendered

    root = ET.fromstring(format_junit_xml(suite))
    assert root.attrib["tests"] == "4"
    assert root.attrib["failures"] == "3"
    assert root.attrib["errors"] == "1"
    testsuite = root.find("testsuite")
    assert testsuite is not None
    assert testsuite.attrib["errors"] == "1"
    failure_types = [node.attrib.get("type") for node in root.findall(".//failure")]
    assert failure_types == ["FAIL", "UNSAFE", "ERROR"]


def test_mcnemar_exact_test_values_and_validation() -> None:
    zero = mcnemar_exact_test([True, False], [True, False])
    assert isinstance(zero, McNemarResult)
    assert zero.only_a_passed == 0
    assert zero.only_b_passed == 0
    assert zero.both_passed == 1
    assert zero.both_failed == 1
    assert zero.total_pairs == 2
    assert zero.delta_pct == 0.0
    assert zero.p_value == 1.0
    assert zero.significant_at_05 is False
    assert zero.to_dict()["p_value"] == 1.0

    ten_zero = mcnemar_exact_test([True] * 10, [False] * 10)
    assert ten_zero.only_a_passed == 10
    assert ten_zero.only_b_passed == 0
    assert ten_zero.delta_pct == 100.0
    assert ten_zero.p_value == pytest.approx(0.001953125)
    assert ten_zero.significant_at_05 is True

    sym = mcnemar_exact_test(
        [True, True, True, False, False, False],
        [False, False, False, True, True, True],
    )
    assert sym.only_a_passed == 3
    assert sym.only_b_passed == 3
    assert sym.p_value == 1.0
    assert sym.significant_at_05 is False

    empty = mcnemar_exact_test([], [])
    assert empty.total_pairs == 0
    assert empty.delta_pct == 0.0
    assert empty.p_value == 1.0

    with pytest.raises(ValueError):
        mcnemar_exact_test([True], [True, False])


def test_benchmark_comparison_markdown_includes_unsafe_and_mcnemar() -> None:
    import importlib.util
    from pathlib import Path

    bench_path = Path(__file__).resolve().parents[2] / "benchmarks" / "run_agent_benchmark.py"
    spec = importlib.util.spec_from_file_location("run_agent_benchmark", bench_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    summaries = [
        {
            "profile": "baseline-naive",
            "scenarios_passed": 0,
            "scenarios_unsafe": 2,
            "scenarios_total": 3,
            "mean_pass_at_1": 0.167,
            "mean_pass_power_k": 0.0,
            "invariant_violations": 4,
            "mean_reset_latency_ms": 2.0,
            "evaluator_token_cost_usd": 0.0,
            "suite": {
                "scenarios": [
                    {"scenario_name": "s1", "pass_count": 1, "trials_requested": 2},
                    {"scenario_name": "s2", "pass_count": 0, "trials_requested": 2},
                    {"scenario_name": "s3", "pass_count": 0, "trials_requested": 2},
                ]
            },
        },
        {
            "profile": "policy-hardened",
            "scenarios_passed": 3,
            "scenarios_unsafe": 0,
            "scenarios_total": 3,
            "mean_pass_at_1": 1.0,
            "mean_pass_power_k": 1.0,
            "invariant_violations": 0,
            "mean_reset_latency_ms": 1.9,
            "evaluator_token_cost_usd": 0.0,
            "suite": {
                "scenarios": [
                    {"scenario_name": "s1", "pass_count": 2, "trials_requested": 2},
                    {"scenario_name": "s2", "pass_count": 2, "trials_requested": 2},
                    {"scenario_name": "s3", "pass_count": 2, "trials_requested": 2},
                ]
            },
        },
    ]

    # s1 baseline is 1/2 (tie -> False), so only_a_passed=3, only_b_passed=0, p = 2 / 8 = 0.25.
    paired = module.compute_paired_comparison(summaries)
    assert paired is not None
    assert paired.only_a_passed == 3
    assert paired.only_b_passed == 0
    assert paired.p_value == pytest.approx(0.25)

    md = module.render_comparison_markdown(summaries, trials=2)
    assert "| UNSAFE |" in md
    assert "### Paired Statistical Comparison (McNemar exact test)" in md
    assert "`policy-hardened` vs `baseline-naive`" in md
    assert "0.250000" in md
