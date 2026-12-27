"""Tests for Cross-Server Tier-2 Peering (`invites/redeem`) and Federated War Rooms."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import federation
import main
from state_store import store


@pytest.fixture(autouse=True)
def _isolated_fed_env(monkeypatch, tmp_path):
    for key in ("DATABASE_URL", "GLASSREEF_OIDC_ISSUER", "GLASSREEF_VAULT_MASTER_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(store, "_local_path", tmp_path / "state.json")
    federation._MEM_INVITES.clear()
    federation._MEM_PEERS.clear()
    yield
    federation._MEM_INVITES.clear()
    federation._MEM_PEERS.clear()


def test_cross_server_invite_redeem_and_federated_war_room():
    client = TestClient(main.app)

    # 1. Reef A mints a peering invite (returns both local token & self-describing remote_invite_token)
    r_inv = client.post(
        "/api/federation/invites",
        json={"name": "Reef A"},
        headers={"X-GlassReef-Tenant-Id": "reef-a"},
    )
    assert r_inv.status_code == 200
    inv = r_inv.json()
    assert inv["invite_token"].startswith("reefpeer_")
    assert inv["remote_invite_token"].startswith("reefpeer_remote.")
    decoded = federation.decode_remote_invite_token(inv["remote_invite_token"])
    assert decoded is not None and decoded[1] == inv["invite_token"]

    # 2. Remote Reef B redeems the one-time invite on Reef A
    r_redeem = client.post(
        "/api/federation/invites/redeem",
        json={
            "invite_token": inv["invite_token"],
            "peer_tenant_id": "reef-default",
            "peer_name": "Reef B (K8s)",
            "peer_url": "https://reef-b.example.org",
        },
    )
    assert r_redeem.status_code == 200
    redeemed = r_redeem.json()
    secret = redeemed["webhook_secret"]
    peer_key = redeemed["assigned_peer_key"]
    assert peer_key == "reef-default@reef-b.example.org"
    assert secret.startswith("whsec_")

    # Re-redeeming the same one-time token fails with 400
    r_replay = client.post(
        "/api/federation/invites/redeem",
        json={
            "invite_token": inv["invite_token"],
            "peer_tenant_id": "reef-default",
            "peer_name": "Reef C",
            "peer_url": "https://reef-c.example.org",
        },
    )
    assert r_replay.status_code == 400

    # 3. Reef B sends an HMAC-SHA256 signed Federated War Room message to Reef A
    body_bytes = json.dumps(
        {"sender": "@architect@reef-b", "text": "Hello from Reef B War Room!", "room_name": "Joint Ops"},
        separators=(",", ":"),
    ).encode("utf-8")
    ts_str, sig_str = federation.sign_webhook_payload(secret, body_bytes)

    r_msg = client.post(
        "/api/federation/rooms/reef-a/joint-ops/messages",
        content=body_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Peer": peer_key,
            "X-Webhook-Timestamp": ts_str,
            "X-Webhook-Signature": sig_str,
        },
    )
    assert r_msg.status_code == 200
    assert r_msg.json()["message"]["source"] == "federated_peer"
    assert r_msg.json()["message"]["content"] == "Hello from Reef B War Room!"

    # Verify message landed in Reef A's room state
    st = store.load(tenant_id="reef-a")
    room = next(r for r in st["rooms"] if r.get("id") == "joint-ops")
    assert len(room["messages"]) == 1
    assert len(st["room_events"]["joint-ops"]) == 1

    # 4. Revoking the peer immediately blocks further Federated War Room messages with 403
    peer_id = redeemed["peer"]["peer_id"]
    r_rev = client.delete(
        f"/api/federation/peers/{peer_id}",
        headers={"X-GlassReef-Tenant-Id": "reef-a"},
    )
    assert r_rev.status_code == 200

    r_blocked = client.post(
        "/api/federation/rooms/reef-a/joint-ops/messages",
        content=body_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Webhook-Peer": peer_key,
            "X-Webhook-Timestamp": ts_str,
            "X-Webhook-Signature": sig_str,
        },
    )
    assert r_blocked.status_code == 403
