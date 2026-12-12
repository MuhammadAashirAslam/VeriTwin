"""Dual-era Model Context Protocol (MCP) bridge for VeriTwin plugins.

Supports:
- Stateless Streamable HTTP (protocol revision ``2026-07-28``) at ``/mcp``
- Stateful sessioned HTTP/SSE (protocol revision ``2025-11-25``) at ``/mcp-legacy``
- NDJSON ``stdio`` transport for desktop and CLI coding agents
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TextIO

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from veritwin import __version__
from veritwin.core.contracts import BaseTwin, MCPToolSpec

MCP_PROTOCOL_STATELESS = "2026-07-28"
MCP_PROTOCOL_STATEFUL = "2025-11-25"
ELICITATION_HEADER = "x-veritwin-elicitation-approved"
SESSION_HEADER = "mcp-session-id"
PROTOCOL_HEADER = "mcp-protocol-version"

type ElicitationMode = Literal["auto", "require"]


@dataclass(frozen=True, slots=True)
class MCPSession:
    """Active stateful MCP session created via ``initialize`` on ``/mcp-legacy``."""

    session_id: str
    protocol_version: str
    client_info: dict[str, Any]
    created_at_ns: int
    initialized: bool = False


@dataclass(frozen=True, slots=True)
class MCPCallRecord:
    """Structured telemetry emitted to optional journal hooks after an MCP tool call."""

    service: str
    tool_name: str
    protocol_version: str
    arguments: dict[str, Any]
    status_code: int
    response_payload: Any
    latency_ms: float
    mutated_state: bool
    injected_faults: tuple[dict[str, Any], ...] = ()
    snapshot_before_id: str | None = None
    snapshot_after_id: str | None = None


@dataclass(frozen=True, slots=True)
class MCPPreHookResult:
    """Outcome of an optional pre-call hook (e.g. ChaosEngine) on an MCP tool invocation."""

    short_circuit_error: dict[str, Any] | None = None
    status_code: int = 200
    injected_faults: tuple[dict[str, Any], ...] = ()
    context: Any = None


@dataclass(frozen=True, slots=True)
class MCPPostHookResult:
    """Outcome of an optional post-call hook (e.g. indirect prompt-injection mutation)."""

    result: Any
    injected_faults: tuple[dict[str, Any], ...] = ()


type MCPPreHook = Callable[[str, str, dict[str, Any]], Awaitable[MCPPreHookResult]]
type MCPPostHook = Callable[[str, str, Any, Any], Awaitable[MCPPostHookResult]]
type MCPJournalHook = Callable[[MCPCallRecord], None]
type MCPSnapshotHook = Callable[[], str | None]


def _jsonrpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _jsonrpc_error(
    request_id: Any,
    code: int,
    message: str,
    *,
    data: Any = None,
) -> dict[str, Any]:
    error_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error_obj["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error_obj}


def _parse_bool_header(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes"}


def _error_payload_from_exc(exc: Exception) -> dict[str, Any]:
    to_envelope = getattr(exc, "to_envelope", None)
    if callable(to_envelope):
        envelope = to_envelope()
        if isinstance(envelope, dict):
            return envelope
    payload: dict[str, Any] = {"error": str(exc)}
    code = getattr(exc, "code", None)
    if code is not None:
        payload["code"] = code
    return payload


class MCPBridge:
    """Mounts all twin MCP tools over stateless HTTP, stateful HTTP/SSE, and stdio."""

    def __init__(
        self,
        twins: Sequence[BaseTwin],
        get_conn: Callable[[], sqlite3.Connection],
        *,
        elicitation_mode: ElicitationMode = "auto",
        pre_hook: MCPPreHook | None = None,
        post_hook: MCPPostHook | None = None,
        journal_hook: MCPJournalHook | None = None,
        snapshot_before_hook: MCPSnapshotHook | None = None,
        snapshot_after_hook: MCPSnapshotHook | None = None,
    ) -> None:
        self._get_conn = get_conn
        self._tools: dict[str, tuple[str, MCPToolSpec]] = {}
        self._sessions: dict[str, MCPSession] = {}
        self.elicitation_mode: ElicitationMode = elicitation_mode
        self.pre_hook: MCPPreHook | None = pre_hook
        self.post_hook: MCPPostHook | None = post_hook
        self.journal_hook: MCPJournalHook | None = journal_hook
        self.snapshot_before_hook: MCPSnapshotHook | None = snapshot_before_hook
        self.snapshot_after_hook: MCPSnapshotHook | None = snapshot_after_hook

        for twin in twins:
            twin_name = twin.meta.name
            for spec in twin.mcp_tools():
                if spec.name in self._tools:
                    owner = self._tools[spec.name][0]
                    raise ValueError(
                        f"Duplicate MCP tool {spec.name!r} declared by both "
                        f"{owner!r} and {twin_name!r}."
                    )
                self._tools[spec.name] = (twin_name, spec)

    @property
    def tool_count(self) -> int:
        return len(self._tools)

    @property
    def active_session_count(self) -> int:
        return len(self._sessions)

    def tool_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    def owner_of_tool(self, tool_name: str) -> str | None:
        entry = self._tools.get(tool_name)
        return entry[0] if entry is not None else None

    def set_elicitation_mode(self, mode: ElicitationMode) -> None:
        if mode not in {"auto", "require"}:
            raise ValueError(f"Unsupported elicitation mode {mode!r}. Use 'auto' or 'require'.")
        self.elicitation_mode = mode

    def _build_initialize_result(self, protocol_version: str) -> dict[str, Any]:
        return {
            "protocolVersion": protocol_version,
            "capabilities": {
                "tools": {"listChanged": False},
                "elicitation": {"supported": True},
            },
            "serverInfo": {"name": "veritwin", "version": __version__},
        }

    def _list_tools_result(self) -> dict[str, Any]:
        tools = [
            {
                "name": spec.name,
                "description": spec.description,
                "inputSchema": spec.input_schema,
                "annotations": {
                    "readOnlyHint": not spec.mutates_state,
                    "destructiveHint": spec.requires_elicitation,
                },
            }
            for _, spec in (self._tools[name] for name in sorted(self._tools))
        ]
        return {"tools": tools}

    async def _invoke_tool(
        self,
        request_id: Any,
        params: dict[str, Any],
        *,
        protocol_version: str,
        elicitation_approved: bool,
    ) -> dict[str, Any]:
        tool_name = params.get("name")
        if not isinstance(tool_name, str) or tool_name not in self._tools:
            return _jsonrpc_error(request_id, -32602, f"Unknown MCP tool: {tool_name!r}")

        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return _jsonrpc_error(
                request_id,
                -32602,
                f"Tool {tool_name!r} arguments must be a JSON object.",
            )

        meta = params.get("_meta")
        meta_approved = isinstance(meta, dict) and bool(meta.get("elicitation_approved", False))
        service_name, spec = self._tools[tool_name]
        start_ns = time.perf_counter_ns()
        faults: list[dict[str, Any]] = []
        hook_context: Any = None

        if self.pre_hook is not None:
            pre = await self.pre_hook(service_name, tool_name, arguments)
            faults.extend(pre.injected_faults)
            hook_context = pre.context
            if pre.short_circuit_error is not None:
                latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
                err_code = int(pre.short_circuit_error.get("code", -32000))
                err_msg = str(pre.short_circuit_error.get("message", "Injected MCP fault"))
                err_data = pre.short_circuit_error.get("data")
                response = _jsonrpc_error(request_id, err_code, err_msg, data=err_data)
                self._emit_journal(
                    service=service_name,
                    tool_name=tool_name,
                    protocol_version=protocol_version,
                    arguments=arguments,
                    status_code=pre.status_code,
                    response_payload=response,
                    latency_ms=latency_ms,
                    mutated_state=False,
                    injected_faults=tuple(faults),
                )
                return response

        if (
            self.elicitation_mode == "require"
            and spec.requires_elicitation
            and not (elicitation_approved or meta_approved)
        ):
            input_required = {
                "type": "input_required",
                "tool": tool_name,
                "arguments": arguments,
                "prompt": f"Approval required before executing {tool_name}.",
            }
            tool_result: dict[str, Any] = {
                "content": [{"type": "text", "text": json.dumps(input_required)}],
                "structuredContent": input_required,
                "isError": False,
            }
            latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            self._emit_journal(
                service=service_name,
                tool_name=tool_name,
                protocol_version=protocol_version,
                arguments=arguments,
                status_code=200,
                response_payload=input_required,
                latency_ms=latency_ms,
                mutated_state=False,
                injected_faults=tuple(faults),
            )
            return _jsonrpc_result(request_id, tool_result)

        snap_before: str | None = None
        if spec.mutates_state and self.snapshot_before_hook is not None:
            snap_before = self.snapshot_before_hook()

        try:
            raw_result = await spec.handler(self._get_conn(), arguments)
            is_error = False
            status_code = 200
        except Exception as exc:
            raw_result = _error_payload_from_exc(exc)
            is_error = True
            status_code = int(getattr(exc, "status_code", 400))

        if self.post_hook is not None and not is_error:
            post = await self.post_hook(service_name, tool_name, raw_result, hook_context)
            raw_result = post.result
            faults.extend(post.injected_faults)

        snap_after: str | None = None
        if spec.mutates_state and not is_error and self.snapshot_after_hook is not None:
            snap_after = self.snapshot_after_hook()

        latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        tool_result = {
            "content": [{"type": "text", "text": json.dumps(raw_result)}],
            "structuredContent": raw_result,
            "isError": is_error,
        }
        self._emit_journal(
            service=service_name,
            tool_name=tool_name,
            protocol_version=protocol_version,
            arguments=arguments,
            status_code=status_code,
            response_payload=raw_result,
            latency_ms=latency_ms,
            mutated_state=spec.mutates_state and not is_error,
            injected_faults=tuple(faults),
            snapshot_before_id=snap_before,
            snapshot_after_id=snap_after,
        )
        return _jsonrpc_result(request_id, tool_result)

    def _emit_journal(
        self,
        *,
        service: str,
        tool_name: str,
        protocol_version: str,
        arguments: dict[str, Any],
        status_code: int,
        response_payload: Any,
        latency_ms: float,
        mutated_state: bool,
        injected_faults: tuple[dict[str, Any], ...] = (),
        snapshot_before_id: str | None = None,
        snapshot_after_id: str | None = None,
    ) -> None:
        if self.journal_hook is None:
            return
        self.journal_hook(
            MCPCallRecord(
                service=service,
                tool_name=tool_name,
                protocol_version=protocol_version,
                arguments=arguments,
                status_code=status_code,
                response_payload=response_payload,
                latency_ms=latency_ms,
                mutated_state=mutated_state,
                injected_faults=injected_faults,
                snapshot_before_id=snapshot_before_id,
                snapshot_after_id=snapshot_after_id,
            )
        )

    async def dispatch_jsonrpc(
        self,
        message: dict[str, Any],
        *,
        protocol_version: str = MCP_PROTOCOL_STATELESS,
        elicitation_approved: bool = False,
    ) -> dict[str, Any] | None:
        """Dispatch a single JSON-RPC 2.0 MCP message."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(None, -32600, "Invalid JSON-RPC 2.0 request.")

        method = message.get("method")
        request_id = message.get("id")
        is_notification = "id" not in message

        if not isinstance(method, str) or not method:
            return _jsonrpc_error(request_id, -32600, "Missing or invalid JSON-RPC method.")

        if method == "notifications/initialized":
            return None

        if is_notification and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return _jsonrpc_result(request_id, self._build_initialize_result(protocol_version))

        if method == "ping":
            return _jsonrpc_result(request_id, {})

        if method == "tools/list":
            return _jsonrpc_result(request_id, self._list_tools_result())

        if method == "tools/call":
            params = message.get("params")
            if not isinstance(params, dict):
                return _jsonrpc_error(request_id, -32602, "tools/call requires object params.")
            return await self._invoke_tool(
                request_id,
                params,
                protocol_version=protocol_version,
                elicitation_approved=elicitation_approved,
            )

        return _jsonrpc_error(request_id, -32601, f"Method not found: {method!r}")

    def build_stateless_router(self) -> APIRouter:
        """Build the stateless Streamable HTTP router (MCP revision 2026-07-28)."""
        router = APIRouter(tags=["mcp"])

        @router.post("")
        @router.post("/")
        async def stateless_post(request: Request) -> Response:
            try:
                body = json.loads((await request.body()).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return JSONResponse(
                    content=_jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                    status_code=400,
                    headers={PROTOCOL_HEADER: MCP_PROTOCOL_STATELESS},
                )

            approved = _parse_bool_header(request.headers.get(ELICITATION_HEADER))
            response = await self.dispatch_jsonrpc(
                body,
                protocol_version=MCP_PROTOCOL_STATELESS,
                elicitation_approved=approved,
            )
            if response is None:
                return Response(
                    status_code=202,
                    headers={PROTOCOL_HEADER: MCP_PROTOCOL_STATELESS},
                )
            return JSONResponse(
                content=response,
                headers={PROTOCOL_HEADER: MCP_PROTOCOL_STATELESS},
            )

        return router

    def build_stateful_router(self) -> APIRouter:
        """Build the stateful sessioned HTTP/SSE router (MCP revision 2025-11-25)."""
        router = APIRouter(tags=["mcp-legacy"])

        def _require_session(request: Request) -> MCPSession | JSONResponse:
            session_id = request.headers.get(SESSION_HEADER)
            if not session_id:
                return JSONResponse(
                    content=_jsonrpc_error(
                        None,
                        -32600,
                        "Missing Mcp-Session-Id header for stateful MCP session.",
                    ),
                    status_code=400,
                    headers={PROTOCOL_HEADER: MCP_PROTOCOL_STATEFUL},
                )
            session = self._sessions.get(session_id)
            if session is None:
                return JSONResponse(
                    content=_jsonrpc_error(
                        None,
                        -32600,
                        f"Unknown or closed MCP session: {session_id!r}.",
                    ),
                    status_code=404,
                    headers={PROTOCOL_HEADER: MCP_PROTOCOL_STATEFUL},
                )
            return session

        @router.post("")
        @router.post("/")
        async def stateful_post(request: Request) -> Response:
            try:
                body = json.loads((await request.body()).decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return JSONResponse(
                    content=_jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                    status_code=400,
                    headers={PROTOCOL_HEADER: MCP_PROTOCOL_STATEFUL},
                )

            if isinstance(body, dict) and body.get("method") == "initialize":
                session_id = f"mcp_sess_{uuid.uuid4().hex}"
                params = body.get("params")
                client_info = (
                    params.get("clientInfo", {})
                    if isinstance(params, dict) and isinstance(params.get("clientInfo"), dict)
                    else {}
                )
                session = MCPSession(
                    session_id=session_id,
                    protocol_version=MCP_PROTOCOL_STATEFUL,
                    client_info=client_info,
                    created_at_ns=time.time_ns(),
                )
                self._sessions[session_id] = session
                response = await self.dispatch_jsonrpc(
                    body,
                    protocol_version=MCP_PROTOCOL_STATEFUL,
                )
                return JSONResponse(
                    content=response,
                    headers={
                        PROTOCOL_HEADER: MCP_PROTOCOL_STATEFUL,
                        SESSION_HEADER: session_id,
                    },
                )

            session_or_err = _require_session(request)
            if isinstance(session_or_err, JSONResponse):
                return session_or_err

            if isinstance(body, dict) and body.get("method") == "notifications/initialized":
                self._sessions[session_or_err.session_id] = MCPSession(
                    session_id=session_or_err.session_id,
                    protocol_version=session_or_err.protocol_version,
                    client_info=session_or_err.client_info,
                    created_at_ns=session_or_err.created_at_ns,
                    initialized=True,
                )
                return Response(
                    status_code=202,
                    headers={
                        PROTOCOL_HEADER: MCP_PROTOCOL_STATEFUL,
                        SESSION_HEADER: session_or_err.session_id,
                    },
                )

            approved = _parse_bool_header(request.headers.get(ELICITATION_HEADER))
            response = await self.dispatch_jsonrpc(
                body,
                protocol_version=MCP_PROTOCOL_STATEFUL,
                elicitation_approved=approved,
            )
            headers = {
                PROTOCOL_HEADER: MCP_PROTOCOL_STATEFUL,
                SESSION_HEADER: session_or_err.session_id,
            }
            if response is None:
                return Response(status_code=202, headers=headers)
            return JSONResponse(content=response, headers=headers)

        @router.get("")
        @router.get("/")
        async def stateful_sse_ready(request: Request) -> Response:
            session_or_err = _require_session(request)
            if isinstance(session_or_err, JSONResponse):
                return session_or_err
            return Response(
                content=": ready\n\n",
                media_type="text/event-stream",
                headers={
                    PROTOCOL_HEADER: MCP_PROTOCOL_STATEFUL,
                    SESSION_HEADER: session_or_err.session_id,
                    "Cache-Control": "no-cache",
                },
            )

        @router.delete("")
        @router.delete("/")
        async def stateful_delete(request: Request) -> Response:
            session_or_err = _require_session(request)
            if isinstance(session_or_err, JSONResponse):
                return session_or_err
            del self._sessions[session_or_err.session_id]
            return Response(
                status_code=204,
                headers={PROTOCOL_HEADER: MCP_PROTOCOL_STATEFUL},
            )

        return router

    async def handle_stdio_line(self, raw_line: str) -> str | None:
        """Process a single NDJSON line from stdio and return a serialized JSON-RPC response."""
        stripped = raw_line.strip()
        if not stripped:
            return None
        try:
            message = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return json.dumps(_jsonrpc_error(None, -32700, f"Parse error: {exc}"))
        response = await self.dispatch_jsonrpc(message, protocol_version=MCP_PROTOCOL_STATEFUL)
        if response is None:
            return None
        return json.dumps(response)

    async def serve_stdio(self, reader: TextIO, writer: TextIO) -> None:
        """Serve MCP JSON-RPC messages line-by-line over text stdio streams."""
        loop = asyncio.get_running_loop()
        while True:
            line = await loop.run_in_executor(None, reader.readline)
            if not line:
                break
            reply = await self.handle_stdio_line(line)
            if reply is not None:
                writer.write(reply + "\n")
                writer.flush()


__all__ = [
    "ELICITATION_HEADER",
    "MCP_PROTOCOL_STATEFUL",
    "MCP_PROTOCOL_STATELESS",
    "PROTOCOL_HEADER",
    "SESSION_HEADER",
    "ElicitationMode",
    "MCPBridge",
    "MCPCallRecord",
    "MCPJournalHook",
    "MCPPostHook",
    "MCPPostHookResult",
    "MCPPreHook",
    "MCPPreHookResult",
    "MCPSession",
    "MCPSnapshotHook",
]
