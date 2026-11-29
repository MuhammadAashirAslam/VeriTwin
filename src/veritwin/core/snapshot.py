"""SQLite WAL snapshot and branching engine with SHA-256 content addressing."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, Self

import orjson

from veritwin.core.diff import RowChange, SQLiteRowDiffEngine, StateDiff

DEFAULT_BRANCH = "main"
_BRANCH_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]*$")


class SnapshotError(Exception):
    """Base error raised by snapshot and branch store operations."""


class SnapshotNotFoundError(SnapshotError):
    """Raised when a requested snapshot ID or label does not exist."""


class BranchError(SnapshotError):
    """Base error raised by branch operations."""


class BranchAlreadyExistsError(BranchError):
    """Raised when creating a branch with a name that already exists."""


class BranchNotFoundError(BranchError):
    """Raised when referencing a branch name that does not exist."""


@dataclass(frozen=True, slots=True)
class SnapshotHandle:
    """Immutable descriptor for a captured SQLite state snapshot."""

    snapshot_id: str
    label: str
    sha256: str
    created_at_ns: int
    size_bytes: int
    parent_id: str | None = None
    branch: str = DEFAULT_BRANCH


@dataclass(frozen=True, slots=True)
class BranchInfo:
    """Immutable descriptor for a named snapshot lineage branch."""

    name: str
    head_snapshot_id: str | None
    created_from_snapshot_id: str | None
    created_at_ns: int


class SnapshotBackend(Protocol):
    """Default: SQLiteSnapshotStore (Python/C). Optional Phase 4 drop-in: Rust PyO3 crate."""

    def snapshot(self, label: str = "") -> SnapshotHandle: ...

    def restore(self, snapshot_id: str) -> float: ...

    def diff(
        self,
        before_id: str,
        after_id: str,
        tables: list[str] | None = None,
    ) -> StateDiff: ...

    def list_snapshots(self) -> list[SnapshotHandle]: ...


def configure_sqlite_connection(conn: sqlite3.Connection) -> None:
    """Apply VeriTwin's standard SQLite pragmas (WAL mode and foreign keys)."""
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA temp_store = MEMORY;")


def _validate_branch_name(name: str) -> None:
    if not _BRANCH_NAME_RE.match(name) or ".." in name or name.endswith("/"):
        raise BranchError(
            f"Invalid branch name {name!r}: must start with an alphanumeric character and "
            "contain only letters, digits, '.', '_', '-', or '/'."
        )


