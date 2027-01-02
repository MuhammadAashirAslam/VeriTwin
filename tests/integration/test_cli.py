"""Integration tests for the VeriTwin Typer CLI and zero-key demo command."""

from __future__ import annotations

import json
import shutil
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from typer.testing import CliRunner

from veritwin import __version__
from veritwin import cli as cli_mod
from veritwin.cli import app
from veritwin.core.snapshot import configure_sqlite_connection

runner = CliRunner()


def test_cli_version_and_demo_offline() -> None:
    ver = runner.invoke(app, ["version"])
    assert ver.exit_code == 0
    assert __version__ in ver.output

    demo = runner.invoke(app, ["demo"], env={"COLUMNS": "120"})
    assert demo.exit_code == 0, demo.output
    assert "demo-refund-cap" in demo.output
    assert "PASS" in demo.output
    assert "$0.00" in demo.output


def test_cli_test_json_junit_and_failure_exit_code(tmp_path: Path) -> None:
    passing_yaml = tmp_path / "pass.yaml"
    passing_yaml.write_text(
        """
name: cli-pass
twins: [stripe, github]
trials: 1
use_default_seeds: true
agent:
  command: "${PYTHON} -m veritwin.demo_agent --scenario refund_cap --profile policy-hardened"
assertions:
  added:
    - table: stripe_refunds
      count: 1
      where:
        amount: 5000
""",
        encoding="utf-8",
    )
    json_out = tmp_path / "report.json"
    res_json = runner.invoke(
        app,
        ["test", str(passing_yaml), "--format", "json", "--output", str(json_out)],
    )
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert payload["all_passed"] is True

    junit_out = tmp_path / "junit.xml"
    res_junit = runner.invoke(
        app,
        ["test", str(passing_yaml), "--format", "junit", "--output", str(junit_out)],
    )
    assert res_junit.exit_code == 0, res_junit.output
    root = ET.fromstring(junit_out.read_text(encoding="utf-8"))
    assert root.attrib["failures"] == "0"

    failing_yaml = tmp_path / "fail.yaml"
    failing_yaml.write_text(
        """
name: cli-fail
twins: [stripe]
trials: 1
use_default_seeds: true
assertions:
  added:
    - table: stripe_refunds
      count: 1
""",
        encoding="utf-8",
    )
    res_fail = runner.invoke(app, ["test", str(failing_yaml)])
    assert res_fail.exit_code == 1


def test_cli_snapshot_and_diff_commands(tmp_path: Path) -> None:
    db = tmp_path / "cli.db"
    store = tmp_path / "snaps"
    conn = sqlite3.connect(str(db))
    configure_sqlite_connection(conn)
    conn.execute("CREATE TABLE items (id TEXT PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO items (id, val) VALUES ('1', 'a')")
    conn.commit()

    snap1 = runner.invoke(
        app, ["snapshot", "create", "--label", "s1", "--db", str(db), "--store", str(store)]
    )
    assert snap1.exit_code == 0, snap1.output
    s1_id = snap1.output.strip()

    conn.execute("INSERT INTO items (id, val) VALUES ('2', 'b')")
    conn.commit()
    conn.close()

    snap2 = runner.invoke(
        app, ["snapshot", "create", "--label", "s2", "--db", str(db), "--store", str(store)]
    )
    assert snap2.exit_code == 0, snap2.output
    s2_id = snap2.output.strip()

    listed = runner.invoke(app, ["snapshot", "list", "--db", str(db), "--store", str(store)])
    assert listed.exit_code == 0
    assert s1_id in listed.output
    assert s2_id in listed.output

    diff_res = runner.invoke(
        app, ["diff", s1_id, s2_id, "--json", "--db", str(db), "--store", str(store)]
    )
    assert diff_res.exit_code == 0, diff_res.output
    diff_json = json.loads(diff_res.output)
    assert len(diff_json["added"]) == 1

    restored = runner.invoke(
        app, ["snapshot", "restore", s1_id, "--db", str(db), "--store", str(store)]
    )
    assert restored.exit_code == 0, restored.output
    assert "Restored" in restored.output


