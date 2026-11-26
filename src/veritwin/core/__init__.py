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
from veritwin.core.registry import (
    TWIN_ENTRYPOINT_GROUP,
    TwinAlreadyRegisteredError,
    TwinConflictError,
    TwinNotFoundError,
    TwinRegistry,
    TwinRegistryError,
    default_registry,
)

__all__ = [
    "INTERNAL_TABLE_PREFIX",
    "SQLITE_INTERNAL_PREFIX",
    "TWIN_ENTRYPOINT_GROUP",
    "BaseTwin",
    "MCPToolHandler",
    "MCPToolSpec",
    "TwinAlreadyRegisteredError",
    "TwinConflictError",
    "TwinMeta",
    "TwinNotFoundError",
    "TwinRegistry",
    "TwinRegistryError",
    "default_registry",
]
