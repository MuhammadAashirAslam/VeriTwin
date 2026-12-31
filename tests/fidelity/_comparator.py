"""Shared normalization and differential comparison helpers for offline golden replay."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

MAX_DEPTH = 2
DEFAULT_VALUE_KEYS: tuple[str, ...] = (
    "state",
    "title",
    "body",
    "locked",
    "comments",
    "name",
    "color",
    "description",
)
PR_VALUE_KEYS: tuple[str, ...] = ("state", "draft", "merged")
ERROR_VALUE_KEYS: tuple[str, ...] = ("message",)
IGNORED_VALUE_PATHS: frozenset[str] = frozenset({"status.name"})
SKIP_RECURSE_KEYS_FOR_VALUES: frozenset[str] = frozenset({"status"})
LINK_REL_RE = re.compile(r'rel="([a-z]+)"')


@dataclass(frozen=True, slots=True)
class CaseComparison:
    """Comparison outcome for a single golden replay case."""

    name: str
    ref_status: int
    cand_status: int
    status_ok: bool
    values_ok: bool | None
    coverage: float | None
    empty_reference_shape: bool
    missing_keys: int
    notes: tuple[str, ...]


def normalize_value(value: Any, run_id: str) -> Any:
    """Replace a per-run marker so dynamic strings compare deterministically."""
    if isinstance(value, str):
        return value.replace(run_id, "<run>")
    return value


def json_type_name(value: Any) -> str:
    """Classify a decoded JSON value using canonical JSON Schema type labels."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def shape_of(payload: Any, prefix: str = "", depth: int = 0) -> dict[str, set[str]]:
    """Map dotted key paths (arrays as ``[]``) to observed JSON type sets."""
    shape: dict[str, set[str]] = {}
    if isinstance(payload, list):
        for item in payload:
            for key, types in shape_of(item, f"{prefix}[]", depth).items():
                shape.setdefault(key, set()).update(types)
        return shape
    if not isinstance(payload, dict) or depth > MAX_DEPTH:
        return shape
    for key, val in payload.items():
        path = f"{prefix}.{key}" if prefix else key
        shape.setdefault(path, set()).add(json_type_name(val))
        if isinstance(val, (dict, list)):
            for sub, types in shape_of(val, path, depth + 1).items():
                shape.setdefault(sub, set()).update(types)
    return shape


def values_of(
    payload: Any,
    keys: tuple[str, ...],
    run_id: str,
) -> dict[str, Any]:
    """Collect comparable scalar values, skipping GitHub's newer ``status`` sub-object."""
    found: dict[str, list[Any]] = {}

    def _walk(node: Any, prefix: str, depth: int) -> None:
        if isinstance(node, list):
            for item in node:
                _walk(item, f"{prefix}[]", depth)
        elif isinstance(node, dict) and depth <= MAX_DEPTH:
            for key, val in node.items():
                path = f"{prefix}.{key}" if prefix else key
                if key in keys and not isinstance(val, (dict, list)):
                    found.setdefault(path, []).append(normalize_value(val, run_id))
                if isinstance(val, dict) and key in SKIP_RECURSE_KEYS_FOR_VALUES:
                    continue
                if isinstance(val, (dict, list)):
                    _walk(val, path, depth + 1)

    _walk(payload, "", 0)
    result: dict[str, Any] = {}
    for path, vals in found.items():
        result[path] = sorted(vals, key=json.dumps) if "[]" in path else vals[0]
    return result


def summarize_response(
    name: str,
    status: int,
    headers: Mapping[str, str],
    payload: Any,
    keys: tuple[str, ...],
    run_id: str,
) -> dict[str, Any]:
    """Summarize one HTTP response into the golden snapshot record format."""
    lower_headers = {k.lower(): v for k, v in headers.items()}
    effective_keys = ERROR_VALUE_KEYS if status >= 400 else keys
    content_type = lower_headers.get("content-type", "").split(";", 1)[0].strip()
    link_rels = sorted(set(LINK_REL_RE.findall(lower_headers.get("link", ""))))
    return {
        "name": name,
        "status": status,
        "headers": {
            "content_type": content_type,
            "link_rels": link_rels,
        },
        "shape": {k: sorted(v) for k, v in sorted(shape_of(payload).items())},
        "values": values_of(payload, effective_keys, run_id) if effective_keys else {},
        "compare_values": bool(effective_keys),
    }


