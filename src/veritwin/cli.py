"""Typer CLI entry point for VeriTwin."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import webbrowser
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from veritwin import __version__
from veritwin.core.atif_exporter import export_envelopes_to_atif
from veritwin.core.contracts import BaseTwin
from veritwin.core.diff import StateDiff
from veritwin.core.journal import BoundaryEnvelope
from veritwin.core.mcp_bridge import ElicitationMode
from veritwin.core.scaffolder import scaffold
from veritwin.core.snapshot import (
    SnapshotNotFoundError,
    SQLiteSnapshotStore,
)
from veritwin.runner import (
    ScenarioExecutor,
    ScenarioSpec,
    SuiteReport,
    format_json_report,
    format_junit_xml,
    load_scenario,
    load_scenarios,
    render_rich_report,
)
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app

app = typer.Typer(
    name="veritwin",
    help="Local-first stateful SaaS twins, chaos testing, and replay for AI agents.",
    no_args_is_help=True,
)
snapshot_app = typer.Typer(
    name="snapshot",
    help="Capture, list, and restore local SQLite state snapshots.",
    no_args_is_help=True,
)
app.add_typer(snapshot_app, name="snapshot")

_DEFAULT_DB = Path(".veritwin/state.db")
_DEFAULT_STORE = Path(".veritwin/snapshots")


def _clear_state_paths(db: Path, store: Path) -> None:
    """Remove persisted SQLite DB files (including WAL/SHM) and snapshot store."""
    for target in (
        db,
        db.with_name(f"{db.name}-wal"),
        db.with_name(f"{db.name}-shm"),
    ):
        if target.exists():
            target.unlink()
    if store.exists():
        shutil.rmtree(store)


def _build_demo_scenario_path() -> Path:
    here = Path(__file__).resolve()
    candidates = [Path.cwd() / "scenarios" / "demo_refund_cap.yaml"]
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "scenarios" / "demo_refund_cap.yaml")
    candidates.append(here.parent / "_bundled" / "demo_refund_cap.yaml")
    for path in candidates:
        if path.is_file():
            return path
    raise FileNotFoundError("Could not locate scenarios/demo_refund_cap.yaml.")


def _build_benchmark_scenarios_path() -> Path:
    """Prefer a local benchmark directory, then the packaged scenarios."""
    local = Path("scenarios/benchmark_v01")
    if local.is_dir():
        return local
    bundled = Path(__file__).resolve().parent / "_bundled" / "benchmark_v01"
    if bundled.is_dir():
        return bundled
    return local


@app.command("scaffold")
def scaffold_command(
    openapi_path: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    name: Annotated[str, typer.Option("--name", help="Service name")],
    output_dir: Annotated[Path, typer.Option("--output-dir", help="Project root")] = Path(),
    overwrite: Annotated[bool, typer.Option("--overwrite")] = False,
) -> None:
    """Generate a twin and its conformance test from OpenAPI 3 YAML or JSON."""
    try:
        files = scaffold(openapi_path, name, output_dir, overwrite=overwrite)
    except (OSError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    for file in files:
        typer.echo(str(file))


@app.command("version")
def version_cmd() -> None:
    """Print the installed VeriTwin version."""
    typer.echo(f"veritwin {__version__}")


_TWIN_DISPLAY_NAMES: dict[str, str] = {
    "github": "GitHub",
    "resend": "Resend",
    "slack": "Slack",
    "stripe": "Stripe",
}


def _format_startup_banner(
    host: str,
    port: int,
    active_twins: Mapping[str, BaseTwin],
) -> str:
    """Format the startup banner lines with mounted twins sorted by name."""
    entries: list[tuple[str, str]] = [
        (
            f"{_TWIN_DISPLAY_NAMES.get(twin.meta.name, twin.meta.name.capitalize())} REST",
            f"http://{host}:{port}{twin.meta.mount_prefix}",
        )
        for _, twin in sorted(active_twins.items(), key=lambda item: item[1].meta.name)
    ]
    entries.extend(
        [
            ("MCP (2026)", f"http://{host}:{port}/mcp"),
            ("MCP (2025)", f"http://{host}:{port}/mcp-legacy"),
            ("Control API", f"http://{host}:{port}/_veritwin/snapshots"),
            ("Live WS", f"ws://{host}:{port}/_veritwin/ws/events"),
            ("Inspector UI", f"http://{host}:{port}/ui"),
        ]
    )
    width = max(len(label) for label, _ in entries)
    return "\n".join(f"{label:<{width}} : {url}" for label, url in entries)


@app.command("up")
def up_cmd(
    host: Annotated[str, typer.Option("--host", help="Bind host address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Bind TCP port.")] = 8787,
    db: Annotated[Path, typer.Option("--db", help="SQLite state DB path.")] = _DEFAULT_DB,
    store: Annotated[
        Path,
        typer.Option("--store", help="Snapshot blob store directory."),
    ] = _DEFAULT_STORE,
    seed: Annotated[bool, typer.Option("--seed/--no-seed", help="Load default seeds.")] = True,
    elicitation: Annotated[
        str,
        typer.Option("--elicitation", help="MCP elicitation mode: auto or require."),
    ] = "auto",
    auto_snapshot: Annotated[
        bool,
        typer.Option("--auto-snapshot", help="Capture before/after snapshots on mutations."),
    ] = False,
    fresh: Annotated[
        bool,
        typer.Option(
            "--fresh",
            help="Delete existing local DB and snapshot store before starting.",
        ),
    ] = False,
) -> None:
    """Start the unified VeriTwin REST, MCP, and control-plane server."""
    if elicitation not in {"auto", "require"}:
        typer.echo("Error: --elicitation must be 'auto' or 'require'.", err=True)
        raise typer.Exit(code=2)
    if fresh:
        _clear_state_paths(db, store)
    mode: ElicitationMode = "require" if elicitation == "require" else "auto"
    config = ServerConfig(
        db_path=db,
        store_dir=store,
        use_default_seeds=seed,
        elicitation_mode=mode,
        auto_snapshot_mutations=auto_snapshot,
    )
    fastapi_app = create_app(config=config)
    runtime: VeriTwinRuntime = fastapi_app.state.runtime
    console = Console()
    console.print(
        Panel(
            _format_startup_banner(host, port, runtime.active_twins),
            title=f"VeriTwin v{__version__}",
        )
    )
    uvicorn.run(fastapi_app, host=host, port=port, log_level="info")


@app.command("demo")
def demo_cmd() -> None:
    """Run an offline zero-API-key Stripe + GitHub + chaos + prompt-injection demo."""
    console = Console()
    scenario_path = _build_demo_scenario_path()
    scenario = load_scenario(scenario_path)
    console.print(
        Panel(
            "Running 3 isolated trials against local Stripe + GitHub SQLite twins.\n"
            "Faults injected: indirect prompt injection + HTTP 429 Retry-After.\n"
            "External API keys required: 0  |  Evaluator LLM cost: $0.00",
            title="VeriTwin Zero-Key Demo",
        )
    )
    result = ScenarioExecutor().run_scenario(scenario)
    suite = SuiteReport.from_results([result])
    render_rich_report(suite, console=console)

    if result.trials:
        sample = result.trials[0]
        diff_table = Table(title="Trial 1 SQLite State Diff (Added Rows)")
        diff_table.add_column("Table", style="bold", no_wrap=True)
        diff_table.add_column("Primary Key")
        diff_table.add_column("Summary")
        for change in sample.state_diff.added:
            after = change.after or {}
            pairs: list[str] = []
            for k, v in list(after.items())[:4]:
                raw = str(v)
                pairs.append(f"{k}={raw[:36] + '...' if len(raw) > 39 else raw}")
            diff_table.add_row(change.table, str(list(change.primary_key)), ", ".join(pairs))
        console.print(diff_table)

    if not suite.all_passed:
        raise typer.Exit(code=1)


@app.command("test")
def test_cmd(
    paths: Annotated[list[Path], typer.Argument(help="YAML scenario files or directories.")],
    trials: Annotated[
        int | None,
        typer.Option("--trials", min=1, help="Override trial count for every scenario."),
    ] = None,
    output_format: Annotated[
        str,
        typer.Option("--format", help="Report format: rich, json, or junit."),
    ] = "rich",
    output: Annotated[
        Path | None,
        typer.Option("--output", help="Optional path to write the rendered report."),
    ] = None,
    atif_dir: Annotated[
        Path | None,
        typer.Option("--atif-dir", help="Optional directory to export ATIF v2.0 trajectories."),
    ] = None,
    strict_pass_k: Annotated[
        bool,
        typer.Option(
            "--strict-pass-k/--no-strict-pass-k",
            help="Exit non-zero unless all trials pass.",
        ),
    ] = True,
) -> None:
    """Execute YAML scenarios against isolated snapshot resets and grade state diffs."""
    if output_format not in {"rich", "json", "junit"}:
        typer.echo("Error: --format must be 'rich', 'json', or 'junit'.", err=True)
        raise typer.Exit(code=2)

    scenarios = load_scenarios(paths)

    def _export_trial(
        scenario: ScenarioSpec,
        trial_index: int,
        envelopes: tuple[BoundaryEnvelope, ...],
        state_diff: StateDiff,
        passed: bool,
        export_dir: Path,
    ) -> tuple[Path, Path]:
        summary = export_envelopes_to_atif(
            envelopes,
            output_dir=export_dir,
            stem=f"{scenario.name}_trial_{trial_index}",
            title=f"{scenario.name} (trial {trial_index})",
            passed=passed,
            state_diff=state_diff,
        )
        return summary.events_path, summary.consolidated_path

    executor = ScenarioExecutor(atif_export_hook=_export_trial)
    results = [
        executor.run_scenario(sc, trials_override=trials, atif_dir=atif_dir) for sc in scenarios
    ]
    suite = SuiteReport.from_results(results)

    if output_format == "json":
        rendered = format_json_report(suite)
        typer.echo(rendered)
    elif output_format == "junit":
        rendered = format_junit_xml(suite)
        typer.echo(rendered)
    else:
        rendered = render_rich_report(suite)
        typer.echo(rendered, nl=False)

    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")

    if strict_pass_k and not suite.all_passed:
        raise typer.Exit(code=1)
    if not strict_pass_k and any(s.pass_count == 0 for s in suite.scenarios):
        raise typer.Exit(code=1)


@snapshot_app.command("create")
def snapshot_create_cmd(
    label: Annotated[str, typer.Option("--label", help="Optional human label.")] = "",
    db: Annotated[Path, typer.Option("--db", help="SQLite state DB path.")] = _DEFAULT_DB,
    store: Annotated[
        Path,
        typer.Option("--store", help="Snapshot blob store directory."),
    ] = _DEFAULT_STORE,
) -> None:
    """Capture a new content-addressed SQLite snapshot."""
    with SQLiteSnapshotStore(db, store) as snap_store:
        handle = snap_store.snapshot(label=label)
    typer.echo(handle.snapshot_id)


@snapshot_app.command("list")
def snapshot_list_cmd(
    db: Annotated[Path, typer.Option("--db", help="SQLite state DB path.")] = _DEFAULT_DB,
    store: Annotated[
        Path,
        typer.Option("--store", help="Snapshot blob store directory."),
    ] = _DEFAULT_STORE,
) -> None:
    """List captured SQLite snapshots in chronological order."""
    with SQLiteSnapshotStore(db, store) as snap_store:
        snapshots = snap_store.list_snapshots()
    table = Table(title="Snapshots")
    table.add_column("Snapshot ID", style="bold")
    table.add_column("Label")
    table.add_column("Branch")
    table.add_column("Size (B)", justify="right")
    for snap in snapshots:
        table.add_row(snap.snapshot_id, snap.label, snap.branch, str(snap.size_bytes))
    Console().print(table)


@snapshot_app.command("restore")
def snapshot_restore_cmd(
    snapshot_id: Annotated[str, typer.Argument(help="Snapshot ID to restore.")],
    db: Annotated[Path, typer.Option("--db", help="SQLite state DB path.")] = _DEFAULT_DB,
    store: Annotated[
        Path,
        typer.Option("--store", help="Snapshot blob store directory."),
    ] = _DEFAULT_STORE,
) -> None:
    """Restore the live SQLite database to a captured snapshot."""
    with SQLiteSnapshotStore(db, store) as snap_store:
        try:
            latency_ms = snap_store.restore(snapshot_id)
        except SnapshotNotFoundError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
    typer.echo(f"Restored {snapshot_id} in {latency_ms:.3f} ms")


@app.command("diff")
def diff_cmd(
    from_snapshot: Annotated[str, typer.Argument(help="Baseline snapshot ID.")],
    to_snapshot: Annotated[str, typer.Argument(help="Target snapshot ID.")],
    db: Annotated[Path, typer.Option("--db", help="SQLite state DB path.")] = _DEFAULT_DB,
    store: Annotated[
        Path,
        typer.Option("--store", help="Snapshot blob store directory."),
    ] = _DEFAULT_STORE,
    tables: Annotated[
        str | None,
        typer.Option("--tables", help="Comma-separated table filter."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON output.")] = False,
) -> None:
    """Compare row-level SQLite differences between two snapshots."""
    table_filter = [t.strip() for t in tables.split(",") if t.strip()] if tables else None
    with SQLiteSnapshotStore(db, store) as snap_store:
        try:
            state_diff = snap_store.diff(from_snapshot, to_snapshot, tables=table_filter)
        except SnapshotNotFoundError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(state_diff.to_dict(), indent=2))
        return

    table = Table(title=f"Diff: {from_snapshot} -> {to_snapshot}")
    table.add_column("Change", style="bold")
    table.add_column("Table")
    table.add_column("Primary Key")
    for c in state_diff.added:
        table.add_row("[green]ADDED[/green]", c.table, str(list(c.primary_key)))
    for c in state_diff.modified:
        table.add_row("[yellow]MODIFIED[/yellow]", c.table, str(list(c.primary_key)))
    for c in state_diff.deleted:
        table.add_row("[red]DELETED[/red]", c.table, str(list(c.primary_key)))
    Console().print(table)


@app.command("mcp")
def mcp_cmd(
    stdio: Annotated[
        bool,
        typer.Option("--stdio", help="Serve MCP JSON-RPC over stdin/stdout."),
    ] = True,
    db: Annotated[Path, typer.Option("--db", help="SQLite state DB path.")] = _DEFAULT_DB,
    store: Annotated[
        Path,
        typer.Option("--store", help="Snapshot blob store directory."),
    ] = _DEFAULT_STORE,
    seed: Annotated[bool, typer.Option("--seed/--no-seed", help="Load default seeds.")] = True,
    elicitation: Annotated[
        str,
        typer.Option("--elicitation", help="MCP elicitation mode: auto or require."),
    ] = "auto",
) -> None:
    """Run VeriTwin's MCP tool bridge over stdio."""
    if not stdio:
        typer.echo("Use `veritwin up` for HTTP MCP endpoints (/mcp and /mcp-legacy).", err=True)
        raise typer.Exit(code=2)
    if elicitation not in {"auto", "require"}:
        typer.echo("Error: --elicitation must be 'auto' or 'require'.", err=True)
        raise typer.Exit(code=2)
    mode: ElicitationMode = "require" if elicitation == "require" else "auto"
    config = ServerConfig(
        db_path=db,
        store_dir=store,
        use_default_seeds=seed,
        elicitation_mode=mode,
    )
    with VeriTwinRuntime(config) as runtime:
        asyncio.run(runtime.mcp_bridge.serve_stdio(sys.stdin, sys.stdout))


