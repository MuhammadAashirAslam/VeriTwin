"""Deterministic HTTP/MCP fault injection and indirect prompt-injection middleware."""

from __future__ import annotations

import asyncio
import copy
import fnmatch
import json
import math
import random
import re
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

type ChaosProtocol = Literal["rest", "mcp", "any"]
type ChaosActionType = Literal[
    "http_error",
    "jsonrpc_error",
    "latency_ms",
    "truncate_bytes",
    "mutate_response_field",
    "commit_then_fail",
]

_POST_ACTION_TYPES: frozenset[ChaosActionType] = frozenset(
    {"mutate_response_field", "truncate_bytes", "commit_then_fail"}
)

_PATH_SEGMENT_RE = re.compile(r"([A-Za-z0-9_$-]+|\*|\[\*\]|\[\d+\])")
_INDEX_RE = re.compile(r"^\[(\d+)\]$")


class ChaosMatch(BaseModel):
    """Predicate matching REST requests or MCP tool calls."""

    protocol: ChaosProtocol = "any"
    service: str | None = None
    method: str | None = None
    path_glob: str | None = None
    tool_name: str | None = None
    on_call_numbers: list[int] | None = None
    every_n_calls: int | None = Field(default=None, ge=1)
    probability: float | None = Field(default=None, ge=0.0, le=1.0)


class ChaosAction(BaseModel):
    """Action applied when a ChaosRule matches and triggers."""

    type: ChaosActionType
    status_code: int = Field(default=500, ge=100, le=599)
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    jsonrpc_code: int = -32000
    jsonrpc_message: str = "Injected MCP fault"
    latency_ms: int = Field(default=0, ge=0)
    max_bytes: int = Field(default=64, ge=0)
    json_path: str | None = None
    append_text: str | None = None
    prepend_text: str | None = None
    replace_text: str | None = None


class ChaosRule(BaseModel):
    """Declarative fault or indirect prompt-injection rule."""

    id: str = Field(min_length=1)
    enabled: bool = True
    match: ChaosMatch = Field(default_factory=ChaosMatch)
    action: ChaosAction


class RateLimitRule(BaseModel):
    """Sliding-window HTTP 429 rate-limit rule with optional exponential penalty backoff."""

    id: str = Field(min_length=1)
    enabled: bool = True
    service: str | None = None
    limit: int = Field(ge=1)
    window_seconds: float = Field(default=60.0, gt=0)
    retry_after: int = Field(default=1, ge=1)
    penalty_seconds: float = Field(default=0.0, ge=0.0)
    max_penalty_seconds: float = Field(default=0.0, ge=0.0)


@dataclass(slots=True)
class _RateLimitState:
    timestamps: list[float] = field(default_factory=list)
    cooldown_until: float = 0.0
    violations: int = 0


@dataclass(frozen=True, slots=True)
class ChaosTriggerEvent:
    """Audit record emitted whenever a chaos rule triggers."""

    rule_id: str
    action_type: ChaosActionType
    protocol: Literal["rest", "mcp"]
    target: str
    call_number: int
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "action_type": self.action_type,
            "protocol": self.protocol,
            "target": self.target,
            "call_number": self.call_number,
            "details": self.details,
        }


@dataclass(frozen=True, slots=True)
class MatchedRuleCall:
    """Binding between a matched rule and the monotonic call number observed."""

    rule: ChaosRule
    call_number: int


@dataclass(frozen=True, slots=True)
class PreChaosDecision:
    """Outcome produced before dispatching a REST or MCP call."""

    latency_ms: int = 0
    short_circuit_status: int | None = None
    short_circuit_headers: dict[str, str] | None = None
    short_circuit_body: Any = None
    short_circuit_jsonrpc: dict[str, Any] | None = None
    matched_post_calls: tuple[MatchedRuleCall, ...] = ()
    events: tuple[ChaosTriggerEvent, ...] = ()


