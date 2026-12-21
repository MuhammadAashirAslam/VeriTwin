"""Integration tests for the VeriTwin Typer CLI and zero-key demo command."""

from __future__ import annotations

import json
import sqlite3
import xml.etree.ElementTree as ET
from pathlib import Path

from typer.testing import CliRunner

from veritwin import __version__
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
