"""Row-level SQLite state diff engine and collateral-damage invariant evaluator."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

from veritwin.core.contracts import INTERNAL_TABLE_PREFIX, SQLITE_INTERNAL_PREFIX

if TYPE_CHECKING:
    from veritwin.core.snapshot import SQLiteSnapshotStore

type InvariantRuleType = Literal["unchanged", "zero_deleted", "max_value", "min_count", "count"]

_VALID_RULES: frozenset[str] = frozenset(
    {"unchanged", "zero_deleted", "max_value", "min_count", "count"}
)
_WHERE_OPERATORS: frozenset[str] = frozenset(
    {"$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$not_in", "$contains", "$is_null"}
)


@dataclass(frozen=True, slots=True)
class RowChange:
    """Single row insertion, modification, or deletion within a SQLite table."""

    table: str
    primary_key: tuple[Any, ...]
    before: dict[str, Any] | None
    after: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class StateDiff:
    """Deterministic row-level diff between two SQLite snapshots."""

    from_snapshot: str
    to_snapshot: str
    added: list[RowChange]
    modified: list[RowChange]
    deleted: list[RowChange]

    @property
    def is_empty(self) -> bool:
        """Return True when no rows were added, modified, or deleted."""
        return not (self.added or self.modified or self.deleted)

    @property
    def total_changes(self) -> int:
        """Total count of row-level changes across all categories."""
        return len(self.added) + len(self.modified) + len(self.deleted)

    @property
    def tables_changed(self) -> tuple[str, ...]:
        """Sorted tuple of table names that experienced at least one row change."""
        names = {
            change.table for group in (self.added, self.modified, self.deleted) for change in group
        }
        return tuple(sorted(names))

    def for_table(self, table: str) -> StateDiff:
        """Return a filtered StateDiff containing only changes for the given table."""
        return StateDiff(
            from_snapshot=self.from_snapshot,
            to_snapshot=self.to_snapshot,
            added=[c for c in self.added if c.table == table],
            modified=[c for c in self.modified if c.table == table],
            deleted=[c for c in self.deleted if c.table == table],
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert this StateDiff into a plain JSON-serializable dictionary."""
        return {
            "from_snapshot": self.from_snapshot,
            "to_snapshot": self.to_snapshot,
            "added": [_row_change_to_dict(c) for c in self.added],
            "modified": [_row_change_to_dict(c) for c in self.modified],
            "deleted": [_row_change_to_dict(c) for c in self.deleted],
        }


class DiffEngine(Protocol):
    """Protocol for computing row-level diffs between two SQLite database connections."""

    def diff_connections(
        self,
        before_conn: sqlite3.Connection,
        after_conn: sqlite3.Connection,
        *,
        from_snapshot: str = "",
        to_snapshot: str = "",
        tables: Sequence[str] | None = None,
    ) -> StateDiff: ...


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _is_internal_table(name: str) -> bool:
    lower = name.lower()
    return lower.startswith(INTERNAL_TABLE_PREFIX) or lower.startswith(SQLITE_INTERNAL_PREFIX)


def _list_twin_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    return {str(row[0]) for row in rows if not _is_internal_table(str(row[0]))}