class SQLiteSnapshotStore:
    """Local SQLite WAL snapshot & branch store using sqlite3.Connection.backup()."""

    def __init__(self, db_path: Path | str, store_dir: Path | str) -> None:
        self._db_path = Path(db_path).resolve()
        self._store_dir = Path(store_dir).resolve()
        self._blobs_dir = self._store_dir / "blobs"
        self._manifest_path = self._store_dir / "manifest.json"

        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._blobs_dir.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        configure_sqlite_connection(self._conn)

        self._snapshots: dict[str, SnapshotHandle] = {}
        self._snapshot_order: list[str] = []
        self._branches: dict[str, BranchInfo] = {}
        self._active_branch: str = DEFAULT_BRANCH
        self._sequence: int = 0
        self._closed: bool = False

        if self._manifest_path.exists():
            self._load_manifest()
        else:
            now_ns = time.time_ns()
            self._branches[DEFAULT_BRANCH] = BranchInfo(
                name=DEFAULT_BRANCH,
                head_snapshot_id=None,
                created_from_snapshot_id=None,
                created_at_ns=now_ns,
            )
            self._save_manifest()

    @property
    def db_path(self) -> Path:
        """Path to the live SQLite database managed by this store."""
        return self._db_path

    @property
    def store_dir(self) -> Path:
        """Directory holding content-addressed snapshot blobs and manifest."""
        return self._store_dir

    @property
    def connection(self) -> sqlite3.Connection:
        """Return the live WAL-configured SQLite connection."""
        self._ensure_open()
        return self._conn

    @property
    def current_branch(self) -> str:
        """Name of the currently checked-out branch."""
        return self._active_branch

    @property
    def current_snapshot_id(self) -> str | None:
        """Head snapshot ID on the currently active branch, if any."""
        return self._branches[self._active_branch].head_snapshot_id

    def snapshot(self, label: str = "") -> SnapshotHandle:
        """Capture a consistent content-addressed snapshot of the live SQLite database."""
        self._ensure_open()
        if self._conn.in_transaction:
            self._conn.commit()

        tmp_path = self._blobs_dir / f".staging-{uuid.uuid4().hex}.sqlite3"
        try:
            dst_conn = sqlite3.connect(str(tmp_path))
            try:
                dst_conn.execute("PRAGMA synchronous = OFF;")
                dst_conn.execute("PRAGMA journal_mode = DELETE;")
                self._conn.backup(dst_conn)
                dst_conn.commit()
            finally:
                dst_conn.close()

            blob_bytes = tmp_path.read_bytes()
            sha256 = hashlib.sha256(blob_bytes).hexdigest()
            size_bytes = len(blob_bytes)
            blob_path = self._blob_path(sha256)

            if blob_path.exists():
                tmp_path.unlink(missing_ok=True)
            else:
                os.replace(tmp_path, blob_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        self._sequence += 1
        snapshot_id = f"snap_{self._sequence:06d}_{sha256[:8]}"
        parent_id = self._branches[self._active_branch].head_snapshot_id
        handle = SnapshotHandle(
            snapshot_id=snapshot_id,
            label=label,
            sha256=sha256,
            created_at_ns=time.time_ns(),
            size_bytes=size_bytes,
            parent_id=parent_id,
            branch=self._active_branch,
        )

        self._snapshots[snapshot_id] = handle
        self._snapshot_order.append(snapshot_id)
        branch_info = self._branches[self._active_branch]
        self._branches[self._active_branch] = BranchInfo(
            name=branch_info.name,
            head_snapshot_id=snapshot_id,
            created_from_snapshot_id=branch_info.created_from_snapshot_id,
            created_at_ns=branch_info.created_at_ns,
        )
        self._save_manifest()
        return handle

    def restore(self, snapshot_id: str) -> float:
        """Restore the live SQLite database to a captured snapshot; returns latency in ms."""
        self._ensure_open()
        start_ns = time.perf_counter_ns()

        handle = self.get_snapshot(snapshot_id)
        blob_path = self._blob_path(handle.sha256)
        if not blob_path.exists():
            raise SnapshotError(
                f"Snapshot blob missing for {snapshot_id!r} (sha256={handle.sha256})."
            )

        if self._conn.in_transaction:
            self._conn.rollback()

        src_conn = sqlite3.connect(f"file:{blob_path}?mode=ro", uri=True)
        try:
            src_conn.backup(self._conn)
        finally:
            src_conn.close()

        # Re-assert WAL and foreign-key enforcement because backup copies page 1 header flags.
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA foreign_keys = ON;")

        branch_info = self._branches[self._active_branch]
        if branch_info.head_snapshot_id != snapshot_id:
            self._branches[self._active_branch] = BranchInfo(
                name=branch_info.name,
                head_snapshot_id=snapshot_id,
                created_from_snapshot_id=branch_info.created_from_snapshot_id,
                created_at_ns=branch_info.created_at_ns,
            )
            self._save_manifest()

        return (time.perf_counter_ns() - start_ns) / 1_000_000.0

    def diff(
        self,
        before_id: str,
        after_id: str,
        tables: list[str] | None = None,
    ) -> StateDiff:
        """Compute row-level state diff between two captured snapshots."""
        before_conn = self.open_snapshot_connection(before_id)
        try:
            after_conn = self.open_snapshot_connection(after_id)
            try:
                return SQLiteRowDiffEngine().diff_connections(
                    before_conn,
                    after_conn,
                    from_snapshot=before_id,
                    to_snapshot=after_id,
                    tables=tables,
                )
            finally:
                after_conn.close()
        finally:
            before_conn.close()

    def get_snapshot(self, snapshot_id: str) -> SnapshotHandle:
        """Look up a snapshot handle by its unique ID."""
        handle = self._snapshots.get(snapshot_id)
        if handle is None:
            raise SnapshotNotFoundError(f"Snapshot {snapshot_id!r} not found.")
        return handle

    def get_snapshot_by_label(self, label: str) -> SnapshotHandle:
        """Return the most recent snapshot matching an exact non-empty label."""
        if not label:
            raise SnapshotNotFoundError("Cannot look up snapshot with an empty label.")
        for snapshot_id in reversed(self._snapshot_order):
            handle = self._snapshots[snapshot_id]
            if handle.label == label:
                return handle
        raise SnapshotNotFoundError(f"No snapshot found with label {label!r}.")

    def list_snapshots(self) -> list[SnapshotHandle]:
        """Return all snapshots in chronological creation order."""
        return [self._snapshots[sid] for sid in self._snapshot_order]

    def resolve_snapshot_path(self, snapshot_id: str) -> Path:
        """Return the immutable SQLite blob path backing a snapshot."""
        handle = self.get_snapshot(snapshot_id)
        blob_path = self._blob_path(handle.sha256)
        if not blob_path.exists():
            raise SnapshotError(
                f"Snapshot blob missing for {snapshot_id!r} (sha256={handle.sha256})."
            )
        return blob_path

    def open_snapshot_connection(self, snapshot_id: str) -> sqlite3.Connection:
        """Open an immutable read-only SQLite connection to a captured snapshot."""
        blob_path = self.resolve_snapshot_path(snapshot_id)
        conn = sqlite3.connect(f"file:{blob_path}?mode=ro&immutable=1", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def create_branch(
        self,
        name: str,
        *,
        from_snapshot_id: str | None = None,
        checkout: bool = False,
    ) -> BranchInfo:
        """Create a new named branch anchored at a snapshot (defaults to current head)."""
        self._ensure_open()
        _validate_branch_name(name)
        if name in self._branches:
            raise BranchAlreadyExistsError(f"Branch {name!r} already exists.")

        if from_snapshot_id is not None:
            self.get_snapshot(from_snapshot_id)
            base_id = from_snapshot_id
        else:
            current_head = self.current_snapshot_id
            if current_head is None:
                base_id = self.snapshot(label=f"branch-base:{name}").snapshot_id
            else:
                base_id = current_head

        branch_info = BranchInfo(
            name=name,
            head_snapshot_id=base_id,
            created_from_snapshot_id=base_id,
            created_at_ns=time.time_ns(),
        )
        self._branches[name] = branch_info
        self._save_manifest()

        if checkout:
            self.checkout_branch(name)
        return branch_info

    def checkout_branch(self, name: str) -> float:
        """Switch active branch and restore its head snapshot; returns restore latency in ms."""
        self._ensure_open()
        branch_info = self._branches.get(name)
        if branch_info is None:
            raise BranchNotFoundError(f"Branch {name!r} does not exist.")
        if branch_info.head_snapshot_id is None:
            raise BranchError(f"Branch {name!r} has no head snapshot to restore.")

        branch_changed = self._active_branch != name
        self._active_branch = name
        latency_ms = self.restore(branch_info.head_snapshot_id)
        if branch_changed:
            self._save_manifest()
        return latency_ms

    def delete_branch(self, name: str) -> None:
        """Delete a non-default, non-active branch without removing underlying snapshot blobs."""
        self._ensure_open()
        if name == DEFAULT_BRANCH:
            raise BranchError(f"Cannot delete default branch {DEFAULT_BRANCH!r}.")
        if name == self._active_branch:
            raise BranchError(f"Cannot delete currently active branch {name!r}.")
        if name not in self._branches:
            raise BranchNotFoundError(f"Branch {name!r} does not exist.")
        del self._branches[name]
        self._save_manifest()

    def list_branches(self) -> list[BranchInfo]:
        """Return all branches sorted deterministically by name."""
        return [self._branches[name] for name in sorted(self._branches)]

    def branch_history(self, name: str | None = None) -> list[SnapshotHandle]:
        """Return snapshot lineage from root ancestor to head for the given branch."""
        target = self._active_branch if name is None else name
        branch_info = self._branches.get(target)
        if branch_info is None:
            raise BranchNotFoundError(f"Branch {target!r} does not exist.")

        lineage: list[SnapshotHandle] = []
        cursor = branch_info.head_snapshot_id
        visited: set[str] = set()
        while cursor is not None:
            if cursor in visited:
                raise SnapshotError(f"Cycle detected in snapshot lineage at {cursor!r}.")
            visited.add(cursor)
            handle = self._snapshots[cursor]
            lineage.append(handle)
            cursor = handle.parent_id
        lineage.reverse()
        return lineage

    def close(self) -> None:
        """Close the live SQLite connection cleanly."""
        if not self._closed:
            self._conn.close()
            self._closed = True

    def __enter__(self) -> Self:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _blob_path(self, sha256: str) -> Path:
        return self._blobs_dir / f"{sha256}.sqlite3"

    def _ensure_open(self) -> None:
        if self._closed:
            raise SnapshotError("SQLiteSnapshotStore connection is closed.")

    def _save_manifest(self) -> None:
        payload: dict[str, Any] = {
            "version": 1,
            "active_branch": self._active_branch,
            "sequence": self._sequence,
            "snapshots": [
                {
                    "snapshot_id": self._snapshots[sid].snapshot_id,
                    "label": self._snapshots[sid].label,
                    "sha256": self._snapshots[sid].sha256,
                    "created_at_ns": self._snapshots[sid].created_at_ns,
                    "size_bytes": self._snapshots[sid].size_bytes,
                    "parent_id": self._snapshots[sid].parent_id,
                    "branch": self._snapshots[sid].branch,
                }
                for sid in self._snapshot_order
            ],
            "branches": {
                name: {
                    "name": info.name,
                    "head_snapshot_id": info.head_snapshot_id,
                    "created_from_snapshot_id": info.created_from_snapshot_id,
                    "created_at_ns": info.created_at_ns,
                }
                for name, info in sorted(self._branches.items())
            },
        }
        tmp_manifest = self._store_dir / f".manifest-{uuid.uuid4().hex}.tmp"
        tmp_manifest.write_bytes(orjson.dumps(payload, option=orjson.OPT_INDENT_2))
        os.replace(tmp_manifest, self._manifest_path)

    def _load_manifest(self) -> None:
        data = orjson.loads(self._manifest_path.read_bytes())
        self._active_branch = str(data["active_branch"])
        self._sequence = int(data["sequence"])

        self._snapshots.clear()
        self._snapshot_order.clear()
        for item in data["snapshots"]:
            handle = SnapshotHandle(
                snapshot_id=str(item["snapshot_id"]),
                label=str(item["label"]),
                sha256=str(item["sha256"]),
                created_at_ns=int(item["created_at_ns"]),
                size_bytes=int(item["size_bytes"]),
                parent_id=item["parent_id"],
                branch=str(item["branch"]),
            )
            self._snapshots[handle.snapshot_id] = handle
            self._snapshot_order.append(handle.snapshot_id)

        self._branches.clear()
        for name, item in data["branches"].items():
            self._branches[str(name)] = BranchInfo(
                name=str(item["name"]),
                head_snapshot_id=item["head_snapshot_id"],
                created_from_snapshot_id=item["created_from_snapshot_id"],
                created_at_ns=int(item["created_at_ns"]),
            )


__all__ = [
    "DEFAULT_BRANCH",
    "BranchAlreadyExistsError",
    "BranchError",
    "BranchInfo",
    "BranchNotFoundError",
    "RowChange",
    "SQLiteSnapshotStore",
    "SnapshotBackend",
    "SnapshotError",
    "SnapshotHandle",
    "SnapshotNotFoundError",
    "StateDiff",
    "configure_sqlite_connection",
]
