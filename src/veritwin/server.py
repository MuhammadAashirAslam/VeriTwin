"""Unified FastAPI runtime and control plane for VeriTwin."""

from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from veritwin import __version__
from veritwin.core.chaos import (
    ChaosEngine,
    ChaosMiddleware,
    ChaosRule,
    RateLimitRule,
)
from veritwin.core.contracts import BaseTwin
from veritwin.core.fidelity import (
    StubTelemetryStore,
    attach_fidelity_fallback,
    extract_twin_routes,
)
from veritwin.core.journal import EventJournal, JournalMiddleware
from veritwin.core.mcp_bridge import (
    MCP_PROTOCOL_STATEFUL,
    MCP_PROTOCOL_STATELESS,
    ElicitationMode,
    MCPBridge,
    MCPCallRecord,
    MCPPostHookResult,
    MCPPreHookResult,
)
from veritwin.core.registry import TwinRegistry, default_registry
from veritwin.core.snapshot import (
    BranchAlreadyExistsError,
    BranchError,
    BranchInfo,
    BranchNotFoundError,
    SnapshotHandle,
    SnapshotNotFoundError,
    SQLiteSnapshotStore,
)
from veritwin.core.webhooks import (
    WebhookDispatcher,
    WebhookMiddleware,
    WebhookSubscription,
)


def _twin_has_existing_rows(conn: sqlite3.Connection, twin: BaseTwin) -> bool:
    """Return True if any existing table owned by ``twin`` already contains at least one row."""
    for table in twin.meta.tables:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
            (table,),
        ).fetchone()
        if exists is None:
            continue
        quoted = '"' + table.replace('"', '""') + '"'
        row = conn.execute(f"SELECT 1 FROM {quoted} LIMIT 1").fetchone()
        if row is not None:
            return True
    return False


def _load_default_seed(twin_name: str) -> dict[str, Any] | None:
    """Load a built-in twin's default seed fixture without hard coupling core to plugins."""
    module_name = f"veritwin.twins.{twin_name}.seeds"
    getter_name = f"get_{twin_name.replace('-', '_')}_seed"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError:
        return None
    getter = getattr(module, getter_name, None)
    if callable(getter):
        fixture = getter("default")
        if isinstance(fixture, dict):
            return fixture
    return None


def _snapshot_to_dict(handle: SnapshotHandle) -> dict[str, Any]:
    return {
        "snapshot_id": handle.snapshot_id,
        "label": handle.label,
        "sha256": handle.sha256,
        "created_at_ns": handle.created_at_ns,
        "size_bytes": handle.size_bytes,
        "parent_id": handle.parent_id,
        "branch": handle.branch,
    }


def _branch_to_dict(info: BranchInfo) -> dict[str, Any]:
    return {
        "name": info.name,
        "head_snapshot_id": info.head_snapshot_id,
        "created_from_snapshot_id": info.created_from_snapshot_id,
        "created_at_ns": info.created_at_ns,
    }


class CreateSnapshotRequest(BaseModel):
    label: str = ""


class CreateBranchRequest(BaseModel):
    name: str = Field(min_length=1)
    from_snapshot_id: str | None = None
    checkout: bool = False


class MCPConfigRequest(BaseModel):
    elicitation_mode: ElicitationMode


@dataclass(frozen=True, slots=True)
class ServerConfig:
    """Configuration controlling a VeriTwin runtime instance."""

    db_path: Path = field(default_factory=lambda: Path(".veritwin/state.db"))
    store_dir: Path = field(default_factory=lambda: Path(".veritwin/snapshots"))
    twins: tuple[str, ...] | None = None
    seeds: dict[str, dict[str, Any]] | None = None
    use_default_seeds: bool = False
    auto_snapshot_mutations: bool = False
    elicitation_mode: ElicitationMode = "auto"
    chaos_rules: tuple[ChaosRule, ...] = ()
    ui_dist_dir: Path | None = None
    scenarios_dir: Path | None = None


