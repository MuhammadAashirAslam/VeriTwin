"""Chronicle-ready BoundaryEnvelope event journal and live WebSocket broadcast middleware."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import orjson

type BoundaryProtocol = Literal["rest", "mcp"]

_MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_SENSITIVE_HEADERS: frozenset[str] = frozenset({"authorization", "proxy-authorization", "cookie"})


def _redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    sanitized: dict[str, str] = {}
    for key, val in headers.items():
        lower = key.lower()
        if lower in _SENSITIVE_HEADERS:
            scheme = val.split(" ", 1)[0] if " " in val else ""
            sanitized[lower] = f"{scheme} [REDACTED]".strip() if scheme else "[REDACTED]"
        else:
            sanitized[lower] = val
    return sanitized


def _decode_payload(raw_bytes: bytes, content_type: str | None) -> Any:
    if not raw_bytes:
        return None
    text = raw_bytes.decode("utf-8", errors="replace")
    if content_type and "json" in content_type.lower():
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return text


@dataclass(frozen=True, slots=True)
class BoundaryEnvelope:
    """Immutable record of a single REST or MCP boundary crossing."""

    step_index: int
    timestamp_ns: int
    protocol: BoundaryProtocol
    service: str
    method: str
    path_or_tool: str
    request_headers: dict[str, str]
    request_body: Any
    status_code: int
    response_body: Any
    latency_ms: float
    mutated_state: bool
    snapshot_before_id: str | None = None
    snapshot_after_id: str | None = None
    injected_faults: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "timestamp_ns": self.timestamp_ns,
            "protocol": self.protocol,
            "service": self.service,
            "method": self.method,
            "path_or_tool": self.path_or_tool,
            "request_headers": dict(self.request_headers),
            "request_body": self.request_body,
            "status_code": self.status_code,
            "response_body": self.response_body,
            "latency_ms": self.latency_ms,
            "mutated_state": self.mutated_state,
            "snapshot_before_id": self.snapshot_before_id,
            "snapshot_after_id": self.snapshot_after_id,
            "injected_faults": [dict(f) for f in self.injected_faults],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BoundaryEnvelope:
        protocol_raw = str(data["protocol"])
        if protocol_raw not in {"rest", "mcp"}:
            raise ValueError(f"Unsupported BoundaryEnvelope protocol: {protocol_raw!r}")
        protocol: BoundaryProtocol = "rest" if protocol_raw == "rest" else "mcp"
        raw_faults = data.get("injected_faults", ())
        return cls(
            step_index=int(data["step_index"]),
            timestamp_ns=int(data["timestamp_ns"]),
            protocol=protocol,
            service=str(data["service"]),
            method=str(data["method"]),
            path_or_tool=str(data["path_or_tool"]),
            request_headers={
                str(k): str(v) for k, v in dict(data.get("request_headers", {})).items()
            },
            request_body=data.get("request_body"),
            status_code=int(data["status_code"]),
            response_body=data.get("response_body"),
            latency_ms=float(data["latency_ms"]),
            mutated_state=bool(data["mutated_state"]),
            snapshot_before_id=data.get("snapshot_before_id"),
            snapshot_after_id=data.get("snapshot_after_id"),
            injected_faults=tuple(dict(item) for item in raw_faults),
        )


class EventJournal:
    """Ordered in-memory journal of BoundaryEnvelopes with live subscriber fan-out."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: list[BoundaryEnvelope] = []
        self._next_step = 1
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def record(
        self,
        *,
        protocol: BoundaryProtocol,
        service: str,
        method: str,
        path_or_tool: str,
        request_headers: Mapping[str, str] | None = None,
        request_body: Any = None,
        status_code: int,
        response_body: Any = None,
        latency_ms: float,
        mutated_state: bool,
        snapshot_before_id: str | None = None,
        snapshot_after_id: str | None = None,
        injected_faults: tuple[dict[str, Any], ...] = (),
        timestamp_ns: int | None = None,
    ) -> BoundaryEnvelope:
        with self._lock:
            step_index = self._next_step
            self._next_step += 1
            envelope = BoundaryEnvelope(
                step_index=step_index,
                timestamp_ns=timestamp_ns if timestamp_ns is not None else time.time_ns(),
                protocol=protocol,
                service=service,
                method=method,
                path_or_tool=path_or_tool,
                request_headers=_redact_headers(request_headers or {}),
                request_body=request_body,
                status_code=status_code,
                response_body=response_body,
                latency_ms=round(latency_ms, 3),
                mutated_state=mutated_state,
                snapshot_before_id=snapshot_before_id,
                snapshot_after_id=snapshot_after_id,
                injected_faults=injected_faults,
            )
            self._events.append(envelope)
            subscribers = list(self._subscribers)

        payload = envelope.to_dict()
        for queue in subscribers:
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    continue
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                continue
        return envelope

    def list_events(
        self,
        *,
        service: str | None = None,
        protocol: str | None = None,
        since_step: int = 0,
    ) -> list[BoundaryEnvelope]:
        with self._lock:
            snapshot = list(self._events)
        results: list[BoundaryEnvelope] = []
        for evt in snapshot:
            if evt.step_index <= since_step:
                continue
            if service is not None and evt.service.lower() != service.lower():
                continue
            if protocol is not None and evt.protocol != protocol:
                continue
            results.append(evt)
        return results

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._next_step = 1

    def subscribe(self, maxsize: int = 256) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        with self._lock:
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(queue)

    def export_jsonl(self, path: Path) -> int:
        """Write all recorded BoundaryEnvelopes as newline-delimited JSON."""
        events = self.list_events()
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [orjson.dumps(evt.to_dict()) for evt in events]
        path.write_bytes(b"\n".join(lines) + (b"\n" if lines else b""))
        return len(events)

    @staticmethod
    def load_jsonl(path: Path) -> list[BoundaryEnvelope]:
        """Load BoundaryEnvelopes from a newline-delimited JSON file."""
        envelopes: list[BoundaryEnvelope] = []
        for raw_line in path.read_bytes().splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            envelopes.append(BoundaryEnvelope.from_dict(orjson.loads(stripped)))
        return envelopes


