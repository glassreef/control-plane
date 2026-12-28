"""Tests for outbound dynamic Remote MCP routing through AgentGateway egress (port 8086)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import audit
import mcp_oauth_client


@pytest.fixture(autouse=True)
def _clean_egress_env(monkeypatch):
    monkeypatch.delenv("GLASSREEF_MCP_EGRESS_URL", raising=False)
    monkeypatch.delenv("GLASSREEF_ALLOW_PRIVATE_MCP_URLS", raising=False)
    yield


def test_resolve_egress_request_direct_when_unset():
    url, headers = mcp_oauth_client._resolve_egress_request(
        "https://mcp.notion.com/mcp?v=2",
        {"Authorization": "Bearer secret-tok"},
        tenant_id="reef-default",
        server_name="notion",
    )
    assert url == "https://mcp.notion.com/mcp?v=2"
    assert headers == {"Authorization": "Bearer secret-tok"}
    assert "X-GlassReef-Egress-Target" not in headers


def test_resolve_egress_request_rewrites_https_through_agentgateway(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MCP_EGRESS_URL", "http://agentgateway:8086/")
    url, headers = mcp_oauth_client._resolve_egress_request(
        "https://mcp.notion.com/mcp?foo=bar",
        {"Authorization": "Bearer secret-tok", "host": "stale.example.com"},
        tenant_id="reef-default",
        server_name="notion",
    )
    assert url == "http://agentgateway:8086/mcp?foo=bar"
    assert headers["Host"] == "mcp.notion.com:443"
    assert headers["X-GlassReef-Egress-Target"] == "mcp.notion.com:443"
    assert headers["X-GlassReef-Tenant-Id"] == "reef-default"
    assert headers["X-GlassReef-Mcp-Server"] == "notion"
    assert headers["Authorization"] == "Bearer secret-tok"
    assert "host" not in headers


def test_resolve_egress_request_preserves_custom_https_port(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MCP_EGRESS_URL", "http://agentgateway:8086")
    url, headers = mcp_oauth_client._resolve_egress_request(
        "https://mcp.example.com:8443/v1/mcp",
        {},
    )
    assert url == "http://agentgateway:8086/v1/mcp"
    assert headers["Host"] == "mcp.example.com:8443"
    assert headers["X-GlassReef-Egress-Target"] == "mcp.example.com:8443"


def test_resolve_egress_request_skips_plaintext_http(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MCP_EGRESS_URL", "http://agentgateway:8086")
    url, headers = mcp_oauth_client._resolve_egress_request(
        "http://127.0.0.1:9000/mcp",
        {"Accept": "application/json"},
    )
    assert url == "http://127.0.0.1:9000/mcp"
    assert "X-GlassReef-Egress-Target" not in headers


@pytest.mark.asyncio
async def test_safe_mcp_request_routes_via_agentgateway_and_strips_auth_on_cross_origin_redirect(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MCP_EGRESS_URL", "http://agentgateway:8086")
    monkeypatch.setattr(mcp_oauth_client, "validate_remote_mcp_url", lambda u: u)

    calls: list[tuple[str, str, dict]] = []
    responses = [
        httpx.Response(307, headers={"location": "https://cdn.other.example/mcp/v2"}),
        httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}),
    ]

    async def _post(url: str, **kwargs):
        calls.append(("POST", url, dict(kwargs.get("headers") or {})))
        return responses.pop(0)

    mock_client = MagicMock(spec=httpx.AsyncClient)
    mock_client.post = _post

    resp = await mcp_oauth_client._safe_mcp_request(
        mock_client,
        "POST",
        "https://mcp.sentry.dev/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        headers={"Authorization": "Bearer top-secret", "Accept": "application/json"},
        tenant_id="reef-default",
        server_name="sentry",
    )
    assert resp.status_code == 200
    assert len(calls) == 2

    # Hop 1 targets mcp.sentry.dev:443 via AgentGateway with Authorization intact
    assert calls[0][1] == "http://agentgateway:8086/mcp"
    assert calls[0][2]["Host"] == "mcp.sentry.dev:443"
    assert calls[0][2]["X-GlassReef-Egress-Target"] == "mcp.sentry.dev:443"
    assert calls[0][2]["X-GlassReef-Tenant-Id"] == "reef-default"
    assert calls[0][2]["X-GlassReef-Mcp-Server"] == "sentry"
    assert calls[0][2]["Authorization"] == "Bearer top-secret"

    # Hop 2 recomputes Host for cdn.other.example:443 and strips Authorization across origins
    assert calls[1][1] == "http://agentgateway:8086/mcp/v2"
    assert calls[1][2]["Host"] == "cdn.other.example:443"
    assert calls[1][2]["X-GlassReef-Egress-Target"] == "cdn.other.example:443"
    assert "Authorization" not in calls[1][2]


@pytest.mark.asyncio
async def test_call_remote_mcp_tool_records_egress_mode_in_audit(monkeypatch):
    monkeypatch.setenv("GLASSREEF_MCP_EGRESS_URL", "http://agentgateway:8086")
    monkeypatch.setattr(mcp_oauth_client, "validate_remote_mcp_url", lambda u: u)
    monkeypatch.setattr(
        mcp_oauth_client,
        "_lookup_remote_mcp_server",
        lambda _t, _n: {"name": "notion", "url": "https://mcp.notion.com/mcp", "auth_mode": "none"},
    )
    monkeypatch.setattr(mcp_oauth_client, "_build_remote_mcp_headers", lambda _t, _n, _m: {"Accept": "application/json"})

    captured_audit: list[dict] = []
    monkeypatch.setattr(audit, "record_audit_event", lambda **kw: captured_audit.append(kw))

    fake_resp = httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": []}})
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post = AsyncMock(return_value=fake_resp)
    monkeypatch.setattr(mcp_oauth_client.httpx, "AsyncClient", lambda **_kw: mock_client)

    out = await mcp_oauth_client.call_remote_mcp_tool(
        tenant_id="reef-default",
        server_name="notion",
        server_url="https://mcp.notion.com/mcp",
        tool_name="search",
        arguments={"query": "roadmap"},
        author="agent:chief_of_staff",
    )
    assert "error" not in out
    assert len(captured_audit) == 1
    assert captured_audit[0]["metadata"]["egress_mode"] == "agentgateway"
    # Verify httpx called AgentGateway URL with Host: mcp.notion.com:443
    post_call = mock_client.__aenter__.return_value.post.await_args
    assert post_call.args[0] == "http://agentgateway:8086/mcp"
    assert post_call.kwargs["headers"]["Host"] == "mcp.notion.com:443"
    assert post_call.kwargs["headers"]["X-GlassReef-Egress-Target"] == "mcp.notion.com:443"
