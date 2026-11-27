"""Unit tests for SQLiteSnapshotStore WAL mode, content addressing, and branching."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from veritwin.core.snapshot import (
    DEFAULT_BRANCH,
    BranchAlreadyExistsError,
    BranchError,
    BranchNotFoundError,
    SnapshotBackend,
    SnapshotError,
    SnapshotNotFoundError,
    SQLiteSnapshotStore,
)


def _init_sample_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS demo_customers (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            balance INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS demo_orders (
            id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL REFERENCES demo_customers(id),
            amount INTEGER NOT NULL
        );
        """
    )


def test_store_enforces_wal_and_foreign_keys_before_and_after_restore(tmp_path: Path) -> None:
    db_path = tmp_path / "world.sqlite3"
    store_dir = tmp_path / "snapshots"

    with SQLiteSnapshotStore(db_path, store_dir) as store:
        conn = store.connection
        journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        fk_enabled = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        assert journal_mode == "wal"
        assert fk_enabled == 1

        _init_sample_schema(conn)
        conn.execute("INSERT INTO demo_customers VALUES ('c1', 'Alice', 1000)")
        conn.commit()
        s1 = store.snapshot("seed")

        # Foreign key violation must be rejected.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO demo_orders VALUES ('o1', 'nonexistent', 50)")

        conn.execute("UPDATE demo_customers SET balance = 250 WHERE id = 'c1'")
        conn.commit()

        latency_ms = store.restore(s1.snapshot_id)
        assert isinstance(latency_ms, float)
        assert latency_ms >= 0.0

        # WAL and foreign keys remain active after restore.
        journal_after = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        fk_after = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        assert journal_after == "wal"
        assert fk_after == 1

        row = conn.execute("SELECT balance FROM demo_customers WHERE id = 'c1'").fetchone()
        assert int(row["balance"]) == 1000

        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO demo_orders VALUES ('o2', 'still_missing', 50)")


def test_snapshot_content_addressing_deduplicates_identical_blobs(tmp_path: Path) -> None:
    db_path = tmp_path / "world.sqlite3"
    store_dir = tmp_path / "snapshots"

    with SQLiteSnapshotStore(db_path, store_dir) as store:
        _init_sample_schema(store.connection)
        store.connection.execute("INSERT INTO demo_customers VALUES ('c1', 'Alice', 500)")
        store.connection.commit()

        s1 = store.snapshot("first")
        s2 = store.snapshot("duplicate")

        assert s1.snapshot_id != s2.snapshot_id
        assert s1.sha256 == s2.sha256
        assert s1.size_bytes == s2.size_bytes
        blobs = list((store_dir / "blobs").glob("*.sqlite3"))
        assert len(blobs) == 1

        store.connection.execute("INSERT INTO demo_customers VALUES ('c2', 'Bob', 900)")
        store.connection.commit()
        s3 = store.snapshot("after-bob")

        assert s3.sha256 != s1.sha256
        blobs_after = list((store_dir / "blobs").glob("*.sqlite3"))
        assert len(blobs_after) == 2

        assert [h.snapshot_id for h in store.list_snapshots()] == [
            s1.snapshot_id,
            s2.snapshot_id,
            s3.snapshot_id,
        ]
        assert store.get_snapshot_by_label("duplicate") == s2


