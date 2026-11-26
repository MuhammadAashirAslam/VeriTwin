"""Shared conformance harness that every isolated VeriTwin plugin must pass."""

from __future__ import annotations

import ast
import inspect
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI

from veritwin.core.contracts import (
    INTERNAL_TABLE_PREFIX,
    SQLITE_INTERNAL_PREFIX,
    BaseTwin,
    MCPToolSpec,
    TwinMeta,
)


class ConformanceError(AssertionError):
    """Raised when a twin plugin violates one or more conformance invariants."""


@dataclass(frozen=True, slots=True)
class ConformanceReport:
    """Summary returned when a twin passes the full conformance suite."""

    twin_name: str
    checks_passed: tuple[str, ...]
    tables_verified: tuple[str, ...]
    route_count: int
    tool_count: int


def _expected_table_prefix(twin_name: str) -> str:
    return f"{twin_name.replace('-', '_')}_"


def _list_user_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    tables: set[str] = set()
    for (name,) in rows:
        lower_name = str(name).lower()
        if lower_name.startswith(SQLITE_INTERNAL_PREFIX) or lower_name.startswith(
            INTERNAL_TABLE_PREFIX
        ):
            continue
        tables.add(str(name))
    return tables


def _infer_twin_source_dir(twin: BaseTwin) -> Path | None:
    try:
        source_file = Path(inspect.getfile(type(twin))).resolve()
    except (TypeError, OSError):
        return None
    parts = source_file.parts
    for idx in range(len(parts) - 2):
        if parts[idx] == "veritwin" and parts[idx + 1] == "twins":
            candidate_dir = Path(*parts[: idx + 3])
            if candidate_dir.is_dir() and not candidate_dir.name.startswith("_"):
                return candidate_dir
    return None


