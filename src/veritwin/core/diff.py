"""Row-level SQLite state diff engine for deterministic VeriTwin grading."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from veritwin.core.contracts import INTERNAL_TABLE_PREFIX, SQLITE_INTERNAL_PREFIX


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


__all__ = [
    "DiffEngine",
    "RowChange",
    "SQLiteRowDiffEngine",
    "StateDiff",
]