def test_restore_discards_uncommitted_transaction_and_persists_across_reopen(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "world.sqlite3"
    store_dir = tmp_path / "snapshots"

    with SQLiteSnapshotStore(db_path, store_dir) as store:
        _init_sample_schema(store.connection)
        store.connection.execute("INSERT INTO demo_customers VALUES ('c1', 'Alice', 100)")
        store.connection.commit()
        s1 = store.snapshot("clean")

        # Leave an uncommitted mutation open.
        store.connection.execute("UPDATE demo_customers SET balance = 999 WHERE id = 'c1'")
        assert store.connection.in_transaction
        store.restore(s1.snapshot_id)

        bal = store.connection.execute(
            "SELECT balance FROM demo_customers WHERE id = 'c1'"
        ).fetchone()[0]
        assert bal == 100

    # Reopen store from disk and verify manifest + snapshots + restore still work.
    with SQLiteSnapshotStore(db_path, store_dir) as reopened:
        assert len(reopened.list_snapshots()) == 1
        assert reopened.current_snapshot_id == s1.snapshot_id
        reopened.connection.execute("DELETE FROM demo_customers")
        reopened.connection.commit()

        reopened.restore(s1.snapshot_id)
        count = reopened.connection.execute("SELECT COUNT(*) FROM demo_customers").fetchone()[0]
        assert count == 1


def test_branching_divergence_checkout_lineage_and_deletion(tmp_path: Path) -> None:
    db_path = tmp_path / "world.sqlite3"
    store_dir = tmp_path / "snapshots"

    with SQLiteSnapshotStore(db_path, store_dir) as store:
        _init_sample_schema(store.connection)
        store.connection.execute("INSERT INTO demo_customers VALUES ('c1', 'Alice', 1000)")
        store.connection.commit()
        base = store.snapshot("base")

        # Branch A: refund 200
        store.create_branch("trial/refund-200", from_snapshot_id=base.snapshot_id, checkout=True)
        assert store.current_branch == "trial/refund-200"
        store.connection.execute("UPDATE demo_customers SET balance = 800 WHERE id = 'c1'")
        store.connection.commit()
        branch_a_snap = store.snapshot("refunded-200")

        # Branch B from base: refund 500
        store.create_branch("trial/refund-500", from_snapshot_id=base.snapshot_id, checkout=True)
        assert store.current_branch == "trial/refund-500"
        store.connection.execute("UPDATE demo_customers SET balance = 500 WHERE id = 'c1'")
        store.connection.commit()
        branch_b_snap = store.snapshot("refunded-500")

        # Switch back to Branch A and verify isolated state.
        latency = store.checkout_branch("trial/refund-200")
        assert latency >= 0.0
        bal_a = store.connection.execute(
            "SELECT balance FROM demo_customers WHERE id = 'c1'"
        ).fetchone()[0]
        assert bal_a == 800

        # Switch back to main and verify base state.
        store.checkout_branch(DEFAULT_BRANCH)
        bal_main = store.connection.execute(
            "SELECT balance FROM demo_customers WHERE id = 'c1'"
        ).fetchone()[0]
        assert bal_main == 1000

        # Verify lineage histories.
        assert [h.snapshot_id for h in store.branch_history("trial/refund-200")] == [
            base.snapshot_id,
            branch_a_snap.snapshot_id,
        ]
        assert [h.snapshot_id for h in store.branch_history("trial/refund-500")] == [
            base.snapshot_id,
            branch_b_snap.snapshot_id,
        ]

        # Branch deletion safeguards.
        with pytest.raises(BranchError, match="Cannot delete default branch"):
            store.delete_branch(DEFAULT_BRANCH)

        store.delete_branch("trial/refund-500")
        assert [b.name for b in store.list_branches()] == ["main", "trial/refund-200"]

        store.checkout_branch("trial/refund-200")
        with pytest.raises(BranchError, match="currently active"):
            store.delete_branch("trial/refund-200")


def test_snapshot_and_branch_error_conditions(tmp_path: Path) -> None:
    db_path = tmp_path / "world.sqlite3"
    store_dir = tmp_path / "snapshots"

    with SQLiteSnapshotStore(db_path, store_dir) as store:
        backend: SnapshotBackend = store
        assert backend.list_snapshots() == []

        with pytest.raises(SnapshotNotFoundError):
            store.get_snapshot("snap_missing")
        with pytest.raises(SnapshotNotFoundError):
            store.get_snapshot_by_label("missing")
        with pytest.raises(SnapshotNotFoundError):
            store.get_snapshot_by_label("")
        with pytest.raises(BranchNotFoundError):
            store.checkout_branch("nope")
        with pytest.raises(BranchNotFoundError):
            store.delete_branch("nope")
        with pytest.raises(BranchError, match="Invalid branch name"):
            store.create_branch("../escape")

        # Creating a branch with no prior snapshots auto-captures a base snapshot.
        _init_sample_schema(store.connection)
        info = store.create_branch("exp-1")
        assert info.head_snapshot_id is not None

        with pytest.raises(BranchAlreadyExistsError):
            store.create_branch("exp-1")

        # Removing the underlying blob raises SnapshotError on restore.
        snap = store.get_snapshot(info.head_snapshot_id)
        store.resolve_snapshot_path(snap.snapshot_id).unlink()
        with pytest.raises(SnapshotError, match="blob missing"):
            store.restore(snap.snapshot_id)

    # Operations after close raise SnapshotError.
    with pytest.raises(SnapshotError, match="closed"):
        store.snapshot("after-close")
