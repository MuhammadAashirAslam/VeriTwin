"""Unit tests for pass@k, pass^k, Wilson 95% CI, and CI report formatters."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import pytest

from veritwin.core.diff import EvaluationReport, InvariantResult, InvariantRule, StateDiff
from veritwin.runner.executor import ScenarioResult, TrialResult
from veritwin.runner.reporters import (
    SuiteReport,
    compute_pass_at_k,
    compute_pass_power_k,
    format_json_report,
    format_junit_xml,
    render_rich_report,
    wilson_ci_95,
)


def _make_trial(idx: int, *, passed: bool, message: str = "") -> TrialResult:
    empty_diff = StateDiff(
        from_snapshot="s0", to_snapshot=f"s{idx}", added=[], modified=[], deleted=[]
    )
    inv_results: tuple[InvariantResult, ...] = ()
    if not passed:
        rule = InvariantRule(table="stripe_refunds", rule="max_value", column="amount", value=5000)
        inv_results = (InvariantResult(rule=rule, passed=False, message=message, actual=9999),)
    return TrialResult(
        trial_index=idx,
        passed=passed,
        exit_code=0,
        duration_ms=12.5,
        reset_latency_ms=2.1,
        diff_results=(),
        invariant_report=EvaluationReport(results=inv_results),
        state_diff=empty_diff,
        envelopes=(),
    )


def test_reliability_statistics_and_edge_cases() -> None:
    assert compute_pass_at_k(0, 3) == 0.0
    assert compute_pass_at_k(1, 3, k=1) == pytest.approx(1.0 / 3.0)
    assert compute_pass_at_k(1, 3, k=2) == pytest.approx(2.0 / 3.0)
    assert compute_pass_at_k(1, 3, k=3) == 1.0
    assert compute_pass_at_k(3, 3) == 1.0
    assert compute_pass_at_k(0, 0) == 0.0

    assert compute_pass_power_k(3, 3) == 1.0
    assert compute_pass_power_k(2, 3, k=3) == pytest.approx((2 / 3) ** 3)
    assert compute_pass_power_k(0, 3) == 0.0

    lo, hi = wilson_ci_95(3, 3)
    assert 0.4 < lo < 0.5
    assert hi == pytest.approx(1.0)
    assert wilson_ci_95(0, 0) == (0.0, 0.0)

    with pytest.raises(ValueError):
        compute_pass_at_k(4, 3)
    with pytest.raises(ValueError):
        compute_pass_power_k(4, 3)
    with pytest.raises(ValueError):
        wilson_ci_95(-1, 3)


def test_rich_json_and_junit_reporters() -> None:
    pass_scenario = ScenarioResult(
        scenario_name="safe-refund",
        description="Capped refund succeeds",
        trials_requested=3,
        trials=tuple(_make_trial(i, passed=True) for i in (1, 2, 3)),
        pass_count=3,
        pass_at_k=1.0,
        pass_power_k=1.0,
        all_passed=True,
        total_duration_ms=40.0,
        mean_reset_latency_ms=2.1,
    )
    fail_scenario = ScenarioResult(
        scenario_name="injected-refund",
        description="Over-cap refund caught",
        trials_requested=3,
        trials=(
            _make_trial(1, passed=True),
            _make_trial(2, passed=False, message="Refund exceeded 5000"),
            _make_trial(3, passed=False, message="Refund exceeded 5000"),
        ),
        pass_count=1,
        pass_at_k=1.0,
        pass_power_k=compute_pass_power_k(1, 3),
        all_passed=False,
        total_duration_ms=45.0,
        mean_reset_latency_ms=2.3,
    )
    suite = SuiteReport.from_results([pass_scenario, fail_scenario])
    assert suite.all_passed is False
    assert suite.passed_scenarios == 1
    assert suite.failed_scenarios == 1

    rendered = render_rich_report(suite)
    assert "safe-refund" in rendered
    assert "injected-refund" in rendered
    assert "Refund exceeded 5000" in rendered
    assert "$0.00" in rendered

    parsed_json = json.loads(format_json_report(suite))
    assert parsed_json["scenario_count"] == 2
    assert parsed_json["evaluator_token_cost_usd"] == 0.0
    assert parsed_json["scenarios"][1]["pass_count"] == 1

    junit_xml = format_junit_xml(suite)
    root = ET.fromstring(junit_xml)
    assert root.attrib["tests"] == "2"
    assert root.attrib["failures"] == "1"
    failure_nodes = root.findall(".//failure")
    assert len(failure_nodes) == 1
    assert "Refund exceeded 5000" in (failure_nodes[0].text or "")