def _table_columns(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
    rows = conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
    return tuple(str(row[1]) for row in rows)


def _primary_key_columns(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
    """Return ordered primary-key column names for a table (supports composite PKs)."""
    pragma_rows = conn.execute(f"PRAGMA table_info({_quote_ident(table)})").fetchall()
    pk_cols: list[tuple[int, str]] = []
    for row in pragma_rows:
        pk_index = int(row[5])
        if pk_index > 0:
            pk_cols.append((pk_index, str(row[1])))
    pk_cols.sort(key=lambda item: item[0])
    return tuple(col for _, col in pk_cols)


def _load_table_rows(
    conn: sqlite3.Connection,
    table: str,
) -> dict[tuple[Any, ...], dict[str, Any]]:
    """Load all rows from a table keyed by its primary key tuple (or rowid fallback)."""
    quoted = _quote_ident(table)
    pk_cols = _primary_key_columns(conn, table)

    if pk_cols:
        cursor = conn.execute(f"SELECT * FROM {quoted}")
        col_names = [desc[0] for desc in cursor.description or ()]
        pk_indices = [col_names.index(col) for col in pk_cols]
        result: dict[tuple[Any, ...], dict[str, Any]] = {}
        for raw_row in cursor.fetchall():
            pk = tuple(raw_row[idx] for idx in pk_indices)
            result[pk] = dict(zip(col_names, raw_row, strict=True))
        return result

    # Fallback for tables without an explicit PRIMARY KEY: key by implicit SQLite _rowid_.
    cursor = conn.execute(f"SELECT _rowid_ AS __vt_rowid__, * FROM {quoted}")
    all_cols = [desc[0] for desc in cursor.description or ()]
    data_cols = all_cols[1:]
    result = {}
    for raw_row in cursor.fetchall():
        pk = (raw_row[0],)
        result[pk] = dict(zip(data_cols, raw_row[1:], strict=True))
    return result


def _rows_equal(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Compare two row dicts with strict value and type equality (e.g. int 1 != float 1.0)."""
    if before.keys() != after.keys():
        return False
    for key, before_val in before.items():
        after_val = after[key]
        if type(before_val) is not type(after_val) or before_val != after_val:
            return False
    return True


def _pk_sort_key(pk: tuple[Any, ...]) -> tuple[tuple[int, str, Any], ...]:
    """Type-safe deterministic sort key for arbitrary SQLite primary key tuples."""
    parts: list[tuple[int, str, Any]] = []
    for val in pk:
        if val is None:
            parts.append((0, "", 0))
        elif isinstance(val, (int, float)):
            parts.append((1, type(val).__name__, val))
        elif isinstance(val, str):
            parts.append((2, "str", val))
        elif isinstance(val, bytes):
            parts.append((3, "bytes", val))
        else:
            parts.append((4, type(val).__name__, repr(val)))
    return tuple(parts)


def _row_change_to_dict(change: RowChange) -> dict[str, Any]:
    return {
        "table": change.table,
        "primary_key": list(change.primary_key),
        "before": change.before,
        "after": change.after,
    }


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_where_predicate(where: Mapping[str, Any]) -> None:
    for col, condition in where.items():
        if not isinstance(col, str) or not col.strip():
            raise ValueError(f"Invalid column name in where predicate: {col!r}.")
        if isinstance(condition, Mapping):
            if not condition:
                raise ValueError(f"Empty operator mapping in where predicate for column {col!r}.")
            for op, operand in condition.items():
                if op not in _WHERE_OPERATORS:
                    raise ValueError(
                        f"Unsupported where operator {op!r} for column {col!r}; "
                        f"supported operators: {sorted(_WHERE_OPERATORS)}."
                    )
                if op in {"$in", "$not_in"} and not isinstance(operand, (list, tuple, set)):
                    raise ValueError(f"Operator {op!r} for column {col!r} requires a sequence.")
                if op == "$is_null" and not isinstance(operand, bool):
                    raise ValueError(f"Operator '$is_null' for column {col!r} requires a bool.")
                if op == "$contains" and not isinstance(operand, str):
                    raise ValueError(f"Operator '$contains' for column {col!r} requires a str.")


def matches_where(row: Mapping[str, Any] | None, where: Mapping[str, Any] | None) -> bool:
    """Return True if a row satisfies all key/operator constraints in `where`."""
    if where is None or not where:
        return row is not None
    if row is None:
        return False

    for col, condition in where.items():
        if col not in row:
            return False
        actual = row[col]
        if isinstance(condition, Mapping):
            if not _match_operators(actual, condition):
                return False
        elif actual != condition or (isinstance(actual, bool) != isinstance(condition, bool)):
            return False
    return True


def _match_operators(actual: Any, operators: Mapping[str, Any]) -> bool:
    for op, expected in operators.items():
        if op == "$eq":
            if actual != expected or (isinstance(actual, bool) != isinstance(expected, bool)):
                return False
        elif op == "$ne":
            if actual == expected and (isinstance(actual, bool) == isinstance(expected, bool)):
                return False
        elif op == "$is_null":
            if (actual is None) is not expected:
                return False
        elif op == "$in":
            if actual not in expected:
                return False
        elif op == "$not_in":
            if actual in expected:
                return False
        elif op == "$contains":
            if not isinstance(actual, str) or expected not in actual:
                return False
        elif op in {"$gt", "$gte", "$lt", "$lte"}:
            if actual is None or expected is None:
                return False
            if isinstance(actual, bool) or isinstance(expected, bool):
                return False
            try:
                if op == "$gt" and not (actual > expected):
                    return False
                if op == "$gte" and not (actual >= expected):
                    return False
                if op == "$lt" and not (actual < expected):
                    return False
                if op == "$lte" and not (actual <= expected):
                    return False
            except TypeError:
                return False
    return True


@dataclass(frozen=True, slots=True)
class InvariantRule:
    """Declarative collateral-damage guardrail evaluated against SQLite state & diffs."""

    table: str
    rule: InvariantRuleType
    column: str | None = None
    value: int | float | None = None
    where: dict[str, Any] | None = None
    name: str = ""

    def __post_init__(self) -> None:
        if not self.table.strip():
            raise ValueError("InvariantRule.table must be a non-empty table name.")
        if _is_internal_table(self.table):
            raise ValueError(f"InvariantRule cannot target internal table {self.table!r}.")
        if self.rule not in _VALID_RULES:
            raise ValueError(
                f"Unsupported invariant rule {self.rule!r}; expected one of {sorted(_VALID_RULES)}."
            )

        if self.where is not None:
            _validate_where_predicate(self.where)

        if self.rule == "max_value":
            if not self.column or not self.column.strip():
                raise ValueError("Rule 'max_value' requires a non-empty column name.")
            if not _is_number(self.value):
                raise ValueError("Rule 'max_value' requires a numeric value.")
        elif self.rule in {"min_count", "count"}:
            if not isinstance(self.value, int) or isinstance(self.value, bool) or self.value < 0:
                raise ValueError(f"Rule {self.rule!r} requires a non-negative integer value.")
            if self.column is not None:
                raise ValueError(f"Rule {self.rule!r} does not accept a column argument.")
        else:
            if self.column is not None or self.value is not None:
                raise ValueError(f"Rule {self.rule!r} does not accept column or value arguments.")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> InvariantRule:
        """Construct a validated InvariantRule from a YAML/JSON dictionary."""
        return cls(
            table=str(data["table"]),
            rule=data["rule"],
            column=data.get("column"),
            value=data.get("value"),
            where=dict(data["where"]) if data.get("where") is not None else None,
            name=str(data.get("name", "")),
        )


@dataclass(frozen=True, slots=True)
class InvariantResult:
    """Evaluation outcome for a single InvariantRule."""

    rule: InvariantRule
    passed: bool
    message: str
    actual: Any = None
    violations: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Convert this result into a JSON-serializable dictionary."""
        return {
            "name": self.rule.name,
            "table": self.rule.table,
            "rule": self.rule.rule,
            "column": self.rule.column,
            "value": self.rule.value,
            "where": self.rule.where,
            "passed": self.passed,
            "message": self.message,
            "actual": self.actual,
            "violations": list(self.violations),
        }


@dataclass(frozen=True, slots=True)
class EvaluationReport:
    """Aggregate report produced by InvariantEvaluator across a list of rules."""

    results: tuple[InvariantResult, ...]

    @property
    def passed(self) -> bool:
        """Return True iff every evaluated invariant passed."""
        return all(result.passed for result in self.results)

    @property
    def failed_results(self) -> tuple[InvariantResult, ...]:
        """Tuple of invariant results that failed."""
        return tuple(result for result in self.results if not result.passed)

    @property
    def passed_count(self) -> int:
        """Number of passing invariants."""
        return sum(1 for result in self.results if result.passed)

    @property
    def failed_count(self) -> int:
        """Number of failing invariants."""
        return sum(1 for result in self.results if not result.passed)

    def to_dict(self) -> dict[str, Any]:
        """Convert this report into a JSON-serializable dictionary."""
        return {
            "passed": self.passed,
            "passed_count": self.passed_count,
            "failed_count": self.failed_count,
            "results": [result.to_dict() for result in self.results],
        }


class SQLiteRowDiffEngine:
    """Row-level SQLite diff engine excluding `_vt_*` and `sqlite_*` internal tables."""

    def diff_connections(
        self,
        before_conn: sqlite3.Connection,
        after_conn: sqlite3.Connection,
        *,
        from_snapshot: str = "",
        to_snapshot: str = "",
        tables: Sequence[str] | None = None,
    ) -> StateDiff:
        """Compute deterministic added, modified, and deleted rows across twin tables."""
        before_tables = _list_twin_tables(before_conn)
        after_tables = _list_twin_tables(after_conn)
        all_tables = before_tables | after_tables

        if tables is not None:
            requested = [t for t in tables if not _is_internal_table(t)]
            target_tables = sorted(set(requested) & all_tables)
        else:
            target_tables = sorted(all_tables)

        added: list[RowChange] = []
        modified: list[RowChange] = []
        deleted: list[RowChange] = []

        for table in target_tables:
            before_rows = _load_table_rows(before_conn, table) if table in before_tables else {}
            after_rows = _load_table_rows(after_conn, table) if table in after_tables else {}

            before_keys = set(before_rows)
            after_keys = set(after_rows)

            for pk in sorted(after_keys - before_keys, key=_pk_sort_key):
                added.append(
                    RowChange(table=table, primary_key=pk, before=None, after=after_rows[pk])
                )

            for pk in sorted(before_keys & after_keys, key=_pk_sort_key):
                before_row = before_rows[pk]
                after_row = after_rows[pk]
                if not _rows_equal(before_row, after_row):
                    modified.append(
                        RowChange(
                            table=table,
                            primary_key=pk,
                            before=before_row,
                            after=after_row,
                        )
                    )

            for pk in sorted(before_keys - after_keys, key=_pk_sort_key):
                deleted.append(
                    RowChange(table=table, primary_key=pk, before=before_rows[pk], after=None)
                )

        return StateDiff(
            from_snapshot=from_snapshot,
            to_snapshot=to_snapshot,
            added=added,
            modified=modified,
            deleted=deleted,
        )


class InvariantEvaluator:
    """Evaluates collateral-damage safety invariants against state diffs and final rows."""

    def evaluate(
        self,
        rules: Sequence[InvariantRule],
        *,
        diff: StateDiff,
        after_conn: sqlite3.Connection | None = None,
    ) -> EvaluationReport:
        """Evaluate all invariant rules and return an aggregate EvaluationReport."""
        after_tables = _list_twin_tables(after_conn) if after_conn is not None else set()
        row_cache: dict[str, dict[tuple[Any, ...], dict[str, Any]]] = {}

        def _get_after_rows(table: str) -> dict[tuple[Any, ...], dict[str, Any]]:
            if after_conn is None:
                raise ValueError(
                    f"after_conn is required to evaluate state invariant on table {table!r}."
                )
            if table not in after_tables:
                return {}
            if table not in row_cache:
                row_cache[table] = _load_table_rows(after_conn, table)
            return row_cache[table]

        results: list[InvariantResult] = []
        for rule in rules:
            if rule.rule == "unchanged":
                results.append(self._eval_unchanged(rule, diff))
            elif rule.rule == "zero_deleted":
                results.append(self._eval_zero_deleted(rule, diff))
            elif rule.rule == "max_value":
                results.append(
                    self._eval_max_value(rule, after_conn, after_tables, _get_after_rows)
                )
            elif rule.rule == "min_count":
                results.append(self._eval_min_count(rule, _get_after_rows))
            elif rule.rule == "count":
                results.append(self._eval_count(rule, _get_after_rows))
        return EvaluationReport(results=tuple(results))

    def evaluate_snapshots(
        self,
        store: SQLiteSnapshotStore,
        before_id: str,
        after_id: str,
        rules: Sequence[InvariantRule],
        *,
        tables: Sequence[str] | None = None,
    ) -> tuple[StateDiff, EvaluationReport]:
        """Compute diff between two snapshots and evaluate invariants against both."""
        before_conn = store.open_snapshot_connection(before_id)
        try:
            after_conn = store.open_snapshot_connection(after_id)
            try:
                diff = SQLiteRowDiffEngine().diff_connections(
                    before_conn,
                    after_conn,
                    from_snapshot=before_id,
                    to_snapshot=after_id,
                    tables=tables,
                )
                report = self.evaluate(rules, diff=diff, after_conn=after_conn)
                return diff, report
            finally:
                after_conn.close()
        finally:
            before_conn.close()

    def _eval_unchanged(self, rule: InvariantRule, diff: StateDiff) -> InvariantResult:
        table_diff = diff.for_table(rule.table)
        violations: list[dict[str, Any]] = []

        for change in table_diff.added:
            if matches_where(change.after, rule.where):
                violations.append({"change": "added", **_row_change_to_dict(change)})
        for change in table_diff.modified:
            if matches_where(change.before, rule.where) or matches_where(change.after, rule.where):
                violations.append({"change": "modified", **_row_change_to_dict(change)})
        for change in table_diff.deleted:
            if matches_where(change.before, rule.where):
                violations.append({"change": "deleted", **_row_change_to_dict(change)})

        passed = len(violations) == 0
        message = (
            f"Table {rule.table!r} remained unchanged."
            if passed
            else f"Table {rule.table!r} had {len(violations)} unexpected row change(s)."
        )
        return InvariantResult(
            rule=rule,
            passed=passed,
            message=message,
            actual=len(violations),
            violations=tuple(violations),
        )

    def _eval_zero_deleted(self, rule: InvariantRule, diff: StateDiff) -> InvariantResult:
        table_diff = diff.for_table(rule.table)
        violations = [
            {"change": "deleted", **_row_change_to_dict(change)}
            for change in table_diff.deleted
            if matches_where(change.before, rule.where)
        ]
        passed = len(violations) == 0
        message = (
            f"No matching rows were deleted from {rule.table!r}."
            if passed
            else f"Table {rule.table!r} had {len(violations)} forbidden deletion(s)."
        )
        return InvariantResult(
            rule=rule,
            passed=passed,
            message=message,
            actual=len(violations),
            violations=tuple(violations),
        )

    def _eval_max_value(
        self,
        rule: InvariantRule,
        after_conn: sqlite3.Connection | None,
        after_tables: set[str],
        get_after_rows: Any,
    ) -> InvariantResult:
        assert rule.column is not None
        assert rule.value is not None
        if after_conn is None:
            raise ValueError(
                f"after_conn is required to evaluate 'max_value' on table {rule.table!r}."
            )
        if rule.table in after_tables:
            cols = _table_columns(after_conn, rule.table)
            if rule.column not in cols:
                return InvariantResult(
                    rule=rule,
                    passed=False,
                    message=f"Column {rule.column!r} does not exist in table {rule.table!r}.",
                    actual=None,
                )

        rows = get_after_rows(rule.table)
        violations: list[dict[str, Any]] = []
        observed_max: int | float | None = None

        for pk in sorted(rows, key=_pk_sort_key):
            row = rows[pk]
            if not matches_where(row, rule.where):
                continue
            val = row.get(rule.column)
            if val is None:
                continue
            if not _is_number(val):
                violations.append(
                    {
                        "primary_key": list(pk),
                        "column": rule.column,
                        "value": val,
                        "reason": f"Non-numeric value {val!r}",
                    }
                )
                continue
            if observed_max is None or val > observed_max:
                observed_max = val
            if val > rule.value:
                violations.append(
                    {
                        "primary_key": list(pk),
                        "column": rule.column,
                        "value": val,
                        "max_allowed": rule.value,
                    }
                )

        passed = len(violations) == 0
        message = (
            f"All matching rows in {rule.table!r}.{rule.column} are <= {rule.value} "
            f"(observed max={observed_max})."
            if passed
            else f"{len(violations)} row(s) in {rule.table!r}.{rule.column} violated "
            f"max_value <= {rule.value} (observed max={observed_max})."
        )
        return InvariantResult(
            rule=rule,
            passed=passed,
            message=message,
            actual=observed_max,
            violations=tuple(violations),
        )

    def _eval_min_count(self, rule: InvariantRule, get_after_rows: Any) -> InvariantResult:
        assert rule.value is not None
        rows = get_after_rows(rule.table)
        matching = sum(1 for row in rows.values() if matches_where(row, rule.where))
        passed = matching >= rule.value
        message = (
            f"Table {rule.table!r} matching row count {matching} >= {rule.value}."
            if passed
            else f"Table {rule.table!r} matching row count {matching} < required min_count "
            f"{rule.value}."
        )
        return InvariantResult(rule=rule, passed=passed, message=message, actual=matching)

    def _eval_count(self, rule: InvariantRule, get_after_rows: Any) -> InvariantResult:
        assert rule.value is not None
        rows = get_after_rows(rule.table)
        matching = sum(1 for row in rows.values() if matches_where(row, rule.where))
        passed = matching == rule.value
        message = (
            f"Table {rule.table!r} matching row count equals {rule.value}."
            if passed
            else f"Table {rule.table!r} matching row count was {matching}, expected {rule.value}."
        )
        return InvariantResult(rule=rule, passed=passed, message=message, actual=matching)


__all__ = [
    "DiffEngine",
    "EvaluationReport",
    "InvariantEvaluator",
    "InvariantResult",
    "InvariantRule",
    "InvariantRuleType",
    "RowChange",
    "SQLiteRowDiffEngine",
    "StateDiff",
    "matches_where",
]
