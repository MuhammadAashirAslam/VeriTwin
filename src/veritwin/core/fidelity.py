"""API fidelity fallback, route coverage extraction, and stub hit telemetry."""

from __future__ import annotations

import threading
import time
from collections import Counter
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from veritwin.core.contracts import BaseTwin

_FALLBACK_ROUTE_NAME = "_veritwin_fidelity_fallback"
_FALLBACK_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


def _split_segments(path: str) -> list[str]:
    return [seg for seg in path.strip("/").split("/") if seg]


def match_method_pattern(pattern: str, method: str) -> bool:
    """Return True if HTTP method matches pattern (supports ``*`` wildcard)."""
    norm_pat = pattern.strip().upper()
    return norm_pat == "*" or norm_pat == method.strip().upper()


def match_path_pattern(pattern: str, path: str) -> bool:
    """Match a URL path against a segment template supporting ``*`` and ``{param}``."""
    pat_segs = _split_segments(pattern)
    path_segs = _split_segments(path)

    if not pat_segs:
        return not path_segs

    for idx, p_seg in enumerate(pat_segs):
        is_last = idx == len(pat_segs) - 1
        if p_seg == "*" and is_last:
            return len(path_segs) > idx
        if idx >= len(path_segs):
            return False
        if p_seg == "*" or (p_seg.startswith("{") and p_seg.endswith("}")):
            continue
        if p_seg != path_segs[idx]:
            return False

    return len(path_segs) == len(pat_segs)


class StubTelemetryStore:
    """Thread-safe telemetry store tracking unplanned stubs, declared stubs, and absent 404s."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []

    def record_stub(self, service: str, endpoint: str, *, planned: bool = False) -> None:
        """Record a hit against a declared or unplanned stub endpoint."""
        event = {
            "service": service,
            "endpoint": endpoint,
            "kind": "declared" if planned else "unplanned",
            "planned": planned,
            "timestamp_ns": time.time_ns(),
        }
        with self._lock:
            self._events.append(event)

    def record_absent(self, service: str, endpoint: str) -> None:
        """Record a hit against an explicitly absent path returning real HTTP 404."""
        event = {
            "service": service,
            "endpoint": endpoint,
            "kind": "absent",
            "planned": False,
            "timestamp_ns": time.time_ns(),
        }
        with self._lock:
            self._events.append(event)

    def report(self, service: str | None = None) -> dict[str, Any]:
        """Return aggregated stub and absent-path telemetry."""
        with self._lock:
            events = list(self._events)

        if service is not None:
            target = service.lower()
            events = [e for e in events if str(e["service"]).lower() == target]

        unplanned_counts: Counter[str] = Counter()
        declared_counts: Counter[str] = Counter()
        absent_counts: Counter[str] = Counter()
        unplanned_hits = 0
        declared_hits = 0
        absent_hits = 0

        for event in events:
            key = f"{event['service']}:{event['endpoint']}"
            kind = event["kind"]
            if kind == "declared":
                declared_hits += 1
                declared_counts[key] += 1
            elif kind == "absent":
                absent_hits += 1
                absent_counts[key] += 1
            else:
                unplanned_hits += 1
                unplanned_counts[key] += 1

        stub_keys = set(unplanned_counts) | set(declared_counts)
        return {
            "total_hits": unplanned_hits + declared_hits,
            "unplanned_hits": unplanned_hits,
            "declared_hits": declared_hits,
            "absent_hits": absent_hits,
            "unique_endpoints": len(stub_keys),
            "summary": dict(sorted(unplanned_counts.items())),
            "declared_endpoints": dict(sorted(declared_counts.items())),
            "absent_endpoints": dict(sorted(absent_counts.items())),
            "recent": list(events[-20:]),
        }

    def clear(self) -> None:
        """Clear all recorded stub and absent-path telemetry."""
        with self._lock:
            self._events.clear()


def extract_twin_routes(twin: BaseTwin, router: APIRouter) -> dict[str, Any]:
    """Extract implemented route coverage metadata from a twin router, excluding the fallback."""
    by_method: Counter[str] = Counter()
    endpoints_set: set[str] = set()

    for route in router.routes:
        if not isinstance(route, APIRoute):
            continue
        if route.name == _FALLBACK_ROUTE_NAME or route.path == "/{_unmatched:path}":
            continue
        methods = sorted(m for m in (route.methods or set()) if m not in {"HEAD", "OPTIONS"})
        for method in methods:
            by_method[method] += 1
            endpoints_set.add(f"{method} {route.path}")

    endpoints = sorted(endpoints_set)
    return {
        "provider": twin.meta.name,
        "mount_prefix": twin.meta.mount_prefix,
        "implemented_routes": len(endpoints),
        "by_method": dict(sorted(by_method.items())),
        "endpoints": endpoints,
        "declared_stubs": [
            {"method": m, "path": p, "reason": r} for m, p, r in twin.declared_stubs()
        ],
        "absent_paths": [{"method": m, "path": p, "reason": r} for m, p, r in twin.absent_paths()],
    }


def attach_fidelity_fallback(
    router: APIRouter,
    twin: BaseTwin,
    telemetry: StubTelemetryStore,
) -> None:
    """Append a lowest-priority catch-all route enforcing auth-before-stub, 404s, and stubs."""

    async def _veritwin_fidelity_fallback(request: Request, _unmatched: str) -> JSONResponse:
        full_path = "/" + _unmatched.lstrip("/")
        method = request.method.upper()
        endpoint = f"{method} {full_path}"
        headers = {k.lower(): v for k, v in request.headers.items()}

        auth_failure = twin.authenticate_request(method, full_path, headers)
        if auth_failure is not None:
            status_code, payload = auth_failure
            return JSONResponse(content=payload, status_code=status_code)

        for method_pat, path_pat, reason in twin.absent_paths():
            if match_method_pattern(method_pat, method) and match_path_pattern(path_pat, full_path):
                telemetry.record_absent(twin.meta.name, endpoint)
                return JSONResponse(
                    content={
                        "error": "not_found",
                        "message": reason,
                        "provider": twin.meta.name,
                        "endpoint": endpoint,
                    },
                    status_code=404,
                    headers={
                        "X-VeriTwin-Absent": "true",
                        "X-Twin-Provider": twin.meta.name,
                    },
                )

        matched_reason: str | None = None
        for method_pat, path_pat, reason in twin.declared_stubs():
            if match_method_pattern(method_pat, method) and match_path_pattern(path_pat, full_path):
                matched_reason = reason
                break

        is_declared = matched_reason is not None
        telemetry.record_stub(twin.meta.name, endpoint, planned=is_declared)
        warning = (
            matched_reason
            if matched_reason is not None
            else f"Unplanned stub hit on {twin.meta.name}: {endpoint} is not implemented."
        )
        return JSONResponse(
            content={
                "_twin_stub": True,
                "_twin_planned": is_declared,
                "_twin_warning": warning,
                "provider": twin.meta.name,
                "endpoint": endpoint,
                "data": [],
            },
            status_code=200,
            headers={
                "X-Twin-Stub": "true",
                "X-Twin-Provider": twin.meta.name,
            },
        )

    router.add_api_route(
        "/{_unmatched:path}",
        _veritwin_fidelity_fallback,
        methods=_FALLBACK_METHODS,
        include_in_schema=False,
        name=_FALLBACK_ROUTE_NAME,
    )


__all__ = [
    "StubTelemetryStore",
    "attach_fidelity_fallback",
    "extract_twin_routes",
    "match_method_pattern",
    "match_path_pattern",
]