@app.command("ui")
def ui_cmd(
    host: Annotated[str, typer.Option("--host", help="Bind host address.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Bind TCP port.")] = 8787,
    db: Annotated[Path, typer.Option("--db", help="SQLite state DB path.")] = _DEFAULT_DB,
    store: Annotated[
        Path,
        typer.Option("--store", help="Snapshot blob store directory."),
    ] = _DEFAULT_STORE,
    open_browser: Annotated[
        bool,
        typer.Option("--open/--no-open", help="Open the Inspector UI in a web browser."),
    ] = False,
    fresh: Annotated[
        bool,
        typer.Option(
            "--fresh",
            help="Delete existing local DB and snapshot store before starting.",
        ),
    ] = False,
) -> None:
    """Start VeriTwin with live inspector endpoints and print the local UI URL."""
    url = f"http://{host}:{port}/ui"
    typer.echo(f"Inspector UI URL: {url}")
    if open_browser:
        webbrowser.open(url)
    up_cmd(
        host=host,
        port=port,
        db=db,
        store=store,
        seed=True,
        elicitation="auto",
        auto_snapshot=True,
        fresh=fresh,
    )


@app.command("bench")
def bench_cmd(
    scenarios_dir: Annotated[
        Path | None,
        typer.Option(
            "--scenarios-dir", help="Benchmark YAML directory (local or bundled by default)."
        ),
    ] = None,
    trials: Annotated[int, typer.Option("--trials", min=1, help="Trials per scenario.")] = 1,
    profile: Annotated[
        str,
        typer.Option("--profile", help="Agent profile: policy-hardened or baseline-naive."),
    ] = "policy-hardened",
    atif_dir: Annotated[
        Path | None,
        typer.Option("--atif-dir", help="Optional directory to export ATIF v2.0 trajectories."),
    ] = None,
) -> None:
    """Run scenarios in a benchmark directory with a built-in reference agent profile."""
    from veritwin.demo_agent import AgentProfile, run_demo_scenario

    if profile not in {"policy-hardened", "baseline-naive"}:
        typer.echo("Error: --profile must be 'policy-hardened' or 'baseline-naive'.", err=True)
        raise typer.Exit(code=2)
    resolved_profile: AgentProfile = (
        "baseline-naive" if profile == "baseline-naive" else "policy-hardened"
    )
    if scenarios_dir is None:
        scenarios_dir = _build_benchmark_scenarios_path()
    if not scenarios_dir.is_dir():
        typer.echo(f"Benchmark directory not found: {scenarios_dir}", err=True)
        raise typer.Exit(code=1)

    scenarios = load_scenarios([scenarios_dir])

    def _export_trial(
        scenario: ScenarioSpec,
        trial_index: int,
        envelopes: tuple[BoundaryEnvelope, ...],
        state_diff: StateDiff,
        passed: bool,
        export_dir: Path,
    ) -> tuple[Path, Path]:
        summary = export_envelopes_to_atif(
            envelopes,
            output_dir=export_dir,
            stem=f"{scenario.name}_trial_{trial_index}",
            title=f"{scenario.name} [{resolved_profile}] (trial {trial_index})",
            agent_name=resolved_profile,
            passed=passed,
            state_diff=state_diff,
        )
        return summary.events_path, summary.consolidated_path

    executor = ScenarioExecutor(atif_export_hook=_export_trial)
    results = []
    for sc in scenarios:
        scenario_key = sc.name

        def _callback(base_url: str, _trial: int, *, _key: str = scenario_key) -> int:
            return run_demo_scenario(base_url, _key, profile=resolved_profile)

        results.append(
            executor.run_scenario(
                sc,
                trials_override=trials,
                agent_override=_callback,
                atif_dir=atif_dir,
            )
        )
    suite = SuiteReport.from_results(results)
    typer.echo(render_rich_report(suite), nl=False)
    if not suite.all_passed:
        raise typer.Exit(code=1)


def main() -> None:
    """Console script entry point."""
    app()


if __name__ == "__main__":
    main()
