"""Stripe nested form-urlencoded request parser and parameter coercion helpers."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl

_BRACKET_TOKEN_RE = re.compile(r"\[([^\]]*)\]")
_MAX_INDEX = 10_000


class FormParseError(ValueError):
    """Raised when a Stripe request body or parameter cannot be parsed."""

    def __init__(self, message: str, *, param: str | None = None) -> None:
        super().__init__(message)
        self.param = param


def _split_bracket_key(raw_key: str) -> list[str]:
    """Split a Stripe bracket-notation key into path segments.

    Examples:
        "metadata[order_id]" -> ["metadata", "order_id"]
        "items[0][price]" -> ["items", "0", "price"]
        "expand[]" -> ["expand", ""]
    """
    first_bracket = raw_key.find("[")
    if first_bracket == -1:
        return [raw_key]

    root = raw_key[:first_bracket]
    if not root:
        raise FormParseError(f"Invalid empty root key in parameter {raw_key!r}.", param=raw_key)

    segments = [root]
    pos = first_bracket
    while pos < len(raw_key):
        match = _BRACKET_TOKEN_RE.match(raw_key, pos)
        if match is None:
            raise FormParseError(
                f"Malformed bracket notation in parameter {raw_key!r}.",
                param=raw_key,
            )
        segments.append(match.group(1))
        pos = match.end()
    return segments


def _normalize_indexed_dict(obj: Any) -> Any:
    """Recursively convert contiguous integer-keyed dicts into Python lists."""
    if isinstance(obj, list):
        return [_normalize_indexed_dict(item) for item in obj]
    if not isinstance(obj, dict):
        return obj

    normalized: dict[str, Any] = {k: _normalize_indexed_dict(v) for k, v in obj.items()}
    if normalized and all(k.isdigit() for k in normalized):
        indices = sorted(int(k) for k in normalized)
        if indices == list(range(len(indices))) and indices[-1] <= _MAX_INDEX:
            return [normalized[str(i)] for i in indices]
    return normalized


def _assign_path(target: dict[str, Any], segments: list[str], value: str, raw_key: str) -> None:
    """Insert a scalar value into a nested dict/list structure following bracket segments."""
    current: Any = target
    last_idx = len(segments) - 1

    for idx, segment in enumerate(segments):
        is_last = idx == last_idx
        next_segment = None if is_last else segments[idx + 1]

        if is_last:
            if segment == "":
                raise FormParseError(
                    f"Unexpected empty segment at end of root key {raw_key!r}.",
                    param=raw_key,
                )
            if isinstance(current, dict):
                current[segment] = value
                return
            raise FormParseError(
                f"Conflicting container types for parameter {raw_key!r}.",
                param=raw_key,
            )

        if not isinstance(current, dict):
            raise FormParseError(
                f"Conflicting container types for parameter {raw_key!r}.",
                param=raw_key,
            )

        if next_segment == "":
            # Unindexed array push (e.g. expand[]=customer or items[][price]=p_1).
            existing = current.get(segment)
            if existing is None:
                arr: list[Any] = []
                current[segment] = arr
            elif isinstance(existing, list):
                arr = existing
            else:
                raise FormParseError(
                    f"Parameter {raw_key!r} mixes array and non-array values.",
                    param=raw_key,
                )

            if idx + 1 == last_idx:
                arr.append(value)
                return

            new_child: dict[str, Any] = {}
            arr.append(new_child)
            # Continue inserting remaining segments starting after the empty segment.
            _assign_path(new_child, segments[idx + 2 :], value, raw_key)
            return

        existing = current.get(segment)
        if existing is None:
            child: dict[str, Any] = {}
            current[segment] = child
            current = child
        elif isinstance(existing, dict):
            current = existing
        else:
            raise FormParseError(
                f"Parameter {raw_key!r} mixes scalar and nested values.",
                param=raw_key,
            )


def parse_stripe_form(body: bytes | str) -> dict[str, Any]:
    """Parse an application/x-www-form-urlencoded Stripe payload into nested structures."""
    text = body.decode("utf-8") if isinstance(body, bytes) else body
    if not text.strip():
        return {}

    raw_pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=False)
    parsed: dict[str, Any] = {}
    for raw_key, value in raw_pairs:
        segments = _split_bracket_key(raw_key)
        _assign_path(parsed, segments, value, raw_key)

    result = _normalize_indexed_dict(parsed)
    if not isinstance(result, dict):
        raise FormParseError("Stripe request body must decode to a key-value object.")
    return result


def parse_stripe_request_body(content_type: str | None, body: bytes) -> dict[str, Any]:
    """Parse a Stripe HTTP request body from form-urlencoded or JSON content."""
    if not body or not body.strip():
        return {}

    media_type = (content_type or "application/x-www-form-urlencoded").split(";", 1)[0].strip()
    media_type = media_type.lower()

    if media_type == "application/json":
        try:
            decoded = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise FormParseError(f"Invalid JSON request body: {exc}") from exc
        if not isinstance(decoded, dict):
            raise FormParseError("JSON request body must be an object.")
        return decoded

    if media_type in {"application/x-www-form-urlencoded", ""}:
        return parse_stripe_form(body)

    raise FormParseError(f"Unsupported Content-Type {media_type!r}.")


def coerce_int(value: Any, field_name: str) -> int:
    """Coerce a form or JSON value to an integer without silently truncating floats."""
    if isinstance(value, bool):
        raise FormParseError(
            f"Invalid integer for {field_name}: boolean values are not allowed.",
            param=field_name,
        )
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            return int(stripped)
    raise FormParseError(
        f"Invalid integer: {value!r} for parameter {field_name!r}.",
        param=field_name,
    )


def coerce_optional_int(value: Any, field_name: str) -> int | None:
    """Coerce an optional parameter to an integer, returning None when omitted or empty."""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None
    return coerce_int(value, field_name)


def coerce_bool(value: Any, field_name: str) -> bool:
    """Coerce a form or JSON value to a boolean."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    raise FormParseError(
        f"Invalid boolean: {value!r} for parameter {field_name!r}.",
        param=field_name,
    )


def coerce_metadata(value: Any) -> dict[str, str]:
    """Validate and coerce Stripe metadata into a flat string-to-string dictionary."""
    if value is None or value == "":
        return {}
    if not isinstance(value, dict):
        raise FormParseError(
            "Invalid metadata: expected a mapping of string keys to values.",
            param="metadata",
        )
    coerced: dict[str, str] = {}
    for k, v in value.items():
        if v is None:
            continue
        coerced[str(k)] = str(v)
    return coerced


__all__ = [
    "FormParseError",
    "coerce_bool",
    "coerce_int",
    "coerce_metadata",
    "coerce_optional_int",
    "parse_stripe_form",
    "parse_stripe_request_body",
]
