"""Integration tests for Web Inspector UI serving, scenarios discovery, and demo fallback."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from typer.testing import CliRunner

from veritwin import cli
from veritwin.core.chaos import ChaosAction, ChaosMatch, ChaosRule
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app

_REAL_UI_DIST = Path(__file__).resolve().parents[2] / "src" / "veritwin" / "ui_dist"


@pytest.fixture
def sample_ui_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "ui_dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text(
        "<!doctype html><html><head><title>VeriTwin</title></head><body>inspector</body></html>",
        encoding="utf-8",
    )
    (assets / "app.js").write_text("console.log('veritwin');", encoding="utf-8")
    return dist


@pytest.fixture
def sample_scenarios_dir(tmp_path: Path) -> Path:
    scenarios = tmp_path / "scenarios"
    nested = scenarios / "suite"
    nested.mkdir(parents=True)
    (scenarios / "valid.yaml").write_text(
        """
name: valid-demo
description: Valid test scenario
twins: [stripe, github]
trials: 2
use_default_seeds: true
chaos:
  - id: r1
    match:
      protocol: rest
      service: stripe
    action:
      type: http_error
      status_code: 429
assertions:
  added:
    - table: stripe_refunds
      count: 1
""",
        encoding="utf-8",
    )
    (nested / "broken.yaml").write_text("not: [valid: yaml", encoding="utf-8")
    (nested / "other.yml").write_text(
        """
name: nested-valid
description: Nested YAML scenario
twins: [github]
trials: 1
assertions:
  invariants:
    - table: github_issues
      rule: zero_deleted
