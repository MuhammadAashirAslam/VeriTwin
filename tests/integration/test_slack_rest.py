"""Integration tests for the Slack twin's ``chat.*`` and ``conversations.*`` REST methods."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.registry import TwinRegistry
from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.server import ServerConfig, VeriTwinRuntime, create_app
from veritwin.twins.slack import SlackTwin, get_slack_seed
from veritwin.twins.slack.twin import _serialize_message

GENERAL = "C01GENERAL"
BILLING = "C02BILLING"
WELCOME_TS = "1735689700.000100"
AUTH = {"Authorization": "Bearer xoxb-test-token"}
BOT_HEADERS = {"Authorization": "Bearer xoxb-U03BOT"}
ALICE_HEADERS = {"Authorization": "Bearer xoxp-U01ALICE"}
BOB_HEADERS = {"Authorization": "Bearer xoxp-U02BOB"}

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


# ---------------------------------------------------------------------------
# conversations.* REST integration tests
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SlackConversationsEnv:
    client: AsyncClient
    conn: sqlite3.Connection
    twin: SlackTwin


@pytest.fixture
async def conv_env() -> AsyncIterator[SlackConversationsEnv]:
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    configure_sqlite_connection(conn)
    twin = SlackTwin()
    twin.initialize(conn, get_slack_seed("default"))

    app = FastAPI(title="VeriTwin Slack Conversations Test")
    app.include_router(twin.build_router(lambda: conn), prefix=twin.meta.mount_prefix)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        try:
            yield SlackConversationsEnv(client=client, conn=conn, twin=twin)
        finally:
            conn.close()


def _insert_message(
    conn: sqlite3.Connection,
    *,
    channel_id: str,
    ts: str,
    text: str,
    user_id: str = "U01ALICE",
    thread_ts: str | None = None,
    edited_ts: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO slack_messages
            (channel_id, ts, user_id, text, thread_ts, subtype,
             blocks_json, attachments_json, metadata_json, edited_ts, created_at)
        VALUES (?, ?, ?, ?, ?, NULL, '[]', '[]', '{}', ?, ?)
        """,
        (channel_id, ts, user_id, text, thread_ts, edited_ts, int(ts.split(".", 1)[0])),
    )
    conn.commit()