class VeriTwinRuntime:
    """Owns the SQLite snapshot store, active twin plugins, and baseline state."""

    def __init__(
        self,
        config: ServerConfig,
        *,
        registry: TwinRegistry | None = None,
    ) -> None:
        self.config = config
        self.registry = registry if registry is not None else default_registry()
        self.store = SQLiteSnapshotStore(config.db_path, config.store_dir)
        self.active_twins: dict[str, BaseTwin] = {}
        self._closed = False

        selected_names: Sequence[str] = (
            config.twins if config.twins is not None else self.registry.names()
        )
        explicit_seeds = config.seeds or {}

        try:
            for name in selected_names:
                twin = self.registry.get(name)
                twin.initialize(self.store.connection, None)
                if name in explicit_seeds:
                    twin.seed(self.store.connection, explicit_seeds[name])
                    self.store.connection.commit()
                elif config.use_default_seeds and not _twin_has_existing_rows(
                    self.store.connection, twin
                ):
                    fixture = _load_default_seed(name)
                    if fixture is not None:
                        twin.seed(self.store.connection, fixture)
                        self.store.connection.commit()
                self.active_twins[name] = twin

            existing_initial = next(
                (s for s in self.store.list_snapshots() if s.label == "initial"),
                None,
            )
            baseline = (
                existing_initial
                if existing_initial is not None
                else self.store.snapshot(label="initial")
            )
            self.baseline_snapshot_id = baseline.snapshot_id
            self.chaos_engine = ChaosEngine(config.chaos_rules)
            self.journal = EventJournal()
            self.webhooks = WebhookDispatcher()
            self.stub_telemetry = StubTelemetryStore()
            self.route_coverage: dict[str, dict[str, Any]] = {}

            async def _mcp_pre_chaos(
                service: str,
                tool_name: str,
                _args: dict[str, Any],
            ) -> MCPPreHookResult:
                decision = self.chaos_engine.evaluate_pre_mcp(service, tool_name)
                if decision.latency_ms > 0:
                    await asyncio.sleep(decision.latency_ms / 1000.0)
                return MCPPreHookResult(
                    short_circuit_error=decision.short_circuit_jsonrpc,
                    status_code=decision.short_circuit_status or 200,
                    injected_faults=tuple(e.to_dict() for e in decision.events),
                    context=decision.matched_post_calls,
                )

            async def _mcp_post_chaos(
                _service: str,
                tool_name: str,
                result: Any,
                context: Any,
            ) -> MCPPostHookResult:
                if not context:
                    return MCPPostHookResult(result=result)
                mutated, post_events = self.chaos_engine.apply_post_mcp(
                    tool_name=tool_name,
                    result_payload=result,
                    matched_calls=context,
                )
                return MCPPostHookResult(
                    result=mutated,
                    injected_faults=tuple(e.to_dict() for e in post_events),
                )

            def _mcp_journal_hook(record: MCPCallRecord) -> None:
                self.journal.record(
                    protocol="mcp",
                    service=record.service,
                    method="tools/call",
                    path_or_tool=record.tool_name,
                    request_headers={"mcp-protocol-version": record.protocol_version},
                    request_body=record.arguments,
                    status_code=record.status_code,
                    response_body=record.response_payload,
                    latency_ms=record.latency_ms,
                    mutated_state=record.mutated_state,
                    snapshot_before_id=record.snapshot_before_id,
                    snapshot_after_id=record.snapshot_after_id,
                    injected_faults=record.injected_faults,
                )

            def _mcp_snap_before() -> str | None:
                if config.auto_snapshot_mutations:
                    return self.store.snapshot(label="pre:mcp").snapshot_id
                return self.store.current_snapshot_id

            def _mcp_snap_after() -> str | None:
                if config.auto_snapshot_mutations:
                    return self.store.snapshot(label="post:mcp").snapshot_id
                return None

            self.mcp_bridge = MCPBridge(
                list(self.active_twins.values()),
                lambda: self.store.connection,
                elicitation_mode=config.elicitation_mode,
                pre_hook=_mcp_pre_chaos,
                post_hook=_mcp_post_chaos,
                journal_hook=_mcp_journal_hook,
                snapshot_before_hook=_mcp_snap_before,
                snapshot_after_hook=_mcp_snap_after,
            )
        except Exception:
            self.store.close()
            raise

    @property
    def mount_prefixes(self) -> dict[str, str]:
        """Map mounted URL prefixes (e.g. '/stripe') to twin names."""
        return {twin.meta.mount_prefix: name for name, twin in self.active_twins.items()}

    def ensure_twin_schemas(self) -> None:
        """Re-apply idempotent DDL for all active twins after restoring an older snapshot."""
        for twin in self.active_twins.values():
            twin.initialize(self.store.connection, None)

    def reset(self) -> float:
        """Restore the live database to the initial baseline snapshot."""
        latency_ms = self.store.restore(self.baseline_snapshot_id)
        self.ensure_twin_schemas()
        return latency_ms

    def close(self) -> None:
        """Close underlying SQLite resources."""
        if not self._closed:
            self.store.close()
            self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