def compare_shape(
    ref: Mapping[str, list[str]],
    cand: Mapping[str, list[str]],
) -> tuple[float, list[str]]:
    """Compute share of reference key paths present in candidate with compatible types."""
    if not ref:
        return 100.0, []
    problems: list[str] = []
    ok = 0
    for path, ref_types in ref.items():
        cand_types = cand.get(path)
        if cand_types is None:
            problems.append(f"missing {path}")
            continue
        real_ref = set(ref_types) - {"null"}
        real_cand = set(cand_types) - {"null"}
        if real_ref and real_cand and not (real_ref & real_cand):
            problems.append(f"type {path}: {sorted(real_ref)} vs {sorted(real_cand)}")
            continue
        ok += 1
    return 100.0 * ok / len(ref), problems


def compare_case(
    ref: Mapping[str, Any],
    cand: Mapping[str, Any],
    *,
    require_deprecation_link: bool = False,
) -> CaseComparison:
    """Compare one golden reference case against a candidate twin response summary."""
    status_ok = int(ref["status"]) == int(cand["status"])
    notes: list[str] = []
    if not status_ok:
        notes.append(f"status {ref['status']} vs {cand['status']}")

    values_ok: bool | None = None
    if ref["compare_values"] and status_ok:
        comparable = {k: v for k, v in ref["values"].items() if k not in IGNORED_VALUE_PATHS}
        diffs = [
            f"{k}: {v!r} vs {cand['values'].get(k, '<absent>')!r}"
            for k, v in comparable.items()
            if cand["values"].get(k, "<absent>") != v
        ]
        values_ok = not diffs
        notes.extend(diffs[:3])

    ref_rels = set(ref["headers"]["link_rels"]) - {"deprecation"}
    cand_rels = set(cand["headers"]["link_rels"]) - {"deprecation"}
    missing_rels = sorted(ref_rels - cand_rels)
    if missing_rels:
        notes.append(f"missing Link rels {missing_rels} (got {sorted(cand_rels)})")
    if require_deprecation_link and "deprecation" not in cand["headers"]["link_rels"]:
        notes.append('missing expected Link rel="deprecation"')

    empty_ref = int(ref["status"]) != 204 and not ref["shape"]
    if empty_ref:
        notes.append("empty reference array/object; excluded from shape coverage average")
        return CaseComparison(
            name=str(ref["name"]),
            ref_status=int(ref["status"]),
            cand_status=int(cand["status"]),
            status_ok=status_ok,
            values_ok=values_ok,
            coverage=None,
            empty_reference_shape=True,
            missing_keys=0,
            notes=tuple(notes),
        )

    coverage, shape_problems = compare_shape(ref["shape"], cand["shape"])
    notes.extend(shape_problems[:3])
    return CaseComparison(
        name=str(ref["name"]),
        ref_status=int(ref["status"]),
        cand_status=int(cand["status"]),
        status_ok=status_ok,
        values_ok=values_ok,
        coverage=coverage,
        empty_reference_shape=False,
        missing_keys=len(shape_problems),
        notes=tuple(notes),
    )


__all__ = [
    "DEFAULT_VALUE_KEYS",
    "ERROR_VALUE_KEYS",
    "IGNORED_VALUE_PATHS",
    "PR_VALUE_KEYS",
    "CaseComparison",
    "compare_case",
    "compare_shape",
    "json_type_name",
    "normalize_value",
    "shape_of",
    "summarize_response",
    "values_of",
]
