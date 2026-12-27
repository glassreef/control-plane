"""Regression tests for WebSocket `session.create` vs `session.resume`."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main
from state_store import store


def _connect_ws(client: TestClient, tenant_id: str = "tenant-sessions"):
    ticket = main._mint_ws_ticket(tenant_id, "tester@example.com")
    return client.websocket_connect(f"/api/ws?ticket={ticket}")


def test_session_create_mints_unique_sessions_for_new_chat(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(store, "_local_path", tmp_path / "state.json")

    client = TestClient(main.app)
    with _connect_ws(client) as ws:
        ready = ws.receive_json()
        assert ready["method"] == "gateway.ready"

        # Create first untitled ("New Chat") session
        ws.send_json(
            {
                "jsonrpc": "2.0",
                "id": "req-1",
                "method": "session.create",
                "params": {"profile": "reef", "source": "gui"},
            }
        )
        res1 = ws.receive_json()
        assert res1["id"] == "req-1"
        sid1 = res1["result"]["session_id"]
        assert sid1 != "reef-main"
        assert sid1.startswith("reef-")
        assert res1["result"]["title"] == "New Chat"

        # Create second untitled ("New Chat") session — must mint a brand-new ID
        ws.send_json(
            {
                "jsonrpc": "2.0",
                "id": "req-2",
                "method": "session.create",
                "params": {"profile": "reef", "source": "gui"},
            }
        )
        res2 = ws.receive_json()
        assert res2["id"] == "req-2"
        sid2 = res2["result"]["session_id"]
        assert sid2 != "reef-main"
        assert sid2 != sid1
        assert res2["result"]["title"] == "New Chat"

        # Titled session.create performs lookup-or-create for non-default titles
        ws.send_json(
            {
                "jsonrpc": "2.0",
                "id": "req-3",
                "method": "session.create",
                "params": {"profile": "reef", "source": "gui", "title": "Card: REEF-10"},
            }
        )
        res3 = ws.receive_json()
        sid3 = res3["result"]["session_id"]
        assert sid3 not in {"reef-main", sid1, sid2}
        assert res3["result"]["title"] == "Card: REEF-10"

        ws.send_json(
            {
                "jsonrpc": "2.0",
                "id": "req-4",
                "method": "session.create",
                "params": {"profile": "reef", "source": "gui", "title": "Card: REEF-10"},
            }
        )
        res4 = ws.receive_json()
        assert res4["result"]["session_id"] == sid3

        # session.resume still resumes an explicit session_id or defaults to <profile>-main
        ws.send_json(
            {
                "jsonrpc": "2.0",
                "id": "req-5",
                "method": "session.resume",
                "params": {"profile": "reef", "session_id": sid2},
            }
        )
        res5 = ws.receive_json()
        assert res5["result"]["session_id"] == sid2

        ws.send_json(
            {
                "jsonrpc": "2.0",
                "id": "req-6",
                "method": "session.resume",
                "params": {"profile": "reef"},
            }
        )
        res6 = ws.receive_json()
        assert res6["result"]["session_id"] == "reef-main"


def test_session_patch_archive_and_delete(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(store, "_local_path", tmp_path / "state.json")

    client = TestClient(main.app)
    with _connect_ws(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "jsonrpc": "2.0",
                "id": "c1",
                "method": "session.create",
                "params": {"profile": "reef", "source": "gui"},
            }
        )
        sid = ws.receive_json()["result"]["session_id"]

    # Rename, pin, archive
    r_patch = client.patch(
        f"/api/sessions/{sid}",
        json={"title": "Renamed Chat", "pinned": True, "archived": True, "expected_revision": 1},
    )
    assert r_patch.status_code == 200
    body = r_patch.json()
    assert body["title"] == "Renamed Chat"
    assert body["pinned"] is True
    assert body["archived"] is True
    assert body["revision"] == 2

    # Stale revision returns 409 with latest revision
    r_conflict = client.patch(
        f"/api/sessions/{sid}",
        json={"archived": False, "expected_revision": 1},
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["revision"] == 2

    # GET /api/sessions respects archived filter and returns metadata
    active_list = client.get("/api/sessions?archived=exclude").json()["sessions"]
    assert all(s["session_id"] != sid for s in active_list)
    all_list = client.get("/api/sessions?archived=include").json()["sessions"]
    matched = [s for s in all_list if s["session_id"] == sid]
    assert len(matched) == 1
    assert matched[0]["archived"] is True
    assert matched[0]["pinned"] is True
    assert matched[0]["revision"] == 2

    # Restore (unarchive) with latest revision
    r_restore = client.patch(
        f"/api/sessions/{sid}",
        json={"archived": False, "expected_revision": 2},
    )
    assert r_restore.status_code == 200
    assert r_restore.json()["archived"] is False
    assert r_restore.json()["revision"] == 3

    # Delete with stale revision -> 409, then with current revision -> 200
    r_del_conflict = client.delete(f"/api/sessions/{sid}?expected_revision=2")
    assert r_del_conflict.status_code == 409
    assert r_del_conflict.json()["revision"] == 3

    r_del = client.delete(f"/api/sessions/{sid}?expected_revision=3")
    assert r_del.status_code == 200
    del_body = r_del.json()
    assert del_body["deleted"] is True
    assert del_body["soft_deleted"] is True
    assert del_body["deleted_at"] is not None

    # Soft-deleted session is hidden from normal list & search, but retained for compliance
    normal_list = client.get("/api/sessions?archived=include").json()["sessions"]
    assert all(s["session_id"] != sid for s in normal_list)

    compliance_list = client.get("/api/sessions?archived=include&include_deleted=true").json()["sessions"]
    retained = [s for s in compliance_list if s["session_id"] == sid]
    assert len(retained) == 1
    assert retained[0]["deleted"] is True
    assert retained[0]["deleted_at"] == del_body["deleted_at"]

    # Patching a soft-deleted session returns 404
    assert client.patch(f"/api/sessions/{sid}", json={"title": "Nope"}).status_code == 404

    # Idempotent delete on already soft-deleted session
    r_del_again = client.delete(f"/api/sessions/{sid}")
    assert r_del_again.status_code == 200
    assert r_del_again.json()["deleted"] is True
    assert r_del_again.json()["soft_deleted"] is True

