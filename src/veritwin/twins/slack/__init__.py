"""Stateful Slack SaaS twin plugin for VeriTwin."""

from __future__ import annotations

from veritwin.twins.slack.seeds import get_slack_seed
from veritwin.twins.slack.twin import SLACK_TABLES, SlackTwin, create_twin

__all__ = ["SLACK_TABLES", "SlackTwin", "create_twin", "get_slack_seed"]
