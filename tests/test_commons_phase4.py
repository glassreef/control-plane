"""Tests for Reef Commons Phase 4: read-only GoToSocial health, inert internal flags API, and human-signed operator proposals."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from dmz.adapters import activitypub
from routers import commons_routes


@pytest.fixture(autouse=True)
def _clean_commons_env(monkeypatch):
    monkeypatch.delenv("GLASSREEF_COMMONS_URL", raising=False)
    yield


@pytest.mark.asyncio
async def test_observe_commons_instance_health_read_only(monkeypatch):
    fake_resp = httpx.Response(
        200,
        json={
            "uri": "commons.glassreef.net",
            "title": "GlassReef Commons",
            "version": "0.19.1",
            "registrations": False,
            "approval_required": True,
            "stats": {"user_count": 4, "status_count": 19, "domain_count": 12},
        },
        request=httpx.Request("GET", "https://commons.glassreef.net/api/v1/instance"),
    )
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.get = AsyncMock(return_value=fake_resp)
    monkeypatch.setattr(activitypub.httpx, "AsyncClient", lambda **_kw: mock_client)

    snap = await activitypub.observe_commons_instance_health(base_url="https://commons.glassreef.net")
    assert snap["ok"] is True
    assert snap["version"] == "0.19.1"
    assert snap["stats"] == {"user_count": 4, "status_count": 19, "domain_count": 12}
    assert snap["registrations"] is False


def test_commons_health_endpoint_unconfigured_and_configured(monkeypatch):
    client = TestClient(main.app)
    r0 = client.get("/api/commons/health")
    assert r0.status_code == 200
    assert r0.json()["configured"] is False

    monkeypatch.setenv("GLASSREEF_COMMONS_URL", "https://commons.glassreef.net")
    monkeypatch.setattr(
        commons_routes,
        "observe_commons_instance_health",
        AsyncMock(
            return_value={
                "ok": True,
                "base_url": "https://commons.glassreef.net",
                "uri": "commons.glassreef.net",
                "title": "GlassReef Commons",
                "version": "0.19.1",
                "registrations": False,
                "approval_required": True,
                "stats": {"user_count": 4, "status_count": 20, "domain_count": 15},
                "observed_at": "2026-12-27T00:00:00+00:00",
                "error": None,
            }
        ),
    )
    r1 = client.get("/api/commons/health")
    assert r1.status_code == 200
    assert r1.json()["ok"] is True
    assert r1.json()["version"] == "0.19.1"


def test_commons_inert_internal_flags_api_enforces_invariant(monkeypatch):
    tenant_id = f"tenant-c4-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(commons_routes, "_request_tenant_id", lambda _r: tenant_id)
    client = TestClient(main.app)

    # 1. Valid inert internal flag succeeds
    r_ok = client.post(
        "/api/commons/flags",
        json={"target_id": "cdraft-1234", "reason": "Possible coordinated bot mention; gather evidence"},
    )
    assert r_ok.status_code == 200
    flag = r_ok.json()["flag"]
    assert flag["inert_metadata"] is True
    assert flag["affects_distribution"] is False

    # 2. Attempting to smuggle a protected distribution field mutation is deterministically blocked (400)
    r_blocked = client.post(
        "/api/commons/flags",
        json={
            "target_id": "cdraft-1234",
            "reason": "Hide this post",
            "mutated_distribution_fields": {"visibility": "private"},
        },
    )
    assert r_blocked.status_code == 400
    assert "inert metadata" in r_blocked.json()["detail"].lower()

    # 3. Listing returns the valid flag
    r_list = client.get("/api/commons/flags")
    assert r_list.status_code == 200
    assert r_list.json()["total"] == 1
    assert r_list.json()["flags"][0]["flag_id"] == flag["flag_id"]


def test_commons_staged_operator_proposals_require_human_signoff(monkeypatch):
    tenant_id = f"tenant-p4-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(commons_routes, "_request_tenant_id", lambda _r: tenant_id)
    monkeypatch.setattr(commons_routes, "_require_tenant_admin", lambda _r: None)
    client = TestClient(main.app)

    # Invalid category rejected
    r_bad = client.post(
        "/api/commons/proposals",
        json={"category": "delete_database", "target": "pg", "summary": "nope"},
    )
    assert r_bad.status_code == 400

    # Stage a valid domain_block proposal
    r_create = client.post(
        "/api/commons/proposals",
        json={
            "category": "domain_block",
            "target": "spam.example.invalid",
            "summary": "Repeated automated spam mentions exceeding rate limit",
            "evidence": "14 spam mentions in 10m across 3 accounts",
        },
    )
    assert r_create.status_code == 200
    prop = r_create.json()["proposal"]
    assert prop["status"] == "pending_human_signoff"
    assert prop["human_approval_id"] is None

    # List pending proposals
    r_list = client.get("/api/commons/proposals?status=pending_human_signoff")
    assert r_list.status_code == 200
    assert r_list.json()["total"] == 1

    # Human approves -> stamps human_approval_id and marks approved
    r_approve = client.post(
        f"/api/commons/proposals/{prop['id']}/approve",
        json={"note": "Verified spam logs; approved domain block"},
    )
    assert r_approve.status_code == 200
    approved = r_approve.json()["proposal"]
    assert approved["status"] == "approved"
    assert approved["human_approval_id"].startswith("happr-")
    assert approved["decision_note"] == "Verified spam logs; approved domain block"

    # Re-approving returns 409
    r_dup = client.post(f"/api/commons/proposals/{prop['id']}/approve", json={})
    assert r_dup.status_code == 409

    # Stage a second proposal and reject it
    r_create2 = client.post(
        "/api/commons/proposals",
        json={
            "category": "config_change",
            "target": "GTS_ACCOUNTS_REGISTRATION_OPEN",
            "summary": "Keep registrations closed",
        },
    )
    prop2 = r_create2.json()["proposal"]
    r_rej = client.post(f"/api/commons/proposals/{prop2['id']}/reject", json={"note": "Already closed"})
    assert r_rej.status_code == 200
    assert r_rej.json()["proposal"]["status"] == "rejected"