""",
        encoding="utf-8",
    )
    return scenarios


@pytest.fixture
async def ui_client(
    tmp_path: Path,
    sample_ui_dist: Path,
    sample_scenarios_dir: Path,
) -> AsyncIterator[tuple[VeriTwinRuntime, AsyncClient]]:
    chaos_rule = ChaosRule(
        id="global-500",
        match=ChaosMatch(protocol="rest"),
        action=ChaosAction(type="http_error", status_code=500),
    )
    config = ServerConfig(
        db_path=tmp_path / "state.db",
        store_dir=tmp_path / "snapshots",
        use_default_seeds=True,
        chaos_rules=(chaos_rule,),
        ui_dist_dir=sample_ui_dist,
        scenarios_dir=sample_scenarios_dir,
    )
    runtime = VeriTwinRuntime(config)
    app = create_app(runtime=runtime)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        try:
            yield runtime, client
        finally:
            runtime.close()


async def test_ui_index_assets_and_spa_fallback(
    ui_client: tuple[VeriTwinRuntime, AsyncClient],
) -> None:
    runtime, client = ui_client

    for path in ("/ui", "/ui/", "/ui/diff", "/ui/reliability"):
        resp = await client.get(path)
        assert resp.status_code == 200, f"{path} failed: {resp.status_code}"
        assert "VeriTwin" in resp.text
        assert "text/html" in resp.headers.get("content-type", "")

    asset = await client.get("/ui/assets/app.js")
    assert asset.status_code == 200
    assert "console.log('veritwin');" in asset.text

    missing_asset = await client.get("/ui/assets/does-not-exist.js")
    assert missing_asset.status_code == 404

    missing_ext = await client.get("/ui/favicon.ico")
    assert missing_ext.status_code == 404

    # ChaosMiddleware and JournalMiddleware must NOT intercept /ui routes.
    assert runtime.journal.list_events() == []


async def test_ui_path_traversal_rejected(
    ui_client: tuple[VeriTwinRuntime, AsyncClient],
) -> None:
    _runtime, client = ui_client

    for bad_path in (
        "/ui/..%2F..%2Fpyproject.toml",
        "/ui/%2e%2e/%2e%2e/pyproject.toml",
        "/ui/..%5C..%5Cpyproject.toml",
    ):
        resp = await client.get(bad_path)
        assert resp.status_code == 404, f"{bad_path} returned {resp.status_code}"
        assert "veritwin" not in resp.text.lower() or "not found" in resp.text.lower()


async def test_ui_returns_503_when_dist_missing(tmp_path: Path) -> None:
    config = ServerConfig(
        db_path=tmp_path / "state.db",
        store_dir=tmp_path / "snapshots",
        ui_dist_dir=tmp_path / "missing_dist",
        scenarios_dir=tmp_path / "missing_scenarios",
    )
    runtime = VeriTwinRuntime(config)
    app = create_app(runtime=runtime)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        try:
            for path in ("/ui", "/ui/", "/ui/diff"):
                resp = await client.get(path)
                assert resp.status_code == 503
                assert resp.json() == {
                    "detail": "Web Inspector assets not built. Run pnpm --dir web build."
                }
            scenarios_resp = await client.get("/_veritwin/scenarios")
            assert scenarios_resp.status_code == 200
            assert scenarios_resp.json() == {"scenarios": []}
        finally:
            runtime.close()


async def test_scenarios_endpoint_lists_valid_and_skips_broken(
    ui_client: tuple[VeriTwinRuntime, AsyncClient],
) -> None:
    _runtime, client = ui_client

    resp = await client.get("/_veritwin/scenarios")
    assert resp.status_code == 200
    items = resp.json()["scenarios"]
    assert len(items) == 2

    by_name = {item["name"]: item for item in items}
    assert set(by_name) == {"valid-demo", "nested-valid"}

    valid = by_name["valid-demo"]
    assert valid["description"] == "Valid test scenario"
    assert valid["twins"] == ["stripe", "github"]
    assert valid["trials"] == 2
    assert valid["chaos_count"] == 1
    assert valid["assertion_count"] == 1
    assert valid["path"] == "valid.yaml"

    nested = by_name["nested-valid"]
    assert nested["path"] == "suite/other.yml"
    assert nested["assertion_count"] == 1


@pytest.mark.skipif(
    not (_REAL_UI_DIST / "index.html").is_file(),
    reason="Bundled src/veritwin/ui_dist/index.html not built yet.",
)
async def test_real_bundled_ui_dist_served(tmp_path: Path) -> None:
    config = ServerConfig(
        db_path=tmp_path / "state.db",
        store_dir=tmp_path / "snapshots",
        use_default_seeds=True,
    )
    runtime = VeriTwinRuntime(config)
    app = create_app(runtime=runtime)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        try:
            resp = await client.get("/ui/")
            assert resp.status_code == 200
            assert "text/html" in resp.headers.get("content-type", "")
            assert "veritwin" in resp.text.lower()
            assert runtime.journal.list_events() == []
        finally:
            runtime.close()


def test_build_demo_scenario_path_and_ui_open_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolved = cli._build_demo_scenario_path()
    assert resolved.is_file()
    assert resolved.name == "demo_refund_cap.yaml"

    # Verify _bundled fallback works when cwd and repo root lack scenarios/.
    fake_pkg = tmp_path / "site-packages" / "veritwin"
    bundled = fake_pkg / "_bundled" / "demo_refund_cap.yaml"
    bundled.parent.mkdir(parents=True)
    bundled.write_text("name: bundled-demo\n", encoding="utf-8")
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    monkeypatch.setattr(cli, "__file__", str(fake_pkg / "cli.py"))
    assert cli._build_demo_scenario_path() == bundled.resolve()

    runner = CliRunner()
    with (
        patch("veritwin.cli.up_cmd") as mock_up,
        patch("veritwin.cli.webbrowser.open") as mock_open,
    ):
        res_no_open = runner.invoke(cli.app, ["ui", "--port", "9123"])
        assert res_no_open.exit_code == 0, res_no_open.output
        assert "http://127.0.0.1:9123/ui" in res_no_open.output
        mock_open.assert_not_called()
        mock_up.assert_called_once()

        mock_up.reset_mock()
        res_open = runner.invoke(cli.app, ["ui", "--port", "9124", "--open"])
        assert res_open.exit_code == 0, res_open.output
        mock_open.assert_called_once_with("http://127.0.0.1:9124/ui")
        mock_up.assert_called_once()


def test_server_module_imports_cleanly_in_fresh_interpreter() -> None:
    proc = subprocess.run(
        [sys.executable, "-c", "from veritwin.server import ServerConfig, create_app"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"


def test_runtime_restart_reuses_existing_seeded_db_and_fresh_flag(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    store_dir = tmp_path / "snapshots"
    config = ServerConfig(
        db_path=db_path,
        store_dir=store_dir,
        use_default_seeds=True,
    )

    with VeriTwinRuntime(config) as r1:
        baseline_1 = r1.baseline_snapshot_id
        r1.store.connection.execute(
            "INSERT INTO stripe_customers "
            "(id, email, name, balance, metadata_json, created, deleted) "
            "VALUES (?, ?, ?, 0, '{}', 1764009999, 0)",
            ("cus_restart_check", "restart@example.com", "Restart User"),
        )
        r1.store.connection.commit()

    # Reopening the same populated DB must not fail with UNIQUE constraint IntegrityError.
    with VeriTwinRuntime(config) as r2:
        assert r2.baseline_snapshot_id == baseline_1
        initial_snaps = [s for s in r2.store.list_snapshots() if s.label == "initial"]
        assert len(initial_snaps) == 1
        persisted = r2.store.connection.execute(
            "SELECT id FROM stripe_customers WHERE id = ?",
            ("cus_restart_check",),
        ).fetchone()
        assert persisted is not None
        r2.reset()
        after_reset = r2.store.connection.execute(
            "SELECT id FROM stripe_customers WHERE id = ?",
            ("cus_restart_check",),
        ).fetchone()
        assert after_reset is None

    # _clear_state_paths wipes the DB and snapshot store so a fresh runtime starts clean.
    cli._clear_state_paths(db_path, store_dir)
    assert not db_path.exists()
    assert not store_dir.exists()
    with VeriTwinRuntime(config) as r3:
        assert r3.baseline_snapshot_id
        assert len([s for s in r3.store.list_snapshots() if s.label == "initial"]) == 1
