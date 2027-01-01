"""Unit tests for the shared fidelity comparator in veritwin.core."""

from collections.abc import Mapping
from typing import Any

from veritwin.core.fidelity_compare import (
    compare_case,
    compare_shape,
    json_type_name,
    normalize_value,
    shape_of,
    summarize_response,
    values_of,
)


def _summary(
    name: str = "case",
    status: int = 200,
    headers: Mapping[str, str] | None = None,
    payload: Any = None,
    keys: tuple[str, ...] = ("name",),
) -> dict[str, Any]:
    return summarize_response(name, status, headers or {}, payload, keys, "run-1")


def test_normalize_value_replaces_run_id():
    assert normalize_value("id-run-1-x", "run-1") == "id-<run>-x"
    assert normalize_value(42, "run-1") == 42


def test_json_type_name_labels():
    assert json_type_name(None) == "null"
    assert json_type_name(True) == "boolean"
    assert json_type_name(3) == "number"
    assert json_type_name("a") == "string"
    assert json_type_name([]) == "array"
    assert json_type_name({}) == "object"


def test_shape_of_nested_paths():
    shape = shape_of({"a": {"b": 1}, "items": [{"id": 1}]})
    assert shape["a"] == {"object"}
    assert shape["a.b"] == {"number"}
    assert shape["items[].id"] == {"number"}


def test_empty_reference_shape_excluded_from_coverage():
    ref = _summary(payload=[])
    cand = _summary(payload=[{"name": "x"}])
    result = compare_case(ref, cand)
    assert result.empty_reference_shape is True
    assert result.coverage is None


def test_null_compatible_types_pass():
    coverage, problems = compare_shape({"title": ["null", "string"]}, {"title": ["string"]})
    assert coverage == 100.0
    assert problems == []
    coverage, problems = compare_shape({"title": ["string"]}, {"title": ["null"]})
    assert coverage == 100.0
    assert problems == []


def test_actual_type_mismatch_reported():
    coverage, problems = compare_shape({"count": ["number"]}, {"count": ["string"]})
    assert coverage == 0.0
    assert problems == ["type count: ['number'] vs ['string']"]


def test_missing_key_reported():
    coverage, problems = compare_shape({"name": ["string"]}, {})
    assert coverage == 0.0
    assert problems == ["missing name"]


def test_link_rel_matching_and_deprecation_requirement():
    ref = _summary(
        headers={"Link": '<https://api.example/x?page=2>; rel="next"'},
        payload={"name": "x"},
    )
    cand_missing = _summary(payload={"name": "x"})
    result = compare_case(ref, cand_missing, require_deprecation_link=True)
    assert any("missing Link rels" in note for note in result.notes)
    assert any("deprecation" in note for note in result.notes)

    cand_ok = _summary(
        headers={
            "Link": '<https://api.example/x?page=2>; rel="next", '
            '<https://api.example/dep>; rel="deprecation"'
        },
        payload={"name": "x"},
    )
    result = compare_case(ref, cand_ok, require_deprecation_link=True)
    assert result.notes == ()
    assert result.coverage == 100.0


def test_status_dict_name_not_collected_as_value():
    payload = {"name": "top", "status": {"name": "open"}}
    values = values_of(payload, ("name",), "run-1")
    assert values == {"name": "top"}
    assert "status.name" not in values
