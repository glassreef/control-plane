"""Regression tests for second-pass review items R1-R7 and N2-N3."""

from __future__ import annotations

import asyncio
import ipaddress
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import auth
import db
import langgraph_engine as eng
import main
import mcp_oauth_client as mcp_cli


def test_r1_member_blocked_on_cron_connectors_sandbox_curator_memory(monkeypatch):
    """R1: Standard member role cannot mutate crons, connectors, remote MCP, sandbox, curator, or memory."""
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.example.com/realms/glassreef")
    member_ctx = auth.AuthContext(
        user_id="u-member",
        tenant_id="tenant-r1",
        roles=("member",),
        authenticated=True,
        subject="u-member",
    )
    monkeypatch.setattr(auth, "resolve_request_auth", lambda req: member_ctx)
    monkeypatch.setattr(main, "resolve_request_auth", lambda req: member_ctx)

    client = TestClient(main.app)
    routes = [
        ("POST", "/api/cron/jobs", {"name": "t", "schedule": "0 9 * * *", "prompt": "hi"}),
        ("PUT", "/api/cron/jobs/cron-1", {"name": "t2"}),
        ("POST", "/api/cron/jobs/cron-1/pause", None),
        ("POST", "/api/cron/jobs/cron-1/resume", None),
        ("DELETE", "/api/cron/jobs/cron-1", None),
        ("POST", "/api/cron/jobs/cron-1/trigger", None),
        ("POST", "/api/curator/pause", None),
        ("POST", "/api/curator/run", None),
        ("POST", "/api/memory", {"content": "secret"}),
        ("POST", "/api/connectors/github/credentials", {"token": "ghp_x"}),
        ("POST", "/api/mcp/remote", {"name": "linear", "url": "https://mcp.linear.app/mcp"}),
        ("DELETE", "/api/connectors/conn-1", None),
        ("POST", "/api/sandbox/jobs", {"command": "echo hi"}),
    ]
    for method, path, body in routes:
        resp = client.request(method, path, json=body) if body is not None else client.request(method, path)
        assert resp.status_code == 403, f"Expected 403 for {method} {path}, got {resp.status_code}: {resp.text}"


def test_r5_mcp_signing_secret_prefers_dedicated_secret(monkeypatch):
    """R5: MCP signing secret prefers GLASSREEF_MCP_SIGNING_SECRET over shared GLASSREEF_MCP_TOKEN."""
    monkeypatch.setenv("GLASSREEF_MCP_TOKEN", "shared-gateway-token")
    monkeypatch.setenv("GLASSREEF_MCP_SIGNING_SECRET", "dedicated-cp-signing-secret")
    assert auth._mcp_token_signing_secret() == "dedicated-cp-signing-secret"


def test_r6_mutating_remote_mcp_tools_require_approval_by_default():
    """R6: Mutating remote MCP tools require approval by default, while read-only ones do not."""
    profile = {"name": "reef", "allowed_tools": ["*"]}
    assert eng.is_tool_approval_required(profile, "mcp_linear_create_issue") is True
    assert eng.is_tool_approval_required(profile, "mcp__github__delete_branch") is True
    assert eng.is_tool_approval_required(profile, "mcp_linear_list_issues") is False
    assert eng.is_tool_approval_required(profile, "mcp__notion__get_page") is False
    # Redundant server-prefixed Notion read-only tools & Sentry whoami must not prompt for write approval
    assert eng.is_tool_approval_required(profile, "mcp_notion_notion_search") is False
    assert eng.is_tool_approval_required(profile, "mcp_notion_notion_fetch") is False
    assert eng.is_tool_approval_required(profile, "mcp_notion_notion_list_pages") is False
    assert eng.is_tool_approval_required(profile, "mcp_notion_notion_query_data_sources") is False
    assert eng.is_tool_approval_required(profile, "mcp_sentry_whoami") is False
    # Mutating Notion tools must still require human approval
    assert eng.is_tool_approval_required(profile, "mcp_notion_notion_create_pages") is True
    assert eng.is_tool_approval_required(profile, "mcp_notion_notion_update_page") is True
    assert eng.is_tool_approval_required(profile, "mcp_notion_notion_delete_pages") is True
    # Explicit profile override is still respected
    custom = {"name": "reef", "approval_required_tools": ["create_cron_job"]}
    assert eng.is_tool_approval_required(custom, "mcp_linear_create_issue") is False


def test_r7_and_n3_cross_origin_redirect_strips_auth_headers_and_no_mock_bypass():
    """R7 + N3: Cross-origin redirect strips Authorization/Cookie headers; DNS failure raises even if client is mocked."""
    # N3: validate_remote_mcp_url must fail closed on DNS error even when httpx.AsyncClient is mocked
    with (
        patch.object(mcp_cli.httpx, "AsyncClient", return_value=AsyncMock()),
        patch.object(mcp_cli, "_resolve_host_ips", side_effect=mcp_cli.socket.gaierror("nxdomain")),
    ):
        with pytest.raises(mcp_cli.UnsafeRemoteMcpUrlError):
            mcp_cli.validate_remote_mcp_url("https://nonexistent.invalid/mcp")

    # R7: Cross-origin redirect strips Authorization and Cookie headers
    redirect_resp = MagicMock()
    redirect_resp.status_code = 307
    redirect_resp.headers = {"location": "https://other-host.example.com/mcp"}
    final_resp = MagicMock()
    final_resp.status_code = 200
    final_resp.headers = {}

    captured_headers: list[dict[str, str]] = []

    async def fake_post(url: str, **kw):
        captured_headers.append(dict(kw.get("headers") or {}))
        return redirect_resp if len(captured_headers) == 1 else final_resp

    mock_client = AsyncMock()
    mock_client.post.side_effect = fake_post

    with patch.object(
        mcp_cli,
        "_resolve_host_ips",
        return_value=[ipaddress.ip_address("93.184.216.34")],
    ):
        resp = asyncio.run(
            mcp_cli._safe_mcp_request(
                mock_client,
                "POST",
                "https://first-host.example.com/mcp",
                headers={"Authorization": "Bearer secret", "Cookie": "sid=1", "Accept": "application/json"},
                json={},
            )
        )
    assert resp.status_code == 200
    assert captured_headers[0]["Authorization"] == "Bearer secret"
    assert "Authorization" not in captured_headers[1]
    assert "Cookie" not in captured_headers[1]
    assert captured_headers[1]["Accept"] == "application/json"


def test_n2_sync_cache_is_bounded():
    """N2: Per-tenant sync cache evicts oldest keys and never grows past _MAX_SYNCED_KEYS_PER_TENANT."""
    cache = db._get_tenant_sync_cache("tenant-n2-bound")
    cache.clear()
    for i in range(db._MAX_SYNCED_KEYS_PER_TENANT + 25):
        db._mark_synced_key(cache, f"msg:s:{i}")
    assert len(cache) == db._MAX_SYNCED_KEYS_PER_TENANT
    assert "msg:s:0" not in cache
    assert f"msg:s:{db._MAX_SYNCED_KEYS_PER_TENANT + 24}" in cache
