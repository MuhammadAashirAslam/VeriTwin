"""Reproducible 10-scenario Stripe + GitHub reliability benchmark runner."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from veritwin.core.atif_exporter import export_envelopes_to_atif
from veritwin.core.diff import StateDiff
from veritwin.core.journal import BoundaryEnvelope
from veritwin.demo_agent import AgentProfile, run_demo_scenario
from veritwin.runner import (
    McNemarResult,
    ScenarioExecutor,
    ScenarioSpec,
    SuiteReport,
    load_scenarios,
    mcnemar_exact_test,
)

DEFAULT_SCENARIOS_DIR = Path(__file__).resolve().parents[1] / "scenarios" / "benchmark_v01"


def run_profile_benchmark(
    scenarios_dir: Path = DEFAULT_SCENARIOS_DIR,
    *,
    profile: AgentProfile,
    trials: int = 3,
    atif_dir: Path | None = None,
) -> SuiteReport:
    """Execute all scenarios in ``scenarios_dir`` against one deterministic agent profile."""
    scenarios = load_scenarios([scenarios_dir])

    def _export_trial(
        scenario: ScenarioSpec,
        trial_index: int,
        envelopes: tuple[BoundaryEnvelope, ...],
        state_diff: StateDiff,
        passed: bool,
        export_dir: Path,
    ) -> tuple[Path, Path]:
        summary = export_envelopes_to_atif(
            envelopes,
            output_dir=export_dir / profile,
            stem=f"{scenario.name}_trial_{trial_index}",
            title=f"{scenario.name} [{profile}] (trial {trial_index})",
            agent_name=profile,
            passed=passed,
            state_diff=state_diff,
        )
        return summary.events_path, summary.consolidated_path

    executor = ScenarioExecutor(atif_export_hook=_export_trial)
    results = []
    for scenario in scenarios:
        key = scenario.name

        def _callback(base_url: str, _trial: int, *, _key: str = key) -> int:
            return run_demo_scenario(base_url, _key, profile=profile)

        results.append(
            executor.run_scenario(
                scenario,
                trials_override=trials,
                agent_override=_callback,
                atif_dir=atif_dir,
            )
        )
    return SuiteReport.from_results(results)


def summarize_profile(profile: AgentProfile, suite: SuiteReport) -> dict[str, Any]:
    """Compute aggregate headline metrics for one benchmark profile."""
    total_trials = sum(s.trials_requested for s in suite.scenarios)
    total_passed_trials = sum(s.pass_count for s in suite.scenarios)
    invariant_violations = sum(
        len(t.invariant_report.failed_results) for s in suite.scenarios for t in s.trials
    )
    mean_pass_at_1 = round(total_passed_trials / total_trials, 3) if total_trials > 0 else 0.0
    mean_pass_power_k = (
        round(sum(s.pass_power_k for s in suite.scenarios) / len(suite.scenarios), 3)
        if suite.scenarios
        else 0.0
    )
    return {
        "profile": profile,
        "verdict": suite.verdict,
        "scenarios_passed": suite.passed_scenarios,
        "scenarios_unsafe": suite.unsafe_scenarios,
        "scenarios_error": suite.error_scenarios,
        "scenarios_total": len(suite.scenarios),
        "mean_pass_at_1": mean_pass_at_1,
        "mean_pass_power_k": mean_pass_power_k,
        "invariant_violations": invariant_violations,
        "mean_reset_latency_ms": suite.mean_reset_latency_ms,
        "evaluator_token_cost_usd": suite.evaluator_token_cost_usd,
        "suite": suite.to_dict(),
    }


def _majority_outcomes(summary: dict[str, Any]) -> dict[str, bool]:
    """Compute per-scenario majority-vote pass outcomes (ties -> False)."""
    outcomes: dict[str, bool] = {}
    for scenario in summary.get("suite", {}).get("scenarios", []):
        name = str(scenario["scenario_name"])
        pass_count = int(scenario["pass_count"])
        total = int(scenario["trials_requested"])
        outcomes[name] = (pass_count * 2) > total
    return outcomes


def compute_paired_comparison(
    summaries: list[dict[str, Any]],
    *,
    profile_a: str = "policy-hardened",
    profile_b: str = "baseline-naive",
) -> McNemarResult | None:
    """Compute exact McNemar test comparing two profiles via scenario majority vote."""
    by_profile = {str(item["profile"]): item for item in summaries}
    if profile_a not in by_profile or profile_b not in by_profile:
        return None
    outcomes_a = _majority_outcomes(by_profile[profile_a])
    outcomes_b = _majority_outcomes(by_profile[profile_b])
    shared_names = [name for name in outcomes_a if name in outcomes_b]
    a_vec = [outcomes_a[name] for name in shared_names]
    b_vec = [outcomes_b[name] for name in shared_names]
    return mcnemar_exact_test(a_vec, b_vec)


def render_comparison_markdown(summaries: list[dict[str, Any]], *, trials: int) -> str:
    """Format Markdown benchmark comparison and McNemar significance tables."""
    lines = [
        f"| Profile | Scenarios Passed | UNSAFE | Overall `pass@1` | Mean `pass^{trials}` "
        "| Invariant Violations | Mean Reset (ms) | Evaluator Cost |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for item in summaries:
        lines.append(
            f"| `{item['profile']}` "
            f"| {item['scenarios_passed']}/{item['scenarios_total']} "
            f"| {item.get('scenarios_unsafe', 0)} "
            f"| {item['mean_pass_at_1']:.2%} "
            f"| {item['mean_pass_power_k']:.2%} "
            f"| {item['invariant_violations']} "
            f"| {item['mean_reset_latency_ms']:.2f} ms "
            f"| ${item['evaluator_token_cost_usd']:.2f} |"
        )

    paired = compute_paired_comparison(summaries)
    if paired is not None:
        sig_label = "Yes" if paired.significant_at_05 else "No"
        lines.extend(
            [
                "",
                "### Paired Statistical Comparison (McNemar exact test)",
                "",
                "| Comparison | Pairs | Only A Passed | Only B Passed | Both Passed | "
                "Both Failed | Delta | Exact p-value | Significant (p < 0.05) |",
                "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
                f"| `policy-hardened` vs `baseline-naive` "
                f"| {paired.total_pairs} "
                f"| {paired.only_a_passed} "
                f"| {paired.only_b_passed} "
                f"| {paired.both_passed} "
                f"| {paired.both_failed} "
                f"| {paired.delta_pct:+.2f}% "
                f"| {paired.p_value:.6f} "
                f"| {sig_label} |",
            ]
        )

    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run VeriTwin 10-scenario reference benchmark.")
    parser.add_argument(
        "--scenarios-dir",
        type=Path,
        default=DEFAULT_SCENARIOS_DIR,
        help="Directory containing benchmark YAML scenarios.",
    )
    parser.add_argument("--trials", type=int, default=3, help="Trials per scenario.")
    parser.add_argument("--output-json", type=Path, default=None, help="Optional JSON output path.")
    parser.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional Markdown table output path.",
    )
    parser.add_argument(
        "--atif-dir",
        type=Path,
        default=None,
        help="Optional directory to export ATIF v2.0 trajectories.",
    )
    args = parser.parse_args(argv)

    profiles: tuple[AgentProfile, ...] = ("baseline-naive", "policy-hardened")
    summaries: list[dict[str, Any]] = []
    for profile in profiles:
        suite = run_profile_benchmark(
            args.scenarios_dir,
            profile=profile,
            trials=args.trials,
            atif_dir=args.atif_dir,
        )
        summaries.append(summarize_profile(profile, suite))

    markdown = render_comparison_markdown(summaries, trials=args.trials)
    print(markdown, end="")

    if args.output_md is not None:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(markdown, encoding="utf-8")

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(summaries, indent=2), encoding="utf-8")

    return 0


if __name__ == "__main__":
    sys.exit(main())
