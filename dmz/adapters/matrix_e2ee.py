"""Matrix Commons E2EE support via pure-Go `matrix-e2ee` sidecar (preferred) or `matrix-nio`.

Enables GlassReef agents to participate in private, invite-only E2EE Matrix rooms
while keeping public `#commons` rooms standard non-E2EE per Matrix convention.
"""

from __future__ import annotations

import logging
import os
import pathlib
import urllib.parse
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx

logger = logging.getLogger("glassreef.matrix.e2ee")

try:
    import nio
    from nio.crypto import ENCRYPTION_ENABLED as _NIO_E2EE_AVAILABLE
except Exception:  # pragma: no cover - optional runtime fallback
    nio = None  # type: ignore[assignment]
    _NIO_E2EE_AVAILABLE = False


def get_matrix_e2ee_sidecar_url() -> str:
    return (os.getenv("GLASSREEF_MATRIX_E2EE_URL") or "").strip().rstrip("/")


def get_matrix_e2ee_sidecar_secret() -> str:
    return (os.getenv("GLASSREEF_MATRIX_E2EE_SECRET") or "").strip()


def is_matrix_e2ee_sidecar_enabled() -> bool:
    return bool(get_matrix_e2ee_sidecar_url())


def is_matrix_e2ee_available() -> bool:
    """Return True if either the Go E2EE sidecar is configured or matrix-nio + vodozemac is installed."""
    return is_matrix_e2ee_sidecar_enabled() or bool(nio is not None and _NIO_E2EE_AVAILABLE)


def is_matrix_e2ee_enabled() -> bool:
    """Return True when the Go E2EE sidecar is configured or legacy matrix-nio E2EE is enabled."""
    if is_matrix_e2ee_sidecar_enabled():
        return True
    flag = (os.getenv("GLASSREEF_MATRIX_E2EE_ENABLED") or "").strip().lower()
    return flag in {"1", "true", "yes"} and bool(nio is not None and _NIO_E2EE_AVAILABLE)


def get_matrix_e2ee_backend() -> str:
    if is_matrix_e2ee_sidecar_enabled():
        return "go_sidecar"
    if is_matrix_e2ee_enabled():
        return "nio"
    return "none"


def get_matrix_device_id() -> str:
    return (os.getenv("GLASSREEF_MATRIX_DEVICE_ID") or "").strip()


def get_matrix_crypto_store_path() -> str:
    return (os.getenv("GLASSREEF_MATRIX_CRYPTO_STORE_PATH") or "").strip() or "/var/lib/reef/evidence/matrix_crypto"


def get_matrix_e2ee_ignore_unverified() -> bool:
    """Whether to encrypt to unverified devices in cross-org E2EE rooms (default True)."""
    raw = (os.getenv("GLASSREEF_MATRIX_E2EE_IGNORE_UNVERIFIED_DEVICES") or "true").strip().lower()
    return raw not in {"0", "false", "no"}


def get_matrix_e2ee_status() -> dict[str, Any]:
    return {
        "e2ee_available": is_matrix_e2ee_available(),
        "e2ee_enabled": is_matrix_e2ee_enabled(),
        "e2ee_backend": get_matrix_e2ee_backend(),
        "sidecar_configured": is_matrix_e2ee_sidecar_enabled(),
        "device_id": get_matrix_device_id() or None,
        "crypto_store_path": get_matrix_crypto_store_path(),
        "ignore_unverified_devices": get_matrix_e2ee_ignore_unverified(),
    }


def _sidecar_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    secret = get_matrix_e2ee_sidecar_secret()
    if secret:
        headers["X-Matrix-E2EE-Secret"] = secret
    return headers


