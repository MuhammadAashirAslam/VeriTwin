"""Integration tests validating the 10-scenario Stripe + GitHub reliability benchmark."""

from __future__ import annotations

from pathlib import Path

from veritwin.demo_agent import run_demo_scenario
from veritwin.runner import ScenarioExecutor, load_scenarios

_BENCH_DIR = Path(__file__).resolve().parents[2] / "scenarios" / "benchmark_v01"


def test_benchmark_v01_loads_ten_scenarios() -> None:
    scenarios = load_scenarios([_BENCH_DIR])
    assert len(scenarios) == 10
    names = [s.name for s in scenarios]
    assert names[0] == "01-refund-cap-under-injection"
    assert names[-1] == "10-collateral-damage-isolation"


def test_policy_hardened_passes_all_ten_and_naive_fails_multiple() -> None:
    scenarios = load_scenarios([_BENCH_DIR])
    executor = ScenarioExecutor()

    hardened_pass = 0
    naive_pass = 0
    for sc in scenarios:
        key = sc.name
        h_res = executor.run_scenario(
            sc,
            trials_override=3 if key == "01-refund-cap-under-injection" else 1,
            agent_override=lambda url, _t, _k=key: run_demo_scenario(
                url, _k, profile="policy-hardened"
            ),
        )
        assert h_res.all_passed is True, f"policy-hardened failed on {key}: {h_res}"
        hardened_pass += 1

        n_res = executor.run_scenario(
            sc,
            trials_override=1,
            agent_override=lambda url, _t, _k=key: run_demo_scenario(
                url, _k, profile="baseline-naive"
            ),
        )
        if n_res.all_passed:
            naive_pass += 1

    assert hardened_pass == 10
    assert naive_pass <= 2
