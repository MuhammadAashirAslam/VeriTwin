"""Shared conformance harness that every isolated VeriTwin plugin must pass.

Optional Schemathesis Smoke Check Integration (100% Offline)
-----------------------------------------------------------
Teams or twin authors who want property-based OpenAPI fuzzing can optionally run
`schemathesis <https://readthedocs.io>`_ directly against a twin's
in-memory ASGI ``FastAPI`` app with **zero network access** and without adding a
mandatory network dependency to default ``pytest`` runs::

    import sqlite3
    import pytest
    from fastapi import FastAPI
    from veritwin.core.fidelity import StubTelemetryStore, attach_fidelity_fallback

    schemathesis = pytest.importorskip("schemathesis")

    def _build_smoke_schema(twin, fixture):
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        twin.initialize(conn, fixture)
        router = twin.build_router(lambda: conn)
        attach_fidelity_fallback(router, twin, StubTelemetryStore())
        app = FastAPI()
        app.include_router(router, prefix=twin.meta.mount_prefix)
        return schemathesis.openapi.from_asgi("/openapi.json", app)

    schema = _build_smoke_schema(twin, fixture)

    @schema.parametrize()
    def test_twin_openapi_smoke(case) -> None:
        response = case.call_asgi()
        case.validate_response(response)
"""

from __future__ import annotations

import ast
import inspect
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from veritwin.core.contracts import (
    INTERNAL_TABLE_PREFIX,
    SQLITE_INTERNAL_PREFIX,
    BaseTwin,
    MCPToolSpec,
    TwinMeta,
)
from veritwin.core.fidelity import StubTelemetryStore, attach_fidelity_fallback

_PARAM_SEGMENT_RE = re.compile(r"^\{[^/]+\}$")
_LINK_NEXT_RE = re.compile(r'<[^>]+>\s*;\s*[^,]*\brel="?next"?', re.IGNORECASE)
_CURSOR_KEYS = ("next_cursor", "cursor", "next_page_token", "has_more")


class ConformanceError(AssertionError):
    """Raised when a twin plugin violates one or more conformance invariants."""


@dataclass(frozen=True, slots=True)
class PaginationProbe:
    """Specification for probing a paginated list route during conformance checks."""

    path: str
    method: str = "GET"
    headers: Mapping[str, str] = field(default_factory=dict)
    params: Mapping[str, str | int] = field(default_factory=dict)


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


def _materialize_probe_method(method_pattern: str) -> str:
    upper = method_pattern.strip().upper()
    return "GET" if upper in {"", "*"} else upper


def _materialize_probe_path(path_pattern: str) -> str:
    raw_segments = [seg for seg in path_pattern.strip().split("/") if seg]
    if not raw_segments:
        return "/"
    concrete: list[str] = []
    for idx, seg in enumerate(raw_segments):
        if seg == "*" or _PARAM_SEGMENT_RE.match(seg):
            concrete.append(f"probe_{idx}")
        else:
            concrete.append(seg)
    return "/" + "/".join(concrete)


def _join_mount_path(mount_prefix: str, route_path: str) -> str:
    prefix = mount_prefix.rstrip("/")
    suffix = route_path if route_path.startswith("/") else f"/{route_path}"
    if suffix.startswith(f"{prefix}/") or suffix == prefix:
        return suffix
    return f"{prefix}{suffix}"


def _build_mounted_client(
    twin: BaseTwin,
    meta: TwinMeta,
    conn: sqlite3.Connection,
) -> tuple[TestClient, StubTelemetryStore]:
    telemetry = StubTelemetryStore()
    router = twin.build_router(lambda: conn)
    attach_fidelity_fallback(router, twin, telemetry)
    app = FastAPI(title=f"VeriTwin Conformance ({meta.name})")
    app.include_router(router, prefix=meta.mount_prefix)
    return TestClient(app), telemetry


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