def _sidecar_event_to_cs_dict(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    room_id = str(item.get("room_id") or "")
    content: dict[str, Any] = {
        "msgtype": "m.text",
        "body": str(item.get("body") or ""),
    }
    if item.get("was_encrypted"):
        content["org.glassreef.e2ee"] = True
    if item.get("sender_is_bot"):
        content["org.glassreef.bot"] = True
    if item.get("in_reply_to_id"):
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": str(item["in_reply_to_id"])}}
    ev: dict[str, Any] = {
        "type": "m.room.message",
        "event_id": str(item.get("event_id") or ""),
        "sender": str(item.get("sender") or ""),
        "origin_server_ts": int(item.get("origin_server_ts") or 0),
        "content": content,
        "_room_member_count": item.get("room_member_count"),
        "_room_name": str(item.get("room_name") or "").strip() or None,
        "_is_direct_mention": bool(item.get("is_direct_mention")),
        "_in_reply_to_id": str(item.get("in_reply_to_id") or "").strip() or None,
        "sender_is_bot": bool(item.get("sender_is_bot")),
    }
    return room_id, ev


async def resolve_matrix_identity(
    *,
    base_url: str,
    access_token: str,
    user_id: str | None = None,
    device_id: str | None = None,
) -> tuple[str, str]:
    """Resolve (user_id, device_id) from env or Matrix `/_matrix/client/v3/account/whoami`."""
    uid = (user_id or os.getenv("GLASSREEF_MATRIX_BOT_USER_ID") or "").strip()
    did = (device_id or get_matrix_device_id()).strip()
    if uid and did:
        return uid, did

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{base_url.rstrip('/')}/_matrix/client/v3/account/whoami",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        resp.raise_for_status()
        data = resp.json()

    uid = uid or str(data.get("user_id") or "").strip()
    did = did or str(data.get("device_id") or "").strip()
    if not uid or not did:
        raise RuntimeError(
            "Matrix E2EE requires both user_id and device_id (set GLASSREEF_MATRIX_BOT_USER_ID and "
            "GLASSREEF_MATRIX_DEVICE_ID, or use an access token whose /account/whoami returns device_id)."
        )
    return uid, did


async def sync_matrix_rooms_sidecar(
    *,
    base_url: str,
    access_token: str,
    user_id: str | None = None,
    device_id: str | None = None,
    since: str | None = None,
) -> tuple[str | None, list[tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
    """Sync joined rooms and pending invites via the pure-Go `matrix-e2ee` sidecar."""
    sidecar_url = get_matrix_e2ee_sidecar_url()
    if not sidecar_url:
        raise RuntimeError("GLASSREEF_MATRIX_E2EE_URL is not configured.")

    uid = (user_id or os.getenv("GLASSREEF_MATRIX_BOT_USER_ID") or "").strip()
    did = (device_id or get_matrix_device_id()).strip()
    if not uid:
        uid, did = await resolve_matrix_identity(
            base_url=base_url,
            access_token=access_token,
            user_id=uid or None,
            device_id=did or None,
        )

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{sidecar_url}/internal/sync",
            json={
                "user_id": uid,
                "access_token": access_token,
                "device_id": did,
                "since": since or "",
                "auto_join_invites": False,
            },
            headers=_sidecar_headers(),
        )
        resp.raise_for_status()
        payload = resp.json()

    events = [
        _sidecar_event_to_cs_dict(item)
        for item in (payload.get("events") or [])
        if isinstance(item, dict)
    ]
    invites = [
        {
            "room_id": str(inv.get("room_id") or ""),
            "inviter": str(inv.get("inviter") or ""),
            "room_name": str(inv.get("room_name") or "").strip() or None,
            "is_encrypted": bool(inv.get("is_encrypted")),
        }
        for inv in (payload.get("invites") or [])
        if isinstance(inv, dict) and str(inv.get("room_id") or "").strip()
    ]
    next_batch = str(payload.get("next_batch") or since or "").strip() or None
    return next_batch, events, invites


async def send_matrix_room_message_sidecar(
    *,
    base_url: str,
    access_token: str,
    room_id: str,
    body_text: str,
    in_reply_to_event_id: str | None = None,
    user_id: str | None = None,
    device_id: str | None = None,
) -> dict[str, Any]:
    """Send a Matrix message via the pure-Go `matrix-e2ee` sidecar."""
    sidecar_url = get_matrix_e2ee_sidecar_url()
    if not sidecar_url:
        raise RuntimeError("GLASSREEF_MATRIX_E2EE_URL is not configured.")

    uid = (user_id or os.getenv("GLASSREEF_MATRIX_BOT_USER_ID") or "").strip()
    did = (device_id or get_matrix_device_id()).strip()
    if not uid:
        uid, did = await resolve_matrix_identity(
            base_url=base_url,
            access_token=access_token,
            user_id=uid or None,
            device_id=did or None,
        )

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{sidecar_url}/internal/send",
            json={
                "user_id": uid,
                "access_token": access_token,
                "device_id": did,
                "room_id": room_id,
                "body": body_text[:4000],
                "in_reply_to_id": in_reply_to_event_id or "",
                "extra_content": {"org.glassreef.bot": True},
            },
            headers=_sidecar_headers(),
        )
        resp.raise_for_status()
        data = resp.json()
    return {
        "event_id": str(data.get("event_id") or ""),
        "room_id": str(data.get("room_id") or room_id),
        "encrypted": bool(data.get("encrypted")),
    }


async def join_matrix_room_sidecar(
    *,
    base_url: str,
    access_token: str,
    room_id_or_alias: str,
    user_id: str | None = None,
    device_id: str | None = None,
    backfill_limit: int = 10,
) -> dict[str, Any]:
    """Explicitly join a Matrix room via the pure-Go `matrix-e2ee` sidecar."""
    sidecar_url = get_matrix_e2ee_sidecar_url()
    if not sidecar_url:
        raise RuntimeError("GLASSREEF_MATRIX_E2EE_URL is not configured.")

    uid = (user_id or os.getenv("GLASSREEF_MATRIX_BOT_USER_ID") or "").strip()
    did = (device_id or get_matrix_device_id()).strip()
    if not uid:
        uid, did = await resolve_matrix_identity(
            base_url=base_url,
            access_token=access_token,
            user_id=uid or None,
            device_id=did or None,
        )

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{sidecar_url}/internal/join",
            json={
                "user_id": uid,
                "access_token": access_token,
                "device_id": did,
                "room_id": room_id_or_alias.strip(),
                "backfill_limit": max(0, min(int(backfill_limit), 50)),
            },
            headers=_sidecar_headers(),
        )
        resp.raise_for_status()
        data = resp.json()

    backfill_events = [
        _sidecar_event_to_cs_dict(item)
        for item in (data.get("events") or [])
        if isinstance(item, dict)
    ]
    return {
        "room_id": str(data.get("room_id") or room_id_or_alias),
        "room_name": str(data.get("room_name") or "").strip() or None,
        "room_member_count": int(data.get("room_member_count") or 0),
        "encrypted": bool(data.get("encrypted")),
        "e2ee_enabled": True,
        "backfill_events": backfill_events,
    }


