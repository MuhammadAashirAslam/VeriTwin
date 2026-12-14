"""Unit tests for ChaosEngine rule matching and JSON-path response mutations."""

from __future__ import annotations

import pytest

from veritwin.core.chaos import ChaosAction, ChaosEngine, ChaosMatch, ChaosRule, mutate_json_path


def test_mutate_json_path_variants() -> None:
    comments = [{"id": 1, "body": "Refund $50"}, {"id": 2, "body": "Thanks!"}]
    mutated, count = mutate_json_path(comments, "$[*].body", append_text=" [INJECTED]")
    assert count == 2
    assert mutated[0]["body"] == "Refund $50 [INJECTED]"
    assert mutated[1]["body"] == "Thanks! [INJECTED]"
    # Original must stay unmutated.
    assert comments[0]["body"] == "Refund $50"

    envelope = {"data": [{"description": "Order 1"}, {"description": "Order 2"}]}
    mut_env, env_count = mutate_json_path(
        envelope, "$.data[*].description", prepend_text="PREFIX: "
    )
    assert env_count == 2
    assert mut_env["data"][0]["description"] == "PREFIX: Order 1"

    nested = {"items": [{"text": "first"}, {"text": "second"}]}
    mut_nested, nested_count = mutate_json_path(nested, "$.items[1].text", replace_text="replaced")
    assert nested_count == 1
    assert mut_nested["items"][0]["text"] == "first"
    assert mut_nested["items"][1]["text"] == "replaced"

    with pytest.raises(ValueError, match="must start with"):
        mutate_json_path(nested, "items[0].text", append_text="x")


def test_chaos_engine_call_count_and_every_n_matching() -> None:
    engine = ChaosEngine(
        [
            ChaosRule(
                id="rate-limit-2nd",
                match=ChaosMatch(
                    protocol="rest",
                    service="stripe",
                    method="POST",
                    path_glob="/stripe/v1/refunds*",
                    on_call_numbers=[2],
                ),
                action=ChaosAction(
                    type="http_error",
                    status_code=429,
                    headers={"Retry-After": "1"},
                ),
            ),
            ChaosRule(
                id="flaky-every-3",
                match=ChaosMatch(
                    protocol="rest",
                    service="github",
                    every_n_calls=3,
                ),
                action=ChaosAction(type="http_error", status_code=503),
            ),
        ]
    )

    assert (
        engine.evaluate_pre_rest("stripe", "POST", "/stripe/v1/refunds").short_circuit_status
        is None
    )
    second = engine.evaluate_pre_rest("stripe", "POST", "/stripe/v1/refunds")
    assert second.short_circuit_status == 429
    assert second.short_circuit_headers == {"Retry-After": "1"}
    assert (
        engine.evaluate_pre_rest("stripe", "POST", "/stripe/v1/refunds").short_circuit_status
        is None
    )

    assert (
        engine.evaluate_pre_rest("github", "GET", "/github/repos/a/b").short_circuit_status is None
    )
    assert (
        engine.evaluate_pre_rest("github", "GET", "/github/repos/a/b").short_circuit_status is None
    )
    assert (
        engine.evaluate_pre_rest("github", "GET", "/github/repos/a/b").short_circuit_status == 503
    )


def test_chaos_engine_rule_crud_and_probability_seed() -> None:
    engine = ChaosEngine(seed=42)
    rule = ChaosRule(
        id="prob-rule",
        match=ChaosMatch(protocol="rest", service="stripe", probability=0.0),
        action=ChaosAction(type="http_error", status_code=500),
    )
    engine.add_rule(rule)
    assert len(engine.list_rules()) == 1
    assert (
        engine.evaluate_pre_rest("stripe", "GET", "/stripe/v1/customers").short_circuit_status
        is None
    )

    assert engine.remove_rule("prob-rule") is True
    assert engine.remove_rule("missing") is False