_UI_NOT_BUILT_DETAIL = "Web Inspector assets not built. Run pnpm --dir web build."
_CONTROL_PATH_PREFIXES = ("/_veritwin", "/health", "/mcp", "/ui")

ASGIApp = Callable[
    [
        dict[str, Any],
        Callable[[], Awaitable[dict[str, Any]]],
        Callable[[dict[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]


def _extract_host_header(scope: Mapping[str, Any]) -> str:
    raw_headers = scope.get("headers", ())
    x_twin_host = ""
    host_header = ""
    for raw_key, raw_val in raw_headers:
        lower_key = raw_key.lower()
        if lower_key == b"x-twin-host" and not x_twin_host:
            x_twin_host = raw_val.decode("latin-1").strip()
        elif lower_key == b"host" and not host_header:
            host_header = raw_val.decode("latin-1").strip()
    candidate = x_twin_host or host_header
    if not candidate:
        return ""
    # Strip optional :port (handling IPv6 literals cleanly too).
    if candidate.startswith("["):
        end_bracket = candidate.find("]")
        hostname = candidate[1:end_bracket] if end_bracket != -1 else candidate
    else:
        hostname = candidate.split(":", 1)[0]
    return hostname.strip().lower().rstrip(".")


def _match_twin_subdomain(hostname: str, active_twins: Mapping[str, BaseTwin]) -> str | None:
    if not hostname:
        return None
    parts = hostname.split(".")
    is_twin_host = (
        (len(parts) == 2 and parts[1] == "localhost")
        or (len(parts) == 4 and parts[2] == "twins" and parts[3] == "local")
        or (len(parts) == 3 and parts[2] == "local")
    )
    if not is_twin_host:
        return None
    twin_name = parts[0]
    return twin_name if twin_name in active_twins else None


def _matches_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def _maybe_trailing_slash_stripe_response(
    scope: Mapping[str, Any],
    active_twins: Mapping[str, BaseTwin],
) -> tuple[int, dict[str, Any]] | None:
    """Return Stripe-shaped JSON 401/404 for trailing-slash /v1/ paths instead of 307 redirects."""
    stripe_twin = active_twins.get("stripe")
    if stripe_twin is None:
        return None
    stripe_prefix = stripe_twin.meta.mount_prefix.rstrip("/")
    path = str(scope.get("path", ""))
    if not (path.startswith(f"{stripe_prefix}/v1/") and path.endswith("/")):
        return None
    method = str(scope.get("method", "GET")).upper()
    subpath = path.removeprefix(stripe_prefix)
    headers = {
        k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", ())
    }
    auth_error = stripe_twin.authenticate_request(method, subpath, headers)
    if auth_error is not None:
        return auth_error
    return (
        404,
        {
            "error": {
                "type": "invalid_request_error",
                "message": f"Unrecognized request URL ({method}: {subpath}).",
            }
        },
    )


async def _send_json_response(
    send: Callable[[dict[str, Any]], Awaitable[None]],
    status_code: int,
    payload: Mapping[str, Any],
) -> None:
    body = json.dumps(payload).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class HostRoutingMiddleware:
    """Pure ASGI outermost middleware mapping twin subdomains to mount prefixes."""

    def __init__(
        self,
        app: ASGIApp,
        get_active_twins: Callable[[], Mapping[str, BaseTwin]],
    ) -> None:
        self.app = app
        self._get_active_twins = get_active_twins

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        active_twins = self._get_active_twins()
        hostname = _extract_host_header(scope)
        twin_name = _match_twin_subdomain(hostname, active_twins)
        if twin_name is not None:
            path = str(scope.get("path", "/")) or "/"
            mount_prefix = active_twins[twin_name].meta.mount_prefix.rstrip("/")
            if (
                mount_prefix
                and not any(_matches_prefix(path, pfx) for pfx in _CONTROL_PATH_PREFIXES)
                and not _matches_prefix(path, mount_prefix)
            ):
                normalized_path = path if path.startswith("/") else f"/{path}"
                rewritten = f"{mount_prefix}{normalized_path}"
                scope["path"] = rewritten
                if "raw_path" in scope:
                    scope["raw_path"] = rewritten.encode("latin-1")

        trailing_resp = _maybe_trailing_slash_stripe_response(scope, active_twins)
        if trailing_resp is not None:
            await _send_json_response(send, trailing_resp[0], trailing_resp[1])
            return
        await self.app(scope, receive, send)


def _parse_tables_param(tables: str | None) -> list[str] | None:
    if tables is None or not tables.strip():
        return None
    parsed = [part.strip() for part in tables.split(",") if part.strip()]
    return parsed if parsed else None


def _discover_scenarios(scenarios_root: Path) -> list[dict[str, Any]]:
    if not scenarios_root.is_dir():
        return []
    # Lazy import avoids circular dependency: runner.__init__ -> runner.executor -> server.
    from veritwin.runner.scenario import load_scenarios

    yaml_files = sorted(
        p for p in scenarios_root.rglob("*") if p.is_file() and p.suffix in {".yaml", ".yml"}
    )
    items: list[dict[str, Any]] = []
    for scenario_file in yaml_files:
        try:
            loaded = load_scenarios([scenario_file])
        except Exception:
            continue
        for spec in loaded:
            assertions = spec.assertions
            assertion_count = (
                len(assertions.added)
                + len(assertions.modified)
                + len(assertions.deleted)
                + len(assertions.invariants)
            )
            items.append(
                {
                    "name": spec.name,
                    "description": spec.description,
                    "twins": list(spec.twins),
                    "trials": spec.trials,
                    "chaos_count": len(spec.chaos),
                    "assertion_count": assertion_count,
                    "path": scenario_file.relative_to(scenarios_root).as_posix(),
                }
            )
    return items


def create_app(
    config: ServerConfig | None = None,
    *,
    runtime: VeriTwinRuntime | None = None,
) -> FastAPI:
    """Create a unified FastAPI application mounting active twins and control plane."""
    owns_runtime = runtime is None
    active_runtime = runtime if runtime is not None else VeriTwinRuntime(config or ServerConfig())

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_runtime:
                active_runtime.close()

    app = FastAPI(
        title="VeriTwin",
        version=__version__,
        description="Local stateful SaaS twins, chaos testing, and replay runtime.",
        lifespan=lifespan,
    )
    app.state.runtime = active_runtime
    # Starlette executes middleware in LIFO order:
    # HostRouting (outermost) -> Journal -> Webhook -> Chaos -> routes.
    app.add_middleware(
        ChaosMiddleware,
        engine=active_runtime.chaos_engine,
        get_mount_prefixes=lambda: active_runtime.mount_prefixes,
    )
    app.add_middleware(
        WebhookMiddleware,
        dispatcher=active_runtime.webhooks,
        get_mount_prefixes=lambda: active_runtime.mount_prefixes,
    )
    app.add_middleware(
        JournalMiddleware,
        journal=active_runtime.journal,
        get_mount_prefixes=lambda: active_runtime.mount_prefixes,
        auto_snapshot_mutations=active_runtime.config.auto_snapshot_mutations,
        get_current_snapshot_id=lambda: active_runtime.store.current_snapshot_id,
        take_snapshot=lambda label: active_runtime.store.snapshot(label=label).snapshot_id,
    )
    app.add_middleware(
        HostRoutingMiddleware,
        get_active_twins=lambda: active_runtime.active_twins,
    )

    for name, twin in active_runtime.active_twins.items():
        twin_router = twin.build_router(lambda: active_runtime.store.connection)
        active_runtime.route_coverage[name] = extract_twin_routes(twin, twin_router)
        attach_fidelity_fallback(twin_router, twin, active_runtime.stub_telemetry)
        app.include_router(
            twin_router,
            prefix=twin.meta.mount_prefix,
        )

    app.include_router(active_runtime.mcp_bridge.build_stateless_router(), prefix="/mcp")
    app.include_router(active_runtime.mcp_bridge.build_stateful_router(), prefix="/mcp-legacy")

    @app.get("/health", tags=["control"])
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "twins": sorted(active_runtime.active_twins),
            "active_branch": active_runtime.store.current_branch,
            "current_snapshot_id": active_runtime.store.current_snapshot_id,
        }

    @app.get("/_veritwin/twins", tags=["control"])
    async def list_twins() -> dict[str, Any]:
        items = [
            {
                "name": twin.meta.name,
                "version": twin.meta.version,
                "mount_prefix": twin.meta.mount_prefix,
                "tables": list(twin.meta.tables),
                "description": twin.meta.description,
                "tags": list(twin.meta.tags),
                "tool_count": len(twin.mcp_tools()),
            }
            for twin in active_runtime.active_twins.values()
        ]
        items.sort(key=lambda entry: str(entry["name"]))
        return {"twins": items}

    @app.get("/_veritwin/snapshots", tags=["control"])
    async def list_snapshots() -> dict[str, Any]:
        return {
            "snapshots": [_snapshot_to_dict(s) for s in active_runtime.store.list_snapshots()],
            "baseline_snapshot_id": active_runtime.baseline_snapshot_id,
            "current_snapshot_id": active_runtime.store.current_snapshot_id,
        }

    @app.post("/_veritwin/snapshots", status_code=201, tags=["control"])
    async def create_snapshot(body: CreateSnapshotRequest | None = None) -> JSONResponse:
        label = body.label if body is not None else ""
        handle = active_runtime.store.snapshot(label=label)
        return JSONResponse(content=_snapshot_to_dict(handle), status_code=201)

    @app.post("/_veritwin/snapshots/{snapshot_id}/restore", tags=["control"])
    async def restore_snapshot(snapshot_id: str) -> dict[str, Any]:
        try:
            latency_ms = active_runtime.store.restore(snapshot_id)
        except SnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        active_runtime.ensure_twin_schemas()
        return {"snapshot_id": snapshot_id, "latency_ms": round(latency_ms, 3)}

    @app.post("/_veritwin/reset", tags=["control"])
    async def reset_to_baseline() -> dict[str, Any]:
        latency_ms = active_runtime.reset()
        return {
            "snapshot_id": active_runtime.baseline_snapshot_id,
            "latency_ms": round(latency_ms, 3),
        }

    @app.get("/_veritwin/diff", tags=["control"])
    async def diff_snapshots(
        from_snapshot: str | None = Query(default=None),
        to_snapshot: str | None = Query(default=None),
        from_alias: str | None = Query(default=None, alias="from"),
        to_alias: str | None = Query(default=None, alias="to"),
        tables: str | None = Query(default=None),
    ) -> dict[str, Any]:
        before_id = from_snapshot or from_alias
        after_id = to_snapshot or to_alias
        if not before_id or not after_id:
            raise HTTPException(
                status_code=400,
                detail="Both 'from_snapshot' (or 'from') and 'to_snapshot' (or 'to') are required.",
            )
        try:
            state_diff = active_runtime.store.diff(
                before_id,
                after_id,
                tables=_parse_tables_param(tables),
            )
        except SnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return state_diff.to_dict()

    @app.get("/_veritwin/branches", tags=["control"])
    async def list_branches() -> dict[str, Any]:
        return {
            "active_branch": active_runtime.store.current_branch,
            "branches": [_branch_to_dict(b) for b in active_runtime.store.list_branches()],
        }

    @app.post("/_veritwin/branches", status_code=201, tags=["control"])
    async def create_branch(body: CreateBranchRequest) -> JSONResponse:
        try:
            info = active_runtime.store.create_branch(
                body.name,
                from_snapshot_id=body.from_snapshot_id,
                checkout=body.checkout,
            )
        except BranchAlreadyExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SnapshotNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BranchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(content=_branch_to_dict(info), status_code=201)

    @app.post("/_veritwin/branches/{name:path}/checkout", tags=["control"])
    async def checkout_branch(name: str) -> dict[str, Any]:
        try:
            latency_ms = active_runtime.store.checkout_branch(name)
        except BranchNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        active_runtime.ensure_twin_schemas()
        return {
            "active_branch": active_runtime.store.current_branch,
            "snapshot_id": active_runtime.store.current_snapshot_id,
            "latency_ms": round(latency_ms, 3),
        }

    @app.get("/_veritwin/mcp/config", tags=["control"])
    async def get_mcp_config() -> dict[str, Any]:
        return {
            "elicitation_mode": active_runtime.mcp_bridge.elicitation_mode,
            "stateless_protocol_version": MCP_PROTOCOL_STATELESS,
            "stateful_protocol_version": MCP_PROTOCOL_STATEFUL,
            "tool_count": active_runtime.mcp_bridge.tool_count,
            "active_sessions": active_runtime.mcp_bridge.active_session_count,
        }

    @app.post("/_veritwin/mcp/config", tags=["control"])
    async def update_mcp_config(body: MCPConfigRequest) -> dict[str, Any]:
        active_runtime.mcp_bridge.set_elicitation_mode(body.elicitation_mode)
        return {"elicitation_mode": active_runtime.mcp_bridge.elicitation_mode}

    @app.get("/_veritwin/chaos/rules", tags=["control"])
    async def list_chaos_rules() -> dict[str, Any]:
        return {"rules": [r.model_dump() for r in active_runtime.chaos_engine.list_rules()]}

    @app.put("/_veritwin/chaos/rules", tags=["control"])
    async def replace_chaos_rules(rules: list[ChaosRule]) -> dict[str, Any]:
        active_runtime.chaos_engine.set_rules(rules)
        return {"rules": [r.model_dump() for r in active_runtime.chaos_engine.list_rules()]}

    @app.post("/_veritwin/chaos/rules", status_code=201, tags=["control"])
    async def add_chaos_rule(rule: ChaosRule) -> JSONResponse:
        active_runtime.chaos_engine.add_rule(rule)
        return JSONResponse(content=rule.model_dump(), status_code=201)

    @app.delete("/_veritwin/chaos/rules/{rule_id}", tags=["control"])
    async def delete_chaos_rule(rule_id: str) -> dict[str, Any]:
        removed = active_runtime.chaos_engine.remove_rule(rule_id)
        if not removed:
            raise HTTPException(status_code=404, detail=f"Chaos rule {rule_id!r} not found.")
        return {"deleted": rule_id}

    @app.post("/_veritwin/chaos/reset", tags=["control"])
    async def reset_chaos_counters() -> dict[str, Any]:
        active_runtime.chaos_engine.reset_counters()
        return {"reset": True}

    @app.get("/_veritwin/chaos/rate-limits", tags=["control"])
    async def list_rate_limits() -> dict[str, Any]:
        return {"rules": [r.model_dump() for r in active_runtime.chaos_engine.list_rate_limits()]}

    @app.put("/_veritwin/chaos/rate-limits", tags=["control"])
    async def replace_rate_limits(rules: list[RateLimitRule]) -> dict[str, Any]:
        active_runtime.chaos_engine.set_rate_limits(rules)
        return {"rules": [r.model_dump() for r in active_runtime.chaos_engine.list_rate_limits()]}

    @app.post("/_veritwin/chaos/rate-limits", status_code=201, tags=["control"])
    async def add_rate_limit(rule: RateLimitRule) -> JSONResponse:
        active_runtime.chaos_engine.add_rate_limit(rule)
        return JSONResponse(content=rule.model_dump(), status_code=201)

    @app.delete("/_veritwin/chaos/rate-limits/{rule_id}", tags=["control"])
    async def delete_rate_limit(rule_id: str) -> dict[str, Any]:
        removed = active_runtime.chaos_engine.remove_rate_limit(rule_id)
        if not removed:
            raise HTTPException(status_code=404, detail=f"Rate limit rule {rule_id!r} not found.")
        return {"deleted": rule_id}

    @app.get("/_veritwin/webhooks", tags=["control"])
    async def list_webhooks() -> dict[str, Any]:
        return {
            "subscriptions": active_runtime.webhooks.list_subscriptions(mask_secrets=True),
            "deliveries": [d.to_dict() for d in active_runtime.webhooks.list_deliveries()],
        }

    @app.post("/_veritwin/webhooks", status_code=201, tags=["control"])
    async def create_webhook(subscription: WebhookSubscription) -> JSONResponse:
        created = active_runtime.webhooks.register(subscription)
        return JSONResponse(content=created.model_dump(), status_code=201)

    @app.delete("/_veritwin/webhooks/deliveries", tags=["control"])
    async def clear_webhook_deliveries() -> dict[str, Any]:
        active_runtime.webhooks.clear_deliveries()
        return {"cleared": True}

    @app.delete("/_veritwin/webhooks/{webhook_id}", tags=["control"])
    async def delete_webhook(webhook_id: str) -> dict[str, Any]:
        removed = active_runtime.webhooks.remove(webhook_id)
        if not removed:
            raise HTTPException(status_code=404, detail=f"Webhook {webhook_id!r} not found.")
        return {"deleted": webhook_id}

    @app.get("/_veritwin/coverage", tags=["control"])
    async def get_coverage(service: str | None = Query(default=None)) -> dict[str, Any]:
        if service is not None:
            key = service.strip().lower()
            entry = active_runtime.route_coverage.get(key)
            if entry is None:
                raise HTTPException(status_code=404, detail=f"Twin {service!r} not found.")
            return {"coverage": {key: entry}}
        return {"coverage": dict(active_runtime.route_coverage)}

    @app.get("/_veritwin/stub-hits", tags=["control"])
    async def get_stub_hits(service: str | None = Query(default=None)) -> dict[str, Any]:
        return active_runtime.stub_telemetry.report(service=service)

    @app.delete("/_veritwin/stub-hits", tags=["control"])
    async def clear_stub_hits() -> dict[str, Any]:
        active_runtime.stub_telemetry.clear()
        return {"cleared": True}

    @app.get("/_veritwin/events", tags=["control"])
    async def list_events(
        service: str | None = Query(default=None),
        protocol: str | None = Query(default=None),
        since_step: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        events = active_runtime.journal.list_events(
            service=service,
            protocol=protocol,
            since_step=since_step,
        )
        return {"events": [evt.to_dict() for evt in events]}

    @app.delete("/_veritwin/events", tags=["control"])
    async def clear_events() -> dict[str, Any]:
        active_runtime.journal.clear()
        return {"cleared": True}

    @app.get("/_veritwin/scenarios", tags=["control"])
    async def list_scenarios() -> dict[str, Any]:
        scenarios_root = (
            active_runtime.config.scenarios_dir
            if active_runtime.config.scenarios_dir is not None
            else Path("scenarios")
        )
        return {"scenarios": _discover_scenarios(scenarios_root)}

    ui_dist_root = (
        active_runtime.config.ui_dist_dir
        if active_runtime.config.ui_dist_dir is not None
        else Path(__file__).resolve().parent / "ui_dist"
    ).resolve()

    def _serve_ui_index() -> Response:
        index_path = ui_dist_root / "index.html"
        if not index_path.is_file():
            return JSONResponse(status_code=503, content={"detail": _UI_NOT_BUILT_DETAIL})
        return FileResponse(index_path)

    @app.get("/ui", include_in_schema=False)
    @app.get("/ui/", include_in_schema=False)
    async def ui_index() -> Response:
        return _serve_ui_index()

    @app.get("/ui/{asset_path:path}", include_in_schema=False)
    async def ui_asset(asset_path: str) -> Response:
        if "\x00" in asset_path:
            raise HTTPException(status_code=404, detail="Not found.")
        normalized = asset_path.replace("\\", "/")
        parts = [part for part in normalized.split("/") if part]
        if any(part == ".." for part in parts):
            raise HTTPException(status_code=404, detail="Not found.")
        if not parts:
            return _serve_ui_index()
        try:
            candidate = (ui_dist_root / normalized.lstrip("/")).resolve()
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=404, detail="Not found.") from exc
        if not candidate.is_relative_to(ui_dist_root):
            raise HTTPException(status_code=404, detail="Not found.")
        index_path = ui_dist_root / "index.html"
        if not index_path.is_file():
            return JSONResponse(status_code=503, content={"detail": _UI_NOT_BUILT_DETAIL})
        if candidate.is_file():
            return FileResponse(candidate)
        if parts[0] == "assets" or "." in parts[-1]:
            raise HTTPException(status_code=404, detail="Not found.")
        return FileResponse(index_path)

    @app.websocket("/_veritwin/ws/events")
    async def stream_events(websocket: WebSocket) -> None:
        await websocket.accept()
        queue = active_runtime.journal.subscribe()
        try:
            while True:
                event_payload = await queue.get()
                await websocket.send_json(event_payload)
        except WebSocketDisconnect:
            return
        finally:
            active_runtime.journal.unsubscribe(queue)

    return app


__all__ = [
    "CreateBranchRequest",
    "CreateSnapshotRequest",
    "HostRoutingMiddleware",
    "MCPConfigRequest",
    "ServerConfig",
    "VeriTwinRuntime",
    "create_app",
]
