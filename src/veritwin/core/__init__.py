"""Core contracts, registry, snapshotting, and state-diff primitives for VeriTwin."""

from __future__ import annotations

from veritwin.core.contracts import (
    INTERNAL_TABLE_PREFIX,
    SQLITE_INTERNAL_PREFIX,
    BaseTwin,
    MCPToolHandler,
    MCPToolSpec,
    TwinMeta,
)
from veritwin.core.diff import (
    DiffEngine,
    RowChange,
    SQLiteRowDiffEngine,
    StateDiff,
)
from veritwin.core.registry import (
    TWIN_ENTRYPOINT_GROUP,
    TwinAlreadyRegisteredError,
    TwinConflictError,
    TwinNotFoundError,
    TwinRegistry,
    TwinRegistryError,
    default_registry,
)
from veritwin.core.snapshot import (
    DEFAULT_BRANCH,
    BranchAlreadyExistsError,
    BranchError,
    BranchInfo,
    BranchNotFoundError,
    SnapshotBackend,
    SnapshotError,
    SnapshotHandle,
    SnapshotNotFoundError,
    SQLiteSnapshotStore,
    configure_sqlite_connection,
)

__all__ = [
    "DEFAULT_BRANCH",
    "INTERNAL_TABLE_PREFIX",
    "SQLITE_INTERNAL_PREFIX",
    "TWIN_ENTRYPOINT_GROUP",
    "BaseTwin",
    "BranchAlreadyExistsError",
    "BranchError",
    "BranchInfo",
    "BranchNotFoundError",
    "DiffEngine",
    "MCPToolHandler",
    "MCPToolSpec",
    "RowChange",
    "SQLiteRowDiffEngine",
    "SQLiteSnapshotStore",
    "SnapshotBackend",
    "SnapshotError",
    "SnapshotHandle",
    "SnapshotNotFoundError",
    "StateDiff",
    "TwinAlreadyRegisteredError",
    "TwinConflictError",
    "TwinMeta",
    "TwinNotFoundError",
    "TwinRegistry",
    "TwinRegistryError",
    "configure_sqlite_connection",
    "default_registry",
]