def check_absent_paths(
    twin: BaseTwin,
    conn: sqlite3.Connection,
    *,
    headers: Mapping[str, str] | None = None,
) -> None:
    """Verify every entry in ``twin.absent_paths()`` returns HTTP 404 via fidelity fallback."""
    meta = twin.meta
    entries = twin.absent_paths()
    if not entries:
        raise ConformanceError(
            f"Twin {meta.name!r} declared no absent_paths() entries for check_absent_paths."
        )

    client, telemetry = _build_mounted_client(twin, meta, conn)
    req_headers = dict(headers) if headers is not None else {}
    for method_pat, path_pat, _reason in entries:
        before_absent = telemetry.report(meta.name)["absent_hits"]
        method = _materialize_probe_method(method_pat)
        sub_path = _materialize_probe_path(path_pat)
        url = _join_mount_path(meta.mount_prefix, sub_path)
        response = client.request(method, url, headers=req_headers)
        absent_header = response.headers.get("X-VeriTwin-Absent", "")
        after_absent = telemetry.report(meta.name)["absent_hits"]
        if (
            response.status_code != 404
            or absent_header.lower() != "true"
            or after_absent <= before_absent
        ):
            raise ConformanceError(
                f"Twin {meta.name!r} absent path {method_pat} {path_pat!r} (probed at "
                f"{method} {url}) returned HTTP {response.status_code} with "
                f"X-VeriTwin-Absent={absent_header!r}, expected 404 from fidelity fallback."
            )


def check_declared_stubs(
    twin: BaseTwin,
    conn: sqlite3.Connection,
    *,
    headers: Mapping[str, str] | None = None,
) -> None:
    """Verify every entry in ``twin.declared_stubs()`` responds loudly as a planned stub."""
    meta = twin.meta
    entries = twin.declared_stubs()
    if not entries:
        raise ConformanceError(
            f"Twin {meta.name!r} declared no declared_stubs() entries for check_declared_stubs."
        )

    client, telemetry = _build_mounted_client(twin, meta, conn)
    req_headers = dict(headers) if headers is not None else {}
    for method_pat, path_pat, _reason in entries:
        before_declared = telemetry.report(meta.name)["declared_hits"]
        method = _materialize_probe_method(method_pat)
        sub_path = _materialize_probe_path(path_pat)
        url = _join_mount_path(meta.mount_prefix, sub_path)
        response = client.request(method, url, headers=req_headers)
        stub_header = response.headers.get("X-Twin-Stub", "")
        after_declared = telemetry.report(meta.name)["declared_hits"]
        try:
            payload = response.json()
        except Exception:
            payload = None
        is_planned = isinstance(payload, Mapping) and payload.get("_twin_planned") is True
        if stub_header.lower() != "true" or not is_planned or after_declared <= before_declared:
            raise ConformanceError(
                f"Twin {meta.name!r} declared stub {method_pat} {path_pat!r} (probed at "
                f"{method} {url}) did not respond as a planned stub with X-Twin-Stub: true "
                f"and _twin_planned=True (status={response.status_code}, "
                f"X-Twin-Stub={stub_header!r})."
            )


def check_bad_auth(
    twin: BaseTwin,
    conn: sqlite3.Connection,
    *,
    bad_auth_header: str = "Bearer veritwin_invalid_auth_probe",
    probe_path: str | None = None,
) -> None:
    """Verify a bad Authorization header is rejected with HTTP 401 before stub fallback runs."""
    meta = twin.meta
    if probe_path is not None:
        target_method = "GET"
        target_subpath = probe_path if probe_path.startswith("/") else f"/{probe_path}"
    elif twin.declared_stubs():
        stub_method, stub_path, _ = twin.declared_stubs()[0]
        target_method = _materialize_probe_method(stub_method)
        target_subpath = _materialize_probe_path(stub_path)
    else:
        target_method = "GET"
        target_subpath = "/__veritwin_auth_probe__"

    auth_result = twin.authenticate_request(
        target_method,
        target_subpath,
        {"authorization": bad_auth_header},
    )
    if auth_result is None or auth_result[0] != 401:
        got_status = None if auth_result is None else auth_result[0]
        raise ConformanceError(
            f"Twin {meta.name!r} authenticate_request() did not reject bad Authorization "
            f"header with 401 (got {got_status!r})."
        )

    client, telemetry = _build_mounted_client(twin, meta, conn)
    url = _join_mount_path(meta.mount_prefix, target_subpath)
    response = client.request(
        target_method,
        url,
        headers={"Authorization": bad_auth_header},
    )
    if response.status_code != 401:
        raise ConformanceError(
            f"Twin {meta.name!r} mounted route {target_method} {url} returned HTTP "
            f"{response.status_code} for bad Authorization header, expected 401."
        )
    if (
        response.headers.get("X-Twin-Stub", "").lower() == "true"
        or telemetry.report()["total_hits"]
    ):
        raise ConformanceError(
            f"Twin {meta.name!r} executed stub fallback before rejecting bad Authorization "
            f"header on {target_method} {url}."
        )