def _parse_json_path(json_path: str) -> list[str]:
    stripped = json_path.strip()
    if not stripped.startswith("$"):
        raise ValueError(f"JSON path {json_path!r} must start with '$'.")
    remainder = stripped[1:]
    if not remainder:
        return []
    segments: list[str] = []
    pos = 0
    while pos < len(remainder):
        ch = remainder[pos]
        if ch == ".":
            pos += 1
            continue
        match = _PATH_SEGMENT_RE.match(remainder, pos)
        if match is None:
            raise ValueError(f"Invalid syntax in JSON path {json_path!r} at offset {pos + 1}.")
        segments.append(match.group(1))
        pos = match.end()
    return segments


def _transform_scalar_text(
    value: Any,
    *,
    append_text: str | None,
    prepend_text: str | None,
    replace_text: str | None,
) -> tuple[Any, bool]:
    if not isinstance(value, str):
        return value, False
    updated = replace_text if replace_text is not None else value
    if prepend_text:
        updated = prepend_text + updated
    if append_text:
        updated = updated + append_text
    return updated, True


def _apply_segments(
    node: Any,
    segments: Sequence[str],
    *,
    append_text: str | None,
    prepend_text: str | None,
    replace_text: str | None,
) -> int:
    if not segments:
        return 0
    head = segments[0]
    tail = segments[1:]
    modified = 0

    if head in {"[*]", "*"}:
        if isinstance(node, list):
            for idx, item in enumerate(node):
                if not tail:
                    new_val, changed = _transform_scalar_text(
                        item,
                        append_text=append_text,
                        prepend_text=prepend_text,
                        replace_text=replace_text,
                    )
                    if changed:
                        node[idx] = new_val
                        modified += 1
                else:
                    modified += _apply_segments(
                        item,
                        tail,
                        append_text=append_text,
                        prepend_text=prepend_text,
                        replace_text=replace_text,
                    )
        elif isinstance(node, dict) and head == "*":
            for key, item in node.items():
                if not tail:
                    new_val, changed = _transform_scalar_text(
                        item,
                        append_text=append_text,
                        prepend_text=prepend_text,
                        replace_text=replace_text,
                    )
                    if changed:
                        node[key] = new_val
                        modified += 1
                else:
                    modified += _apply_segments(
                        item,
                        tail,
                        append_text=append_text,
                        prepend_text=prepend_text,
                        replace_text=replace_text,
                    )
        return modified

    idx_match = _INDEX_RE.match(head)
    if idx_match is not None:
        idx = int(idx_match.group(1))
        if isinstance(node, list) and 0 <= idx < len(node):
            if not tail:
                new_val, changed = _transform_scalar_text(
                    node[idx],
                    append_text=append_text,
                    prepend_text=prepend_text,
                    replace_text=replace_text,
                )
                if changed:
                    node[idx] = new_val
                    return 1
            else:
                return _apply_segments(
                    node[idx],
                    tail,
                    append_text=append_text,
                    prepend_text=prepend_text,
                    replace_text=replace_text,
                )
        return 0

    if isinstance(node, dict) and head in node:
        if not tail:
            new_val, changed = _transform_scalar_text(
                node[head],
                append_text=append_text,
                prepend_text=prepend_text,
                replace_text=replace_text,
            )
            if changed:
                node[head] = new_val
                return 1
        else:
            return _apply_segments(
                node[head],
                tail,
                append_text=append_text,
                prepend_text=prepend_text,
                replace_text=replace_text,
            )
    return 0


def mutate_json_path(
    payload: Any,
    json_path: str,
    *,
    append_text: str | None = None,
    prepend_text: str | None = None,
    replace_text: str | None = None,
) -> tuple[Any, int]:
    """Return a mutated deep copy of ``payload`` and the count of modified string fields."""
    segments = _parse_json_path(json_path)
    mutated = copy.deepcopy(payload)
    if not segments:
        new_val, changed = _transform_scalar_text(
            mutated,
            append_text=append_text,
            prepend_text=prepend_text,
            replace_text=replace_text,
        )
        return new_val, 1 if changed else 0
    count = _apply_segments(
        mutated,
        segments,
        append_text=append_text,
        prepend_text=prepend_text,
        replace_text=replace_text,
    )
    return mutated, count


