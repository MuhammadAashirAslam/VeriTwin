"""Integration tests for the Slack twin's ``chat.*`` REST methods."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app
from veritwin.twins.slack import SlackTwin, get_slack_seed
from veritwin.twins.slack.twin import _serialize_message

GENERAL = "C01GENERAL"
BILLING = "C02BILLING"
WELCOME_TS = "1735689700.000100"
AUTH = {"Authorization": "Bearer xoxb-test-token"}

BLOCKS: list[dict[str, Any]] = [
    {"type": "header", "text": {"type": "plain_text", "text": "Refund ✅", "emoji": True}},
    {
        "type": "actions",
        "block_id": "refund",
        "elements": [
            {"type": "button", "action_id": "ok", "value": "42", "text": {"type": "plain_text"}}
        ],
    },
]
ATTACHMENTS: list[dict[str, Any]] = [
    {"color": "#36a64f", "fields": [{"title": "A", "short": True}]}
]


class SlackClient:
    """Calls Slack methods over HTTP and reads the twin's tables directly."""

    def __init__(self, http: AsyncClient, conn: sqlite3.Connection) -> None:
        self.http = http
        self.conn = conn

    async def call(self, method: str, **args: Any) -> dict[str, Any]:
        response = await self.http.post(f"/slack/api/{method}", json=args)
        assert response.status_code == 200
        return response.json()

    async def post(self, **args: Any) -> str:
        reply = await self.call("chat.postMessage", **{"channel": GENERAL, "text": "hi", **args})
        assert reply["ok"] is True
        return reply["ts"]

    def message(self, ts: str, channel: str = GENERAL) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM slack_messages WHERE channel_id = ? AND ts = ?", (channel, ts)
        ).fetchone()
        return None if row is None else _serialize_message(self.conn, row)

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM slack_messages").fetchone()[0])


@pytest.fixture
async def slack() -> AsyncIterator[SlackClient]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    configure_sqlite_connection(conn)
    twin = SlackTwin()
    twin.initialize(conn, get_slack_seed("default"))
    conn.execute(
        """
        INSERT INTO slack_channels (id, team_id, name, is_archived, created_at)
        VALUES ('C03OLD', 'T01VERITWIN', 'old', 1, 1735689600)
        """
    )
    conn.execute(
        """
        INSERT INTO slack_messages (channel_id, ts, text, created_at)
        VALUES ('C03OLD', '1735689700.000100', 'old', 1735689700)
        """
    )
    conn.commit()
    app = FastAPI()
    app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=AUTH
    ) as http:
        yield SlackClient(http, conn)
    conn.close()


@pytest.mark.parametrize("channel", [BILLING, "billing", "#billing"])
async def test_post_message_accepts_a_channel_id_or_name(slack: SlackClient, channel: str) -> None:
    reply = await slack.call("chat.postMessage", channel=channel, text="Refund approved")

    assert reply["ok"] is True
    assert reply["channel"] == BILLING
    assert reply["message"]["ts"] == reply["ts"]
    assert reply["message"]["type"] == "message"
    assert reply["message"]["user"] == "U03BOT"
    assert reply["message"]["team"] == "T01VERITWIN"
    assert reply["message"]["text"] == "Refund approved"
    assert slack.conn.in_transaction is False
    stored = slack.message(reply["ts"], BILLING)
    assert stored is not None
    assert stored["text"] == "Refund approved"


async def test_block_kit_json_round_trips_through_post_and_update(slack: SlackClient) -> None:
    posted = await slack.call(
        "chat.postMessage", channel=GENERAL, blocks=BLOCKS, attachments=ATTACHMENTS
    )
    stored = slack.message(posted["ts"])
    assert stored is not None
    for message in (posted["message"], stored):
        assert message["blocks"] == BLOCKS
        assert message["attachments"] == ATTACHMENTS

    swapped = list(reversed(BLOCKS))
    updated = await slack.call("chat.update", channel=GENERAL, ts=posted["ts"], blocks=swapped)
    stored = slack.message(posted["ts"])
    assert stored is not None
    for message in (updated["message"], stored):
        assert message["blocks"] == swapped
        assert message["attachments"] == ATTACHMENTS