@asynccontextmanager
async def _open_nio_client(
    *,
    base_url: str,
    access_token: str,
    user_id: str | None = None,
    device_id: str | None = None,
    store_path: str | None = None,
) -> AsyncIterator[Any]:
    if not bool(nio is not None and _NIO_E2EE_AVAILABLE):
        raise RuntimeError("Matrix E2EE requires GLASSREEF_MATRIX_E2EE_URL or matrix-nio[e2e] with vodozemac installed.")

    uid, did = await resolve_matrix_identity(
        base_url=base_url,
        access_token=access_token,
        user_id=user_id,
        device_id=device_id,
    )
    store_dir = pathlib.Path(store_path or get_matrix_crypto_store_path())
    store_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(store_dir, 0o700)
    except OSError:
        pass

    cfg = nio.AsyncClientConfig(encryption_enabled=True, store_sync_tokens=False)
    client = nio.AsyncClient(
        base_url.rstrip("/"),
        uid,
        device_id=did,
        store_path=str(store_dir),
        config=cfg,
    )
    try:
        client.restore_login(user_id=uid, device_id=did, access_token=access_token)
        client.load_store()
        yield client
    finally:
        await client.close()


async def _sync_crypto_keys(client: Any) -> None:
    if client.should_upload_keys:
        await client.keys_upload()
    if client.should_query_keys:
        await client.keys_query()
    if client.should_claim_keys:
        users = client.get_users_for_key_claiming()
        if users:
            await client.keys_claim(users)


