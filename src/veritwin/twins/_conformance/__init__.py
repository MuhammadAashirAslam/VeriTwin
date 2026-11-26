"""Shared conformance suite verifying every VeriTwin plugin."""

from __future__ import annotations

from veritwin.twins._conformance.suite import (
    ConformanceError,
    ConformanceReport,
    assert_twin_conforms,
    check_plugin_isolation,
    run_twin_conformance,
)

__all__ = [
    "ConformanceError",
    "ConformanceReport",
    "assert_twin_conforms",
    "check_plugin_isolation",
    "run_twin_conformance",
]
