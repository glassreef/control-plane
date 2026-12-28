"""Matrix Commons E2EE (Olm/Megolm via matrix-nio + Rust vodozemac) support.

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


def is_matrix_e2ee_available() -> bool:
    """Return True if matrix-nio + Rust vodozemac E2EE bindings are installed."""
    return bool(nio is not None and _NIO_E2EE_AVAILABLE)


def is_matrix_e2ee_enabled() -> bool:
    """Return True when E2EE is explicitly enabled via env and vodozemac is available."""
    flag = (os.getenv("GLASSREEF_MATRIX_E2EE_ENABLED") or "").strip().lower()
    return flag in {"1", "true", "yes"} and is_matrix_e2ee_available()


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
        "device_id": get_matrix_device_id() or None,
        "crypto_store_path": get_matrix_crypto_store_path(),
        "ignore_unverified_devices": get_matrix_e2ee_ignore_unverified(),
    }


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


@asynccontextmanager
async def _open_nio_client(
    *,
    base_url: str,
    access_token: str,
    user_id: str | None = None,
    device_id: str | None = None,
    store_path: str | None = None,
) -> AsyncIterator[Any]:
    if not is_matrix_e2ee_available():
        raise RuntimeError("Matrix E2EE requires matrix-nio[e2e] with vodozemac installed.")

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


async def sync_matrix_rooms_e2ee(
    *,
    base_url: str,
    access_token: str,
    since: str | None = None,
    timeout_ms: int = 0,
    store_path: str | None = None,
) -> tuple[str | None, list[tuple[str, dict[str, Any]]]]:
    """Sync joined Matrix rooms with Olm/Megolm decryption via matrix-nio + vodozemac."""
    async with _open_nio_client(
        base_url=base_url,
        access_token=access_token,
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
        return getattr(resp, "next_batch", None), events


async def send_matrix_room_message_e2ee(
    *,
    base_url: str,
    access_token: str,
    room_id: str,
    body_text: str,
    in_reply_to_event_id: str | None = None,
    msgtype: str = "m.text",
    store_path: str | None = None,
) -> dict[str, Any]:
    """Send a Matrix message via matrix-nio (auto-encrypts E2EE rooms, keeps public rooms plaintext)."""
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
) -> dict[str, Any]:
    """Explicitly join a Matrix room (or accept an invite to a private E2EE room)."""
    encoded = urllib.parse.quote(room_id_or_alias.strip(), safe="")
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{base_url.rstrip('/')}/_matrix/client/v3/join/{encoded}",
            json={},
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()

    if is_matrix_e2ee_enabled():
        try:
            async with _open_nio_client(base_url=base_url, access_token=access_token) as nio_client:
                await _sync_crypto_keys(nio_client)
        except Exception as exc:
            logger.warning("Post-join Matrix E2EE key sync warning: %s", exc)

    return {"room_id": data.get("room_id") or room_id_or_alias, "e2ee_enabled": is_matrix_e2ee_enabled()}