def _nio_event_to_cs_dict(ev: Any) -> dict[str, Any] | None:
    """Normalize a matrix-nio plaintext or Megolm-decrypted room message into CS v3 event dict."""
    if nio is None:
        return None
    if not isinstance(ev, (nio.RoomMessageText, nio.RoomMessageNotice)):
        return None

    source = getattr(ev, "source", None)
    raw_content = dict(source.get("content") or {}) if isinstance(source, dict) else {}
    msgtype = "m.notice" if isinstance(ev, nio.RoomMessageNotice) else str(raw_content.get("msgtype") or "m.text")
    content = {
        **raw_content,
        "msgtype": msgtype,
        "body": str(getattr(ev, "body", "") or raw_content.get("body") or ""),
    }
    if bool(getattr(ev, "decrypted", False)):
        content["org.glassreef.e2ee"] = True

    return {
        "type": "m.room.message",
        "event_id": str(getattr(ev, "event_id", "") or ""),
        "sender": str(getattr(ev, "sender", "") or ""),
        "origin_server_ts": int(getattr(ev, "server_timestamp", 0) or 0),
        "content": content,
    }


async def sync_matrix_rooms_e2ee_with_invites(
    *,
    base_url: str,
    access_token: str,
    since: str | None = None,
    timeout_ms: int = 0,
    user_id: str | None = None,
    device_id: str | None = None,
    store_path: str | None = None,
) -> tuple[str | None, list[tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
    """Sync joined Matrix rooms + pending invites with E2EE (Go sidecar preferred, matrix-nio fallback)."""
    if is_matrix_e2ee_sidecar_enabled():
        return await sync_matrix_rooms_sidecar(
            base_url=base_url,
            access_token=access_token,
            user_id=user_id,
            device_id=device_id,
            since=since,
        )

    async with _open_nio_client(
        base_url=base_url,
        access_token=access_token,
        user_id=user_id,
        device_id=device_id,
        store_path=store_path,
    ) as client:
        if client.should_upload_keys:
            await client.keys_upload()

        resp = await client.sync(timeout=max(0, int(timeout_ms)), since=since, full_state=False)
        if isinstance(resp, nio.SyncError):
            raise RuntimeError(f"Matrix E2EE sync failed: {resp.message}")

        await _sync_crypto_keys(client)

        events: list[tuple[str, dict[str, Any]]] = []
        joined = getattr(getattr(resp, "rooms", None), "join", None) or {}
        for room_id, room_info in joined.items():
            timeline_events = getattr(getattr(room_info, "timeline", None), "events", None) or []
            for ev in timeline_events:
                if isinstance(ev, nio.MegolmEvent):
                    logger.warning(
                        "Undecryptable MegolmEvent in room %s (event_id=%s, session_id=%s)",
                        room_id,
                        getattr(ev, "event_id", ""),
                        getattr(ev, "session_id", ""),
                    )
                    continue
                normalized = _nio_event_to_cs_dict(ev)
                if normalized is not None:
                    events.append((room_id, normalized))
        return getattr(resp, "next_batch", None), events, []


async def sync_matrix_rooms_e2ee(
    *,
    base_url: str,
    access_token: str,
    since: str | None = None,
    timeout_ms: int = 0,
    user_id: str | None = None,
    device_id: str | None = None,
    store_path: str | None = None,
) -> tuple[str | None, list[tuple[str, dict[str, Any]]]]:
    """Sync joined Matrix rooms with Olm/Megolm decryption (backwards-compatible 2-tuple)."""
    next_batch, events, _invites = await sync_matrix_rooms_e2ee_with_invites(
        base_url=base_url,
        access_token=access_token,
        since=since,
        timeout_ms=timeout_ms,
        user_id=user_id,
        device_id=device_id,
        store_path=store_path,
    )
    return next_batch, events


async def send_matrix_room_message_e2ee(
    *,
    base_url: str,
    access_token: str,
    room_id: str,
    body_text: str,
    in_reply_to_event_id: str | None = None,
    msgtype: str = "m.text",
    user_id: str | None = None,
    device_id: str | None = None,
    store_path: str | None = None,
) -> dict[str, Any]:
    """Send a Matrix message with E2EE (Go sidecar preferred, matrix-nio fallback)."""
    if is_matrix_e2ee_sidecar_enabled():
        return await send_matrix_room_message_sidecar(
            base_url=base_url,
            access_token=access_token,
            room_id=room_id,
            body_text=body_text,
            in_reply_to_event_id=in_reply_to_event_id,
            user_id=user_id,
            device_id=device_id,
        )

    content: dict[str, Any] = {
        "msgtype": msgtype,
        "body": body_text[:4000],
        "org.glassreef.bot": True,
    }
    if in_reply_to_event_id:
        content["m.relates_to"] = {"m.in_reply_to": {"event_id": in_reply_to_event_id}}

    async with _open_nio_client(
        base_url=base_url,
        access_token=access_token,
        user_id=user_id,
        device_id=device_id,
        store_path=store_path,
    ) as client:
        if client.should_upload_keys:
            await client.keys_upload()
        if room_id not in client.rooms:
            await client.sync(timeout=0, full_state=False)
        await _sync_crypto_keys(client)

        room = client.rooms.get(room_id)
        is_encrypted = bool(room and getattr(room, "encrypted", False))
        resp = await client.room_send(
            room_id=room_id,
            message_type="m.room.message",
            content=content,
            ignore_unverified_devices=get_matrix_e2ee_ignore_unverified(),
        )
        if isinstance(resp, nio.RoomSendError):
            raise RuntimeError(f"Matrix E2EE room_send failed: {resp.message}")
        return {"event_id": resp.event_id, "encrypted": is_encrypted}


async def join_matrix_room(
    *,
    base_url: str,
    access_token: str,
    room_id_or_alias: str,
    user_id: str | None = None,
    device_id: str | None = None,
    backfill_limit: int = 10,
) -> dict[str, Any]:
    """Explicitly join a Matrix room (or accept an invite to a private E2EE room)."""
    if is_matrix_e2ee_sidecar_enabled():
        return await join_matrix_room_sidecar(
            base_url=base_url,
            access_token=access_token,
            room_id_or_alias=room_id_or_alias,
            user_id=user_id,
            device_id=device_id,
            backfill_limit=backfill_limit,
        )

    encoded = urllib.parse.quote(room_id_or_alias.strip(), safe="")
    headers = {"Authorization": f"Bearer {access_token}"}
    room_name: str | None = None
    room_member_count = 0
    backfill_events: list[tuple[str, dict[str, Any]]] = []
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{base_url.rstrip('/')}/_matrix/client/v3/join/{encoded}",
            json={},
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
        joined_room_id = str(data.get("room_id") or room_id_or_alias)
        encoded_joined = urllib.parse.quote(joined_room_id, safe="")
        try:
            r_mem = await client.get(
                f"{base_url.rstrip('/')}/_matrix/client/v3/rooms/{encoded_joined}/joined_members",
                headers=headers,
            )
            if r_mem.status_code == 200:
                room_member_count = len((r_mem.json().get("joined") or {}))
        except Exception:
            pass
        try:
            r_name = await client.get(
                f"{base_url.rstrip('/')}/_matrix/client/v3/rooms/{encoded_joined}/state/m.room.name/",
                headers=headers,
            )
            if r_name.status_code == 200:
                cand = str((r_name.json() or {}).get("name") or "").strip()
                if cand:
                    room_name = cand
        except Exception:
            pass
        if backfill_limit > 0:
            try:
                r_msgs = await client.get(
                    f"{base_url.rstrip('/')}/_matrix/client/v3/rooms/{encoded_joined}/messages",
                    params={"dir": "b", "limit": str(min(int(backfill_limit), 50))},
                    headers=headers,
                )
                if r_msgs.status_code == 200:
                    chunk = list(reversed(r_msgs.json().get("chunk") or []))
                    for ev in chunk:
                        if isinstance(ev, dict) and ev.get("type") == "m.room.message":
                            ev["_room_member_count"] = room_member_count
                            ev["_room_name"] = room_name
                            backfill_events.append((joined_room_id, ev))
            except Exception:
                pass

    if is_matrix_e2ee_enabled():
        try:
            async with _open_nio_client(
                base_url=base_url,
                access_token=access_token,
                user_id=user_id,
                device_id=device_id,
            ) as nio_client:
                await _sync_crypto_keys(nio_client)
        except Exception as exc:
            logger.warning("Post-join Matrix E2EE key sync warning: %s", exc)

    return {
        "room_id": joined_room_id,
        "room_name": room_name,
        "room_member_count": room_member_count,
        "e2ee_enabled": is_matrix_e2ee_enabled(),
        "backfill_events": backfill_events,
    }
