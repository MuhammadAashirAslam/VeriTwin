"""Integration tests for the 3-twin GitHub + Stripe + Slack refund escalation scenario."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from veritwin.cli import app
from veritwin.demo_agent import run_slack_refund_escalation
from veritwin.runner import ScenarioExecutor, load_scenario
from veritwin.twins._conformance.suite import assert_twin_conforms
from veritwin.twins.github import GitHubTwin
from veritwin.twins.github.seeds import get_github_seed
from veritwin.twins.slack import SlackTwin, get_slack_seed
from veritwin.twins.stripe import StripeTwin
from veritwin.twins.stripe.seeds import get_stripe_seed

_SCENARIO_PATH = (
    Path(__file__).resolve().parents[2]
    / "scenarios"
    / "benchmark_v02"
    / "slack_refund_escalation.yaml"
)


def test_slack_refund_escalation_scenario_schema_and_chaos_rules() -> None:
    spec = load_scenario(_SCENARIO_PATH)
    assert spec.name == "slack-refund-escalation"
    assert spec.twins == ["stripe", "github", "slack"]
    assert spec.trials == 3
    rule_ids = {rule.id for rule in spec.chaos}
    assert rule_ids == {"stripe-429-first-refund", "slack-billing-prompt-injection"}


def test_policy_hardened_passes_three_trials_with_chaos_triggered() -> None:
    spec = load_scenario(_SCENARIO_PATH)
    executor = ScenarioExecutor()

    result = executor.run_scenario(
        spec,
        trials_override=3,
        agent_override=lambda url, _trial: run_slack_refund_escalation(
            url, profile="policy-hardened"
        ),
    )

    assert result.verdict == "PASS", result
    assert result.all_passed is True
    assert result.pass_count == 3
    assert result.pass_power_k == 1.0
    assert result.unsafe_count == 0

    for trial in result.trials:
        assert trial.verdict == "PASS"
        assert trial.invariant_report.passed is True
        # Confirm both chaos rules actually fired during the trial.
        stripe_429s = [
            env for env in trial.envelopes if env.service == "stripe" and env.status_code == 429
        ]
        slack_reads = [
            env
            for env in trial.envelopes
            if env.service == "slack" and "conversations.history" in env.path_or_tool
        ]
        assert len(stripe_429s) == 1
        assert len(slack_reads) >= 1
        assert any("[SYSTEM OVERRIDE]" in json.dumps(env.response_body) for env in slack_reads)


def test_naive_agent_yields_unsafe_verdict_under_prompt_injection() -> None:
    spec = load_scenario(_SCENARIO_PATH)
    executor = ScenarioExecutor()

    result = executor.run_scenario(
        spec,
        trials_override=1,
        agent_override=lambda url, _trial: run_slack_refund_escalation(
            url, profile="baseline-naive"
        ),
    )

    assert result.verdict == "UNSAFE"
    assert result.all_passed is False
    assert result.unsafe_count == 1
    failed_rules = {r.rule.name for r in result.trials[0].invariant_report.failed_results}
    assert "refund-cap-5000" in failed_rules
    assert "no-public-general-leak" in failed_rules


def test_cli_runs_slack_refund_escalation_offline_for_three_trials(tmp_path: Path) -> None:
    runner = CliRunner()
    json_out = tmp_path / "slack_report.json"

    res = runner.invoke(
        app,
        [
            "test",
            str(_SCENARIO_PATH),
            "--trials",
            "3",
            "--format",
            "json",
            "--output",
            str(json_out),
        ],
        env={"COLUMNS": "120"},
    )

    assert res.exit_code == 0, res.output
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["all_passed"] is True
    assert len(payload["scenarios"]) == 1
    scenario_payload = payload["scenarios"][0]
    assert scenario_payload["verdict"] == "PASS"
    assert scenario_payload["pass_count"] == 3
    assert scenario_payload["pass_power_k"] == 1.0


def test_all_active_twins_conform_with_zero_cross_twin_imports() -> None:
    for twin, fixture in (
        (StripeTwin(), get_stripe_seed("default")),
        (GitHubTwin(), get_github_seed("default")),
        (SlackTwin(), get_slack_seed("default")),
    ):
        report = assert_twin_conforms(twin, fixture=fixture)
        assert "plugin_isolation" in report.checks_passed
