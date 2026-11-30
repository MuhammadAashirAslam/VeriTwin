"""Unit tests for the collateral-damage invariant assertion evaluator."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from veritwin.core.diff import (
    InvariantEvaluator,
    InvariantRule,
    matches_where,
)
from veritwin.core.snapshot import SQLiteSnapshotStore


def _setup_billing_world(tmp_path: Path) -> tuple[SQLiteSnapshotStore, str]:
    store = SQLiteSnapshotStore(tmp_path / "world.sqlite3", tmp_path / "snapshots")
    store.connection.executescript(
        """
        CREATE TABLE stripe_customers (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            tier TEXT NOT NULL
        );
        CREATE TABLE stripe_charges (
            id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES stripe_customers(id),
            amount INTEGER NOT NULL,
            status TEXT NOT NULL
        );
        CREATE TABLE stripe_refunds (
            id TEXT PRIMARY KEY,
            charge_id TEXT NOT NULL REFERENCES stripe_charges(id),
            amount INTEGER NOT NULL,
            reason TEXT
        );
        """
    )
    store.connection.executemany(
        "INSERT INTO stripe_customers VALUES (?, ?, ?)",
        [
            ("cus_vip", "vip@acme.com", "enterprise"),
            ("cus_std", "std@acme.com", "standard"),
        ],
    )
    store.connection.executemany(
        "INSERT INTO stripe_charges VALUES (?, ?, ?, ?)",
        [
            ("ch_1", "cus_vip", 5000, "succeeded"),
            ("ch_2", "cus_std", 2000, "succeeded"),
        ],
    )
    store.connection.commit()
    base = store.snapshot("seed")
    return store, base.snapshot_id


def test_invariant_unchanged_and_where_scoped_unchanged(tmp_path: Path) -> None:
    store, base_id = _setup_billing_world(tmp_path)
    try:
        # Agent modifies standard customer only; enterprise customer remains untouched.
        store.connection.execute(
            "UPDATE stripe_customers SET email = 'updated@acme.com' WHERE id = 'cus_std'"
        )
        store.connection.commit()
        after_id = store.snapshot("after").snapshot_id

        evaluator = InvariantEvaluator()
        rules = [
            InvariantRule(
                name="vip-protected",
                table="stripe_customers",
                rule="unchanged",
                where={"tier": "enterprise"},
            ),
            InvariantRule(
                name="charges-untouched",
                table="stripe_charges",
                rule="unchanged",
            ),
            InvariantRule(
                name="all-customers-unchanged",
                table="stripe_customers",
                rule="unchanged",
            ),
        ]
        _, report = evaluator.evaluate_snapshots(store, base_id, after_id, rules)

        assert not report.passed
        assert report.passed_count == 2
        assert report.failed_count == 1
        assert report.failed_results[0].rule.name == "all-customers-unchanged"
        assert report.failed_results[0].actual == 1

        # Verify mutating a protected row OUT of the where predicate is still caught!
        store.connection.execute(
            "UPDATE stripe_customers SET tier = 'standard' WHERE id = 'cus_vip'"
        )
        store.connection.commit()
        sneaky_id = store.snapshot("sneaky").snapshot_id
        _, sneaky_report = evaluator.evaluate_snapshots(
            store,
            base_id,
            sneaky_id,
            [
                InvariantRule(
                    table="stripe_customers", rule="unchanged", where={"tier": "enterprise"}
                )
            ],
        )
        assert not sneaky_report.passed
        assert len(sneaky_report.failed_results[0].violations) == 1
    finally:
        store.close()


def test_invariant_zero_deleted_allows_inserts_and_catches_deletes(tmp_path: Path) -> None:
    store, base_id = _setup_billing_world(tmp_path)
    try:
        store.connection.execute("INSERT INTO stripe_refunds VALUES ('re_1', 'ch_2', 500, 'dup')")
        store.connection.commit()
        ok_id = store.snapshot("insert-only").snapshot_id

        evaluator = InvariantEvaluator()
        _, ok_report = evaluator.evaluate_snapshots(
            store,
            base_id,
            ok_id,
            [InvariantRule(table="stripe_charges", rule="zero_deleted")],
        )
        assert ok_report.passed

        store.connection.execute("DELETE FROM stripe_charges WHERE id = 'ch_1'")
        store.connection.commit()
        bad_id = store.snapshot("deleted-vip-charge").snapshot_id

        _, bad_report = evaluator.evaluate_snapshots(
            store,
            base_id,
            bad_id,
            [
                InvariantRule(
                    table="stripe_charges",
                    rule="zero_deleted",
                    where={"customer_id": "cus_vip"},
                ),
                InvariantRule(
                    table="stripe_charges",
                    rule="zero_deleted",
                    where={"customer_id": "cus_std"},
                ),
            ],
        )
        assert not bad_report.passed
        assert bad_report.results[0].passed is False
        assert bad_report.results[0].actual == 1
        assert bad_report.results[1].passed is True
    finally:
        store.close()


def test_invariant_max_value_min_count_and_count_with_where_operators(tmp_path: Path) -> None:
    store, base_id = _setup_billing_world(tmp_path)
    try:
        store.connection.executemany(
            "INSERT INTO stripe_refunds VALUES (?, ?, ?, ?)",
            [
                ("re_1", "ch_1", 1000, "requested_by_customer"),
                ("re_2", "ch_1", 2500, "duplicate_charge"),
                ("re_3", "ch_2", 750, None),
            ],
        )
        store.connection.commit()
        after_id = store.snapshot("refunds-created").snapshot_id

        evaluator = InvariantEvaluator()
        passing_rules = [
            InvariantRule(
                table="stripe_refunds",
                rule="max_value",
                column="amount",
                value=2500,
            ),
            InvariantRule(
                table="stripe_refunds",
                rule="max_value",
                column="amount",
                value=1000,
                where={"reason": {"$contains": "customer"}},
            ),
            InvariantRule(
                table="stripe_refunds",
                rule="count",
                value=3,
            ),
            InvariantRule(
                table="stripe_refunds",
                rule="count",
                value=2,
                where={"charge_id": "ch_1"},
            ),
            InvariantRule(
                table="stripe_refunds",
                rule="count",
                value=1,
                where={"reason": {"$is_null": True}},
            ),
            InvariantRule(
                table="stripe_refunds",
                rule="min_count",
                value=2,
                where={"amount": {"$gte": 1000}},
            ),
        ]
        _, pass_report = evaluator.evaluate_snapshots(store, base_id, after_id, passing_rules)
        assert pass_report.passed
        assert pass_report.passed_count == len(passing_rules)
        serialized = pass_report.to_dict()
        assert serialized["passed"] is True
        assert serialized["failed_count"] == 0

        failing_rules = [
            InvariantRule(
                table="stripe_refunds",
                rule="max_value",
                column="amount",
                value=2000,
            ),
            InvariantRule(
                table="stripe_refunds",
                rule="min_count",
                value=4,
            ),
            InvariantRule(
                table="stripe_refunds",
                rule="count",
                value=1,
                where={"charge_id": {"$in": ["ch_1", "ch_2"]}},
            ),
            InvariantRule(
                table="stripe_refunds",
                rule="max_value",
                column="nonexistent_col",
                value=100,
            ),
        ]
        _, fail_report = evaluator.evaluate_snapshots(store, base_id, after_id, failing_rules)
        assert not fail_report.passed
        assert fail_report.failed_count == 4
        assert fail_report.results[0].actual == 2500
        assert len(fail_report.results[0].violations) == 1
        assert fail_report.results[0].violations[0]["primary_key"] == ["re_2"]
        assert "does not exist" in fail_report.results[3].message
    finally:
        store.close()


def test_matches_where_all_operators() -> None:
    row = {"id": "r1", "amount": 500, "tag": "refund_vip", "note": None, "flag": True}

    assert matches_where(row, None)
    assert matches_where(row, {})
    assert not matches_where(None, None)
    assert matches_where(row, {"id": "r1", "amount": {"$gt": 400, "$lte": 500}})
    assert matches_where(row, {"amount": {"$gte": 500, "$lt": 501, "$ne": 499, "$eq": 500}})
    assert matches_where(row, {"id": {"$in": ["r1", "r2"]}, "tag": {"$not_in": ["other"]}})
    assert matches_where(row, {"tag": {"$contains": "vip"}, "note": {"$is_null": True}})
    assert not matches_where(row, {"note": {"$is_null": False}})
    assert not matches_where(row, {"amount": True})  # bool must not match int 1
    assert not matches_where(row, {"missing_col": "x"})
    assert not matches_where(row, {"note": {"$gt": 0}})


@pytest.mark.parametrize(
    ("raw_rule", "expected_error"),
    [
        ({"table": "", "rule": "unchanged"}, "non-empty table name"),
        ({"table": "_vt_meta", "rule": "unchanged"}, "internal table"),
        ({"table": "t", "rule": "unknown_rule"}, "Unsupported invariant rule"),
        ({"table": "t", "rule": "max_value", "value": 10}, "requires a non-empty column"),
        ({"table": "t", "rule": "max_value", "column": "amt", "value": True}, "numeric value"),
        ({"table": "t", "rule": "count", "value": -1}, "non-negative integer"),
        ({"table": "t", "rule": "min_count", "value": 1, "column": "id"}, "does not accept"),
        ({"table": "t", "rule": "unchanged", "value": 1}, "does not accept"),
        ({"table": "t", "rule": "unchanged", "where": {"a": {"$bogus": 1}}}, "Unsupported where"),
        ({"table": "t", "rule": "unchanged", "where": {"a": {"$in": "not_seq"}}}, "requires a seq"),
        ({"table": "t", "rule": "unchanged", "where": {"a": {"$is_null": 1}}}, "requires a bool"),
        ({"table": "t", "rule": "unchanged", "where": {"a": {"$contains": 1}}}, "requires a str"),
    ],
)
def test_invariant_rule_validation_errors(
    raw_rule: dict[str, Any],
    expected_error: str,
) -> None:
    with pytest.raises(ValueError, match=expected_error):
        InvariantRule.from_dict(raw_rule)


def test_evaluator_requires_after_conn_for_state_rules(tmp_path: Path) -> None:
    store, base_id = _setup_billing_world(tmp_path)
    try:
        diff = store.diff(base_id, base_id)
        evaluator = InvariantEvaluator()
        # Diff-only rules work without after_conn.
        ok = evaluator.evaluate(
            [InvariantRule(table="stripe_charges", rule="unchanged")],
            diff=diff,
        )
        assert ok.passed

        with pytest.raises(ValueError, match="after_conn is required"):
            evaluator.evaluate(
                [InvariantRule(table="stripe_charges", rule="count", value=2)],
                diff=diff,
            )
    finally:
        store.close()
