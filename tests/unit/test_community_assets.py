"""Unit tests validating documentation, coding-agent skill, and GitHub workflows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_yaml(path: Path) -> dict[Any, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path} must parse to a YAML mapping."
    return data


def _workflow_triggers(data: dict[Any, Any]) -> dict[str, Any]:
    # PyYAML (YAML 1.1) parses bare `on:` as boolean True.
    triggers = data.get("on") if "on" in data else data.get(True)
    assert isinstance(triggers, dict)
    return triggers


def test_skill_markdown_frontmatter_and_sections() -> None:
    skill_path = REPO_ROOT / "skills" / "veritwin" / "SKILL.md"
    assert skill_path.is_file()

    content = skill_path.read_text(encoding="utf-8")
    assert content.startswith("---\n")
    parts = content.split("---", 2)
    assert len(parts) == 3

    frontmatter = yaml.safe_load(parts[1])
    assert isinstance(frontmatter, dict)
    assert frontmatter.get("name") == "veritwin"
    description = frontmatter.get("description")
    assert isinstance(description, str) and description.strip()

    for required in (
        "veritwin demo",
        "veritwin up",
        "veritwin ui",
        "veritwin test",
        "veritwin bench",
        "veritwin mcp --stdio",
        "veritwin snapshot",
        "veritwin diff",
        "http://127.0.0.1:8787/stripe",
        "http://127.0.0.1:8787/github",
        "/mcp",
        "/mcp-legacy",
        "2026-07-28",
        "2025-11-25",
        "--atif-dir",
        "Troubleshooting",
    ):
        assert required in content, f"Missing {required!r} in SKILL.md"


def test_contributing_security_and_changelog_exist_with_key_sections() -> None:
    contributing = (REPO_ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    for snippet in (
        "uv sync",
        "pnpm --dir web install",
        "ruff check .",
        "ruff format --check .",
        "pyright",
        "pytest",
        "benchmarks/snapshot_latency.py --assert-p95-ms 10",
        "pnpm --dir web test",
        "BaseTwin",
        "src/veritwin/twins/_conformance/suite.py",
        "Conventional Commits",
        "Claiming an Issue",
        "/assign",
        "/unassign",
        "2 open assigned issues",
        "2 open pull",
    ):
        assert snippet in contributing, f"Missing {snippet!r} in CONTRIBUTING.md"

    security = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    for snippet in (
        "0.1.x",
        "Security Advisories",
        "127.0.0.1",
        "EventJournal",
        "/ui",
        "pr-triage.yml",
    ):
        assert snippet in security, f"Missing {snippet!r} in SECURITY.md"

    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    for snippet in (
        "[0.1.0]",
        "8.070 ms",
        "2.374 ms",
        "7.777 ms",
        "baseline-naive",
        "policy-hardened",
    ):
        assert snippet in changelog, f"Missing {snippet!r} in CHANGELOG.md"


def test_pr_triage_workflow_is_fork_safe_yaml() -> None:
    workflow_path = REPO_ROOT / ".github" / "workflows" / "pr-triage.yml"
    assert workflow_path.is_file()

    raw = workflow_path.read_text(encoding="utf-8")
    assert "actions/checkout" not in raw, "pr-triage.yml must NEVER invoke actions/checkout!"

    data = _load_yaml(workflow_path)
    triggers = _workflow_triggers(data)
    assert "pull_request_target" in triggers

    permissions = data.get("permissions")
    assert permissions == {"pull-requests": "write", "contents": "read"}

    for expected_label in (
        "twin:stripe",
        "twin:github",
        "core",
        "runner",
        "ui",
        "docs",
        "ci",
        "scenarios",
    ):
        assert expected_label in raw, f"Missing auto-label {expected_label!r} in pr-triage.yml"

    assert "github.rest.pulls.listFiles" in raw
    assert data.get("concurrency") == {
        "group": "pr-triage-${{ github.event.pull_request.user.login }}",
        "cancel-in-progress": False,
    }
    for snippet in (
        "MAX_OPEN_PRS = 2",
        "github.rest.pulls.list",
        "github.rest.pulls.update",
        'state: "closed"',
        "<!-- veritwin-pr-limit -->",
        'p !== "CHANGELOG.md"',
    ):
        assert snippet in raw, f"Missing {snippet!r} in pr-triage.yml"


def test_assign_and_welcome_workflows_are_fork_safe_yaml() -> None:
    assign_path = REPO_ROOT / ".github" / "workflows" / "assign.yml"
    assert assign_path.is_file()
    assign_raw = assign_path.read_text(encoding="utf-8")
    assert "actions/checkout" not in assign_raw, "assign.yml must NEVER invoke actions/checkout!"
    assign_data = _load_yaml(assign_path)
    assign_triggers = _workflow_triggers(assign_data)
    assert assign_triggers.get("issue_comment", {}).get("types") == ["created"]
    assert assign_data.get("permissions") == {"issues": "write", "contents": "read"}
    assert assign_data.get("concurrency") == {
        "group": "assign-bot",
        "cancel-in-progress": False,
    }
    for snippet in (
        "github.event.issue.pull_request == null",
        "MAX_OPEN_ISSUES = 2",
        "github.rest.issues.listForRepo",
        "!item.pull_request",
        "addAssignees",
        "removeAssignees",
        "CONTRIBUTING.md",
        "/assign",
        "/unassign",
        'startsWith(">")',
        "commands.size !== 1",
        'l.name === "parent"',
    ):
        assert snippet in assign_raw, f"Missing {snippet!r} in assign.yml"

    welcome_path = REPO_ROOT / ".github" / "workflows" / "welcome-first-pr.yml"
    assert welcome_path.is_file()
    welcome_raw = welcome_path.read_text(encoding="utf-8")
    assert "actions/checkout" not in welcome_raw, (
        "welcome-first-pr.yml must NEVER invoke actions/checkout!"
    )
    welcome_data = _load_yaml(welcome_path)
    welcome_triggers = _workflow_triggers(welcome_data)
    assert welcome_triggers.get("pull_request_target", {}).get("types") == ["opened"]
    assert welcome_data.get("permissions") == {"pull-requests": "write", "contents": "read"}
    for snippet in (
        "<!-- veritwin-first-pr-welcome -->",
        "search.issuesAndPullRequests",
        "CONTRIBUTING.md",
        "/assign",
        "star",
    ):
        assert snippet in welcome_raw, f"Missing {snippet!r} in welcome-first-pr.yml"


def test_release_workflow_valid_yaml_and_stages() -> None:
    workflow_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    assert workflow_path.is_file()

    raw = workflow_path.read_text(encoding="utf-8")
    data = _load_yaml(workflow_path)
    triggers = _workflow_triggers(data)
    assert triggers.get("push", {}).get("tags") == ["v*.*.*"]
    assert "workflow_dispatch" in triggers

    for snippet in (
        "pnpm --dir web install --frozen-lockfile",
        "pnpm --dir web test",
        "pnpm --dir web build",
        "uv build",
        "veritwin",
        "demo",
        "softprops/action-gh-release@v2",
        "pypa/gh-action-pypi-publish@release/v1",
        "startsWith(github.ref, 'refs/tags/v')",
    ):
        assert snippet in raw, f"Missing {snippet!r} in release.yml"


def test_readme_contains_benchmarks_and_quickstarts() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for snippet in (
        "uv sync",
        "uv run veritwin demo",
        "uv run veritwin up",
        "uv run veritwin ui",
        "uv run veritwin test",
        "uv run veritwin bench",
        "http://127.0.0.1:8787/stripe",
        "http://127.0.0.1:8787/github",
        "http://127.0.0.1:8787/mcp",
        "http://127.0.0.1:8787/mcp-legacy",
        "veritwin mcp --stdio",
        "http://127.0.0.1:8787/ui",
        "skills/veritwin/SKILL.md",
        "8.070 ms",
        "2.374 ms",
        "7.777 ms",
        "168.0 KiB",
        "baseline-naive",
        "policy-hardened",
        "0/10",
        "10/10",
        "100.00%",
        "8.36 ms",
        "8.78 ms",
        "$0.00",
        "```mermaid",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "Apache-2.0",
    ):
        assert snippet in readme, f"Missing {snippet!r} in README.md"