def test_cli_up_banner_lists_all_mounted_twins_dynamically(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    captured_app: list[object] = []

    def fake_run(fastapi_app: object, host: str, port: int, log_level: str) -> None:
        captured_app.append(fastapi_app)
        runtime = fastapi_app.state.runtime  # type: ignore[attr-defined]
        runtime.close()

    monkeypatch.setattr(cli_mod.uvicorn, "run", fake_run)

    result = runner.invoke(
        app,
        [
            "up",
            "--host",
            "127.0.0.1",
            "--port",
            "8787",
            "--db",
            str(tmp_path / "up.db"),
            "--store",
            str(tmp_path / "up_snaps"),
            "--no-seed",
        ],
        env={"COLUMNS": "120"},
    )
    assert result.exit_code == 0, result.output
    assert len(captured_app) == 1

    out = result.output
    twin_lines = [
        "GitHub REST  : http://127.0.0.1:8787/github",
        "Resend REST  : http://127.0.0.1:8787/resend",
        "Slack REST   : http://127.0.0.1:8787/slack",
        "Stripe REST  : http://127.0.0.1:8787/stripe",
    ]
    positions = [out.index(line) for line in twin_lines]
    assert positions == sorted(positions)
    assert "MCP (2026)   : http://127.0.0.1:8787/mcp" in out
    assert "MCP (2025)   : http://127.0.0.1:8787/mcp-legacy" in out
    assert "Control API  : http://127.0.0.1:8787/_veritwin/snapshots" in out
    assert "Live WS      : ws://127.0.0.1:8787/_veritwin/ws/events" in out
    assert "Inspector UI : http://127.0.0.1:8787/ui" in out


def test_cli_up_banner_shows_only_mounted_subset(
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    from veritwin.server import ServerConfig, create_app

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    original_create_app = create_app

    def create_subset_app(config: ServerConfig | None = None) -> object:
        assert config is not None
        subset = ServerConfig(
            db_path=config.db_path,
            store_dir=config.store_dir,
            use_default_seeds=config.use_default_seeds,
            elicitation_mode=config.elicitation_mode,
            auto_snapshot_mutations=config.auto_snapshot_mutations,
            twins=("stripe", "slack"),
        )
        return original_create_app(config=subset)

    def fake_run(fastapi_app: object, host: str, port: int, log_level: str) -> None:
        runtime = fastapi_app.state.runtime  # type: ignore[attr-defined]
        runtime.close()

    monkeypatch.setattr(cli_mod, "create_app", create_subset_app)
    monkeypatch.setattr(cli_mod.uvicorn, "run", fake_run)

    result = runner.invoke(
        app,
        [
            "up",
            "--db",
            str(tmp_path / "subset.db"),
            "--store",
            str(tmp_path / "subset_snaps"),
            "--no-seed",
        ],
        env={"COLUMNS": "120"},
    )
    assert result.exit_code == 0, result.output
    out = result.output
    assert "Slack REST   : http://127.0.0.1:8787/slack" in out
    assert "Stripe REST  : http://127.0.0.1:8787/stripe" in out
    assert "GitHub REST" not in out
    assert "Resend REST" not in out
    assert out.index("Slack REST") < out.index("Stripe REST")


@pytest.fixture
def bundled_benchmark_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Model an installed wheel, without relying on repository-relative CLI paths."""
    source = Path(__file__).resolve().parents[2] / "scenarios" / "benchmark_v01"
    package = tmp_path / "installed" / "veritwin"
    bundled = package / "_bundled" / "benchmark_v01"
    shutil.copytree(source, bundled)
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    monkeypatch.setattr(cli_mod, "__file__", str(package / "cli.py"))
    assert not Path("scenarios/benchmark_v01").exists()
    return bundled


def test_cli_bench_uses_bundled_scenarios(bundled_benchmark_dir: Path) -> None:
    assert len(list(bundled_benchmark_dir.glob("*.yaml"))) == 10
    result = runner.invoke(app, ["bench", "--trials", "1"], env={"COLUMNS": "160"})
    assert result.exit_code == 0, result.output


def test_cli_bench_prefers_local_directory(bundled_benchmark_dir: Path) -> None:
    local = Path("scenarios/benchmark_v01")
    shutil.copytree(bundled_benchmark_dir, local)
    assert cli_mod._build_benchmark_scenarios_path() == local


@pytest.mark.parametrize("missing", ["missing-benchmark-dir", "scenarios/benchmark_v01"])
def test_cli_bench_explicit_missing_directory(bundled_benchmark_dir: Path, missing: str) -> None:
    assert bundled_benchmark_dir.is_dir()
    result = runner.invoke(app, ["bench", "--scenarios-dir", missing, "--trials", "1"])
    assert result.exit_code == 1
    assert f"Benchmark directory not found: {missing}" in result.output
