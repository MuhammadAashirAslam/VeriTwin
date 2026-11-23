"""Package metadata smoke tests."""

from __future__ import annotations

import veritwin


def test_package_exposes_version() -> None:
    assert isinstance(veritwin.__version__, str)
    assert veritwin.__version__ == "0.1.0"