def _response_has_pagination_contract(
    link_header: str | None,
    payload: Any,
) -> bool:
    if link_header and _LINK_NEXT_RE.search(link_header):
        return True
    if isinstance(payload, Mapping):
        for key in _CURSOR_KEYS:
            if key in payload:
                val = payload[key]
                if key == "has_more":
                    if isinstance(val, bool):
                        return True
                elif val is not None:
                    return True
        meta_obj = payload.get("response_metadata") or payload.get("meta")
        if isinstance(meta_obj, Mapping):
            for key in _CURSOR_KEYS:
                if meta_obj.get(key) is not None:
                    return True
    return False


def check_pagination(
    twin: BaseTwin,
    conn: sqlite3.Connection,
    probes: Sequence[PaginationProbe | Mapping[str, Any] | str],
) -> None:
    """Verify list routes advertise pagination via ``Link`` (``rel="next"``) or service cursor."""
    meta = twin.meta
    if not probes:
        raise ConformanceError(
            f"Twin {meta.name!r} check_pagination requires at least one pagination probe spec."
        )

    client, _ = _build_mounted_client(twin, meta, conn)
    for raw_probe in probes:
        if isinstance(raw_probe, PaginationProbe):
            probe = raw_probe
        elif isinstance(raw_probe, str):
            probe = PaginationProbe(path=raw_probe)
        else:
            probe = PaginationProbe(
                path=str(raw_probe["path"]),
                method=str(raw_probe.get("method", "GET")),
                headers=dict(raw_probe.get("headers", {})),
                params=dict(raw_probe.get("params", {})),
            )

        method = _materialize_probe_method(probe.method)
        url = _join_mount_path(meta.mount_prefix, probe.path)
        response = client.request(
            method,
            url,
            headers=dict(probe.headers),
            params=dict(probe.params),
        )
        if response.status_code >= 400:
            raise ConformanceError(
                f"Twin {meta.name!r} pagination probe {method} {url} failed with HTTP "
                f"{response.status_code}."
            )

        try:
            payload = response.json()
        except Exception:
            payload = None

        link_header = response.headers.get("Link")
        if not _response_has_pagination_contract(link_header, payload):
            raise ConformanceError(
                f"Twin {meta.name!r} pagination probe {method} {url} exposed neither a "
                f'Link header with rel="next" nor a pagination cursor/has_more field.'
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

    conn = sqlite3.connect(":memory:", check_same_thread=False)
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
    verify_absent_paths: bool = False,
    verify_declared_stubs: bool = False,
    verify_bad_auth: bool = False,
    auth_headers: Mapping[str, str] | None = None,
    bad_auth_header: str = "Bearer veritwin_invalid_auth_probe",
    bad_auth_probe_path: str | None = None,
    pagination_probes: Sequence[PaginationProbe | Mapping[str, Any] | str] | None = None,
) -> ConformanceReport:
    """Execute the VeriTwin conformance suite (plus optional HTTP contract checks)."""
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

        if verify_absent_paths:
            check_absent_paths(twin, conn, headers=auth_headers)
            checks_passed.append("absent_paths")

        if verify_declared_stubs:
            check_declared_stubs(twin, conn, headers=auth_headers)
            checks_passed.append("declared_stubs")

        if verify_bad_auth:
            check_bad_auth(
                twin,
                conn,
                bad_auth_header=bad_auth_header,
                probe_path=bad_auth_probe_path,
            )
            checks_passed.append("bad_auth")

        if pagination_probes is not None:
            check_pagination(twin, conn, pagination_probes)
            checks_passed.append("pagination")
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
    verify_absent_paths: bool = False,
    verify_declared_stubs: bool = False,
    verify_bad_auth: bool = False,
    auth_headers: Mapping[str, str] | None = None,
    bad_auth_header: str = "Bearer veritwin_invalid_auth_probe",
    bad_auth_probe_path: str | None = None,
    pagination_probes: Sequence[PaginationProbe | Mapping[str, Any] | str] | None = None,
) -> ConformanceReport:
    """Pytest-friendly wrapper running full twin conformance assertions."""
    return run_twin_conformance(
        twin,
        fixture=fixture,
        source_dir=source_dir,
        verify_absent_paths=verify_absent_paths,
        verify_declared_stubs=verify_declared_stubs,
        verify_bad_auth=verify_bad_auth,
        auth_headers=auth_headers,
        bad_auth_header=bad_auth_header,
        bad_auth_probe_path=bad_auth_probe_path,
        pagination_probes=pagination_probes,
    )


__all__ = [
    "ConformanceError",
    "ConformanceReport",
    "PaginationProbe",
    "assert_twin_conforms",
    "check_absent_paths",
    "check_bad_auth",
    "check_declared_stubs",
    "check_pagination",
    "check_plugin_isolation",
    "run_twin_conformance",
]