async def test_form_encoded_requests_carry_blocks_as_json(slack: SlackClient) -> None:
    response = await slack.http.post(
        "/slack/api/chat.postMessage",
        content=urlencode({"channel": "#general", "text": "a & b", "blocks": json.dumps(BLOCKS)}),
        headers={"content-type": "application/x-www-form-urlencoded"},
    )

    reply = response.json()
    assert reply["ok"] is True
    assert reply["message"]["text"] == "a & b"
    assert reply["message"]["blocks"] == BLOCKS


@pytest.mark.parametrize("method", ["chat.postMessage", "chat.postEphemeral"])
@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"channel": "C404"}, "channel_not_found"),
        ({"channel": "#missing"}, "channel_not_found"),
        ({"channel": None}, "channel_not_found"),
        ({"channel": "C03OLD"}, "is_archived"),
        ({"channel": "old"}, "is_archived"),
        ({"text": None}, "no_text"),
        ({"text": "  "}, "no_text"),
        ({"text": "", "blocks": [], "attachments": []}, "no_text"),
        ({"text": 5}, "invalid_arguments"),
        ({"blocks": "not json"}, "invalid_blocks_format"),
        ({"blocks": {"type": "divider"}}, "invalid_blocks_format"),
        ({"attachments": ["x"]}, "invalid_arguments"),
        ({"thread_ts": "1.000000"}, "thread_not_found"),
    ],
)
async def test_rejected_posts_store_nothing(
    slack: SlackClient, method: str, args: dict[str, Any], error: str
) -> None:
    before = slack.count()
    request = {"channel": GENERAL, "user": "U02BOB", "text": "hi", **args}
    assert await slack.call(method, **request) == {"ok": False, "error": error}
    assert slack.count() == before


async def test_replies_update_the_parent_on_post_and_delete(slack: SlackClient) -> None:
    def parent() -> tuple[Any, Any]:
        message = slack.message(WELCOME_TS)
        assert message is not None
        return message.get("reply_count"), message.get("latest_reply")

    assert parent() == (None, None)
    first = await slack.post(thread_ts=WELCOME_TS)
    assert parent() == (1, first)
    second = await slack.post(thread_ts=WELCOME_TS)
    assert parent() == (2, second)
    # A reply to a reply joins the same thread.
    third = await slack.post(thread_ts=first)
    assert parent() == (3, third)
    reply = slack.message(third)
    assert reply is not None
    assert reply["thread_ts"] == WELCOME_TS
    assert "reply_count" not in reply

    for ts, expected in [(third, (2, second)), (first, (1, second)), (second, (None, None))]:
        assert (await slack.call("chat.delete", channel=GENERAL, ts=ts))["ok"] is True
        assert parent() == expected


async def test_the_latest_reply_is_the_highest_ts_as_a_number(slack: SlackClient) -> None:
    for ts in ("999.000001", "1000.000001"):
        slack.conn.execute(
            """
            INSERT INTO slack_messages (channel_id, ts, thread_ts, created_at)
            VALUES (?, ?, ?, 0)
            """,
            (GENERAL, ts, WELCOME_TS),
        )
    message = slack.message(WELCOME_TS)
    assert message is not None
    assert (message["reply_count"], message["latest_reply"]) == (2, "1000.000001")


@pytest.mark.parametrize(
    "method", ["chat.postMessage", "chat.update", "chat.delete", "chat.postEphemeral"]
)
@pytest.mark.parametrize(("header", "error"), [("", "not_authed"), ("Bearer nope", "invalid_auth")])
async def test_chat_methods_need_a_bearer_token(
    slack: SlackClient, method: str, header: str, error: str
) -> None:
    before = slack.count()
    response = await slack.http.post(
        f"/slack/api/{method}",
        json={"channel": GENERAL, "ts": WELCOME_TS, "user": "U02BOB", "text": "x"},
        headers={"Authorization": header},
    )
    assert response.status_code == 401
    assert response.json() == {"ok": False, "error": error}
    assert slack.count() == before
    welcome = slack.message(WELCOME_TS)
    assert welcome is not None
    assert "edited" not in welcome


