"""Tests for Matrix Commons Phase 4 E2EE (matrix-nio + Rust vodozemac) support."""

from __future__ import annotations

import stat
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import httpx
import nio
import pytest
from fastapi.testclient import TestClient

import main
import matrix_bridge
from dmz.adapters import matrix as matrix_adapter
from dmz.adapters import matrix_e2ee


@pytest.fixture(autouse=True)
def _clean_matrix_e2ee_env(monkeypatch):
    for k in (
        "GLASSREEF_MATRIX_URL",
        "GLASSREEF_MATRIX_TOKEN",
        "GLASSREEF_MATRIX_BOT_USER_ID",
        "GLASSREEF_MATRIX_E2EE_ENABLED",
        "GLASSREEF_MATRIX_DEVICE_ID",
        "GLASSREEF_MATRIX_CRYPTO_STORE_PATH",
        "GLASSREEF_MATRIX_E2EE_IGNORE_UNVERIFIED_DEVICES",
    ):
        monkeypatch.delenv(k, raising=False)
    yield


def test_e2ee_available_and_default_disabled():
    assert matrix_e2ee.is_matrix_e2ee_available() is True
    assert matrix_e2ee.is_matrix_e2ee_enabled() is False
    status = matrix_e2ee.get_matrix_e2ee_status()
    assert status["e2ee_available"] is True
    assert status["e2ee_enabled"] is False
    assert status["ignore_unverified_devices"] is True


@pytest.mark.asyncio
async def test_open_nio_client_persists_real_vodozemac_crypto_store(tmp_path):
    """Verify real Olm/Megolm vodozemac keys are generated and persisted across restarts."""
    store_dir = tmp_path / "matrix_crypto"
    async with matrix_e2ee._open_nio_client(
        base_url="https://matrix.example.org",
        access_token="syt_test_token",
        user_id="@chief_of_staff:matrix.example.org",
        device_id="GLASSREEFDEV1",
        store_path=str(store_dir),
    ) as client1:
        assert client1.olm is not None
        ed25519_1 = client1.olm.account.identity_keys["ed25519"]
        curve25519_1 = client1.olm.account.identity_keys["curve25519"]
        assert len(ed25519_1) > 20
        assert len(curve25519_1) > 20
        assert (stat.S_IMODE(store_dir.stat().st_mode) & 0o077) == 0

    # Re-open the persisted store and confirm identical device identity keys
    async with matrix_e2ee._open_nio_client(
        base_url="https://matrix.example.org",
        access_token="syt_test_token",
        user_id="@chief_of_staff:matrix.example.org",
        device_id="GLASSREEFDEV1",
        store_path=str(store_dir),
    ) as client2:
        assert client2.olm is not None
        assert client2.olm.account.identity_keys["ed25519"] == ed25519_1
        assert client2.olm.account.identity_keys["curve25519"] == curve25519_1


@pytest.mark.asyncio
async def test_resolve_matrix_identity_via_whoami_and_fail_closed(monkeypatch):
    mock_resp = httpx.Response(
        200,
        json={"user_id": "@chief_of_staff:matrix.example.org", "device_id": "DEV_WHOAMI_1"},
        request=httpx.Request("GET", "https://matrix.example.org/_matrix/client/v3/account/whoami"),
    )
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.get = AsyncMock(return_value=mock_resp)
    monkeypatch.setattr(matrix_e2ee.httpx, "AsyncClient", lambda **_kw: mock_client)

    uid, did = await matrix_e2ee.resolve_matrix_identity(
        base_url="https://matrix.example.org",
        access_token="syt_tok",
    )
    assert uid == "@chief_of_staff:matrix.example.org"
    assert did == "DEV_WHOAMI_1"

    # Fail closed if whoami omits device_id
    bad_resp = httpx.Response(
        200,
        json={"user_id": "@chief_of_staff:matrix.example.org"},
        request=httpx.Request("GET", "https://matrix.example.org/_matrix/client/v3/account/whoami"),
    )
    mock_client.__aenter__.return_value.get = AsyncMock(return_value=bad_resp)
    with pytest.raises(RuntimeError, match="device_id"):
        await matrix_e2ee.resolve_matrix_identity(
            base_url="https://matrix.example.org",
            access_token="syt_tok",
        )


def test_decrypted_megolm_event_normalizes_and_quarantines_in_dmz(monkeypatch):
    import uuid

    monkeypatch.setenv("GLASSREEF_MATRIX_BOT_USER_ID", "@chief_of_staff:matrix.example.org")
    tenant_id = f"tenant-e2ee-{uuid.uuid4().hex[:8]}"
    ev = nio.RoomMessageText(
        source={
            "type": "m.room.message",
            "event_id": "$enc_evt_1",
            "sender": "@alice:partner.org",
            "origin_server_ts": 1735340000000,
            "content": {"msgtype": "m.text", "body": "Private cross-org roadmap question"},
        },
        body="Private cross-org roadmap question",
        formatted_body=None,
        format=None,
    )
    ev.decrypted = True

    cs_dict = matrix_e2ee._nio_event_to_cs_dict(ev)
    assert cs_dict is not None
    assert cs_dict["content"]["org.glassreef.e2ee"] is True
    assert cs_dict["sender"] == "@alice:partner.org"

    res = matrix_bridge.ingest_matrix_event(
        tenant_id,
        "!private_room:partner.org",
        cs_dict,
    )
    assert res["action"] == "quarantined_and_drafted"
    assert res["draft"]["e2ee"] is True
    assert res["draft"]["status"] == "pending_approval"

    from state_store import store

    state = store.load(tenant_id=tenant_id)
    found_cards = []
    for board in (state.get("boards") or {}).values():
        if isinstance(board, dict):
            found_cards.extend(board.get("tasks") or [])
    card = next((c for c in found_cards if isinstance(c, dict) and c.get("id") == res["card_id"]), None)
    assert card is not None
    assert "E2EE Megolm" in str(card.get("body") or "")


