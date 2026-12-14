"""Unified FastAPI runtime and control plane for VeriTwin."""

from __future__ import annotations

import importlib
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from veritwin import __version__
from veritwin.core.chaos import (
    ChaosEngine,
    ChaosMiddleware,
    ChaosRule,
)
from veritwin.core.contracts import BaseTwin
from veritwin.core.mcp_bridge import (
    MCP_PROTOCOL_STATEFUL,
    MCP_PROTOCOL_STATELESS,
    ElicitationMode,
    MCPBridge,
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
                fixture = explicit_seeds.get(name)
                if fixture is None and config.use_default_seeds:
                    fixture = _load_default_seed(name)
                twin.initialize(self.store.connection, fixture)
                self.active_twins[name] = twin

            baseline = self.store.snapshot(label="initial")
            self.baseline_snapshot_id = baseline.snapshot_id
            self.chaos_engine = ChaosEngine(config.chaos_rules)

            async def _mcp_pre_chaos(
                service: str,
                tool_name: str,
                _args: dict[str, Any],
            ) -> MCPPreHookResult:
                import asyncio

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

            self.mcp_bridge = MCPBridge(
                list(self.active_twins.values()),
                lambda: self.store.connection,
                elicitation_mode=config.elicitation_mode,
                pre_hook=_mcp_pre_chaos,
                post_hook=_mcp_post_chaos,
            )
        except Exception:
            self.store.close()
            raise

    @property
    def mount_prefixes(self) -> dict[str, str]:
        """Map mounted URL prefixes (e.g. '/stripe') to twin names."""
        return {twin.meta.mount_prefix: name for name, twin in self.active_twins.items()}

    def reset(self) -> float:
        """Restore the live database to the initial baseline snapshot."""
        return self.store.restore(self.baseline_snapshot_id)

    def close(self) -> None:
        """Close underlying SQLite resources."""
        if not self._closed:
            self.store.close()
            self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


def _parse_tables_param(tables: str | None) -> list[str] | None:
    if tables is None or not tables.strip():
        return None
    parsed = [part.strip() for part in tables.split(",") if part.strip()]
    return parsed if parsed else None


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
    app.add_middleware(
        ChaosMiddleware,
        engine=active_runtime.chaos_engine,
        get_mount_prefixes=lambda: active_runtime.mount_prefixes,
    )

    for twin in active_runtime.active_twins.values():
        app.include_router(
            twin.build_router(lambda: active_runtime.store.connection),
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

    return app


__all__ = [
    "CreateBranchRequest",
    "CreateSnapshotRequest",
    "MCPConfigRequest",
    "ServerConfig",
    "VeriTwinRuntime",
    "create_app",
]