async def test_a_thread_belongs_to_its_channel(slack: SlackClient) -> None:
    reply = await slack.call("chat.postMessage", channel=BILLING, text="x", thread_ts=WELCOME_TS)
    assert reply == {"ok": False, "error": "thread_not_found"}


async def test_update_changes_only_the_fields_it_gets(slack: SlackClient) -> None:
    ts = await slack.post(text="before", blocks=BLOCKS)

    reply = await slack.call("chat.update", channel="#general", ts=ts, text="after")
    assert reply["ok"] is True
    assert (reply["channel"], reply["ts"], reply["text"]) == (GENERAL, ts, "after")
    assert reply["message"]["blocks"] == BLOCKS
    assert reply["message"]["edited"]["user"] == "U03BOT"
    assert float(reply["message"]["edited"]["ts"]) > float(ts)

    reply = await slack.call("chat.update", channel=GENERAL, ts=ts, blocks=[])
    assert reply["message"]["blocks"] == []
    assert reply["message"]["text"] == "after"
    # Nothing would be left to show.
    reply = await slack.call("chat.update", channel=GENERAL, ts=ts, text="")
    assert reply == {"ok": False, "error": "no_text"}
    assert await slack.call("chat.update", channel=GENERAL, ts=ts) == {
        "ok": False,
        "error": "no_text",
    }


async def test_delete_removes_the_message_and_its_reactions(slack: SlackClient) -> None:
    reply = await slack.call("chat.delete", channel=GENERAL, ts=WELCOME_TS)

    assert reply == {"ok": True, "channel": GENERAL, "ts": WELCOME_TS}
    assert slack.message(WELCOME_TS) is None
    reactions = slack.conn.execute("SELECT COUNT(*) FROM slack_reactions").fetchone()[0]
    assert reactions == 0


@pytest.mark.parametrize("method", ["chat.update", "chat.delete"])
@pytest.mark.parametrize(
    ("args", "error"),
    [
        ({"ts": "1.000000"}, "message_not_found"),
        # The message exists, but in another channel.
        ({"channel": BILLING}, "message_not_found"),
        ({"channel": "C404"}, "channel_not_found"),
        ({"channel": "C03OLD"}, "is_archived"),
        ({"ts": None}, "invalid_arguments"),
    ],
)
async def test_update_and_delete_need_an_existing_message(
    slack: SlackClient, method: str, args: dict[str, Any], error: str
) -> None:
    request = {"channel": GENERAL, "ts": WELCOME_TS, "text": "x", **args}
    assert await slack.call(method, **request) == {"ok": False, "error": error}


async def test_ephemeral_messages_are_not_stored(slack: SlackClient) -> None:
    before = slack.count()
    reply = await slack.call("chat.postEphemeral", channel=GENERAL, user="U02BOB", blocks=BLOCKS)

    assert reply["ok"] is True
    assert set(reply) == {"ok", "message_ts"}
    assert slack.message(reply["message_ts"]) is None
    assert slack.count() == before


@pytest.mark.parametrize(
    ("user", "error"), [("U404", "user_not_in_channel"), (None, "invalid_arguments")]
)
async def test_ephemeral_messages_need_a_channel_member(
    slack: SlackClient, user: str | None, error: str
) -> None:
    reply = await slack.call("chat.postEphemeral", channel=GENERAL, user=user, text="hi")
    assert reply == {"ok": False, "error": error}


async def test_chat_methods_run_in_the_veritwin_server(tmp_path: Path) -> None:
    runtime = VeriTwinRuntime(
        ServerConfig(
            db_path=tmp_path / "state.db",
            store_dir=tmp_path / "snapshots",
            twins=("slack",),
            seeds={"slack": get_slack_seed("default")},
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=create_app(runtime=runtime)),
        base_url="http://test",
        headers=AUTH,
    ) as http:
        args = {"channel": "#billing", "text": "Needs approval"}
        reply = (await http.post("/slack/api/chat.postMessage", json=args)).json()
        assert reply["ok"] is True
        args = {"channel": BILLING, "ts": reply["ts"]}
        assert (await http.post("/slack/api/chat.delete", json=args)).json()["ok"] is True
    runtime.close()
