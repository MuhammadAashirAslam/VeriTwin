"""Stateful GitHub SaaS twin plugin for VeriTwin."""

from __future__ import annotations

from veritwin.twins.github.twin import GITHUB_TABLES, GitHubTwin, create_twin

__all__ = ["GITHUB_TABLES", "GitHubTwin", "create_twin"]