type ASGIApp = Callable[
    [
        dict[str, Any],
        Callable[[], Awaitable[dict[str, Any]]],
        Callable[[dict[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]


def _resolve_twin_service(path: str, mount_prefixes: Mapping[str, str]) -> str | None:
    for prefix, service_name in mount_prefixes.items():
        if path == prefix or path.startswith(prefix + "/"):
            return service_name
    return None


class JournalMiddleware:
    """Pure ASGI middleware recording BoundaryEnvelopes for twin REST routes."""

    def __init__(
        self,
        app: ASGIApp,
        journal: EventJournal,
        get_mount_prefixes: Callable[[], Mapping[str, str]],
        *,
        auto_snapshot_mutations: bool = False,
        get_current_snapshot_id: Callable[[], str | None] | None = None,
        take_snapshot: Callable[[str], str] | None = None,
    ) -> None:
        self.app = app
        self.journal = journal
        self._get_mount_prefixes = get_mount_prefixes
        self._auto_snapshot_mutations = auto_snapshot_mutations
        self._get_current_snapshot_id = get_current_snapshot_id
        self._take_snapshot = take_snapshot

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        service = _resolve_twin_service(path, self._get_mount_prefixes())
        if service is None:
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        mutated_state = method in _MUTATING_METHODS
        raw_req_headers = scope.get("headers", [])
        req_headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in raw_req_headers}

        request_chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            chunk = message.get("body", b"")
            if chunk:
                request_chunks.append(chunk)
            if not message.get("more_body", False):
                break
        request_bytes = b"".join(request_chunks)
        body_sent = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": request_bytes, "more_body": False}
            return {"type": "http.disconnect"}

        snap_before: str | None = None
        if mutated_state and self._auto_snapshot_mutations and self._take_snapshot is not None:
            snap_before = self._take_snapshot(f"pre:{method}:{path}")
        elif self._get_current_snapshot_id is not None:
            snap_before = self._get_current_snapshot_id()

        start_ns = time.perf_counter_ns()
        status_code = 500
        resp_content_type: str | None = None
        response_chunks: list[bytes] = []

        async def capture_send(message: dict[str, Any]) -> None:
            nonlocal status_code, resp_content_type
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                for key, val in message.get("headers", []):
                    if key.lower() == b"content-type":
                        resp_content_type = val.decode("latin-1")
                        break
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    response_chunks.append(chunk)
            await send(message)

        await self.app(scope, replay_receive, capture_send)
        latency_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0

        snap_after: str | None = None
        if (
            mutated_state
            and self._auto_snapshot_mutations
            and status_code < 400
            and self._take_snapshot is not None
        ):
            snap_after = self._take_snapshot(f"post:{method}:{path}")

        state = scope.get("state", {})
        chaos_events = tuple(state.get("veritwin_chaos_events", ()))

        self.journal.record(
            protocol="rest",
            service=service,
            method=method,
            path_or_tool=path,
            request_headers=req_headers,
            request_body=_decode_payload(request_bytes, req_headers.get("content-type")),
            status_code=status_code,
            response_body=_decode_payload(b"".join(response_chunks), resp_content_type),
            latency_ms=latency_ms,
            mutated_state=mutated_state and status_code < 400,
            snapshot_before_id=snap_before,
            snapshot_after_id=snap_after,
            injected_faults=chaos_events,
        )


__all__ = [
    "BoundaryEnvelope",
    "BoundaryProtocol",
    "EventJournal",
    "JournalMiddleware",
]
