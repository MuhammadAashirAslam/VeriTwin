"""Unit tests for TwinRegistry discovery and collision enforcement."""

from __future__ import annotations

import importlib
import importlib.metadata
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.core.registry import (
    TWIN_ENTRYPOINT_GROUP,
    TwinAlreadyRegisteredError,
    TwinConflictError,
    TwinNotFoundError,
    TwinRegistry,
    TwinRegistryError,
    default_registry,
)


def _make_twin_class(
    name: str,
    mount_prefix: str,
    tables: tuple[str, ...],
) -> type[BaseTwin]:
    class _FixtureTwin(BaseTwin):
        @property
        def meta(self) -> TwinMeta:
            return TwinMeta(
                name=name,
                version="2026-01",
                mount_prefix=mount_prefix,
                tables=tables,
                description=f"Fixture twin {name}",
            )

        def schema_sql(self) -> str:
            return "\n".join(
                f"CREATE TABLE IF NOT EXISTS {tbl} (id TEXT PRIMARY KEY);" for tbl in tables
            )

        def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
            for tbl, ids in fixture.items():
                conn.executemany(f"INSERT INTO {tbl} (id) VALUES (?)", [(i,) for i in ids])

        def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
            router = APIRouter()

            @router.get("/health")
            def health() -> dict[str, Any]:
                row = get_conn().execute("SELECT 1").fetchone()
                return {"ok": bool(row)}

            return router

        def mcp_tools(self) -> list[MCPToolSpec]:
            return []

    return _FixtureTwin


def test_registry_register_get_list_and_unregister() -> None:
    reg = TwinRegistry()
    alpha = _make_twin_class("alpha", "/alpha", ("alpha_items",))()
    beta = _make_twin_class("beta", "/beta", ("beta_items",))()

    reg.register(beta)
    reg.register(alpha)

    assert len(reg) == 2
    assert "alpha" in reg
    assert "gamma" not in reg
    assert reg.names() == ("alpha", "beta")
    assert [t.meta.name for t in reg.list_twins()] == ["alpha", "beta"]
    assert [t.meta.name for t in reg] == ["alpha", "beta"]
    assert reg.get("alpha") is alpha
    assert reg.owner_of_table("ALPHA_ITEMS") == "alpha"
    assert reg.owner_of_table("unknown_tbl") is None

    removed = reg.unregister("alpha")
    assert removed is alpha
    assert "alpha" not in reg
    assert reg.owner_of_table("alpha_items") is None

    # Re-registering after unregister succeeds cleanly.
    reg.register(alpha)
    assert reg.get("alpha") is alpha

    with pytest.raises(TwinNotFoundError):
        reg.get("missing")
    with pytest.raises(TwinNotFoundError):
        reg.unregister("missing")


def test_registry_enforces_name_mount_and_table_collisions() -> None:
    reg = TwinRegistry()
    stripe_a = _make_twin_class("stripe", "/stripe", ("stripe_charges",))()
    reg.register(stripe_a)

    with pytest.raises(TwinAlreadyRegisteredError):
        reg.register(_make_twin_class("stripe", "/stripe-v2", ("stripe_v2_charges",))())

    with pytest.raises(TwinConflictError, match="mount_prefix"):
        reg.register(_make_twin_class("payments", "/stripe", ("payments_charges",))())

    with pytest.raises(TwinConflictError, match="table"):
        reg.register(_make_twin_class("payments", "/payments", ("STRIPE_CHARGES",))())

    with pytest.raises(TwinRegistryError, match="BaseTwin"):
        reg.register("not-a-twin")  # type: ignore[arg-type]


def test_registry_discover_entrypoints(monkeypatch: pytest.MonkeyPatch) -> None:
    cls_twin = _make_twin_class("alpha", "/alpha", ("alpha_records",))
    inst_twin = _make_twin_class("beta", "/beta", ("beta_records",))()
    factory_twin_cls = _make_twin_class("gamma", "/gamma", ("gamma_records",))

    class _FakeEntryPoint:
        def __init__(self, name: str, payload: Any) -> None:
            self.name = name
            self._payload = payload

        def load(self) -> Any:
            return self._payload

    fake_eps = [
        _FakeEntryPoint("gamma", lambda: factory_twin_cls()),
        _FakeEntryPoint("alpha", cls_twin),
        _FakeEntryPoint("beta", inst_twin),
    ]

    def _fake_entry_points(*, group: str) -> list[_FakeEntryPoint]:
        assert group == TWIN_ENTRYPOINT_GROUP
        return fake_eps

    monkeypatch.setattr(importlib.metadata, "entry_points", _fake_entry_points)

    reg = TwinRegistry()
    discovered = reg.discover_entrypoints()
    assert [t.meta.name for t in discovered] == ["alpha", "beta", "gamma"]
    assert reg.names() == ("alpha", "beta", "gamma")

    # skip_existing=True allows idempotent re-discovery
    assert reg.discover_entrypoints(skip_existing=True) == []


def test_registry_discover_entrypoints_rejects_invalid_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BadEntryPoint:
        name = "broken"

        def load(self) -> Any:
            return 42

    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda *, group: [_BadEntryPoint()],
    )

    reg = TwinRegistry()
    with pytest.raises(TwinRegistryError, match="must be a BaseTwin"):
        reg.discover_entrypoints()


def test_registry_discover_builtins_from_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_root = tmp_path / "synthetic_twins_pkg"
    (pkg_root / "_conformance").mkdir(parents=True)
    (pkg_root / "acme").mkdir(parents=True)

    (pkg_root / "__init__.py").write_text("", encoding="utf-8")
    (pkg_root / "_conformance" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_root / "acme" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_root / "acme" / "twin.py").write_text(
        """from __future__ import annotations
import sqlite3
from collections.abc import Callable
from typing import Any
from fastapi import APIRouter
from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta

class AcmeTwin(BaseTwin):
    @property
    def meta(self) -> TwinMeta:
        return TwinMeta(
            name="acme",
            version="2026-01",
            mount_prefix="/acme",
            tables=("acme_orders",),
        )

    def schema_sql(self) -> str:
        return "CREATE TABLE IF NOT EXISTS acme_orders (id TEXT PRIMARY KEY);"

    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        orders = fixture.get("orders", [])
        conn.executemany("INSERT INTO acme_orders (id) VALUES (?)", [(o,) for o in orders])

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        router = APIRouter()
        @router.get("/orders")
        def list_orders() -> dict[str, Any]:
            rows = get_conn().execute("SELECT id FROM acme_orders").fetchall()
            return {"orders": [r[0] for r in rows]}
        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        return []
""",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    try:
        reg = TwinRegistry()
        found = reg.discover_builtins("synthetic_twins_pkg")
        assert [t.meta.name for t in found] == ["acme"]
        assert "acme" in reg
    finally:
        for mod_name in list(sys.modules):
            if mod_name == "synthetic_twins_pkg" or mod_name.startswith("synthetic_twins_pkg."):
                sys.modules.pop(mod_name, None)


def test_default_registry_succeeds_with_no_twins_yet() -> None:
    reg = default_registry()
    assert isinstance(reg, TwinRegistry)
