"""Unit tests for GitHub label color normalization."""

from __future__ import annotations

import pytest

from veritwin.twins.github.models import GitHubAPIError
from veritwin.twins.github.twin import _normalize_label_color


def test_normalize_label_color_accepts_hex_with_and_without_hash() -> None:
    assert _normalize_label_color("A1B2C3") == "a1b2c3"
    assert _normalize_label_color("#A1B2C3") == "a1b2c3"
    assert _normalize_label_color(None) == "ededed"


@pytest.mark.parametrize(
    "value", ["not-hex", "12345", "1234567", "gggggg", "#12345", "", 123, ["ffffff"]]
)
def test_normalize_label_color_rejects_invalid_values(value: object) -> None:
    with pytest.raises(GitHubAPIError) as exc_info:
        _normalize_label_color(value)
    assert exc_info.value.status_code == 422
    assert exc_info.value.errors == [{"resource": "Label", "field": "color", "code": "invalid"}]


def test_normalize_label_color_rejects_none_when_disallowed() -> None:
    with pytest.raises(GitHubAPIError) as exc_info:
        _normalize_label_color(None, allow_none=False)
    assert exc_info.value.errors == [{"resource": "Label", "field": "color", "code": "invalid"}]
