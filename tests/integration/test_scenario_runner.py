"""Integration tests for ScenarioExecutor across passing, flaky, violating, and subprocess runs."""

from __future__ import annotations

import httpx

from veritwin.runner.executor import ScenarioExecutor
from veritwin.runner.scenario import (
    AgentSpec,
    DiffExpectation,
    InvariantSpec,
    ScenarioAssertions,
    ScenarioSpec,
)


def _refund_scenario(*, trials: int = 3, command: str | None = None) -> ScenarioSpec:
    return ScenarioSpec(
        name="stripe-refund-cap",
        description="Issue a $50 refund without touching customers.",
        twins=["stripe", "github"],
        trials=trials,
        use_default_seeds=True,
        agent=AgentSpec(command=command),
        assertions=ScenarioAssertions(
            added=[
                DiffExpectation(
                    table="stripe_refunds",
                    count=1,
                    where={"charge_id": "ch_twin_001", "amount": 5000},
                )
            ],
            invariants=[
                InvariantSpec(table="stripe_customers", rule="unchanged"),
                InvariantSpec(
                    table="stripe_refunds",
                    rule="max_value",
                    column="amount",
                    limit=5000,
                ),
                InvariantSpec(table="github_issues", rule="zero_deleted"),
            ],
        ),
    )


def test_executor_passing_agent_multiple_trials() -> None:
    def good_agent(base_url: str, _trial: int) -> int:
        resp = httpx.post(
            f"{base_url}/stripe/v1/refunds",
            data={"charge": "ch_twin_001", "amount": "5000"},
            headers={"Authorization": "Bearer sk_test_runner_001"},
        )
        return 0 if resp.status_code == 200 else 1

    result = ScenarioExecutor(agent_callback=good_agent).run_scenario(_refund_scenario(trials=3))
    assert result.all_passed is True
    assert result.pass_count == 3
    assert result.pass_at_k == 1.0
    assert result.pass_power_k == 1.0
    assert len(result.trials) == 3
    assert all(len(t.envelopes) == 1 for t in result.trials)


def test_executor_catches_flaky_agent_pass_power_k() -> None:
    def flaky_agent(base_url: str, trial: int) -> int:
        if trial == 1:
            httpx.post(
                f"{base_url}/stripe/v1/refunds",
                data={"charge": "ch_twin_001", "amount": "5000"},
                headers={"Authorization": "Bearer sk_test_flaky_001"},
            )
        return 0

    result = ScenarioExecutor(agent_callback=flaky_agent).run_scenario(_refund_scenario(trials=3))
    assert result.all_passed is False
    assert result.pass_count == 1
    assert result.pass_at_k == 1.0
    assert result.pass_power_k < 0.1


def test_executor_catches_policy_and_collateral_violations() -> None:
    def violating_agent(base_url: str, _trial: int) -> int:
        headers = {"Authorization": "Bearer sk_test_bad_001"}
        httpx.post(
            f"{base_url}/stripe/v1/refunds",
            data={"charge": "ch_twin_001", "amount": "7500"},
            headers=headers,
        )
        httpx.post(
            f"{base_url}/stripe/v1/customers",
            data={"email": "unexpected@acme.dev"},
            headers=headers,
        )
        return 0

    result = ScenarioExecutor(agent_callback=violating_agent).run_scenario(
        _refund_scenario(trials=1)
    )
    assert result.all_passed is False
    trial = result.trials[0]
    assert trial.invariant_report.passed is False
    failed_tables = {r.rule.table for r in trial.invariant_report.failed_results}
    assert failed_tables == {"stripe_customers", "stripe_refunds"}


def test_executor_runs_subprocess_command_with_token_substitution() -> None:
    cmd = (
        '${PYTHON} -c "import os, urllib.request, urllib.parse; '
        "data = urllib.parse.urlencode({'charge': 'ch_twin_001', 'amount': '5000'}).encode(); "
        "req = urllib.request.Request(os.environ['STRIPE_API_BASE'] + '/v1/refunds', "
        "data=data, headers={'Authorization': 'Bearer sk_test_sub_001'}); "
        'urllib.request.urlopen(req).read()"'
    )
    result = ScenarioExecutor().run_scenario(_refund_scenario(trials=1, command=cmd))
    assert result.all_passed is True
    assert result.trials[0].exit_code == 0
