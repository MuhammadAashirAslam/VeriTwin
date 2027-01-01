"""Backwards-compatible re-export of the shared fidelity comparator.

The implementation now lives in ``veritwin.core.fidelity_compare`` so the
CLI and external differential-testing scripts can reuse it. Existing
fidelity tests keep importing from here unchanged.
"""

from veritwin.core.fidelity_compare import (
    DEFAULT_VALUE_KEYS,
    ERROR_VALUE_KEYS,
    IGNORED_VALUE_PATHS,
    LINK_REL_RE,
    MAX_DEPTH,
    PR_VALUE_KEYS,
    SKIP_RECURSE_KEYS_FOR_VALUES,
    CaseComparison,
    compare_case,
    compare_shape,
    json_type_name,
    normalize_value,
    shape_of,
    summarize_response,
    values_of,
)

__all__ = [
    "DEFAULT_VALUE_KEYS",
    "ERROR_VALUE_KEYS",
    "IGNORED_VALUE_PATHS",
    "LINK_REL_RE",
    "MAX_DEPTH",
    "PR_VALUE_KEYS",
    "SKIP_RECURSE_KEYS_FOR_VALUES",
    "CaseComparison",
    "compare_case",
    "compare_shape",
    "json_type_name",
    "normalize_value",
    "shape_of",
    "summarize_response",
    "values_of",
]
