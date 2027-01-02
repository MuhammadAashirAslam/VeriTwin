from __future__ import annotations

import importlib
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from typer.testing import CliRunner

import veritwin.twins
from veritwin.cli import app
from veritwin.core.scaffolder import scaffold
from veritwin.twins._conformance.suite import assert_twin_conforms


@pytest.mark.asyncio
async def test_generated_twin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = tmp_path / "api.yaml"
    spec.write_text("openapi: 3.0.3\ncomponents:\n  schemas:\n    Order: {}\n    Pet: {}\n")
    result = CliRunner().invoke(
        app, ["scaffold", str(spec), "--name", "pet-store", "--output-dir", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    twins = tmp_path / "src/veritwin/twins"
    assert (tmp_path / "tests/conformance/test_pet_store_twin.py").is_file()
    monkeypatch.setattr(veritwin.twins, "__path__", [str(twins), *veritwin.twins.__path__])
    monkeypatch.setattr(veritwin.twins, "pet_store", None, raising=False)
    try:
        await _check_plugin()
    finally:
        for name in list(sys.modules):
            if name == "veritwin.twins.pet_store" or name.startswith("veritwin.twins.pet_store."):
                del sys.modules[name]


async def _check_plugin() -> None:
    plugin = importlib.import_module("veritwin.twins.pet_store")
    seeds = importlib.import_module("veritwin.twins.pet_store.seeds")
    fixture = seeds.get_pet_store_seed("default")
    seeds.get_pet_store_seed()["resources"].clear()
    assert fixture == seeds.get_pet_store_seed()
    twin = plugin.create_twin()
    report = assert_twin_conforms(twin, fixture=fixture)
    assert report.tables_verified == ("pet_store_resources",)
    assert "plugin_isolation" in report.checks_passed
    conn = sqlite3.connect(":memory:")
    try:
        twin.initialize(conn, fixture)
        api = FastAPI()
        api.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)
        (tool,) = twin.mcp_tools()
        assert tool.name == "pet-store.list_resources"
        async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test") as client:
            path = "/pet-store/resources"
            expected = {"resources": [{"name": "Order"}, {"name": "Pet"}]}
            assert (await client.get(path)).json() == expected
            assert await tool.handler(conn, {}) == expected
            assert (await client.get(path + "/Pet")).json() == {"name": "Pet"}
            assert (await client.get(path + "/missing")).status_code == 404
    finally:
        conn.close()


def test_refuse_partial_overwrite(tmp_path: Path) -> None:
    spec = tmp_path / "api.json"
    spec.write_text('{"openapi": "3.1.0"}')
    test = tmp_path / "tests/conformance/test_orders_twin.py"
    test.parent.mkdir(parents=True)
    test.write_text("local edits")
    with pytest.raises(FileExistsError):
        scaffold(spec, "orders", tmp_path)
    assert not (tmp_path / "src").exists()
    assert test.read_text() == "local edits"
    files = scaffold(spec, "orders", tmp_path, overwrite=True)
    assert len(files) == 6
    assert "assert_twin_conforms" in test.read_text()
    for file in files:
        assert all(
            word not in file.read_text() for word in ("TODO", "FIXME", "NotImplementedError")
        )


@pytest.mark.parametrize("service", ["../bad", "Bad", "1service", "a.b", "sqlite"])
def test_bad_name(service: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        scaffold(tmp_path / "api.yaml", service, tmp_path)


@pytest.mark.parametrize("content", ["[", "{}", "openapi: 3.0.1\ncomponents: []"])
def test_bad_document(content: str, tmp_path: Path) -> None:
    spec = tmp_path / "api.yaml"
    spec.write_text(content)
    with pytest.raises(ValueError):
        scaffold(spec, "orders", tmp_path)
    assert not (tmp_path / "src").exists()


def test_output_cannot_follow_link_outside_project(tmp_path: Path) -> None:
    spec = tmp_path / "api.json"
    spec.write_text('{"openapi": "3.1.0"}')
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    try:
        (root / "src").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable")
    with pytest.raises(ValueError, match="Unsafe output"):
        scaffold(spec, "example", root, overwrite=True)
    assert not list(outside.iterdir())


def test_generated_quality(tmp_path: Path) -> None:
    spec = tmp_path / "api.json"
    spec.write_text('{\n\t"openapi": "3.1.0", "components": {"schemas": {"Pet": {}}}}')
    scaffold(spec, "google-calendar", tmp_path)
    for command in (["ruff", "check"], ["ruff", "format", "--check"]):
        subprocess.run([*command, str(tmp_path)], check=True)
    project = Path(__file__).resolve().parents[2]
    shutil.copytree(project / "src", tmp_path / "src", dirs_exist_ok=True)
    config = tmp_path / "pyrightconfig.json"
    config.write_text(
        json.dumps(
            {
                "extends": str(project / "pyproject.toml"),
                "include": ["src/veritwin/twins/google_calendar", "tests"],
                "extraPaths": ["src"],
                "venvPath": str(project),
            }
        )
    )
    subprocess.run(["pyright", "--project", str(config)], check=True)