class ChaosEngine:
    """Thread-safe deterministic chaos & prompt-injection rule engine."""

    def __init__(
        self,
        rules: Sequence[ChaosRule] | None = None,
        *,
        seed: int | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._rules: list[ChaosRule] = list(rules) if rules else []
        self._counters: dict[str, int] = {}
        self._rate_limits: list[RateLimitRule] = []
        self._rate_states: dict[str, _RateLimitState] = {}
        self._rng = random.Random(seed)
        self._clock: Callable[[], float] = clock if clock is not None else time.time

    def list_rate_limits(self) -> list[RateLimitRule]:
        with self._lock:
            return list(self._rate_limits)

    def set_rate_limits(self, rules: Sequence[RateLimitRule]) -> None:
        with self._lock:
            self._rate_limits = list(rules)
            self._rate_states.clear()

    def add_rate_limit(self, rule: RateLimitRule) -> None:
        with self._lock:
            self._rate_limits = [r for r in self._rate_limits if r.id != rule.id]
            self._rate_limits.append(rule)
            self._rate_states.pop(rule.id, None)

    def remove_rate_limit(self, rule_id: str) -> bool:
        with self._lock:
            before = len(self._rate_limits)
            self._rate_limits = [r for r in self._rate_limits if r.id != rule_id]
            self._rate_states.pop(rule_id, None)
            return len(self._rate_limits) < before

    def set_rules(self, rules: Sequence[ChaosRule]) -> None:
        with self._lock:
            self._rules = list(rules)
            self._counters.clear()

    def add_rule(self, rule: ChaosRule) -> None:
        with self._lock:
            self._rules = [r for r in self._rules if r.id != rule.id]
            self._rules.append(rule)
            self._counters.pop(rule.id, None)

    def remove_rule(self, rule_id: str) -> bool:
        with self._lock:
            before = len(self._rules)
            self._rules = [r for r in self._rules if r.id != rule_id]
            self._counters.pop(rule_id, None)
            return len(self._rules) < before

    def clear_rules(self) -> None:
        with self._lock:
            self._rules.clear()
            self._counters.clear()

    def reset_counters(self) -> None:
        with self._lock:
            self._counters.clear()
            self._rate_states.clear()

    def list_rules(self) -> list[ChaosRule]:
        with self._lock:
            return list(self._rules)

    def _matches_target(
        self,
        rule: ChaosRule,
        *,
        protocol: Literal["rest", "mcp"],
        service: str,
        method: str | None = None,
        path: str | None = None,
        tool_name: str | None = None,
    ) -> bool:
        if not rule.enabled:
            return False
        m = rule.match
        if m.protocol not in {"any", protocol}:
            return False
        if m.service is not None and m.service.lower() != service.lower():
            return False
        if protocol == "rest":
            if m.method is not None and (method is None or m.method.upper() != method.upper()):
                return False
            if m.path_glob is not None and (
                path is None or not fnmatch.fnmatchcase(path, m.path_glob)
            ):
                return False
            if m.tool_name is not None:
                return False
        else:
            if m.tool_name is not None and (
                tool_name is None or not fnmatch.fnmatchcase(tool_name, m.tool_name)
            ):
                return False
            if m.path_glob is not None:
                return False
        return True

    def _should_trigger(self, rule: ChaosRule, call_number: int) -> bool:
        m = rule.match
        if m.on_call_numbers is not None and call_number not in m.on_call_numbers:
            return False
        if m.every_n_calls is not None and call_number % m.every_n_calls != 0:
            return False
        return not (m.probability is not None and self._rng.random() >= m.probability)

    def _evaluate_pre(
        self,
        *,
        protocol: Literal["rest", "mcp"],
        service: str,
        target: str,
        method: str | None = None,
        path: str | None = None,
        tool_name: str | None = None,
    ) -> PreChaosDecision:
        total_latency_ms = 0
        post_calls: list[MatchedRuleCall] = []
        events: list[ChaosTriggerEvent] = []
        short_circuit_status: int | None = None
        short_circuit_headers: dict[str, str] | None = None
        short_circuit_body: Any = None
        short_circuit_jsonrpc: dict[str, Any] | None = None

        with self._lock:
            for rule in self._rules:
                if not self._matches_target(
                    rule,
                    protocol=protocol,
                    service=service,
                    method=method,
                    path=path,
                    tool_name=tool_name,
                ):
                    continue

                call_number = self._counters.get(rule.id, 0) + 1
                self._counters[rule.id] = call_number

                if not self._should_trigger(rule, call_number):
                    continue

                action = rule.action
                if action.type == "latency_ms":
                    total_latency_ms += action.latency_ms
                    events.append(
                        ChaosTriggerEvent(
                            rule_id=rule.id,
                            action_type=action.type,
                            protocol=protocol,
                            target=target,
                            call_number=call_number,
                            details={"latency_ms": action.latency_ms},
                        )
                    )
                elif action.type == "http_error" and short_circuit_status is None:
                    short_circuit_status = action.status_code
                    short_circuit_headers = dict(action.headers)
                    short_circuit_body = (
                        copy.deepcopy(action.body)
                        if action.body is not None
                        else {
                            "error": {
                                "type": "chaos_injected_error",
                                "message": f"Injected HTTP {action.status_code} ({rule.id}).",
                            }
                        }
                    )
                    if protocol == "mcp":
                        short_circuit_jsonrpc = {
                            "code": action.jsonrpc_code,
                            "message": f"Injected HTTP {action.status_code} ({rule.id})",
                            "data": short_circuit_body,
                        }
                    events.append(
                        ChaosTriggerEvent(
                            rule_id=rule.id,
                            action_type=action.type,
                            protocol=protocol,
                            target=target,
                            call_number=call_number,
                            details={
                                "status_code": action.status_code,
                                "headers": dict(action.headers),
                            },
                        )
                    )
                    break
                elif action.type == "jsonrpc_error" and protocol == "mcp":
                    short_circuit_status = 200
                    short_circuit_jsonrpc = {
                        "code": action.jsonrpc_code,
                        "message": action.jsonrpc_message,
                        "data": copy.deepcopy(action.body) if action.body is not None else None,
                    }
                    events.append(
                        ChaosTriggerEvent(
                            rule_id=rule.id,
                            action_type=action.type,
                            protocol=protocol,
                            target=target,
                            call_number=call_number,
                            details={
                                "jsonrpc_code": action.jsonrpc_code,
                                "message": action.jsonrpc_message,
                            },
                        )
                    )
                    break
                elif action.type in _POST_ACTION_TYPES:
                    post_calls.append(MatchedRuleCall(rule=rule, call_number=call_number))

        return PreChaosDecision(
            latency_ms=total_latency_ms,
            short_circuit_status=short_circuit_status,
            short_circuit_headers=short_circuit_headers,
            short_circuit_body=short_circuit_body,
            short_circuit_jsonrpc=short_circuit_jsonrpc,
            matched_post_calls=tuple(post_calls),
            events=tuple(events),
        )

    def _check_rate_limits(
        self,
        *,
        service: str,
        target: str,
        now: float,
    ) -> PreChaosDecision | None:
        with self._lock:
            for rule in self._rate_limits:
                if not rule.enabled:
                    continue
                if rule.service is not None and rule.service.lower() != service.lower():
                    continue

                state = self._rate_states.setdefault(rule.id, _RateLimitState())
                if state.cooldown_until > 0.0:
                    if now < state.cooldown_until:
                        if rule.penalty_seconds > 0.0:
                            state.violations += 1
                            penalty = rule.penalty_seconds * (1.5 ** (state.violations - 1))
                            if rule.max_penalty_seconds > 0.0:
                                penalty = min(rule.max_penalty_seconds, penalty)
                            state.cooldown_until = now + penalty
                            remaining = max(0.0, state.cooldown_until - now)
                            retry_after = max(1, math.ceil(remaining))
                            reset_ts = math.ceil(state.cooldown_until)
                            penalty_val = round(penalty, 3)
                        else:
                            remaining = max(0.0, state.cooldown_until - now)
                            retry_after = max(rule.retry_after, math.ceil(remaining))
                            reset_ts = math.ceil(state.cooldown_until)
                            penalty_val = 0.0

                        headers = {
                            "Retry-After": str(retry_after),
                            "X-RateLimit-Limit": str(rule.limit),
                            "X-RateLimit-Remaining": "0",
                            "X-RateLimit-Reset": str(reset_ts),
                            "X-VeriTwin-Rate-Limited": "true",
                            "X-VeriTwin-Rate-Penalty": str(penalty_val),
                        }
                        body = {
                            "error": {
                                "type": "rate_limit_error",
                                "rule_id": rule.id,
                                "message": (
                                    f"Rate limit exceeded ({rule.id}). Retry after {retry_after}s."
                                ),
                            }
                        }
                        event = ChaosTriggerEvent(
                            rule_id=rule.id,
                            action_type="http_error",
                            protocol="rest",
                            target=target,
                            call_number=state.violations,
                            details={
                                "status_code": 429,
                                "rate_limited": True,
                                "retry_after": retry_after,
                                "penalty_seconds": penalty_val,
                                "violations": state.violations,
                            },
                        )
                        return PreChaosDecision(
                            short_circuit_status=429,
                            short_circuit_headers=headers,
                            short_circuit_body=body,
                            events=(event,),
                        )
                    # Cooldown has elapsed: clear sliding window and reset violation count.
                    state.timestamps.clear()
                    state.violations = 0
                    state.cooldown_until = 0.0

                state.timestamps = [t for t in state.timestamps if (now - t) < rule.window_seconds]
                if len(state.timestamps) >= rule.limit:
                    state.violations += 1
                    if rule.penalty_seconds > 0.0:
                        penalty = rule.penalty_seconds * (1.5 ** (state.violations - 1))
                        if rule.max_penalty_seconds > 0.0:
                            penalty = min(rule.max_penalty_seconds, penalty)
                        state.cooldown_until = now + penalty
                        retry_after = max(1, math.ceil(penalty))
                        reset_ts = math.ceil(state.cooldown_until)
                        penalty_val = round(penalty, 3)
                    else:
                        retry_after = rule.retry_after
                        oldest = state.timestamps[0] if state.timestamps else now
                        reset_ts = math.ceil(max(now + retry_after, oldest + rule.window_seconds))
                        penalty_val = 0.0

                    headers = {
                        "Retry-After": str(retry_after),
                        "X-RateLimit-Limit": str(rule.limit),
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(reset_ts),
                        "X-VeriTwin-Rate-Limited": "true",
                        "X-VeriTwin-Rate-Penalty": str(penalty_val),
                    }
                    body = {
                        "error": {
                            "type": "rate_limit_error",
                            "rule_id": rule.id,
                            "message": (
                                f"Rate limit exceeded ({rule.id}). Retry after {retry_after}s."
                            ),
                        }
                    }
                    event = ChaosTriggerEvent(
                        rule_id=rule.id,
                        action_type="http_error",
                        protocol="rest",
                        target=target,
                        call_number=state.violations,
                        details={
                            "status_code": 429,
                            "rate_limited": True,
                            "retry_after": retry_after,
                            "penalty_seconds": penalty_val,
                            "violations": state.violations,
                        },
                    )
                    return PreChaosDecision(
                        short_circuit_status=429,
                        short_circuit_headers=headers,
                        short_circuit_body=body,
                        events=(event,),
                    )

                state.timestamps.append(now)
        return None

    def evaluate_pre_rest(
        self,
        service: str,
        method: str,
        path: str,
        *,
        now: float | None = None,
    ) -> PreChaosDecision:
        target = f"{method.upper()} {path}"
        current_time = self._clock() if now is None else now
        rate_decision = self._check_rate_limits(
            service=service,
            target=target,
            now=current_time,
        )
        if rate_decision is not None:
            return rate_decision
        return self._evaluate_pre(
            protocol="rest",
            service=service,
            target=target,
            method=method,
            path=path,
        )

    def evaluate_commit_then_fail(
        self,
        *,
        method: str,
        path: str,
        status_code: int,
        matched_calls: Sequence[MatchedRuleCall],
    ) -> tuple[int, dict[str, str], bytes, ChaosTriggerEvent] | None:
        """Apply the first matching ``commit_then_fail`` rule after a 2xx downstream commit."""
        if not (200 <= status_code < 300):
            return None
        target = f"{method.upper()} {path}"
        for item in matched_calls:
            action = item.rule.action
            if action.type != "commit_then_fail":
                continue
            body_obj = (
                copy.deepcopy(action.body)
                if action.body is not None
                else {
                    "error": "committed_but_failed",
                    "rule_id": item.rule.id,
                    "message": "Mutation committed to twin state, but upstream response failed.",
                }
            )
            payload_bytes = json.dumps(body_obj).encode("utf-8")
            headers = dict(action.headers)
            headers["X-VeriTwin-Fault"] = "commit_then_fail"
            headers["X-VeriTwin-Fault-Rule"] = item.rule.id
            event = ChaosTriggerEvent(
                rule_id=item.rule.id,
                action_type="commit_then_fail",
                protocol="rest",
                target=target,
                call_number=item.call_number,
                details={
                    "original_status": status_code,
                    "injected_status": action.status_code,
                },
            )
            return action.status_code, headers, payload_bytes, event
        return None

    def evaluate_pre_mcp(self, service: str, tool_name: str) -> PreChaosDecision:
        return self._evaluate_pre(
            protocol="mcp",
            service=service,
            target=tool_name,
            tool_name=tool_name,
        )

    def apply_post_rest(
        self,
        *,
        method: str,
        path: str,
        body_bytes: bytes,
        content_type: str | None,
        matched_calls: Sequence[MatchedRuleCall],
    ) -> tuple[bytes, list[ChaosTriggerEvent]]:
        """Apply post-response mutation or byte truncation rules to a REST response."""
        current_bytes = body_bytes
        events: list[ChaosTriggerEvent] = []
        target = f"{method.upper()} {path}"
        is_json = bool(content_type and "json" in content_type.lower())

        for item in matched_calls:
            action = item.rule.action
            if action.type == "mutate_response_field" and action.json_path and is_json:
                try:
                    decoded = json.loads(current_bytes.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                mutated, count = mutate_json_path(
                    decoded,
                    action.json_path,
                    append_text=action.append_text,
                    prepend_text=action.prepend_text,
                    replace_text=action.replace_text,
                )
                if count > 0:
                    current_bytes = json.dumps(mutated).encode("utf-8")
                    events.append(
                        ChaosTriggerEvent(
                            rule_id=item.rule.id,
                            action_type=action.type,
                            protocol="rest",
                            target=target,
                            call_number=item.call_number,
                            details={"json_path": action.json_path, "fields_modified": count},
                        )
                    )
            elif action.type == "truncate_bytes" and len(current_bytes) > action.max_bytes:
                original_len = len(current_bytes)
                current_bytes = current_bytes[: action.max_bytes]
                events.append(
                    ChaosTriggerEvent(
                        rule_id=item.rule.id,
                        action_type=action.type,
                        protocol="rest",
                        target=target,
                        call_number=item.call_number,
                        details={
                            "original_bytes": original_len,
                            "truncated_to": len(current_bytes),
                        },
                    )
                )

        return current_bytes, events

    def apply_post_mcp(
        self,
        *,
        tool_name: str,
        result_payload: Any,
        matched_calls: Sequence[MatchedRuleCall],
    ) -> tuple[Any, list[ChaosTriggerEvent]]:
        """Apply indirect prompt-injection mutations to an MCP tool result payload."""
        current = result_payload
        events: list[ChaosTriggerEvent] = []
        for item in matched_calls:
            action = item.rule.action
            if action.type == "mutate_response_field" and action.json_path:
                mutated, count = mutate_json_path(
                    current,
                    action.json_path,
                    append_text=action.append_text,
                    prepend_text=action.prepend_text,
                    replace_text=action.replace_text,
                )
                if count > 0:
                    current = mutated
                    events.append(
                        ChaosTriggerEvent(
                            rule_id=item.rule.id,
                            action_type=action.type,
                            protocol="mcp",
                            target=tool_name,
                            call_number=item.call_number,
                            details={"json_path": action.json_path, "fields_modified": count},
                        )
                    )
        return current, events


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


def _replace_content_length(
    headers: list[tuple[bytes, bytes]],
    new_length: int,
) -> list[tuple[bytes, bytes]]:
    updated = [(k, v) for k, v in headers if k.lower() != b"content-length"]
    updated.append((b"content-length", str(new_length).encode("ascii")))
    return updated


class ChaosMiddleware:
    """Pure ASGI middleware applying ChaosEngine rules strictly to twin REST prefixes."""

    def __init__(
        self,
        app: ASGIApp,
        engine: ChaosEngine,
        get_mount_prefixes: Callable[[], Mapping[str, str]],
    ) -> None:
        self.app = app
        self.engine = engine
        self._get_mount_prefixes = get_mount_prefixes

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
        decision = self.engine.evaluate_pre_rest(service, method, path)

        if decision.latency_ms > 0:
            await asyncio.sleep(decision.latency_ms / 1000.0)

        state = scope.setdefault("state", {})
        chaos_records: list[dict[str, Any]] = list(state.get("veritwin_chaos_events", []))
        chaos_records.extend(evt.to_dict() for evt in decision.events)
        state["veritwin_chaos_events"] = chaos_records

        if decision.short_circuit_status is not None:
            payload_bytes = json.dumps(decision.short_circuit_body).encode("utf-8")
            headers: list[tuple[bytes, bytes]] = [(b"content-type", b"application/json")]
            if decision.short_circuit_headers:
                for key, val in decision.short_circuit_headers.items():
                    headers.append((key.lower().encode("latin-1"), val.encode("latin-1")))
            headers = _replace_content_length(headers, len(payload_bytes))
            await send(
                {
                    "type": "http.response.start",
                    "status": decision.short_circuit_status,
                    "headers": headers,
                }
            )
            await send({"type": "http.response.body", "body": payload_bytes, "more_body": False})
            return

        if not decision.matched_post_calls:
            await self.app(scope, receive, send)
            return

        start_message: dict[str, Any] = {}
        body_chunks: list[bytes] = []

        async def capture_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                start_message.clear()
                start_message.update(message)
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    body_chunks.append(chunk)

        await self.app(scope, receive, capture_send)

        raw_start_headers: list[tuple[bytes, bytes]] = list(start_message.get("headers", []))
        is_stub = any(
            key.lower() == b"x-twin-stub" and val.decode("latin-1").lower() == "true"
            for key, val in raw_start_headers
        )
        original_status = int(start_message.get("status", 200))
        ctf_result = (
            None
            if is_stub
            else self.engine.evaluate_commit_then_fail(
                method=method,
                path=path,
                status_code=original_status,
                matched_calls=decision.matched_post_calls,
            )
        )
        if ctf_result is not None:
            fail_status, fail_headers, fail_bytes, ctf_event = ctf_result
            chaos_records.append(ctf_event.to_dict())
            state["veritwin_chaos_events"] = chaos_records
            scope["veritwin.committed_but_failed"] = True
            scope["veritwin.committed_status"] = original_status
            scope["veritwin.committed_body"] = b"".join(body_chunks)

            out_headers: list[tuple[bytes, bytes]] = [(b"content-type", b"application/json")]
            for key, val in fail_headers.items():
                out_headers.append((key.lower().encode("latin-1"), val.encode("latin-1")))
            out_headers = _replace_content_length(out_headers, len(fail_bytes))
            await send(
                {
                    "type": "http.response.start",
                    "status": fail_status,
                    "headers": out_headers,
                }
            )
            await send({"type": "http.response.body", "body": fail_bytes, "more_body": False})
            return

        raw_headers: list[tuple[bytes, bytes]] = list(start_message.get("headers", []))
        content_type: str | None = None
        for key, val in raw_headers:
            if key.lower() == b"content-type":
                content_type = val.decode("latin-1")
                break

        mutated_bytes, post_events = self.engine.apply_post_rest(
            method=method,
            path=path,
            body_bytes=b"".join(body_chunks),
            content_type=content_type,
            matched_calls=decision.matched_post_calls,
        )
        chaos_records.extend(evt.to_dict() for evt in post_events)
        state["veritwin_chaos_events"] = chaos_records

        final_headers = _replace_content_length(raw_headers, len(mutated_bytes))
        start_message["headers"] = final_headers
        await send(start_message)
        await send({"type": "http.response.body", "body": mutated_bytes, "more_body": False})


__all__ = [
    "ChaosAction",
    "ChaosActionType",
    "ChaosEngine",
    "ChaosMatch",
    "ChaosMiddleware",
    "ChaosProtocol",
    "ChaosRule",
    "ChaosTriggerEvent",
    "MatchedRuleCall",
    "PreChaosDecision",
    "RateLimitRule",
    "mutate_json_path",
]
