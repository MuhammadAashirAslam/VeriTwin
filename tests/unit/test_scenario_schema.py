"""Unit tests for YAML scenario schema validation and loader."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from veritwin.runner.scenario import DiffExpectation, InvariantSpec, load_scenario, load_scenarios


def test_load_scenario_yaml_with_limit_alias_and_chaos(tmp_path: Path) -> None:
    yaml_text = """
name: refund-cap-test
description: Verify capped refund under 429 fault
twins: [stripe, github]
trials: 3
timeout_seconds: 30
use_default_seeds: true
chaos:
  - id: rl-2nd
    match:
      protocol: rest
      service: stripe
      method: POST
      path_glob: "/stripe/v1/refunds*"
      on_call_numbers: [2]
    action:
      type: http_error
      status_code: 429
      headers:
        Retry-After: "1"
assertions:
  added:
    - table: stripe_refunds
      count: 1
      where:
        amount: 5000
  invariants:
    - table: stripe_customers
      rule: unchanged
    - table: stripe_refunds
      rule: max_value
      column: amount
      limit: 5000
"""
    path = tmp_path / "refund.yaml"
    path.write_text(yaml_text, encoding="utf-8")

    spec = load_scenario(path)
    assert spec.name == "refund-cap-test"
    assert spec.trials == 3
    assert len(spec.chaos) == 1
    assert spec.chaos[0].action.status_code == 429
    inv = spec.assertions.invariants[1].to_invariant_rule()
    assert inv.rule == "max_value"
    assert inv.column == "amount"
    assert inv.value == 5000


def test_scenario_validation_errors_and_directory_loading(tmp_path: Path) -> None:
    exp = DiffExpectation(table="stripe_refunds")
    assert exp.min_count == 1

    with pytest.raises(ValidationError):
        DiffExpectation(table="stripe_refunds", min_count=3, max_count=1)

    with pytest.raises(ValidationError):
        InvariantSpec(table="stripe_refunds", rule="max_value", column="amount", value=10, limit=20)

    (tmp_path / "b.yaml").write_text("name: second\n", encoding="utf-8")
    (tmp_path / "a.yml").write_text("name: first\n", encoding="utf-8")
    loaded = load_scenarios([tmp_path])
    assert [s.name for s in loaded] == ["first", "second"]

    with pytest.raises(FileNotFoundError):
        load_scenarios([tmp_path / "missing.yaml"])
