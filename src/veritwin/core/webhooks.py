"""Signed outbound webhook dispatching, HMAC verification, and ASGI middleware."""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

type WebhookSigningScheme = Literal["stripe", "github", "slack", "svix", "resend", "veritwin"]
type WebhookSender = Callable[[str, dict[str, str], bytes, float], int]
type ASGIApp = Callable[
    [
        dict[str, Any],
        Callable[[], Awaitable[dict[str, Any]]],
        Callable[[dict[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]

_MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) <= 8:
        return "****"
    return f"{secret[:4]}****{secret[-4:]}"


class WebhookSubscription(BaseModel):
    """Configuration for a registered outbound webhook target."""

    id: str = Field(default="", validate_default=True)
    url: str
    service: str = "*"
    events: list[str] = Field(default_factory=lambda: ["*"])
    secret: str = Field(default="", validate_default=True)
    signing_scheme: WebhookSigningScheme | None = None
    max_attempts: int = Field(default=3, ge=1, le=10)
    timeout_seconds: float = Field(default=2.0, gt=0)
    enabled: bool = True

    @field_validator("id", mode="before")
    @classmethod
    def _default_id(cls, value: Any) -> str:
        raw = str(value).strip() if value is not None else ""
        return raw if raw else f"wh_{uuid.uuid4().hex[:8]}"

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        stripped = value.strip()
        parsed = urllib.parse.urlparse(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Webhook URL {value!r} must use http:// or https:// with a host.")
        return stripped

    @field_validator("secret", mode="before")
    @classmethod
    def _default_secret(cls, value: Any) -> str:
        raw = str(value).strip() if value is not None else ""
        return raw if raw else f"whsec_twin_{uuid.uuid4().hex[:12]}"


@dataclass(frozen=True, slots=True)
class WebhookDeliveryRecord:
    """Immutable audit record of a single webhook delivery attempt sequence."""

    delivery_id: str
    webhook_id: str
    service: str
    event_type: str
    url: str
    attempts: int
    status_code: int | None
    ok: bool
    signature_header: str
    signature_value: str
    payload: dict[str, Any]
    error: str | None
    created_at_ns: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivery_id": self.delivery_id,
            "webhook_id": self.webhook_id,
            "service": self.service,
            "event_type": self.event_type,
            "url": self.url,
            "attempts": self.attempts,
            "status_code": self.status_code,
            "ok": self.ok,
            "signature_header": self.signature_header,
            "signature_value": self.signature_value,
            "payload": self.payload,
            "error": self.error,
            "created_at_ns": self.created_at_ns,
        }


def sign_stripe_webhook(secret: str, timestamp: int, raw_body: bytes) -> str:
    """Compute a Stripe-compatible ``Stripe-Signature`` header value."""
    signed_payload = f"{timestamp}.".encode() + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def verify_stripe_webhook(
    secret: str,
    header: str,
    raw_body: bytes,
    *,
    tolerance_seconds: int | None = None,
    now: int | None = None,
) -> bool:
    """Verify a Stripe ``Stripe-Signature`` header using constant-time comparison."""
    timestamp_str: str | None = None
    v1_signatures: list[str] = []
    for part in header.split(","):
        if "=" not in part:
            continue
        key, val = part.split("=", 1)
        key = key.strip()
        val = val.strip()
        if key == "t":
            timestamp_str = val
        elif key == "v1" and val:
            v1_signatures.append(val)

    if timestamp_str is None or not v1_signatures:
        return False
    try:
        timestamp = int(timestamp_str)
    except ValueError:
        return False

    if tolerance_seconds is not None:
        current = now if now is not None else int(time.time())
        if abs(current - timestamp) > tolerance_seconds:
            return False

    signed_payload = f"{timestamp}.".encode() + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, candidate) for candidate in v1_signatures)


def sign_github_webhook(secret: str, raw_body: bytes) -> str:
    """Compute a GitHub-compatible ``X-Hub-Signature-256`` header value."""
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_github_webhook(secret: str, header: str, raw_body: bytes) -> bool:
    """Verify a GitHub ``X-Hub-Signature-256`` header using constant-time comparison."""
    if not header.startswith("sha256="):
        return False
    expected = sign_github_webhook(secret, raw_body)
    return hmac.compare_digest(expected, header)


def sign_slack_webhook(secret: str, timestamp: int | str, raw_body: bytes) -> str:
    """Compute a Slack-compatible ``X-Slack-Signature`` header value."""
    basestring = f"v0:{timestamp}:".encode() + raw_body
    digest = hmac.new(secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    return f"v0={digest}"


def verify_slack_webhook(
    secret: str,
    timestamp: int | str,
    signature: str,
    raw_body: bytes,
    *,
    tolerance_seconds: int | None = None,
    now: int | None = None,
) -> bool:
    """Verify a Slack ``X-Slack-Signature`` header using constant-time comparison."""
    if not signature.startswith("v0="):
        return False
    if tolerance_seconds is not None:
        try:
            ts_int = int(timestamp)
        except (TypeError, ValueError):
            return False
        current = now if now is not None else int(time.time())
        if abs(current - ts_int) > tolerance_seconds:
            return False
    expected = sign_slack_webhook(secret, timestamp, raw_body)
    return hmac.compare_digest(expected, signature)


def _decode_svix_secret(secret: str) -> bytes:
    raw = secret[6:] if secret.startswith("whsec_") else secret
    try:
        padded = raw + "=" * (-len(raw) % 4)
        return base64.b64decode(padded, validate=True)
    except Exception:
        return secret.encode("utf-8")


def sign_svix_webhook(
    secret: str,
    msg_id: str,
    timestamp: int | str,
    raw_body: bytes,
) -> str:
    """Compute a Svix/Resend-compatible ``svix-signature`` header value."""
    signed_content = f"{msg_id}.{timestamp}.".encode() + raw_body
    digest = hmac.new(_decode_svix_secret(secret), signed_content, hashlib.sha256).digest()
    encoded = base64.b64encode(digest).decode("ascii")
    return f"v1,{encoded}"


def verify_svix_webhook(
    secret: str,
    msg_id: str,
    timestamp: int | str,
    signature: str,
    raw_body: bytes,
    *,
    tolerance_seconds: int | None = None,
    now: int | None = None,
) -> bool:
    """Verify a Svix/Resend ``svix-signature`` header using constant-time comparison."""
    try:
        ts_int = int(timestamp)
    except (TypeError, ValueError):
        return False

    if tolerance_seconds is not None:
        current = now if now is not None else int(time.time())
        if abs(current - ts_int) > tolerance_seconds:
            return False

    expected = sign_svix_webhook(secret, msg_id, ts_int, raw_body)
    candidates = [part.strip() for part in signature.split() if part.strip()]
    return any(
        cand.startswith("v1,") and hmac.compare_digest(expected, cand) for cand in candidates
    )


def _default_sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> int:
    request = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.getcode() or 200)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _normalize_service_path(service: str, path: str) -> str:
    clean = path if path.startswith("/") else f"/{path}"
    prefix = f"/{service.lower()}"
    if clean.lower() == prefix:
        return "/"
    if clean.lower().startswith(prefix + "/"):
        clean = clean[len(prefix) :]
    if len(clean) > 1 and clean.endswith("/"):
        clean = clean.rstrip("/")
    return clean


def _mapping_field(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return None


def _stripe_event_envelope(event_type: str, data_obj: Any, timestamp: int) -> dict[str, Any]:
    return {
        "id": f"evt_{uuid.uuid4().hex[:16]}",
        "object": "event",
        "type": event_type,
        "created": timestamp,
        "livemode": False,
        "data": {"object": data_obj if data_obj is not None else {}},
    }


def _github_event_envelope(
    event_type: str,
    owner: str,
    repo: str,
    data_obj: Any,
) -> dict[str, Any]:
    action = event_type.split(".", 1)[1] if "." in event_type else event_type
    return {
        "action": action,
        "event": event_type,
        "repository": {"full_name": f"{owner}/{repo}"},
        "data": data_obj if data_obj is not None else {},
    }


def _slack_event_envelope(
    event: dict[str, Any], timestamp: int, *, team_id: Any = None
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "type": "event_callback",
        "event_id": f"Ev{uuid.uuid4().hex[:10].upper()}",
        "event_time": timestamp,
        "event": event,
    }
    if team_id:
        envelope["team_id"] = team_id
    return envelope


def _slack_message_event(req_body: Any, resp_body: Any) -> tuple[str, dict[str, Any]]:
    """Build the subscription name and inner ``message`` event for ``chat.postMessage``."""
    message = _mapping_field(resp_body, "message")
    if isinstance(message, Mapping):
        event = dict(message)
    else:
        fields = ("text", "blocks", "attachments", "thread_ts")
        event = {
            key: value for key in fields if (value := _mapping_field(req_body, key)) is not None
        }
    event["type"] = "message"

    channel = _mapping_field(resp_body, "channel") or _mapping_field(req_body, "channel")
    if channel:
        event["channel"] = channel
    ts = _mapping_field(resp_body, "ts") or event.get("ts")
    if ts:
        event["ts"] = ts
        event["event_ts"] = ts

    # Slack names the subscription after the conversation kind, which the ID prefix encodes.
    channel_type = {"G": "group", "D": "im"}.get(str(channel or "")[:1], "channel")
    event["channel_type"] = channel_type
    subscription = "message.im" if channel_type == "im" else f"message.{channel_type}s"
    return subscription, event


def _slack_reaction_event(req_body: Any, timestamp: int) -> dict[str, Any]:
    """Build the inner ``reaction_added`` event; ``reactions.add`` only replies ``{"ok": true}``."""
    return {
        "type": "reaction_added",
        "reaction": _mapping_field(req_body, "name"),
        "item": {
            "type": "message",
            "channel": _mapping_field(req_body, "channel"),
            "ts": _mapping_field(req_body, "timestamp"),
        },
        "event_ts": f"{timestamp}.000000",
    }


def _slack_events(
    method: str, segments: list[str], req_body: Any, resp_body: Any, timestamp: int
) -> list[tuple[str, dict[str, Any]]]:
    """Map a Slack Web API call to the Events API callbacks it triggers."""
    # Slack reports failures as HTTP 200 with ``{"ok": false}``, so the status code is not enough.
    if method != "POST" or not segments or _mapping_field(resp_body, "ok") is False:
        return []
    api_method = segments[1:] if segments[0] == "api" else segments

    if api_method == ["chat.postMessage"]:
        event_type, event = _slack_message_event(req_body, resp_body)
        return [(event_type, _slack_event_envelope(event, timestamp, team_id=event.get("team")))]
    if api_method == ["reactions.add"]:
        event = _slack_reaction_event(req_body, timestamp)
        return [("reaction_added", _slack_event_envelope(event, timestamp))]
    if api_method == ["conversations.create"]:
        data_obj = resp_body if resp_body is not None else req_body
        event = {"type": "channel.created", "data": data_obj if data_obj is not None else {}}
        return [("channel.created", _slack_event_envelope(event, timestamp))]
    return []


def _is_resend_bounce_recipient(address: str) -> bool:
    lowered = address.strip().lower()
    if "<" in lowered and lowered.endswith(">"):
        lowered = lowered.split("<", 1)[1][:-1].strip()
    if "@" not in lowered:
        return False
    local, domain = lowered.split("@", 1)
    if domain == "bounce.resend.dev":
        return True
    return domain == "resend.dev" and (local == "bounce" or local.startswith("bounced"))


def _resend_recipients(req_body: Any, resp_body: Any) -> list[str]:
    recipients: list[str] = []
    for key in ("to", "cc", "bcc"):
        val = _mapping_field(resp_body, key)
        if val is None:
            val = _mapping_field(req_body, key)
        if isinstance(val, str) and val.strip():
            recipients.append(val.strip())
        elif isinstance(val, list):
            recipients.extend(str(item).strip() for item in val if str(item).strip())
    return recipients


def _resend_event_envelope(
    event_type: str,
    email_data: dict[str, Any],
    timestamp: int,
) -> dict[str, Any]:
    created_at = datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "type": event_type,
        "created_at": created_at,
        "data": email_data,
    }


def _resend_events(
    method: str,
    segments: list[str],
    req_body: Any,
    resp_body: Any,
    timestamp: int,
) -> list[tuple[str, dict[str, Any]]]:
    """Map a Resend REST call to signed webhook event envelopes."""
    if method != "POST" or not segments:
        return []
    if _mapping_field(resp_body, "statusCode") is not None:
        return []

    if segments == ["emails"]:
        email_id = str(_mapping_field(resp_body, "id") or f"em_{uuid.uuid4().hex[:16]}")
        recipients = _resend_recipients(req_body, resp_body)
        base_data: dict[str, Any] = {
            "email_id": email_id,
            "from": _mapping_field(resp_body, "from") or _mapping_field(req_body, "from"),
            "to": recipients,
            "subject": _mapping_field(resp_body, "subject") or _mapping_field(req_body, "subject"),
            "created_at": _mapping_field(resp_body, "created_at")
            or datetime.fromtimestamp(timestamp, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        events: list[tuple[str, dict[str, Any]]] = [
            ("email.sent", _resend_event_envelope("email.sent", dict(base_data), timestamp))
        ]
        if any(_is_resend_bounce_recipient(addr) for addr in recipients):
            bounced_data = {
                **base_data,
                "bounce": {"message": "The recipient address bounced."},
            }
            events.append(
                ("email.bounced", _resend_event_envelope("email.bounced", bounced_data, timestamp))
            )
        else:
            events.append(
                (
                    "email.delivered",
                    _resend_event_envelope("email.delivered", dict(base_data), timestamp),
                )
            )
        return events

    if len(segments) == 3 and segments[0] == "emails" and segments[2] == "cancel":
        email_id = segments[1]
        return [
            (
                "email.canceled",
                _resend_event_envelope("email.canceled", {"email_id": email_id}, timestamp),
            )
        ]

    return []


class WebhookDispatcher:
    """Thread-safe outbound webhook registry and synchronous retry dispatcher."""

    def __init__(self, *, sender: WebhookSender | None = None) -> None:
        self._lock = threading.Lock()
        self._subscriptions: list[WebhookSubscription] = []
        self._deliveries: list[WebhookDeliveryRecord] = []
        self._sender: WebhookSender = sender if sender is not None else _default_sender

    def register(self, subscription: WebhookSubscription) -> WebhookSubscription:
        """Register or replace a webhook subscription by id."""
        with self._lock:
            self._subscriptions = [s for s in self._subscriptions if s.id != subscription.id]
            self._subscriptions.append(subscription)
        return subscription

    def remove(self, webhook_id: str) -> bool:
        """Remove a webhook subscription by id."""
        with self._lock:
            before = len(self._subscriptions)
            self._subscriptions = [s for s in self._subscriptions if s.id != webhook_id]
            return len(self._subscriptions) < before

    def list_subscriptions(self, *, mask_secrets: bool = True) -> list[dict[str, Any]]:
        """Return registered subscriptions as dictionaries, optionally masking secrets."""
        with self._lock:
            snapshot = list(self._subscriptions)
        items: list[dict[str, Any]] = []
        for sub in snapshot:
            data = sub.model_dump()
            if mask_secrets:
                data["secret"] = _mask_secret(sub.secret)
            items.append(data)
        return items

    def clear_subscriptions(self) -> None:
        """Remove all registered webhook subscriptions."""
        with self._lock:
            self._subscriptions.clear()

    def list_deliveries(
        self,
        *,
        service: str | None = None,
        limit: int = 200,
    ) -> list[WebhookDeliveryRecord]:
        """Return recorded delivery records, most recent last, optionally filtered by service."""
        with self._lock:
            items = list(self._deliveries)
        if service is not None:
            target = service.lower()
            items = [d for d in items if d.service.lower() == target]
        if limit > 0 and len(items) > limit:
            items = items[-limit:]
        return items

    def clear_deliveries(self) -> None:
        """Clear all recorded delivery logs."""
        with self._lock:
            self._deliveries.clear()

    def reset(self) -> None:
        """Clear both subscriptions and delivery logs."""
        with self._lock:
            self._subscriptions.clear()
            self._deliveries.clear()

    def events_for_http(
        self,
        service: str,
        method: str,
        path: str,
        req_body: Any = None,
        resp_body: Any = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Map a mutating twin HTTP call to provider-authentic webhook event envelopes."""
        svc = service.lower()
        upper_method = method.upper()
        norm_path = _normalize_service_path(svc, path)
        segments = [seg for seg in norm_path.split("/") if seg]
        data_obj = resp_body if resp_body is not None else req_body
        now_ts = int(time.time())
        events: list[tuple[str, dict[str, Any]]] = []

        if svc == "stripe":
            if upper_method == "POST" and segments == ["v1", "customers"]:
                events.append(
                    (
                        "customer.created",
                        _stripe_event_envelope("customer.created", data_obj, now_ts),
                    )
                )
            elif upper_method == "POST" and segments == ["v1", "refunds"]:
                events.append(
                    ("charge.refunded", _stripe_event_envelope("charge.refunded", data_obj, now_ts))
                )
            elif upper_method == "POST" and segments == ["v1", "payment_intents"]:
                events.append(
                    (
                        "payment_intent.created",
                        _stripe_event_envelope("payment_intent.created", data_obj, now_ts),
                    )
                )
                if _mapping_field(resp_body, "status") == "succeeded":
                    events.append(
                        (
                            "payment_intent.succeeded",
                            _stripe_event_envelope("payment_intent.succeeded", data_obj, now_ts),
                        )
                    )
            elif (
                upper_method == "POST"
                and len(segments) == 4
                and segments[0] == "v1"
                and segments[1] == "payment_intents"
                and segments[3] == "confirm"
            ):
                status = _mapping_field(resp_body, "status")
                if status is None or status == "succeeded":
                    events.append(
                        (
                            "payment_intent.succeeded",
                            _stripe_event_envelope("payment_intent.succeeded", data_obj, now_ts),
                        )
                    )
            elif upper_method == "POST" and segments == ["v1", "subscriptions"]:
                events.append(
                    (
                        "customer.subscription.created",
                        _stripe_event_envelope("customer.subscription.created", data_obj, now_ts),
                    )
                )
            elif (
                upper_method in {"POST", "PATCH"}
                and len(segments) == 3
                and segments[0] == "v1"
                and segments[1] == "subscriptions"
            ):
                events.append(
                    (
                        "customer.subscription.updated",
                        _stripe_event_envelope("customer.subscription.updated", data_obj, now_ts),
                    )
                )
            elif (
                upper_method == "DELETE"
                and len(segments) == 3
                and segments[0] == "v1"
                and segments[1] == "subscriptions"
            ):
                events.append(
                    (
                        "customer.subscription.deleted",
                        _stripe_event_envelope("customer.subscription.deleted", data_obj, now_ts),
                    )
                )
            elif upper_method == "POST" and segments == ["v1", "products"]:
                events.append(
                    ("product.created", _stripe_event_envelope("product.created", data_obj, now_ts))
                )
            elif upper_method == "POST" and segments == ["v1", "prices"]:
                events.append(
                    ("price.created", _stripe_event_envelope("price.created", data_obj, now_ts))
                )
            elif (
                upper_method == "POST"
                and len(segments) == 5
                and segments[0] == "v1"
                and segments[1] == "checkout"
                and segments[2] == "sessions"
                and segments[4] == "complete"
            ):
                events.append(
                    (
                        "checkout.session.completed",
                        _stripe_event_envelope("checkout.session.completed", data_obj, now_ts),
                    )
                )
            return events

        if svc == "github":
            if len(segments) >= 4 and segments[0] == "repos":
                owner, repo = segments[1], segments[2]
                tail = segments[3:]
                if upper_method == "POST" and tail == ["issues"]:
                    events.append(
                        (
                            "issues.opened",
                            _github_event_envelope("issues.opened", owner, repo, data_obj),
                        )
                    )
                elif upper_method == "PATCH" and len(tail) == 2 and tail[0] == "issues":
                    req_state = _mapping_field(req_body, "state")
                    resp_state = _mapping_field(resp_body, "state")
                    ev_type = (
                        "issues.closed"
                        if req_state == "closed" or resp_state == "closed"
                        else "issues.edited"
                    )
                    events.append((ev_type, _github_event_envelope(ev_type, owner, repo, data_obj)))
                elif (
                    upper_method == "POST"
                    and len(tail) == 3
                    and tail[0] == "issues"
                    and tail[2] == "comments"
                ):
                    events.append(
                        (
                            "issue_comment.created",
                            _github_event_envelope("issue_comment.created", owner, repo, data_obj),
                        )
                    )
                elif upper_method == "POST" and tail == ["pulls"]:
                    events.append(
                        (
                            "pull_request.opened",
                            _github_event_envelope("pull_request.opened", owner, repo, data_obj),
                        )
                    )
                elif (
                    upper_method == "PUT"
                    and len(tail) == 3
                    and tail[0] == "pulls"
                    and tail[2] == "merge"
                ):
                    events.append(
                        (
                            "pull_request.merged",
                            _github_event_envelope("pull_request.merged", owner, repo, data_obj),
                        )
                    )
                elif (
                    upper_method == "POST"
                    and len(tail) == 3
                    and tail[0] == "pulls"
                    and tail[2] == "reviews"
                ):
                    events.append(
                        (
                            "pull_request_review.submitted",
                            _github_event_envelope(
                                "pull_request_review.submitted", owner, repo, data_obj
                            ),
                        )
                    )
                elif upper_method == "PUT" and len(tail) >= 2 and tail[0] == "contents":
                    events.append(
                        (
                            "contents.updated",
                            _github_event_envelope("contents.updated", owner, repo, data_obj),
                        )
                    )
            return events

        if svc == "slack":
            return _slack_events(upper_method, segments, req_body, resp_body, now_ts)

        if svc == "resend":
            return _resend_events(upper_method, segments, req_body, resp_body, now_ts)

        return events

    def _resolve_scheme(self, sub: WebhookSubscription, service: str) -> WebhookSigningScheme:
        if sub.signing_scheme is not None:
            return sub.signing_scheme
        svc = service.lower()
        if svc == "stripe":
            return "stripe"
        if svc == "github":
            return "github"
        if svc == "slack":
            return "slack"
        if svc == "resend":
            return "svix"
        return "veritwin"

    def _build_headers(
        self,
        sub: WebhookSubscription,
        service: str,
        event_type: str,
        delivery_id: str,
        raw_body: bytes,
    ) -> tuple[dict[str, str], str, str]:
        scheme = self._resolve_scheme(sub, service)
        ts = int(time.time())
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": "VeriTwin-Webhooks/0.1",
            "X-VeriTwin-Delivery": delivery_id,
            "X-VeriTwin-Event": event_type,
        }
        if scheme == "stripe":
            sig_header = "Stripe-Signature"
            sig_value = sign_stripe_webhook(sub.secret, ts, raw_body)
            headers[sig_header] = sig_value
        elif scheme == "github":
            sig_header = "X-Hub-Signature-256"
            sig_value = sign_github_webhook(sub.secret, raw_body)
            headers[sig_header] = sig_value
            headers["X-GitHub-Event"] = event_type
            headers["X-GitHub-Delivery"] = delivery_id
        elif scheme == "slack":
            sig_header = "X-Slack-Signature"
            sig_value = sign_slack_webhook(sub.secret, ts, raw_body)
            headers[sig_header] = sig_value
            headers["X-Slack-Request-Timestamp"] = str(ts)
        elif scheme in {"svix", "resend"}:
            sig_header = "svix-signature"
            sig_value = sign_svix_webhook(sub.secret, delivery_id, ts, raw_body)
            headers["svix-id"] = delivery_id
            headers["svix-timestamp"] = str(ts)
            headers[sig_header] = sig_value
        else:
            sig_header = "X-VeriTwin-Signature"
            sig_value = sign_github_webhook(sub.secret, raw_body)
            headers[sig_header] = sig_value
        return headers, sig_header, sig_value

    def _matching_subscriptions(self, service: str, event_type: str) -> list[WebhookSubscription]:
        svc_lower = service.lower()
        with self._lock:
            subs = list(self._subscriptions)
        matched: list[WebhookSubscription] = []
        for sub in subs:
            if not sub.enabled:
                continue
            if sub.service != "*" and sub.service.lower() != svc_lower:
                continue
            if any(
                pat == "*" or pat == event_type or fnmatch.fnmatchcase(event_type, pat)
                for pat in sub.events
            ):
                matched.append(sub)
        return matched

    def dispatch_http_mutation(
        self,
        *,
        service: str,
        method: str,
        path: str,
        req_body: Any = None,
        resp_body: Any = None,
        status_code: int = 200,
        committed_but_failed: bool = False,
    ) -> list[WebhookDeliveryRecord]:
        """Emit signed webhook deliveries for a committed mutating HTTP request.

        When ``committed_but_failed`` is set, ``resp_body`` must be the response the twin
        committed (or ``None`` if unknown), not the injected failure the client received.
        """
        if not committed_but_failed and not (200 <= status_code < 300):
            return []
        if _mapping_field(resp_body, "_twin_stub") is True:
            return []

        mapped_events = self.events_for_http(service, method, path, req_body, resp_body)
        if not mapped_events:
            return []

        records: list[WebhookDeliveryRecord] = []
        for event_type, payload in mapped_events:
            subs = self._matching_subscriptions(service, event_type)
            if not subs:
                continue
            raw_body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            for sub in subs:
                delivery_id = f"dlv_{uuid.uuid4().hex[:12]}"
                headers, sig_header, sig_value = self._build_headers(
                    sub, service, event_type, delivery_id, raw_body
                )
                attempts = 0
                last_status: int | None = None
                last_error: str | None = None
                ok = False
                for _ in range(sub.max_attempts):
                    attempts += 1
                    try:
                        status = self._sender(sub.url, headers, raw_body, sub.timeout_seconds)
                        last_status = status
                        if 200 <= status < 300:
                            ok = True
                            last_error = None
                            break
                        last_error = f"HTTP {status}"
                    except Exception as exc:
                        last_error = f"{type(exc).__name__}: {exc}"

                record = WebhookDeliveryRecord(
                    delivery_id=delivery_id,
                    webhook_id=sub.id,
                    service=service.lower(),
                    event_type=event_type,
                    url=sub.url,
                    attempts=attempts,
                    status_code=last_status,
                    ok=ok,
                    signature_header=sig_header,
                    signature_value=sig_value,
                    payload=payload,
                    error=last_error,
                    created_at_ns=time.time_ns(),
                )
                with self._lock:
                    self._deliveries.append(record)
                records.append(record)
        return records


def _resolve_twin_service(path: str, mount_prefixes: Mapping[str, str]) -> str | None:
    for prefix, service_name in mount_prefixes.items():
        if path == prefix or path.startswith(prefix + "/"):
            return service_name
    return None


def _decode_body(raw_bytes: bytes, content_type: str | None) -> Any:
    if not raw_bytes:
        return None
    text = raw_bytes.decode("utf-8", errors="replace")
    lower_ct = (content_type or "").lower()
    if "application/x-www-form-urlencoded" in lower_ct:
        parsed = urllib.parse.parse_qs(text, keep_blank_values=True)
        return {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}
    if "json" in lower_ct or text.lstrip().startswith(("{", "[")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return text


class WebhookMiddleware:
    """Pure ASGI middleware emitting webhooks on committed mutating twin HTTP requests."""

    def __init__(
        self,
        app: ASGIApp,
        dispatcher: WebhookDispatcher,
        get_mount_prefixes: Callable[[], Mapping[str, str]],
    ) -> None:
        self.app = app
        self.dispatcher = dispatcher
        self._get_mount_prefixes = get_mount_prefixes

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        service = _resolve_twin_service(path, self._get_mount_prefixes())
        if service is None:
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        if method not in _MUTATING_METHODS:
            await self.app(scope, receive, send)
            return

        raw_headers = scope.get("headers", [])
        req_content_type: str | None = None
        for key, val in raw_headers:
            if key.lower() == b"content-type":
                req_content_type = val.decode("latin-1")
                break

        request_chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            chunk = message.get("body", b"")
            if chunk:
                request_chunks.append(chunk)
            if not message.get("more_body", False):
                break
        request_bytes = b"".join(request_chunks)
        body_sent = False

        async def replay_receive() -> dict[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": request_bytes, "more_body": False}
            return {"type": "http.disconnect"}

        status_code = 500
        resp_content_type: str | None = None
        is_stub = False
        response_chunks: list[bytes] = []

        async def capture_send(message: dict[str, Any]) -> None:
            nonlocal status_code, resp_content_type, is_stub
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                for key, val in message.get("headers", []):
                    lower_key = key.lower()
                    if lower_key == b"content-type":
                        resp_content_type = val.decode("latin-1")
                    elif lower_key == b"x-twin-stub" and val.decode("latin-1").lower() == "true":
                        is_stub = True
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    response_chunks.append(chunk)
            await send(message)

        await self.app(scope, replay_receive, capture_send)

        committed_but_failed = scope.get("veritwin.committed_but_failed") is True
        if not is_stub and ((200 <= status_code < 300) or committed_but_failed):
            req_body = _decode_body(request_bytes, req_content_type)
            if committed_but_failed:
                # The client got an injected failure; the event must describe what was committed.
                resp_body = _decode_body(scope.get("veritwin.committed_body", b""), None)
            else:
                resp_body = _decode_body(b"".join(response_chunks), resp_content_type)
            self.dispatcher.dispatch_http_mutation(
                service=service,
                method=method,
                path=path,
                req_body=req_body,
                resp_body=resp_body,
                status_code=status_code,
                committed_but_failed=committed_but_failed,
            )


__all__ = [
    "WebhookDeliveryRecord",
    "WebhookDispatcher",
    "WebhookMiddleware",
    "WebhookSender",
    "WebhookSigningScheme",
    "WebhookSubscription",
    "sign_github_webhook",
    "sign_slack_webhook",
    "sign_stripe_webhook",
    "sign_svix_webhook",
    "verify_github_webhook",
    "verify_slack_webhook",
    "verify_stripe_webhook",
    "verify_svix_webhook",
]