def check_plugin_isolation(source_dir: Path, twin_name: str) -> None:
    """Verify via AST that a twin package never imports another sibling twin."""
    if not source_dir.is_dir():
        raise ConformanceError(f"Twin source directory does not exist: {source_dir}")

    violations: list[str] = []
    for py_file in sorted(source_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            imported_modules: list[str] = []
            if isinstance(node, ast.Import):
                imported_modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported_modules.append(node.module)

            for mod_name in imported_modules:
                parts = mod_name.split(".")
                if len(parts) >= 3 and parts[0] == "veritwin" and parts[1] == "twins":
                    target_twin = parts[2]
                    if target_twin not in {twin_name, "_conformance"}:
                        rel_path = py_file.relative_to(source_dir)
                        violations.append(
                            f"{rel_path}:{getattr(node, 'lineno', 0)} imports {mod_name!r}"
                        )

    if violations:
        details = "; ".join(violations)
        raise ConformanceError(
            f"Plugin isolation violation for twin {twin_name!r}: cross-twin imports are "
            f"forbidden ({details})."
        )


def _check_metadata(twin: BaseTwin) -> TwinMeta:
    meta = twin.meta
    if not isinstance(meta, TwinMeta):
        raise ConformanceError(f"twin.meta must return TwinMeta, got {type(meta).__name__}.")

    prefix = _expected_table_prefix(meta.name)
    unprefixed = [table for table in meta.tables if not table.startswith(prefix)]
    if unprefixed:
        raise ConformanceError(
            f"Twin {meta.name!r} tables must be prefixed with {prefix!r}; "
            f"invalid tables: {unprefixed}."
        )
    return meta


def _check_schema_and_seed(
    twin: BaseTwin,
    meta: TwinMeta,
    fixture: dict[str, Any] | None,
) -> sqlite3.Connection:
    ddl = twin.schema_sql()
    if not isinstance(ddl, str) or not ddl.strip():
        raise ConformanceError(f"Twin {meta.name!r} returned empty schema_sql().")

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")

    try:
        conn.executescript(ddl)
        # Re-applying DDL must be idempotent (e.g. CREATE TABLE IF NOT EXISTS).
        conn.executescript(ddl)
    except sqlite3.Error as exc:
        conn.close()
        raise ConformanceError(
            f"Twin {meta.name!r} schema_sql() failed or is not idempotent: {exc}"
        ) from exc

    actual_tables = _list_user_tables(conn)
    declared_tables = set(meta.tables)
    missing = sorted(declared_tables - actual_tables)
    undeclared = sorted(actual_tables - declared_tables)
    if missing or undeclared:
        conn.close()
        raise ConformanceError(
            f"Twin {meta.name!r} schema/meta table mismatch: missing={missing}, "
            f"undeclared={undeclared}."
        )

    try:
        twin.seed(conn, fixture if fixture is not None else {})
        conn.commit()
    except Exception as exc:
        conn.close()
        raise ConformanceError(
            f"Twin {meta.name!r} seed() raised {type(exc).__name__}: {exc}"
        ) from exc

    fk_errors = conn.execute("PRAGMA foreign_key_check;").fetchall()
    if fk_errors:
        conn.close()
        raise ConformanceError(
            f"Twin {meta.name!r} failed PRAGMA foreign_key_check after seed(): "
            f"{[tuple(row) for row in fk_errors]}"
        )

    integrity = conn.execute("PRAGMA integrity_check;").fetchone()
    if integrity is None or str(integrity[0]).lower() != "ok":
        conn.close()
        raise ConformanceError(f"Twin {meta.name!r} failed PRAGMA integrity_check: {integrity}")

    return conn


def _check_router(twin: BaseTwin, meta: TwinMeta, conn: sqlite3.Connection) -> int:
    router = twin.build_router(lambda: conn)
    if not isinstance(router, APIRouter):
        raise ConformanceError(
            f"Twin {meta.name!r} build_router() must return APIRouter, got {type(router).__name__}."
        )
    if not router.routes:
        raise ConformanceError(
            f"Twin {meta.name!r} build_router() returned an APIRouter with zero routes."
        )

    app = FastAPI(title=f"VeriTwin Conformance ({meta.name})")
    app.include_router(router, prefix=meta.mount_prefix)
    schema = app.openapi()
    if "paths" not in schema:
        raise ConformanceError(f"Twin {meta.name!r} failed to generate a valid OpenAPI schema.")
    return len(router.routes)


def _check_mcp_tools(twin: BaseTwin, meta: TwinMeta) -> int:
    tools = twin.mcp_tools()
    if not isinstance(tools, list):
        raise ConformanceError(
            f"Twin {meta.name!r} mcp_tools() must return a list[MCPToolSpec], "
            f"got {type(tools).__name__}."
        )

    seen_names: set[str] = set()
    allowed_prefixes = (f"{meta.name}.", f"{meta.name}_")
    for tool in tools:
        if not isinstance(tool, MCPToolSpec):
            raise ConformanceError(
                f"Twin {meta.name!r} mcp_tools() item must be MCPToolSpec, "
                f"got {type(tool).__name__}."
            )
        if not tool.name.startswith(allowed_prefixes):
            raise ConformanceError(
                f"Twin {meta.name!r} MCP tool {tool.name!r} must be namespaced with "
                f"{allowed_prefixes[0]!r} or {allowed_prefixes[1]!r}."
            )
        if tool.name in seen_names:
            raise ConformanceError(
                f"Twin {meta.name!r} declared duplicate MCP tool name {tool.name!r}."
            )
        seen_names.add(tool.name)
    return len(tools)


def run_twin_conformance(
    twin: BaseTwin,
    *,
    fixture: dict[str, Any] | None = None,
    source_dir: Path | None = None,
) -> ConformanceReport:
    """Execute the full VeriTwin conformance suite against a twin plugin."""
    checks_passed: list[str] = []

    meta = _check_metadata(twin)
    checks_passed.append("metadata")

    conn = _check_schema_and_seed(twin, meta, fixture)
    try:
        checks_passed.append("schema_idempotency")
        checks_passed.append("seed_integrity")

        route_count = _check_router(twin, meta, conn)
        checks_passed.append("rest_router")

        tool_count = _check_mcp_tools(twin, meta)
        checks_passed.append("mcp_tools")
    finally:
        conn.close()

    resolved_dir = source_dir if source_dir is not None else _infer_twin_source_dir(twin)
    if resolved_dir is not None:
        check_plugin_isolation(resolved_dir, meta.name)
        checks_passed.append("plugin_isolation")

    return ConformanceReport(
        twin_name=meta.name,
        checks_passed=tuple(checks_passed),
        tables_verified=meta.tables,
        route_count=route_count,
        tool_count=tool_count,
    )


def assert_twin_conforms(
    twin: BaseTwin,
    *,
    fixture: dict[str, Any] | None = None,
    source_dir: Path | None = None,
) -> ConformanceReport:
    """Pytest-friendly wrapper running full twin conformance assertions."""
    return run_twin_conformance(twin, fixture=fixture, source_dir=source_dir)


__all__ = [
    "ConformanceError",
    "ConformanceReport",
    "assert_twin_conforms",
    "check_plugin_isolation",
    "run_twin_conformance",
]
