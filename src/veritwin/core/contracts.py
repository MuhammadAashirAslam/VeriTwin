"""Plugin contracts for isolated VeriTwin SaaS twins."""

from __future__ import annotations

import re
import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter

INTERNAL_TABLE_PREFIX = "_vt_"
SQLITE_INTERNAL_PREFIX = "sqlite_"

_TWIN_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_TOOL_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]*$")
_TABLE_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_MOUNT_PREFIX_RE = re.compile(r"^/[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*$")

type MCPToolHandler = Callable[[sqlite3.Connection, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class MCPToolSpec:
    """Declarative specification for a single MCP tool exposed by a twin."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: MCPToolHandler
    mutates_state: bool = False
    requires_elicitation: bool = False

    def __post_init__(self) -> None:
        if not _TOOL_NAME_RE.match(self.name):
            raise ValueError(
                f"Invalid MCP tool name {self.name!r}: must start with a letter and contain "
                "only letters, digits, '_', '.', or '-'."
            )
        if not self.description.strip():
            raise ValueError(f"MCP tool {self.name!r} must provide a non-empty description.")
        if not isinstance(self.input_schema, dict) or self.input_schema.get("type") != "object":
            raise ValueError(
                f"MCP tool {self.name!r} input_schema must be a JSON Schema dict with "
                "type='object'."
            )
        if not callable(self.handler):
            raise ValueError(f"MCP tool {self.name!r} handler must be callable.")


@dataclass(frozen=True, slots=True)
class TwinMeta:
    """Immutable metadata describing a SaaS twin plugin and its owned tables."""

    name: str
    version: str
    mount_prefix: str
    tables: tuple[str, ...]
    description: str = ""
    tags: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if not _TWIN_NAME_RE.match(self.name):
            raise ValueError(
                f"Invalid twin name {self.name!r}: must match {_TWIN_NAME_RE.pattern!r}."
            )
        if not self.version.strip():
            raise ValueError(f"Twin {self.name!r} must declare a non-empty version.")
        if not _MOUNT_PREFIX_RE.match(self.mount_prefix):
            raise ValueError(
                f"Invalid mount_prefix {self.mount_prefix!r} for twin {self.name!r}: "
                "must start with '/' and have no trailing or duplicate slashes."
            )
        if not self.tables:
            raise ValueError(f"Twin {self.name!r} must declare at least one owned SQLite table.")

        seen_tables: set[str] = set()
        for table in self.tables:
            if not _TABLE_NAME_RE.match(table):
                raise ValueError(f"Invalid SQLite table name {table!r} for twin {self.name!r}.")
            lower_table = table.lower()
            if lower_table.startswith(INTERNAL_TABLE_PREFIX) or lower_table.startswith(
                SQLITE_INTERNAL_PREFIX
            ):
                raise ValueError(
                    f"Table {table!r} uses a reserved internal prefix "
                    f"({INTERNAL_TABLE_PREFIX!r} or {SQLITE_INTERNAL_PREFIX!r})."
                )
            if lower_table in seen_tables:
                raise ValueError(f"Duplicate table declaration {table!r} in twin {self.name!r}.")
            seen_tables.add(lower_table)

        for tag in self.tags:
            if not tag.strip():
                raise ValueError(f"Twin {self.name!r} tags must not contain empty values.")


class BaseTwin(ABC):
    """Abstract base contract implemented by every isolated VeriTwin plugin."""

    @property
    @abstractmethod
    def meta(self) -> TwinMeta:
        """Return immutable metadata describing this twin."""

    @abstractmethod
    def schema_sql(self) -> str:
        """Return idempotent SQLite DDL statements creating this twin's tables."""

    @abstractmethod
    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        """Populate this twin's SQLite tables from a structured fixture payload."""

    @abstractmethod
    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        """Construct the FastAPI router serving this twin's REST endpoints."""

    @abstractmethod
    def mcp_tools(self) -> list[MCPToolSpec]:
        """Return typed MCP tool specifications backed by the same SQLite tables."""

    def declared_stubs(self) -> tuple[tuple[str, str, str], ...]:
        """Return ``(method, path_pattern, reason)`` entries for intentionally stubbed routes."""
        return ()

    def absent_paths(self) -> tuple[tuple[str, str, str], ...]:
        """Return ``(method, path_pattern, reason)`` entries that must return real HTTP 404."""
        return ()

    def authenticate_request(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
    ) -> tuple[int, dict[str, Any]] | None:
        """Optionally authenticate unmatched requests before stub/absent fallback handling.

        Return ``(status_code, json_payload)`` to reject the request, or ``None`` to allow.
        """
        return None

    def initialize(
        self,
        conn: sqlite3.Connection,
        fixture: dict[str, Any] | None = None,
    ) -> None:
        """Apply this twin's schema DDL and optionally seed initial fixture data."""
        ddl = self.schema_sql()
        if not ddl.strip():
            raise ValueError(f"Twin {self.meta.name!r} returned empty schema_sql().")
        conn.executescript(ddl)
        if fixture is not None:
            self.seed(conn, fixture)
            conn.commit()


__all__ = [
    "INTERNAL_TABLE_PREFIX",
    "SQLITE_INTERNAL_PREFIX",
    "BaseTwin",
    "MCPToolHandler",
    "MCPToolSpec",
    "TwinMeta",
]