@pytest.mark.asyncio
async def test_sync_and_send_delegate_to_e2ee_when_enabled(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MATRIX_E2EE_ENABLED", "true")

    fake_sync = AsyncMock(return_value=("s_next_42", [("!priv:partner.org", {"type": "m.room.message"})]))
    fake_send = AsyncMock(return_value={"event_id": "$sent_e2ee_1", "encrypted": True})
    monkeypatch.setattr(matrix_adapter, "sync_matrix_rooms_e2ee", fake_sync)
    monkeypatch.setattr(matrix_adapter, "send_matrix_room_message_e2ee", fake_send)

    next_batch, events = await matrix_adapter.sync_matrix_rooms(
        base_url="https://matrix.example.org",
        access_token="syt_tok",
        since="s_prev",
    )
    assert next_batch == "s_next_42"
    assert len(events) == 1
    fake_sync.assert_awaited_once()

    sent = await matrix_adapter.send_matrix_room_message(
        base_url="https://matrix.example.org",
        access_token="syt_tok",
        room_id="!priv:partner.org",
        body_text="Approved reply",
    )
    assert sent == {"event_id": "$sent_e2ee_1", "encrypted": True}
    fake_send.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_matrix_room_message_e2ee_distinguishes_encrypted_vs_public_rooms(monkeypatch):
    fake_client = MagicMock()
    fake_client.should_upload_keys = False
    fake_client.should_query_keys = False
    fake_client.should_claim_keys = False
    fake_client.rooms = {
        "!priv:partner.org": MagicMock(encrypted=True),
        "!pub:matrix.example.org": MagicMock(encrypted=False),
    }
    fake_client.room_send = AsyncMock(
        return_value=nio.RoomSendResponse(event_id="$ev_1", room_id="!priv:partner.org")
    )

    @asynccontextmanager
    async def _fake_open(**_kw):
        yield fake_client

    monkeypatch.setattr(matrix_e2ee, "_open_nio_client", _fake_open)

    r_enc = await matrix_e2ee.send_matrix_room_message_e2ee(
        base_url="https://matrix.example.org",
        access_token="syt_tok",
        room_id="!priv:partner.org",
        body_text="Secret update",
    )
    assert r_enc == {"event_id": "$ev_1", "encrypted": True}

    r_pub = await matrix_e2ee.send_matrix_room_message_e2ee(
        base_url="https://matrix.example.org",
        access_token="syt_tok",
        room_id="!pub:matrix.example.org",
        body_text="Public hello",
    )
    assert r_pub == {"event_id": "$ev_1", "encrypted": False}


def test_matrix_status_and_join_room_routes(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MATRIX_URL", "https://matrix.example.org")
    monkeypatch.setenv("GLASSREEF_MATRIX_TOKEN", "syt_tok")
    monkeypatch.setenv("GLASSREEF_MATRIX_E2EE_ENABLED", "true")
    monkeypatch.setenv("GLASSREEF_MATRIX_DEVICE_ID", "DEV_ROUTE_1")

    client = TestClient(main.app)

    import routers.matrix_routes as matrix_routes

    # Status exposes E2EE fields
    st = client.get("/api/matrix/status")
    assert st.status_code == 200
    body = st.json()
    assert body["e2ee_available"] is True
    assert body["e2ee_enabled"] is True
    assert body["device_id"] == "DEV_ROUTE_1"

    # Non-admin blocked from joining private rooms when RBAC rejects
    from fastapi import HTTPException

    def _deny_non_admin(_req):
        raise HTTPException(status_code=403, detail="admin required")

    monkeypatch.setattr(matrix_routes, "_require_tenant_admin", _deny_non_admin)
    denied = client.post("/api/matrix/rooms/join", json={"room_id": "!priv:partner.org"})
    assert denied.status_code == 403

    # Admin allowed to join room
    monkeypatch.setattr(matrix_routes, "_require_tenant_admin", lambda _req: None)
    monkeypatch.setattr(
        matrix_routes,
        "join_matrix_room",
        AsyncMock(return_value={"room_id": "!priv:partner.org", "e2ee_enabled": True}),
    )
    ok = client.post("/api/matrix/rooms/join", json={"room_id": "!priv:partner.org"})
    assert ok.status_code == 200
    assert ok.json()["joined"] == {"room_id": "!priv:partner.org", "e2ee_enabled": True}
