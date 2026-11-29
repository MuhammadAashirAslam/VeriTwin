"""Unit tests for the row-level SQLite state diff engine."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from veritwin.core.diff import DiffEngine, RowChange, SQLiteRowDiffEngine
from veritwin.core.snapshot import SQLiteSnapshotStore


def _connect_mem() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def test_diff_detects_added_modified_and_deleted_rows() -> None:
    before = _connect_mem()
    after = _connect_mem()
    try:
        ddl = """
        CREATE TABLE stripe_charges (
            id TEXT PRIMARY KEY,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL
        );
        """
        before.executescript(ddl)
        after.executescript(ddl)

        before.executemany(
            "INSERT INTO stripe_charges VALUES (?, ?, ?)",
            [
                ("ch_1", 1000, "succeeded"),
                ("ch_2", 2000, "succeeded"),
                ("ch_3", 3000, "pending"),
            ],
        )
        after.executemany(
            "INSERT INTO stripe_charges VALUES (?, ?, ?)",
            [
                ("ch_1", 1000, "succeeded"),
                ("ch_2", 2000, "refunded"),
                ("ch_4", 4000, "succeeded"),
            ],
        )

        engine: DiffEngine = SQLiteRowDiffEngine()
        diff = engine.diff_connections(before, after, from_snapshot="s0", to_snapshot="s1")

        assert not diff.is_empty
        assert diff.total_changes == 3
        assert diff.tables_changed == ("stripe_charges",)
        assert diff.added == [
            RowChange(
                table="stripe_charges",
                primary_key=("ch_4",),
                before=None,
                after={"id": "ch_4", "amount": 4000, "status": "succeeded"},
            )
        ]
        assert diff.modified == [
            RowChange(
                table="stripe_charges",
                primary_key=("ch_2",),
                before={"id": "ch_2", "amount": 2000, "status": "succeeded"},
                after={"id": "ch_2", "amount": 2000, "status": "refunded"},
            )
        ]
        assert diff.deleted == [
            RowChange(
                table="stripe_charges",
                primary_key=("ch_3",),
                before={"id": "ch_3", "amount": 3000, "status": "pending"},
                after=None,
            )
        ]
        serialized = diff.to_dict()
        assert serialized["from_snapshot"] == "s0"
        assert serialized["to_snapshot"] == "s1"
        assert len(serialized["added"]) == 1
    finally:
        before.close()
        after.close()


def test_diff_handles_composite_primary_keys_in_declared_order() -> None:
    before = _connect_mem()
    after = _connect_mem()
    try:
        # Note PRIMARY KEY (repo, issue_number, org) intentionally differs from column order.
        ddl = """
        CREATE TABLE github_issue_labels (
            org TEXT NOT NULL,
            repo TEXT NOT NULL,
            issue_number INTEGER NOT NULL,
            label TEXT NOT NULL,
            color TEXT NOT NULL,
            PRIMARY KEY (repo, issue_number, org)
        );
        """
        before.executescript(ddl)
        after.executescript(ddl)

        before.executemany(
            "INSERT INTO github_issue_labels VALUES (?, ?, ?, ?, ?)",
            [
                ("acme", "api", 10, "bug", "red"),
                ("acme", "api", 11, "docs", "blue"),
            ],
        )
        after.executemany(
            "INSERT INTO github_issue_labels VALUES (?, ?, ?, ?, ?)",
            [
                ("acme", "api", 10, "bug", "orange"),
                ("acme", "web", 1, "feature", "green"),
            ],
        )

        diff = SQLiteRowDiffEngine().diff_connections(before, after)

        assert len(diff.added) == 1
        assert diff.added[0].primary_key == ("web", 1, "acme")

        assert len(diff.modified) == 1
        assert diff.modified[0].primary_key == ("api", 10, "acme")
        assert diff.modified[0].before is not None
        assert diff.modified[0].after is not None
        assert diff.modified[0].before["color"] == "red"
        assert diff.modified[0].after["color"] == "orange"

        assert len(diff.deleted) == 1
        assert diff.deleted[0].primary_key == ("api", 11, "acme")
    finally:
        before.close()
        after.close()


def test_diff_excludes_internal_vt_and_sqlite_tables() -> None:
    before = _connect_mem()
    after = _connect_mem()
    try:
        ddl = """
        CREATE TABLE _vt_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, step INTEGER);
        CREATE TABLE _vt_snapshots (id TEXT PRIMARY KEY);
        CREATE TABLE app_items (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT);
        """
        before.executescript(ddl)
        after.executescript(ddl)

        before.execute("INSERT INTO app_items (name) VALUES ('stable')")
        after.execute("INSERT INTO app_items (name) VALUES ('stable')")

        # Mutate internal tables only; diff must stay completely empty.
        after.execute("INSERT INTO _vt_journal (step) VALUES (1)")
        after.execute("INSERT INTO _vt_snapshots (id) VALUES ('snap_1')")

        diff = SQLiteRowDiffEngine().diff_connections(before, after)
        assert diff.is_empty
        assert diff.total_changes == 0

        # Explicitly passing an internal table name in filter must still ignore it.
        filtered = SQLiteRowDiffEngine().diff_connections(before, after, tables=["_vt_journal"])
        assert filtered.is_empty
    finally:
        before.close()
        after.close()


def test_diff_supports_table_filtering_schema_delta_rowid_and_type_changes() -> None:
    before = _connect_mem()
    after = _connect_mem()
    try:
        before.executescript(
            """
            CREATE TABLE t_keep (id TEXT PRIMARY KEY, val BLOB);
            CREATE TABLE t_drop (id TEXT PRIMARY KEY);
            CREATE TABLE t_no_pk (label TEXT, score REAL);
            """
        )
        after.executescript(
            """
            CREATE TABLE t_keep (id TEXT PRIMARY KEY, val BLOB);
            CREATE TABLE t_new (id TEXT PRIMARY KEY);
            CREATE TABLE t_no_pk (label TEXT, score REAL);
            """
        )

        # Same numeric equality (1 vs 1.0) but different SQLite storage types.
        before.execute("INSERT INTO t_keep VALUES ('k1', 1)")
        after.execute("INSERT INTO t_keep VALUES ('k1', 1.0)")

        before.execute("INSERT INTO t_drop VALUES ('d1')")
        after.execute("INSERT INTO t_new VALUES ('n1')")

        before.execute("INSERT INTO t_no_pk VALUES ('alpha', 1.5)")
        after.execute("INSERT INTO t_no_pk VALUES ('alpha', 2.5)")

        full = SQLiteRowDiffEngine().diff_connections(before, after)
        assert full.tables_changed == ("t_drop", "t_keep", "t_new", "t_no_pk")
        assert len(full.for_table("t_keep").modified) == 1
        assert len(full.for_table("t_drop").deleted) == 1
        assert len(full.for_table("t_new").added) == 1
        assert len(full.for_table("t_no_pk").modified) == 1

        only_keep = SQLiteRowDiffEngine().diff_connections(before, after, tables=["t_keep"])
        assert only_keep.tables_changed == ("t_keep",)
        assert only_keep.total_changes == 1
    finally:
        before.close()
        after.close()


def test_snapshot_store_diff_integration(tmp_path: Path) -> None:
    db_path = tmp_path / "world.sqlite3"
    store_dir = tmp_path / "snapshots"

    with SQLiteSnapshotStore(db_path, store_dir) as store:
        store.connection.executescript(
            """
            CREATE TABLE stripe_refunds (
                id TEXT PRIMARY KEY,
                charge_id TEXT NOT NULL,
                amount INTEGER NOT NULL
            );
            CREATE TABLE _vt_meta (k TEXT PRIMARY KEY, v TEXT);
            """
        )
        store.connection.execute("INSERT INTO _vt_meta VALUES ('run', '1')")
        store.connection.commit()
        s0 = store.snapshot("initial")

        store.connection.execute("INSERT INTO stripe_refunds VALUES ('re_1', 'ch_1', 500)")
        store.connection.execute("UPDATE _vt_meta SET v = '2' WHERE k = 'run'")
        store.connection.commit()
        s1 = store.snapshot("after-refund")

        diff = store.diff(s0.snapshot_id, s1.snapshot_id)
        assert diff.from_snapshot == s0.snapshot_id
        assert diff.to_snapshot == s1.snapshot_id
        assert len(diff.added) == 1
        assert diff.added[0].table == "stripe_refunds"
        assert diff.added[0].primary_key == ("re_1",)
        assert diff.modified == []
        assert diff.deleted == []
