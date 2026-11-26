"""Conformance tests exercising the shared twin conformance harness."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta
from veritwin.twins._conformance.suite import (
    ConformanceError,
    assert_twin_conforms,
    check_plugin_isolation,
)


async def _list_widgets(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    limit = int(args.get("limit", 10))
    rows = conn.execute(
        "SELECT id, account_id, title FROM widget_items ORDER BY id LIMIT ?",
        (limit,),
    ).fetchall()
    return {"items": [dict(r) for r in rows]}


class _ValidWidgetTwin(BaseTwin):
    """Fixture twin implementing foreign keys, REST routes, and MCP tools."""

    @property
    def meta(self) -> TwinMeta:
        return TwinMeta(
            name="widget",
            version="2026-01",
            mount_prefix="/widget",
            tables=("widget_accounts", "widget_items"),
            description="Reference fixture twin for conformance testing",
            tags=("fixture",),
        )

    def schema_sql(self) -> str:
        return """
        CREATE TABLE IF NOT EXISTS widget_accounts (
            id TEXT PRIMARY KEY,
            email TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS widget_items (
            id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL REFERENCES widget_accounts(id),
            title TEXT NOT NULL
        );
        """

    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        for account in fixture.get("accounts", []):
            conn.execute(
                "INSERT INTO widget_accounts (id, email) VALUES (?, ?)",
                (account["id"], account["email"]),
            )
        for item in fixture.get("items", []):
            conn.execute(
                "INSERT INTO widget_items (id, account_id, title) VALUES (?, ?, ?)",
                (item["id"], item["account_id"], item["title"]),
            )

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        router = APIRouter()

        @router.get("/items")
        def list_items() -> dict[str, Any]:
            rows = get_conn().execute("SELECT id, account_id, title FROM widget_items").fetchall()
            return {"items": [dict(row) for row in rows]}

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        return [
            MCPToolSpec(
                name="widget.list_items",
                description="List seeded widget items",
                input_schema={"type": "object", "properties": {"limit": {"type": "integer"}}},
                handler=_list_widgets,
                mutates_state=False,
            )
        ]


def test_valid_fixture_twin_passes_conformance(tmp_path: Path) -> None:
    twin_dir = tmp_path / "widget"
    twin_dir.mkdir()
    (twin_dir / "twin.py").write_text(
        "from veritwin.core.contracts import BaseTwin\n"
        "from veritwin.twins._conformance.suite import ConformanceReport\n",
        encoding="utf-8",
    )

    fixture = {
        "accounts": [{"id": "acc_1", "email": "ops@example.com"}],
        "items": [{"id": "w_1", "account_id": "acc_1", "title": "Starter"}],
    }
    report = assert_twin_conforms(_ValidWidgetTwin(), fixture=fixture, source_dir=twin_dir)

    assert report.twin_name == "widget"
    assert report.tables_verified == ("widget_accounts", "widget_items")
    assert report.route_count == 1
    assert report.tool_count == 1
    assert set(report.checks_passed) == {
        "metadata",
        "schema_idempotency",
        "seed_integrity",
        "rest_router",
        "mcp_tools",
        "plugin_isolation",
    }


def test_conformance_rejects_unprefixed_tables() -> None:
    class _BadPrefixTwin(_ValidWidgetTwin):
        @property
        def meta(self) -> TwinMeta:
            return TwinMeta(
                name="widget",
                version="1",
                mount_prefix="/widget",
                tables=("accounts",),
            )

    with pytest.raises(ConformanceError, match="must be prefixed with 'widget_'"):
        assert_twin_conforms(_BadPrefixTwin())


def test_conformance_rejects_non_idempotent_schema() -> None:
    class _NonIdempotentTwin(_ValidWidgetTwin):
        def schema_sql(self) -> str:
            return (
                "CREATE TABLE widget_accounts (id TEXT PRIMARY KEY, email TEXT NOT NULL);"
                "CREATE TABLE widget_items (id TEXT PRIMARY KEY, account_id TEXT, title TEXT);"
            )

    with pytest.raises(ConformanceError, match="not idempotent"):
        assert_twin_conforms(_NonIdempotentTwin())


def test_conformance_rejects_undeclared_or_missing_tables() -> None:
    class _ExtraTableTwin(_ValidWidgetTwin):
        def schema_sql(self) -> str:
            return super().schema_sql() + "CREATE TABLE IF NOT EXISTS widget_extra (id TEXT);"

    with pytest.raises(ConformanceError, match="undeclared=\\['widget_extra'\\]"):
        assert_twin_conforms(_ExtraTableTwin())


def test_conformance_rejects_foreign_key_violation_on_seed() -> None:
    bad_fixture = {
        "accounts": [],
        "items": [{"id": "w_1", "account_id": "missing_acc", "title": "Orphan"}],
    }
    with pytest.raises(ConformanceError, match="seed\\(\\) raised IntegrityError"):
        assert_twin_conforms(_ValidWidgetTwin(), fixture=bad_fixture)


def test_conformance_rejects_empty_router() -> None:
    class _EmptyRouterTwin(_ValidWidgetTwin):
        def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
            return APIRouter()

    with pytest.raises(ConformanceError, match="zero routes"):
        assert_twin_conforms(_EmptyRouterTwin())


def test_conformance_rejects_unnamespaced_or_duplicate_mcp_tools() -> None:
    class _UnnamespacedToolTwin(_ValidWidgetTwin):
        def mcp_tools(self) -> list[MCPToolSpec]:
            return [
                MCPToolSpec(
                    name="list_items",
                    description="Missing twin prefix",
                    input_schema={"type": "object"},
                    handler=_list_widgets,
                )
            ]

    with pytest.raises(ConformanceError, match="must be namespaced"):
        assert_twin_conforms(_UnnamespacedToolTwin())

    class _DuplicateToolTwin(_ValidWidgetTwin):
        def mcp_tools(self) -> list[MCPToolSpec]:
            tool = MCPToolSpec(
                name="widget.list_items",
                description="Duplicate",
                input_schema={"type": "object"},
                handler=_list_widgets,
            )
            return [tool, tool]

    with pytest.raises(ConformanceError, match="duplicate MCP tool name"):
        assert_twin_conforms(_DuplicateToolTwin())


def test_check_plugin_isolation_catches_cross_twin_imports(tmp_path: Path) -> None:
    stripe_dir = tmp_path / "stripe"
    stripe_dir.mkdir()
    (stripe_dir / "bad.py").write_text(
        "from veritwin.twins.github import models\n",
        encoding="utf-8",
    )

    with pytest.raises(ConformanceError, match="cross-twin imports are forbidden"):
        check_plugin_isolation(stripe_dir, "stripe")
