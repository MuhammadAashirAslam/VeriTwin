"""Unit tests for BaseTwin, TwinMeta, and MCPToolSpec contracts."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

import pytest
from fastapi import APIRouter

from veritwin.core.contracts import BaseTwin, MCPToolSpec, TwinMeta


async def _sample_handler(conn: sqlite3.Connection, args: dict[str, Any]) -> dict[str, Any]:
    row = conn.execute("SELECT COUNT(*) FROM sample_items").fetchone()
    return {"count": int(row[0]) if row else 0, "echo": args.get("tag", "")}


class _SampleTwin(BaseTwin):
    @property
    def meta(self) -> TwinMeta:
        return TwinMeta(
            name="sample",
            version="2026-01",
            mount_prefix="/sample",
            tables=("sample_items",),
            description="Minimal test twin",
            tags=("testing",),
        )

    def schema_sql(self) -> str:
        return "CREATE TABLE IF NOT EXISTS sample_items (id TEXT PRIMARY KEY, name TEXT NOT NULL);"

    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None:
        items = fixture.get("items", [])
        conn.executemany(
            "INSERT INTO sample_items (id, name) VALUES (?, ?)",
            [(item["id"], item["name"]) for item in items],
        )

    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter:
        router = APIRouter()

        @router.get("/items")
        def list_items() -> dict[str, Any]:
            rows = get_conn().execute("SELECT id, name FROM sample_items ORDER BY id").fetchall()
            return {"items": [{"id": r[0], "name": r[1]} for r in rows]}

        return router

    def mcp_tools(self) -> list[MCPToolSpec]:
        return [
            MCPToolSpec(
                name="sample.count_items",
                description="Count sample items",
                input_schema={"type": "object", "properties": {"tag": {"type": "string"}}},
                handler=_sample_handler,
                mutates_state=False,
            )
        ]


def test_twin_meta_valid_construction_and_immutability() -> None:
    meta = TwinMeta(
        name="stripe",
        version="2026-01",
        mount_prefix="/stripe",
        tables=("stripe_customers", "stripe_charges"),
        description="Local Stripe twin",
        tags=("payments", "billing"),
    )
    assert meta.name == "stripe"
    assert meta.mount_prefix == "/stripe"
    assert meta.tables == ("stripe_customers", "stripe_charges")
    with pytest.raises(AttributeError):
        meta.name = "other"  # pyright: ignore[reportAttributeAccessIssue]


@pytest.mark.parametrize(
    ("kwargs", "expected_fragment"),
    [
        (
            {
                "name": "Stripe",
                "version": "1",
                "mount_prefix": "/stripe",
                "tables": ("stripe_a",),
            },
            "Invalid twin name",
        ),
        (
            {
                "name": "_internal",
                "version": "1",
                "mount_prefix": "/internal",
                "tables": ("t_a",),
            },
            "Invalid twin name",
        ),
        (
            {
                "name": "stripe",
                "version": "   ",
                "mount_prefix": "/stripe",
                "tables": ("stripe_a",),
            },
            "non-empty version",
        ),
        (
            {
                "name": "stripe",
                "version": "1",
                "mount_prefix": "stripe",
                "tables": ("stripe_a",),
            },
            "Invalid mount_prefix",
        ),
        (
            {
                "name": "stripe",
                "version": "1",
                "mount_prefix": "/stripe/",
                "tables": ("stripe_a",),
            },
            "Invalid mount_prefix",
        ),
        (
            {
                "name": "stripe",
                "version": "1",
                "mount_prefix": "/stripe",
                "tables": (),
            },
            "at least one owned SQLite table",
        ),
        (
            {
                "name": "stripe",
                "version": "1",
                "mount_prefix": "/stripe",
                "tables": ("_vt_meta",),
            },
            "reserved internal prefix",
        ),
        (
            {
                "name": "stripe",
                "version": "1",
                "mount_prefix": "/stripe",
                "tables": ("sqlite_master",),
            },
            "reserved internal prefix",
        ),
        (
            {
                "name": "stripe",
                "version": "1",
                "mount_prefix": "/stripe",
                "tables": ("stripe_a", "STRIPE_A"),
            },
            "Duplicate table declaration",
        ),
        (
            {
                "name": "stripe",
                "version": "1",
                "mount_prefix": "/stripe",
                "tables": ("stripe_a",),
                "tags": ("valid", "  "),
            },
            "must not contain empty values",
        ),
    ],
)
def test_twin_meta_validation_errors(kwargs: dict[str, Any], expected_fragment: str) -> None:
    with pytest.raises(ValueError, match=expected_fragment):
        TwinMeta(**kwargs)


def test_mcp_tool_spec_valid_and_invalid() -> None:
    spec = MCPToolSpec(
        name="stripe.create_refund",
        description="Create a refund for a charge",
        input_schema={"type": "object", "properties": {"charge": {"type": "string"}}},
        handler=_sample_handler,
        mutates_state=True,
        requires_elicitation=True,
    )
    assert spec.mutates_state is True
    assert spec.requires_elicitation is True

    with pytest.raises(ValueError, match="Invalid MCP tool name"):
        MCPToolSpec(
            name="123bad",
            description="Bad tool",
            input_schema={"type": "object"},
            handler=_sample_handler,
        )

    with pytest.raises(ValueError, match="non-empty description"):
        MCPToolSpec(
            name="valid_tool",
            description="   ",
            input_schema={"type": "object"},
            handler=_sample_handler,
        )

    with pytest.raises(ValueError, match="type='object'"):
        MCPToolSpec(
            name="valid_tool",
            description="Desc",
            input_schema={"type": "array"},
            handler=_sample_handler,
        )


def test_base_twin_cannot_be_instantiated_without_abstract_methods() -> None:
    with pytest.raises(TypeError):
        BaseTwin()  # type: ignore[abstract]


async def test_base_twin_initialize_and_mcp_handler() -> None:
    twin = _SampleTwin()
    conn = sqlite3.connect(":memory:")
    try:
        twin.initialize(conn, {"items": [{"id": "i1", "name": "Alpha"}, {"id": "i2", "name": "B"}]})
        tools = twin.mcp_tools()
        assert len(tools) == 1
        result = await tools[0].handler(conn, {"tag": "ok"})
        assert result == {"count": 2, "echo": "ok"}
    finally:
        conn.close()
