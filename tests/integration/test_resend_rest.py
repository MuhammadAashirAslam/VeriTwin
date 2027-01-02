"""REST integration tests for Resend email authentication and lifecycle routes."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from veritwin.core.snapshot import configure_sqlite_connection
from veritwin.twins.resend import ResendTwin
from veritwin.twins.resend.seeds import get_resend_seed

AUTH = {"Authorization": "Bearer re_veritwin_local"}
VALID_EMAIL = {
    "from": "noreply@acme.test",
    "to": "jane@example.test",
    "subject": "Hello",
    "text": "Hello Jane",
}


@pytest.fixture
async def resend_client() -> AsyncIterator[tuple[AsyncClient, sqlite3.Connection]]:
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    ResendTwin().initialize(conn, get_resend_seed("default"))

    app = FastAPI()
    app.include_router(ResendTwin().build_router(lambda: conn), prefix="/resend")
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        yield client, conn
    conn.close()


@pytest.mark.asyncio
async def test_email_routes_require_a_valid_api_key(
    resend_client: tuple[AsyncClient, sqlite3.Connection],
) -> None:
    client, _ = resend_client

    missing = await client.post("/resend/emails", json=VALID_EMAIL)
    assert missing.status_code == 401
    assert missing.json()["name"] == "missing_api_key"

    invalid = await client.get(
        "/resend/emails",
        headers={"Authorization": "Bearer re_unknown"},
    )
    assert invalid.status_code == 401
    assert invalid.json()["name"] == "invalid_api_key"

    valid = await client.get("/resend/emails", headers=AUTH)
    assert valid.status_code == 200


@pytest.mark.asyncio
async def test_send_email_validates_payload_and_returns_detail(
    resend_client: tuple[AsyncClient, sqlite3.Connection],
) -> None:
    client, _ = resend_client

    invalid = await client.post(
        "/resend/emails",
        headers=AUTH,
        json={**VALID_EMAIL, "to": "not-an-email"},
    )
    assert invalid.status_code == 422

    missing_content = await client.post(
        "/resend/emails",
        headers=AUTH,
        json={key: value for key, value in VALID_EMAIL.items() if key != "text"},
    )
    assert missing_content.status_code == 422

    response = await client.post("/resend/emails", headers=AUTH, json=VALID_EMAIL)
    assert response.status_code == 200
    email = response.json()
    assert email["from"] == VALID_EMAIL["from"]
    assert email["to"] == [VALID_EMAIL["to"]]
    assert email["status"] == "sent"

    detail = await client.get(f"/resend/emails/{email['id']}", headers=AUTH)
    assert detail.status_code == 200
    assert detail.json() == email


@pytest.mark.asyncio
async def test_sender_and_reply_to_accept_display_names(
    resend_client: tuple[AsyncClient, sqlite3.Connection],
) -> None:
    client, _ = resend_client
    payload = {
        **VALID_EMAIL,
        "from": "Acme <noreply@acme.test>",
        "reply_to": "Support <help@acme.test>",
    }

    response = await client.post("/resend/emails", headers=AUTH, json=payload)

    assert response.status_code == 200
    assert response.json()["from"] == "Acme <noreply@acme.test>"
    assert response.json()["reply_to"] == ["Support <help@acme.test>"]

    invalid = await client.post(
        "/resend/emails",
        headers=AUTH,
        json={**payload, "from": "Acme <not-an-email>"},
    )
    assert invalid.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "payload"),
    [
        ("/resend/emails", VALID_EMAIL),
        ("/resend/emails/batch", [VALID_EMAIL]),
    ],
)
@pytest.mark.parametrize("idempotency_key", ["", "   ", "x" * 257])
async def test_invalid_idempotency_keys_return_400(
    resend_client: tuple[AsyncClient, sqlite3.Connection],
    route: str,
    payload: dict[str, str] | list[dict[str, str]],
    idempotency_key: str,
) -> None:
    client, _ = resend_client

    response = await client.post(
        route,
        headers={**AUTH, "Idempotency-Key": idempotency_key},
        json=payload,
    )

    assert response.status_code == 400
    assert response.json()["name"] == "invalid_idempotency_key"


def test_initialize_adds_scheduled_at_to_legacy_email_table() -> None:
    twin = ResendTwin()
    conn = sqlite3.connect(":memory:")
    configure_sqlite_connection(conn)
    legacy_schema = twin.schema_sql().replace(
        "    last_event TEXT NOT NULL DEFAULT 'sent',\n    scheduled_at TEXT\n",
        "    last_event TEXT NOT NULL DEFAULT 'sent'\n",
    )
    conn.executescript(legacy_schema)

    legacy_columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(resend_emails)").fetchall()
    }
    assert "scheduled_at" not in legacy_columns

    twin.initialize(conn)
    twin.initialize(conn)

    migrated_columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(resend_emails)").fetchall()
    }
    assert "scheduled_at" in migrated_columns
    conn.close()


@pytest.mark.asyncio
async def test_idempotency_replays_same_request_and_rejects_changed_payload(
    resend_client: tuple[AsyncClient, sqlite3.Connection],
) -> None:
    client, conn = resend_client
    headers = {**AUTH, "Idempotency-Key": "resend-email-once"}

    first = await client.post("/resend/emails", headers=headers, json=VALID_EMAIL)
    replay = await client.post("/resend/emails", headers=headers, json=VALID_EMAIL)
    changed = await client.post(
        "/resend/emails",
        headers=headers,
        json={**VALID_EMAIL, "subject": "Changed"},
    )

    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert changed.status_code == 409
    assert changed.json()["name"] == "invalid_idempotent_request"
    assert conn.execute("SELECT COUNT(*) FROM resend_emails").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_expired_idempotency_key_can_be_reused(
    resend_client: tuple[AsyncClient, sqlite3.Connection],
) -> None:
    client, conn = resend_client
    created_at = (datetime.now(UTC) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute(
        "INSERT INTO resend_idempotency_keys "
        "(idempotency_key, method, path, request_hash, status_code, response_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "expired-email-key",
            "POST",
            "/resend/emails",
            "old-request-hash",
            200,
            '{"id":"em_old"}',
            created_at,
        ),
    )
    conn.commit()

    response = await client.post(
        "/resend/emails",
        headers={**AUTH, "Idempotency-Key": "expired-email-key"},
        json=VALID_EMAIL,
    )

    assert response.status_code == 200
    assert response.json()["id"] != "em_old"
    assert conn.execute("SELECT COUNT(*) FROM resend_emails").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_scheduled_email_can_be_canceled_and_sent_email_cannot(
    resend_client: tuple[AsyncClient, sqlite3.Connection],
) -> None:
    client, _ = resend_client
    scheduled = await client.post(
        "/resend/emails",
        headers=AUTH,
        json={**VALID_EMAIL, "scheduled_at": "2027-02-01T10:00:00Z"},
    )
    assert scheduled.status_code == 200
    assert scheduled.json()["status"] == "scheduled"

    canceled = await client.post(
        f"/resend/emails/{scheduled.json()['id']}/cancel",
        headers=AUTH,
    )
    assert canceled.status_code == 200
    assert canceled.json()["status"] == "canceled"

    sent_cancel = await client.post(
        "/resend/emails/em_twin_welcome_001/cancel",
        headers=AUTH,
    )
    assert sent_cancel.status_code == 422


@pytest.mark.asyncio
async def test_email_list_uses_stable_cursor_pagination(
    resend_client: tuple[AsyncClient, sqlite3.Connection],
) -> None:
    client, _ = resend_client
    for key in ("page-email-1", "page-email-2"):
        response = await client.post(
            "/resend/emails",
            headers={**AUTH, "Idempotency-Key": key},
            json=VALID_EMAIL,
        )
        assert response.status_code == 200

    first_page = await client.get("/resend/emails?limit=1", headers=AUTH)
    assert first_page.status_code == 200
    assert len(first_page.json()["data"]) == 1
    assert first_page.json()["has_more"] is True

    next_page = await client.get(
        f"/resend/emails?limit=1&after={first_page.json()['data'][0]['id']}",
        headers=AUTH,
    )
    assert next_page.status_code == 200
    assert len(next_page.json()["data"]) == 1
    assert next_page.json()["data"][0]["id"] != first_page.json()["data"][0]["id"]


@pytest.mark.asyncio
async def test_batch_send_is_atomic_and_rejects_more_than_100_emails(
    resend_client: tuple[AsyncClient, sqlite3.Connection],
) -> None:
    client, conn = resend_client
    batch = await client.post(
        "/resend/emails/batch",
        headers=AUTH,
        json=[VALID_EMAIL, {**VALID_EMAIL, "to": "bob@example.test"}],
    )
    assert batch.status_code == 200
    assert len(batch.json()["data"]) == 2

    invalid_batch = await client.post(
        "/resend/emails/batch",
        headers=AUTH,
        json=[VALID_EMAIL, {**VALID_EMAIL, "to": "invalid"}],
    )
    assert invalid_batch.status_code == 422
    assert conn.execute("SELECT COUNT(*) FROM resend_emails").fetchone()[0] == 3

    wrapped_batch = await client.post(
        "/resend/emails/batch",
        headers=AUTH,
        json={"emails": [VALID_EMAIL]},
    )
    assert wrapped_batch.status_code == 422

    oversized = await client.post(
        "/resend/emails/batch",
        headers=AUTH,
        json=[VALID_EMAIL] * 101,
    )
    assert oversized.status_code == 422
