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