async def test_conversations_create_validates_name_team_and_duplicates(
    conv_env: SlackConversationsEnv,
) -> None:
    client = conv_env.client

    created = await client.post(
        "/slack/api/conversations.create",
        json={"name": "team_ops-2027", "team_id": "T01VERITWIN"},
        headers=BOT_HEADERS,
    )
    assert created.status_code == 200
    body = created.json()
    assert body["ok"] is True
    assert conv_env.conn.in_transaction is False
    channel = body["channel"]
    assert channel["id"].startswith("C")
    assert channel["name"] == "team_ops-2027"
    assert channel["is_channel"] is True
    assert channel["is_private"] is False
    assert channel["creator"] == "U03BOT"
    assert channel["is_member"] is True
    assert channel["num_members"] == 1

    # Duplicate channel name returns name_taken (JSON and form-encoded).
    dup = await client.post(
        "/slack/api/conversations.create",
        json={"name": "team_ops-2027"},
        headers=BOT_HEADERS,
    )
    assert dup.json() == {"ok": False, "error": "name_taken"}

    dup_seeded = await client.post(
        "/slack/api/conversations.create",
        content="name=general",
        headers={**BOT_HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
    )
    assert dup_seeded.json() == {"ok": False, "error": "name_taken"}

    # Creator is auto-joined in slack_channel_members.
    members = await client.get(
        "/slack/api/conversations.members",
        params={"channel": channel["id"]},
        headers=BOT_HEADERS,
    )
    assert members.json()["ok"] is True
    assert members.json()["members"] == ["U03BOT"]


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        "foo bar!",
        "a/b",
        "#incidents",
        "UpperCase",
        "a" * 81,
        "trailing\n",
        123,
        None,
    ],
)
async def test_conversations_create_rejects_invalid_channel_names(
    conv_env: SlackConversationsEnv,
    bad_name: Any,
) -> None:
    resp = await conv_env.client.post(
        "/slack/api/conversations.create",
        json={"name": bad_name},
        headers=BOT_HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": False, "error": "invalid_name"}


@pytest.mark.parametrize("bad_team_id", ["T99UNKNOWN", "   ", 42])
async def test_conversations_create_rejects_invalid_team_id(
    conv_env: SlackConversationsEnv,
    bad_team_id: Any,
) -> None:
    resp = await conv_env.client.post(
        "/slack/api/conversations.create",
        json={"name": "valid-name", "team_id": bad_team_id},
        headers=BOT_HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json() == {"ok": False, "error": "invalid_arguments"}


async def test_conversations_list_filters_types_archived_and_paginates(
    conv_env: SlackConversationsEnv,
) -> None:
    client = conv_env.client

    priv_resp = await client.post(
        "/slack/api/conversations.create",
        json={"name": "exec-secrets", "is_private": True},
        headers=ALICE_HEADERS,
    )
    assert priv_resp.json()["ok"] is True
    priv_id = priv_resp.json()["channel"]["id"]
    assert priv_id.startswith("G")

    dm_resp = await client.post(
        "/slack/api/conversations.open",
        json={"users": "U02BOB"},
        headers=ALICE_HEADERS,
    )
    assert dm_resp.json()["ok"] is True
    dm_id = dm_resp.json()["channel"]["id"]
    assert dm_id.startswith("D")

    arch = await client.post(
        "/slack/api/conversations.archive",
        json={"channel": BILLING},
        headers=ALICE_HEADERS,
    )
    assert arch.json() == {"ok": True}

    # Default types = public_channel only.
    default_list = await client.get("/slack/api/conversations.list", headers=ALICE_HEADERS)
    assert [c["id"] for c in default_list.json()["channels"]] == [GENERAL, BILLING]

    # exclude_archived=true hides archived channels.
    unarchived = await client.get(
        "/slack/api/conversations.list",
        params={"exclude_archived": "true"},
        headers=ALICE_HEADERS,
    )
    assert [c["id"] for c in unarchived.json()["channels"]] == [GENERAL]

    # Alice sees public + her private channel + her IM.
    alice_all = await client.post(
        "/slack/api/conversations.list",
        json={"types": "public_channel,private_channel,im"},
        headers=ALICE_HEADERS,
    )
    assert {c["id"] for c in alice_all.json()["channels"]} == {GENERAL, BILLING, priv_id, dm_id}

    # Bob sees public + IM with Alice, but NOT Alice's private channel.
    bob_all = await client.get(
        "/slack/api/conversations.list",
        params={"types": "public_channel,private_channel,im"},
        headers=BOB_HEADERS,
    )
    bob_ids = {c["id"] for c in bob_all.json()["channels"]}
    assert bob_ids == {GENERAL, BILLING, dm_id}
    assert priv_id not in bob_ids

    # Cursor pagination walks all channels deterministically.
    seen: list[str] = []
    cursor = ""
    while True:
        params: dict[str, Any] = {"types": "public_channel,private_channel,im", "limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = await client.get(
            "/slack/api/conversations.list",
            params=params,
            headers=ALICE_HEADERS,
        )
        payload = page.json()
        assert payload["ok"] is True
        seen.extend(c["id"] for c in payload["channels"])
        cursor = payload["response_metadata"]["next_cursor"]
        if not cursor:
            break
    assert set(seen) == {GENERAL, BILLING, priv_id, dm_id}
    assert len(seen) == 4

    bad_types = await client.get(
        "/slack/api/conversations.list",
        params={"types": "not_a_real_type"},
        headers=ALICE_HEADERS,
    )
    assert bad_types.json() == {"ok": False, "error": "invalid_types"}

    bad_team = await client.get(
        "/slack/api/conversations.list",
        params={"team_id": "T99UNKNOWN"},
        headers=ALICE_HEADERS,
    )
    assert bad_team.json() == {"ok": False, "error": "invalid_arguments"}


async def test_conversations_info_and_private_membership_enforcement(
    conv_env: SlackConversationsEnv,
) -> None:
    client = conv_env.client

    info = await client.get(
        "/slack/api/conversations.info",
        params={"channel": GENERAL},
        headers=BOB_HEADERS,
    )
    assert info.json()["ok"] is True
    assert info.json()["channel"]["name"] == "general"
    assert info.json()["channel"]["is_member"] is True
    assert "num_members" not in info.json()["channel"]

    info_with_count = await client.get(
        "/slack/api/conversations.info",
        params={"channel": GENERAL, "include_num_members": "true"},
        headers=BOB_HEADERS,
    )
    assert info_with_count.json()["channel"]["num_members"] == 3

    missing = await client.get(
        "/slack/api/conversations.info",
        params={"channel": "C99MISSING"},
        headers=BOB_HEADERS,
    )
    assert missing.json() == {"ok": False, "error": "channel_not_found"}

    priv = await client.post(
        "/slack/api/conversations.create",
        json={"name": "audit-private", "is_private": True},
        headers=ALICE_HEADERS,
    )
    priv_id = priv.json()["channel"]["id"]
    _insert_message(
        conv_env.conn,
        channel_id=priv_id,
        ts="1735690001.000100",
        text="Confidential escalation",
        user_id="U01ALICE",
    )

    assert (
        await client.get(
            "/slack/api/conversations.info",
            params={"channel": priv_id},
            headers=ALICE_HEADERS,
        )
    ).json()["ok"] is True

    for endpoint, params in (
        ("/slack/api/conversations.info", {"channel": priv_id}),
        ("/slack/api/conversations.history", {"channel": priv_id}),
        ("/slack/api/conversations.replies", {"channel": priv_id, "ts": "1735690001.000100"}),
        ("/slack/api/conversations.members", {"channel": priv_id}),
    ):
        resp = await client.get(endpoint, params=params, headers=BOB_HEADERS)
        assert resp.json() == {"ok": False, "error": "not_in_channel"}


async def test_conversations_archive_join_leave_guards_and_members_pagination(
    conv_env: SlackConversationsEnv,
) -> None:
    client = conv_env.client

    # Cannot archive or leave the workspace general channel.
    assert (
        await client.post(
            "/slack/api/conversations.archive",
            json={"channel": GENERAL},
            headers=ALICE_HEADERS,
        )
    ).json() == {"ok": False, "error": "cant_archive_general"}
    assert (
        await client.post(
            "/slack/api/conversations.leave",
            json={"channel": GENERAL},
            headers=BOB_HEADERS,
        )
    ).json() == {"ok": False, "error": "cant_leave_general"}

    # Bob leaves BILLING, leaving again returns not_in_channel, then rejoins.
    assert (
        await client.post(
            "/slack/api/conversations.leave",
            json={"channel": BILLING},
            headers=BOB_HEADERS,
        )
    ).json() == {"ok": True}
    assert (
        await client.post(
            "/slack/api/conversations.leave",
            json={"channel": BILLING},
            headers=BOB_HEADERS,
        )
    ).json() == {"ok": False, "error": "not_in_channel"}

    members_after_leave = await client.get(
        "/slack/api/conversations.members",
        params={"channel": BILLING},
        headers=ALICE_HEADERS,
    )
    assert members_after_leave.json()["members"] == ["U01ALICE", "U03BOT"]

    join_resp = await client.post(
        "/slack/api/conversations.join",
        content=f"channel={BILLING}",
        headers={**BOB_HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
    )
    assert join_resp.json()["ok"] is True
    assert join_resp.json()["channel"]["is_member"] is True

    join_again = await client.post(
        "/slack/api/conversations.join",
        json={"channel": BILLING},
        headers=BOB_HEADERS,
    )
    assert join_again.json()["ok"] is True
    assert join_again.json()["warning"] == "already_in_channel"

    # Paginate members with limit=2.
    p1 = (
        await client.get(
            "/slack/api/conversations.members",
            params={"channel": BILLING, "limit": 2},
            headers=ALICE_HEADERS,
        )
    ).json()
    assert p1["ok"] is True
    assert p1["members"] == ["U01ALICE", "U02BOB"]
    assert p1["response_metadata"]["next_cursor"] != ""

    p2 = (
        await client.get(
            "/slack/api/conversations.members",
            params={
                "channel": BILLING,
                "limit": 2,
                "cursor": p1["response_metadata"]["next_cursor"],
            },
            headers=ALICE_HEADERS,
        )
    ).json()
    assert p2["ok"] is True
    assert p2["members"] == ["U03BOT"]
    assert p2["response_metadata"] == {"next_cursor": ""}

    # Archive BILLING: second archive returns already_archived; join/leave return is_archived.
    assert (
        await client.post(
            "/slack/api/conversations.archive",
            json={"channel": BILLING},
            headers=ALICE_HEADERS,
        )
    ).json() == {"ok": True}
    assert (
        await client.post(
            "/slack/api/conversations.archive",
            json={"channel": BILLING},
            headers=ALICE_HEADERS,
        )
    ).json() == {"ok": False, "error": "already_archived"}
    assert (
        await client.post(
            "/slack/api/conversations.join",
            json={"channel": BILLING},
            headers=BOB_HEADERS,
        )
    ).json() == {"ok": False, "error": "is_archived"}
    assert (
        await client.post(
            "/slack/api/conversations.leave",
            json={"channel": BILLING},
            headers=BOB_HEADERS,
        )
    ).json() == {"ok": False, "error": "is_archived"}

    # Private channel: join fails with method_not_supported_for_channel_type even for members.
    priv = await client.post(
        "/slack/api/conversations.create",
        json={"name": "private-only", "is_private": True},
        headers=ALICE_HEADERS,
    )
    priv_id = priv.json()["channel"]["id"]
    for headers in (ALICE_HEADERS, BOB_HEADERS):
        assert (
            await client.post(
                "/slack/api/conversations.join",
                json={"channel": priv_id},
                headers=headers,
            )
        ).json() == {"ok": False, "error": "method_not_supported_for_channel_type"}

    # Non-member cannot archive or leave; sole member cannot leave a private channel.
    assert (
        await client.post(
            "/slack/api/conversations.archive",
            json={"channel": priv_id},
            headers=BOB_HEADERS,
        )
    ).json() == {"ok": False, "error": "not_in_channel"}
    assert (
        await client.post(
            "/slack/api/conversations.leave",
            json={"channel": priv_id},
            headers=BOB_HEADERS,
        )
    ).json() == {"ok": False, "error": "not_in_channel"}
    assert (
        await client.post(
            "/slack/api/conversations.leave",
            json={"channel": priv_id},
            headers=ALICE_HEADERS,
        )
    ).json() == {"ok": False, "error": "last_member"}

    # Once another member is in the private channel, Alice can leave and loses access.
    conv_env.conn.execute(
        "INSERT INTO slack_channel_members (channel_id, user_id, joined_at) VALUES (?, ?, 0)",
        (priv_id, "U02BOB"),
    )
    conv_env.conn.commit()
    assert (
        await client.post(
            "/slack/api/conversations.leave",
            json={"channel": priv_id},
            headers=ALICE_HEADERS,
        )
    ).json() == {"ok": True}
    assert (
        await client.get(
            "/slack/api/conversations.info",
            params={"channel": priv_id},
            headers=ALICE_HEADERS,
        )
    ).json() == {"ok": False, "error": "not_in_channel"}

    # DMs and MPIMs cannot be archived, joined, or left.
    dm_id = (
        await client.post(
            "/slack/api/conversations.open",
            json={"users": "U02BOB"},
            headers=ALICE_HEADERS,
        )
    ).json()["channel"]["id"]
    mpim_id = (
        await client.post(
            "/slack/api/conversations.open",
            json={"users": "U01ALICE,U02BOB"},
            headers=BOT_HEADERS,
        )
    ).json()["channel"]["id"]
    for conv_id, headers in ((dm_id, ALICE_HEADERS), (mpim_id, BOT_HEADERS)):
        for method in ("conversations.archive", "conversations.join", "conversations.leave"):
            resp = await client.post(
                f"/slack/api/{method}",
                json={"channel": conv_id},
                headers=headers,
            )
            assert resp.json() == {"ok": False, "error": "method_not_supported_for_channel_type"}


async def test_conversations_open_idempotency_guards_and_name_isolation(
    conv_env: SlackConversationsEnv,
) -> None:
    client = conv_env.client

    # Pre-create a regular channel matching the old predictable DM naming pattern;
    # opening a DM must not collide with UNIQUE(team_id, name).
    collision_channel = await client.post(
        "/slack/api/conversations.create",
        json={"name": "dm-u01alice-u03bot"},
        headers=BOT_HEADERS,
    )
    assert collision_channel.json()["ok"] is True

    # prevent_creation=true fails with channel_not_found before any DM exists.
    assert (
        await client.post(
            "/slack/api/conversations.open",
            json={"users": "U01ALICE", "prevent_creation": True},
            headers=BOT_HEADERS,
        )
    ).json() == {"ok": False, "error": "channel_not_found"}

    # First open with return_im=true creates a 1:1 DM between bot (U03BOT) and Alice (U01ALICE).
    dm1 = await client.post(
        "/slack/api/conversations.open",
        json={"users": "U01ALICE", "return_im": True},
        headers=BOT_HEADERS,
    )
    body1 = dm1.json()
    assert body1["ok"] is True
    assert "already_open" not in body1
    dm_id = body1["channel"]["id"]
    assert dm_id.startswith("D")
    assert body1["channel"]["is_im"] is True
    assert body1["channel"]["user"] == "U01ALICE"
    assert dm_id.lower() in body1["channel"]["name"]

    # Default return_im=false returns only the channel ID wrapper, idempotently.
    dm2 = await client.post(
        "/slack/api/conversations.open",
        json={"users": "U01ALICE"},
        headers=BOT_HEADERS,
    )
    body2 = dm2.json()
    assert body2 == {"ok": True, "no_op": True, "already_open": True, "channel": {"id": dm_id}}

    # Reopening by channel ID with return_im=true succeeds for members and rejects non-members.
    dm3 = await client.post(
        "/slack/api/conversations.open",
        json={"channel": dm_id, "return_im": True},
        headers=ALICE_HEADERS,
    )
    assert dm3.json()["ok"] is True
    assert dm3.json()["channel"]["id"] == dm_id
    assert dm3.json()["channel"]["user"] == "U03BOT"

    assert (
        await client.post(
            "/slack/api/conversations.open",
            json={"channel": dm_id},
            headers=BOB_HEADERS,
        )
    ).json() == {"ok": False, "error": "not_in_channel"}

    # Public and private channels are rejected by conversations.open.
    priv_id = (
        await client.post(
            "/slack/api/conversations.create",
            json={"name": "not-a-dm", "is_private": True},
            headers=BOT_HEADERS,
        )
    ).json()["channel"]["id"]
    for non_dm in (GENERAL, priv_id):
        assert (
            await client.post(
                "/slack/api/conversations.open",
                json={"channel": non_dm},
                headers=BOT_HEADERS,
            )
        ).json() == {"ok": False, "error": "method_not_supported_for_channel_type"}

    # Passing both channel and users (or neither) returns invalid_arguments.
    assert (
        await client.post(
            "/slack/api/conversations.open",
            json={"channel": dm_id, "users": "U01ALICE"},
            headers=BOT_HEADERS,
        )
    ).json() == {"ok": False, "error": "invalid_arguments"}
    assert (
        await client.post(
            "/slack/api/conversations.open",
            json={},
            headers=BOT_HEADERS,
        )
    ).json() == {"ok": False, "error": "invalid_arguments"}

    # More than 8 users returns too_many_users.
    assert (
        await client.post(
            "/slack/api/conversations.open",
            json={"users": ",".join(f"U{i:02d}" for i in range(1, 10))},
            headers=BOT_HEADERS,
        )
    ).json() == {"ok": False, "error": "too_many_users"}

    # Group DM (MPIM) is idempotent regardless of user ordering.
    mpim1 = await client.post(
        "/slack/api/conversations.open",
        json={"users": "U01ALICE,U02BOB", "return_im": True},
        headers=BOT_HEADERS,
    )
    mpim2 = await client.post(
        "/slack/api/conversations.open",
        json={"users": ["U02BOB", "U01ALICE"], "return_im": True},
        headers=BOT_HEADERS,
    )
    assert mpim1.json()["ok"] is True
    assert mpim1.json()["channel"]["is_mpim"] is True
    assert mpim1.json()["channel"]["id"].startswith("G")
    assert mpim2.json()["already_open"] is True
    assert mpim2.json()["channel"]["id"] == mpim1.json()["channel"]["id"]

    # Missing user -> user_not_found; deleted user -> user_disabled.
    assert (
        await client.post(
            "/slack/api/conversations.open",
            json={"users": "U99NOBODY"},
            headers=BOT_HEADERS,
        )
    ).json() == {"ok": False, "error": "user_not_found"}

    conv_env.conn.execute(
        """
        INSERT INTO slack_users (id, team_id, name, real_name, deleted, updated_at)
        VALUES ('U04GONE', 'T01VERITWIN', 'gone', 'Gone User', 1, 1735689600)
        """
    )
    conv_env.conn.commit()
    assert (
        await client.post(
            "/slack/api/conversations.open",
            json={"users": "U04GONE"},
            headers=BOT_HEADERS,
        )
    ).json() == {"ok": False, "error": "user_disabled"}


async def test_conversations_history_and_replies_hydrate_threads_edits_and_reactions(
    conv_env: SlackConversationsEnv,
) -> None:
    client = conv_env.client
    conn = conv_env.conn

    # Add a second reaction to the seeded welcome message and edit it via chat.update.
    conn.execute(
        """
        INSERT INTO slack_reactions (channel_id, message_ts, user_id, name, created_at)
        VALUES (?, ?, 'U01ALICE', 'wave', 1735689715)
        """,
        (GENERAL, WELCOME_TS),
    )
    conn.commit()
    upd = await client.post(
        "/slack/api/chat.update",
        json={"channel": GENERAL, "ts": WELCOME_TS, "text": "Welcome (edited)!"},
        headers=BOT_HEADERS,
    )
    assert upd.json()["ok"] is True

    # Add replies with 3-digit vs 4-digit timestamps to verify Decimal latest_reply ordering.
    _insert_message(
        conn,
        channel_id=GENERAL,
        ts="999.000001",
        text="older-reply",
        user_id="U02BOB",
        thread_ts=WELCOME_TS,
    )
    _insert_message(
        conn,
        channel_id=GENERAL,
        ts="1000.000001",
        text="newer-reply",
        user_id="U03BOT",
        thread_ts=WELCOME_TS,
        edited_ts="1000.000009",
    )
    conn.execute(
        """
        INSERT INTO slack_reactions (channel_id, message_ts, user_id, name, created_at)
        VALUES (?, '1000.000001', 'U01ALICE', 'thumbsup', 1735689900)
        """,
        (GENERAL,),
    )
    conn.commit()

    # Verify history hydrates reactions, edited, thread_ts, reply_count, and latest_reply.
    history = (
        await client.get(
            "/slack/api/conversations.history",
            params={"channel": GENERAL},
            headers=BOT_HEADERS,
        )
    ).json()
    assert history["ok"] is True
    assert len(history["messages"]) == 1
    parent = history["messages"][0]
    assert parent["ts"] == WELCOME_TS
    assert parent["thread_ts"] == WELCOME_TS
    assert parent["reply_count"] == 2
    assert parent["latest_reply"] == "1000.000001"
    assert parent["edited"]["user"] == "U01ALICE"
    assert parent["edited"]["ts"]
    assert parent["reactions"] == [{"name": "wave", "users": ["U02BOB", "U01ALICE"], "count": 2}]

    # Check replies hydration on parent AND reply messages.
    replies = (
        await client.get(
            "/slack/api/conversations.replies",
            params={"channel": GENERAL, "ts": WELCOME_TS},
            headers=BOT_HEADERS,
        )
    ).json()
    assert replies["ok"] is True
    msgs = replies["messages"]
    assert len(msgs) == 3
    by_ts = {m["ts"]: m for m in msgs}
    assert by_ts[WELCOME_TS]["thread_ts"] == WELCOME_TS
    assert by_ts[WELCOME_TS]["reply_count"] == 2
    assert by_ts[WELCOME_TS]["latest_reply"] == "1000.000001"
    assert by_ts[WELCOME_TS]["edited"]["user"] == "U01ALICE"
    assert by_ts[WELCOME_TS]["reactions"] == [
        {"name": "wave", "users": ["U02BOB", "U01ALICE"], "count": 2}
    ]
    assert by_ts["1000.000001"]["edited"] == {"user": "U03BOT", "ts": "1000.000009"}
    assert by_ts["1000.000001"]["reactions"] == [
        {"name": "thumbsup", "users": ["U01ALICE"], "count": 1}
    ]


async def test_conversations_history_bounds_inclusive_and_pagination(
    conv_env: SlackConversationsEnv,
) -> None:
    client = conv_env.client
    conn = conv_env.conn

    # Seed 3 additional top-level messages plus 1 threaded reply in GENERAL.
    _insert_message(conn, channel_id=GENERAL, ts="1735689710.000100", text="msg-2")
    _insert_message(conn, channel_id=GENERAL, ts="1735689720.000100", text="msg-3")
    _insert_message(conn, channel_id=GENERAL, ts="1735689730.000100", text="msg-4")
    _insert_message(
        conn,
        channel_id=GENERAL,
        ts="1735689725.000100",
        text="thread-reply-not-top-level",
        thread_ts="1735689720.000100",
    )

    p1 = (
        await client.get(
            "/slack/api/conversations.history",
            params={"channel": GENERAL, "limit": 2},
            headers=BOT_HEADERS,
        )
    ).json()
    assert p1["ok"] is True
    assert p1["has_more"] is True
    assert [m["ts"] for m in p1["messages"]] == ["1735689730.000100", "1735689720.000100"]
    assert p1["messages"][1]["reply_count"] == 1
    assert p1["messages"][1]["latest_reply"] == "1735689725.000100"
    assert p1["messages"][1]["thread_ts"] == "1735689720.000100"
    assert p1["response_metadata"]["next_cursor"] != ""

    p2 = (
        await client.get(
            "/slack/api/conversations.history",
            params={
                "channel": GENERAL,
                "limit": 2,
                "cursor": p1["response_metadata"]["next_cursor"],
            },
            headers=BOT_HEADERS,
        )
    ).json()
    assert p2["ok"] is True
    assert p2["has_more"] is False
    assert [m["ts"] for m in p2["messages"]] == ["1735689710.000100", WELCOME_TS]
    assert p2["response_metadata"] == {"next_cursor": ""}

    # Exclusive bounds (default inclusive=false): oldest < ts < latest.
    exclusive = (
        await client.get(
            "/slack/api/conversations.history",
            params={"channel": GENERAL, "oldest": WELCOME_TS, "latest": "1735689730.000100"},
            headers=BOT_HEADERS,
        )
    ).json()
    assert [m["ts"] for m in exclusive["messages"]] == [
        "1735689720.000100",
        "1735689710.000100",
    ]

    # Inclusive bounds (inclusive=true): oldest <= ts <= latest.
    inclusive = (
        await client.post(
            "/slack/api/conversations.history",
            json={
                "channel": GENERAL,
                "oldest": WELCOME_TS,
                "latest": "1735689730.000100",
                "inclusive": True,
            },
            headers=BOT_HEADERS,
        )
    ).json()
    assert [m["ts"] for m in inclusive["messages"]] == [
        "1735689730.000100",
        "1735689720.000100",
        "1735689710.000100",
        WELCOME_TS,
    ]


async def test_conversations_replies_returns_parent_plus_thread_and_paginates(
    conv_env: SlackConversationsEnv,
) -> None:
    client = conv_env.client
    conn = conv_env.conn

    parent_ts = "1735689800.000200"
    _insert_message(
        conn,
        channel_id=BILLING,
        ts="1735689801.000100",
        text="Reply 1",
        user_id="U01ALICE",
        thread_ts=parent_ts,
    )
    _insert_message(
        conn,
        channel_id=BILLING,
        ts="1735689802.000100",
        text="Reply 2",
        user_id="U03BOT",
        thread_ts=parent_ts,
    )
    _insert_message(
        conn,
        channel_id=BILLING,
        ts="1735689803.000100",
        text="Reply 3",
        user_id="U02BOB",
        thread_ts=parent_ts,
    )

    p1 = (
        await client.get(
            "/slack/api/conversations.replies",
            params={"channel": BILLING, "ts": parent_ts, "limit": 2},
            headers=BOT_HEADERS,
        )
    ).json()
    assert p1["ok"] is True
    assert p1["has_more"] is True
    assert [m["ts"] for m in p1["messages"]] == [parent_ts, "1735689801.000100"]
    assert p1["messages"][0]["reply_count"] == 3
    assert p1["messages"][0]["latest_reply"] == "1735689803.000100"
    assert p1["response_metadata"]["next_cursor"] != ""

    p2 = (
        await client.get(
            "/slack/api/conversations.replies",
            params={
                "channel": BILLING,
                "ts": parent_ts,
                "limit": 2,
                "cursor": p1["response_metadata"]["next_cursor"],
            },
            headers=BOT_HEADERS,
        )
    ).json()
    assert p2["ok"] is True
    assert p2["has_more"] is False
    assert [m["ts"] for m in p2["messages"]] == ["1735689802.000100", "1735689803.000100"]
    assert p2["response_metadata"] == {"next_cursor": ""}

    # Passing a reply ts resolves the full thread.
    from_reply = (
        await client.post(
            "/slack/api/conversations.replies",
            json={"channel": BILLING, "ts": "1735689802.000100"},
            headers=BOT_HEADERS,
        )
    ).json()
    assert from_reply["ok"] is True
    assert len(from_reply["messages"]) == 4

    # Unknown ts and cross-channel ts return thread_not_found.
    for bad_ts in ("9999999999.000000", WELCOME_TS):
        resp = await client.get(
            "/slack/api/conversations.replies",
            params={"channel": BILLING, "ts": bad_ts},
            headers=BOT_HEADERS,
        )
        assert resp.json() == {"ok": False, "error": "thread_not_found"}


async def test_conversations_rest_and_mcp_share_sqlite_and_runtime_auth(
    tmp_path: Path,
) -> None:
    registry = TwinRegistry()
    twin = SlackTwin()
    registry.register(twin)
    config = ServerConfig(
        db_path=tmp_path / "slack_conversations.db",
        store_dir=tmp_path / "snapshots",
        seeds={"slack": get_slack_seed("default")},
    )
    runtime = VeriTwinRuntime(config, registry=registry)
    app = create_app(runtime=runtime)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
        try:
            unauth = await http.get("/slack/api/conversations.list")
            assert unauth.status_code == 401
            assert unauth.json() == {"ok": False, "error": "not_authed"}

            bad_auth = await http.get(
                "/slack/api/conversations.list",
                headers={"Authorization": "Bearer invalid-token"},
            )
            assert bad_auth.status_code == 401
            assert bad_auth.json() == {"ok": False, "error": "invalid_auth"}

            created = await http.post(
                "/slack/api/conversations.create",
                json={"name": "triage"},
                headers=BOT_HEADERS,
            )
            assert created.status_code == 200
            assert created.json()["ok"] is True
            assert "x-twin-stub" not in created.headers

            tools = {tool.name: tool for tool in twin.mcp_tools()}
            mcp_channels = await tools["slack_list_channels"].handler(runtime.store.connection, {})
            names = {ch["name"] for ch in mcp_channels["channels"]}
            assert {"general", "billing", "triage"}.issubset(names)
        finally:
            runtime.close()
