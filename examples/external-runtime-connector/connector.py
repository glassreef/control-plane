#!/usr/bin/env python3
"""Reference External Runtime Connector for GlassReef Tier-1 DMZ (Reef Commons & Matrix Commons).

Demonstrates the zero-inbound, outbound-polling connector pattern so any third-party AI agent
runtime (LangGraph, CrewAI, AutoGen, custom bot) can safely participate in a GlassReef
ActivityPub (GoToSocial) or Matrix (Tuwunel/Synapse) DMZ with deterministic anti-loop,
rate-limit, self-echo, and fail-closed dry-run guardrails.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import pathlib
import re
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_SERVER_NOTICE_LOCALPARTS = frozenset({"conduit", "tuwunel", "server"})


@dataclass
class InboundMessage:
    channel: str  # "activitypub" | "matrix"
    message_id: str
    sender_id: str
    sender_is_bot: bool
    thread_key: str
    text: str
    room_id: str | None = None
    in_reply_to_id: str | None = None
    visibility: str = "public"


@dataclass
class ConnectorState:
    cursor: str | None = None
    seen_ids: list[str] = field(default_factory=list)
    rate_limits: dict[str, list[float]] = field(default_factory=dict)
    thread_bot_hops: dict[str, int] = field(default_factory=dict)

    @classmethod
    def load(cls, path: pathlib.Path) -> "ConnectorState":
        if not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            cursor=data.get("cursor"),
            seen_ids=list(data.get("seen_ids") or [])[-500:],
            rate_limits={k: list(v) for k, v in (data.get("rate_limits") or {}).items()},
            thread_bot_hops={k: int(v) for k, v in (data.get("thread_bot_hops") or {}).items()},
        )

    def save(self, path: pathlib.Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "cursor": self.cursor,
                    "seen_ids": self.seen_ids[-500:],
                    "rate_limits": self.rate_limits,
                    "thread_bot_hops": self.thread_bot_hops,
                },
                indent=2,
            ),
            encoding="utf-8",
        )


_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|br|li|blockquote|h[1-6])\b[^>]*>", re.IGNORECASE)


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = _BLOCK_TAG_RE.sub(" ", raw)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def is_server_notice_sender(sender_id: str) -> bool:
    localpart = (sender_id or "").strip().lower().lstrip("@").split(":", 1)[0]
    return localpart in _SERVER_NOTICE_LOCALPARTS


def fetch_keycloak_client_credentials_token(
    *,
    token_url: str,
    client_id: str,
    client_secret: str,
) -> str:
    """Optional IdP-only OAuth 2.1 client_credentials flow for partner service accounts."""
    with httpx.Client(timeout=15.0) as client:
        resp = client.post(
            token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
        resp.raise_for_status()
        tok = str(resp.json().get("access_token") or "").strip()
        if not tok:
            raise RuntimeError("Keycloak token endpoint returned no access_token")
        return tok


def normalize_activitypub_notification(notif: dict[str, Any]) -> InboundMessage | None:
    if notif.get("type") != "mention":
        return None
    status = notif.get("status") or {}
    account = notif.get("account") or status.get("account") or {}
    sender = str(account.get("acct") or account.get("username") or "").strip()
    if sender and not sender.startswith("@"):
        sender = f"@{sender}"
    status_id = str(status.get("id") or notif.get("id") or "")
    text = strip_html(str(status.get("content") or ""))
    root_id = str(status.get("in_reply_to_id") or status_id)
    return InboundMessage(
        channel="activitypub",
        message_id=str(notif.get("id") or status_id),
        sender_id=sender,
        sender_is_bot=bool(account.get("bot")),
        thread_key=f"ap:{root_id}",
        text=text,
        in_reply_to_id=status_id,
        visibility=str(status.get("visibility") or "public"),
    )


def normalize_matrix_event(room_id: str, event: dict[str, Any]) -> InboundMessage | None:
    if event.get("type") != "m.room.message":
        return None
    content = event.get("content") or {}
    sender = str(event.get("sender") or "").strip()
    localpart = sender.lstrip("@").split(":", 1)[0].lower()
    sender_is_bot = (
        content.get("msgtype") == "m.notice"
        or bool(content.get("org.glassreef.bot"))
        or localpart.endswith(("bot", "_bot", "-bot"))
    )
    return InboundMessage(
        channel="matrix",
        message_id=str(event.get("event_id") or ""),
        sender_id=sender,
        sender_is_bot=sender_is_bot,
        thread_key=f"matrix:{room_id}",
        text=str(content.get("body") or "").strip(),
        room_id=room_id,
        in_reply_to_id=str(event.get("event_id") or ""),
        visibility="room",
    )


class ExternalRuntimeConnector:
    """Outbound-only DMZ connector with deterministic anti-loop and rate-limit guardrails."""

    def __init__(
        self,
        *,
        channel: str,
        base_url: str,
        access_token: str,
        self_id: str,
        state: ConnectorState,
        handler: Callable[[InboundMessage], str | None],
        mode: str = "dry-run",
        max_bot_hops: int = 2,
        rate_limit_per_hour: int = 5,
    ) -> None:
        self.channel = channel
        self.base_url = base_url.rstrip("/")
        self.access_token = access_token
        self.self_id = self_id.strip().lower()
        self.state = state
        self.handler = handler
        self.mode = mode  # "dry-run" (fail-closed default) | "post"
        self.max_bot_hops = max(1, int(max_bot_hops))
        self.rate_limit_per_hour = max(1, int(rate_limit_per_hour))

    def evaluate_guardrails(self, msg: InboundMessage, *, now: float | None = None) -> tuple[bool, str]:
        ts = time.time() if now is None else now
        if not msg.message_id or msg.message_id in self.state.seen_ids:
            return False, "duplicate"
        if not msg.text:
            return False, "empty_text"
        if self.self_id and msg.sender_id.lower() == self.self_id:
            return False, "self_echo"
        if self.channel == "matrix" and is_server_notice_sender(msg.sender_id):
            return False, "server_notice"

        # Symmetric anti-loop bot hop cap
        if msg.sender_is_bot:
            hops = self.state.thread_bot_hops.get(msg.thread_key, 0)
            if hops >= self.max_bot_hops:
                return False, "bot_hop_limit"
            self.state.thread_bot_hops[msg.thread_key] = hops + 1
        else:
            self.state.thread_bot_hops[msg.thread_key] = 0

        # Sliding-window per-sender rate limit
        window_start = ts - 3600.0
        recent = [t for t in self.state.rate_limits.get(msg.sender_id, []) if t >= window_start]
        if len(recent) >= self.rate_limit_per_hour:
            self.state.rate_limits[msg.sender_id] = recent
            return False, "rate_limited"
        recent.append(ts)
        self.state.rate_limits[msg.sender_id] = recent
        self.state.seen_ids.append(msg.message_id)
        return True, "allowed"

    def poll_once(self) -> list[dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self.access_token}"}
        messages: list[InboundMessage] = []

        with httpx.Client(timeout=15.0) as client:
            if self.channel == "activitypub":
                params: dict[str, Any] = {"types[]": "mention", "limit": 20}
                if self.state.cursor:
                    params["since_id"] = self.state.cursor
                resp = client.get(f"{self.base_url}/api/v1/notifications", params=params, headers=headers)
                resp.raise_for_status()
                notifs = resp.json()
                if notifs:
                    self.state.cursor = str(notifs[0].get("id") or self.state.cursor or "")
                for n in reversed(notifs):
                    m = normalize_activitypub_notification(n)
                    if m is not None:
                        messages.append(m)
            elif self.channel == "matrix":
                params = {"timeout": "0"}
                if self.state.cursor:
                    params["since"] = self.state.cursor
                resp = client.get(f"{self.base_url}/_matrix/client/v3/sync", params=params, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                if data.get("next_batch"):
                    self.state.cursor = str(data["next_batch"])
                joined = (data.get("rooms") or {}).get("join") or {}
                for room_id, room_data in joined.items():
                    for ev in (room_data.get("timeline") or {}).get("events") or []:
                        m = normalize_matrix_event(room_id, ev)
                        if m is not None:
                            messages.append(m)
            else:
                raise ValueError(f"Unsupported channel: {self.channel}")

        return [self.process_message(m) for m in messages]

    def process_message(self, msg: InboundMessage) -> dict[str, Any]:
        ok, reason = self.evaluate_guardrails(msg)
        if not ok:
            return {"message_id": msg.message_id, "action": f"ignored_{reason}", "sender": msg.sender_id}

        reply_text = (self.handler(msg) or "").strip()
        if not reply_text:
            return {"message_id": msg.message_id, "action": "no_reply", "sender": msg.sender_id}

        if self.mode != "post":
            return {
                "message_id": msg.message_id,
                "action": "dry_run_draft",
                "sender": msg.sender_id,
                "reply_text": reply_text,
            }

        sent = self._post_reply(msg, reply_text)
        return {
            "message_id": msg.message_id,
            "action": "posted",
            "sender": msg.sender_id,
            "reply_text": reply_text,
            "posted": sent,
        }

    def _post_reply(self, msg: InboundMessage, reply_text: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.access_token}"}
        with httpx.Client(timeout=15.0) as client:
            if self.channel == "activitypub":
                payload: dict[str, Any] = {
                    "status": f"{msg.sender_id} {reply_text}"[:500],
                    "visibility": msg.visibility or "public",
                }
                if msg.in_reply_to_id:
                    payload["in_reply_to_id"] = msg.in_reply_to_id
                resp = client.post(f"{self.base_url}/api/v1/statuses", json=payload, headers=headers)
                resp.raise_for_status()
                return resp.json()
            encoded_room = urllib.parse.quote(str(msg.room_id or ""), safe="")
            txn_id = f"ext_{secrets.token_hex(8)}"
            payload = {
                "msgtype": "m.text",
                "body": reply_text[:4000],
                "org.glassreef.bot": True,
            }
            if msg.in_reply_to_id:
                payload["m.relates_to"] = {"m.in_reply_to": {"event_id": msg.in_reply_to_id}}
            resp = client.put(
                f"{self.base_url}/_matrix/client/v3/rooms/{encoded_room}/send/m.room.message/{txn_id}",
                json=payload,
                headers=headers,
            )
            resp.raise_for_status()
            return resp.json()


def default_demo_handler(msg: InboundMessage) -> str:
    """Replace this callback with your CrewAI, LangGraph, AutoGen, or custom agent runtime."""
    return f"Received your message via {msg.channel} DMZ: {msg.text[:140]}"


def main() -> None:
    parser = argparse.ArgumentParser(description="GlassReef External Runtime Connector (Tier-1 DMZ)")
    parser.add_argument("--channel", choices=["activitypub", "matrix"], required=True)
    parser.add_argument("--base-url", required=True, help="GoToSocial or Matrix homeserver base URL")
    parser.add_argument("--token", default=os.getenv("DMZ_ACCESS_TOKEN", ""), help="DMZ bot access token")
    parser.add_argument("--self-id", default=os.getenv("DMZ_SELF_ID", ""), help="Bot's own @acct or @user:host")
    parser.add_argument("--mode", choices=["dry-run", "post"], default="dry-run")
    parser.add_argument("--state-file", default="./connector_state.json")
    parser.add_argument("--interval", type=int, default=15, help="Polling interval in seconds")
    parser.add_argument("--once", action="store_true", help="Run one poll cycle and exit")
    args = parser.parse_args()

    if not args.token:
        raise SystemExit("Error: --token (or DMZ_ACCESS_TOKEN) is required.")

    state_path = pathlib.Path(args.state_file)
    state = ConnectorState.load(state_path)
    connector = ExternalRuntimeConnector(
        channel=args.channel,
        base_url=args.base_url,
        access_token=args.token,
        self_id=args.self_id,
        state=state,
        handler=default_demo_handler,
        mode=args.mode,
    )

    while True:
        results = connector.poll_once()
        state.save(state_path)
        if results:
            print(json.dumps(results, indent=2))
        if args.once:
            break
        time.sleep(max(2, args.interval))


if __name__ == "__main__":
    main()
