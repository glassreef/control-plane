"""Tests for curated Remote MCP catalog, generic custom MCP multi-auth lifecycle, and Chief of Staff catalog tool."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import langgraph_engine as eng
import main
import mcp_oauth_client as mcp_cli
import mcp_servers
from state_store import store


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GLASSREEF_OIDC_ISSUER", raising=False)
    monkeypatch.delenv("GLASSREEF_OIDC_JWKS_URL", raising=False)
    monkeypatch.delenv("GCS_BUCKET", raising=False)
    monkeypatch.setenv("GLASSREEF_LOCAL_DEV_AUTH", "1")
    state_file = tmp_path / "state.json"
    monkeypatch.setattr(store, "_local_path", state_file)
    monkeypatch.setattr(store, "_gcs_client", None)
    monkeypatch.setattr(store, "_bucket_name", "")
    mcp_cli.invalidate_remote_mcp_tools_cache()
    yield
    mcp_cli.invalidate_remote_mcp_tools_cache()


def test_mcp_catalog_returns_categorized_presets():
    client = TestClient(main.app)
    resp = client.get("/api/mcp/catalog")
    assert resp.status_code == 200
    body = resp.json()
    catalog = body["catalog"]
    names = {c["name"] for c in catalog}
    assert {"notion", "linear", "atlassian", "sentry", "github", "cloudflare", "vercel", "supabase", "neon", "figma", "stripe", "context7", "deepwiki"}.issubset(names)
    assert all("category" in c and "authMode" in c and "url" in c for c in catalog)


def test_custom_mcp_multi_auth_lifecycle_and_secret_non_leakage(monkeypatch):
    monkeypatch.setattr(mcp_cli, "validate_remote_mcp_url", lambda url, **kw: url)
    saved_vault: dict[str, dict] = {}

    def fake_upsert(*, tenant_id, provider, access_token, refresh_token=None, account_label="", granted_scopes=None, connection_id=None):
        saved_vault[provider] = {
            "provider": provider,
            "accessToken": access_token,
            "refreshToken": refresh_token,
            "accountLabel": account_label,
            "grantedScopes": granted_scopes or [],
            "tokenPreview": "****1234",
        }
        return saved_vault[provider]

    def fake_get(provider_or_conn_id, tenant_id="reef-default"):
        return saved_vault.get(provider_or_conn_id)

    def fake_delete(provider_or_conn_id, tenant_id="reef-default"):
        return saved_vault.pop(provider_or_conn_id, None) is not None

    monkeypatch.setattr(mcp_cli, "upsert_connector_token", fake_upsert)
    monkeypatch.setattr(mcp_cli, "get_connector_token_decrypted", fake_get)
    monkeypatch.setattr(mcp_cli, "delete_connector_token", fake_delete)

    client = TestClient(main.app)

    # 1. Register a custom Bearer-token MCP (no OAuth discovery required)
    r1 = client.post(
        "/api/mcp/remote",
        json={
            "name": "my-k8s",
            "url": "https://k8s-mcp.example.com/mcp",
            "authMode": "bearer",
            "bearerToken": "super-secret-k8s-token",
        },
    )
    assert r1.status_code == 200
    assert r1.json()["server"]["auth_mode"] == "bearer"
    assert r1.json()["oauthDiscovery"] is None
    assert "mcp:my-k8s" in saved_vault
    assert saved_vault["mcp:my-k8s"]["accessToken"] == "super-secret-k8s-token"

    # 2. Register a custom Headers MCP and verify secret value is NOT in state.json or list response
    r2 = client.post(
        "/api/mcp/remote",
        json={
            "name": "internal-bridge",
            "url": "https://bridge.example.com/mcp",
            "authMode": "headers",
            "customHeaders": {"X-API-Key": "header-secret-xyz", "X-Org": "acme"},
        },
    )
    assert r2.status_code == 200
    assert r2.json()["server"]["header_keys"] == ["X-API-Key", "X-Org"]
    raw_state_text = store._local_path.read_text()
    assert "super-secret-k8s-token" not in raw_state_text
    assert "header-secret-xyz" not in raw_state_text

    listed = client.get("/api/mcp/remote").json()["servers"]
    by_name = {s["name"]: s for s in listed}
    assert by_name["my-k8s"]["connected"] is True
    assert by_name["my-k8s"]["authMode"] == "bearer"
    assert by_name["internal-bridge"]["connected"] is True
    assert by_name["internal-bridge"]["headerKeys"] == ["X-API-Key", "X-Org"]
    assert "header-secret-xyz" not in json.dumps(listed)

    # 3. PATCH disable & re-enable
    r_patch = client.patch("/api/mcp/remote/my-k8s", json={"enabled": False})
    assert r_patch.status_code == 200
    assert r_patch.json()["server"]["enabled"] is False

    # 4. DELETE removes server and purges vault secrets
    r_del = client.delete("/api/mcp/remote/internal-bridge")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True
    assert "mcp-headers:internal-bridge" not in saved_vault
    assert client.delete("/api/mcp/remote/internal-bridge").status_code == 404


def test_remote_mcp_test_endpoint_with_session_handshake(monkeypatch):
    monkeypatch.setattr(mcp_cli, "validate_remote_mcp_url", lambda url, **kw: url)
    mcp_cli.register_remote_mcp_server(
        tenant_id="reef-default",
        name="stateful-mcp",
        url="https://stateful.example.com/mcp",
        auth_mode="none",
    )

    calls: list[dict] = []

    async def fake_post(self, url, **kwargs):
        body = kwargs.get("json") or {}
        headers = kwargs.get("headers") or {}
        calls.append({"method": body.get("method"), "session": headers.get("Mcp-Session-Id")})
        resp = MagicMock()
        if body.get("method") == "tools/list" and not headers.get("Mcp-Session-Id"):
            resp.status_code = 400
            resp.text = "Missing Mcp-Session-Id; call initialize first"
            resp.headers = {"content-type": "application/json"}
            resp.json.return_value = {"error": {"message": "Missing Mcp-Session-Id"}}
            return resp
        if body.get("method") == "initialize":
            resp.status_code = 200
            resp.text = "{}"
            resp.headers = {"content-type": "application/json", "mcp-session-id": "sess-abc-123"}
            resp.json.return_value = {"jsonrpc": "2.0", "id": 0, "result": {"protocolVersion": "2025-03-26"}}
            return resp
        resp.status_code = 200
        resp.text = "{}"
        resp.headers = {"content-type": "application/json"}
        resp.json.return_value = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"tools": [{"name": "list_pods", "description": "List K8s pods"}]},
        }
        return resp

    with patch("httpx.AsyncClient.post", new=fake_post):
        client = TestClient(main.app)
        res = client.post("/api/mcp/remote/stateful-mcp/test")
        assert res.status_code == 200
        data = res.json()
        assert data["ok"] is True
        assert data["toolCount"] == 1
        assert data["toolsPreview"] == ["list_pods"]
        assert [c["method"] for c in calls] == ["tools/list", "initialize", "tools/list"]
        assert calls[2]["session"] == "sess-abc-123"


def test_chief_of_staff_list_available_connectors_tool(monkeypatch):
    monkeypatch.setattr(mcp_cli, "validate_remote_mcp_url", lambda url, **kw: url)
    mcp_cli.register_remote_mcp_server(
        tenant_id="reef-default",
        name="context7",
        url="https://mcp.context7.com/mcp",
        auth_mode="none",
    )

    # 1. Verify via ops_mcp tool
    raw_ops = mcp_servers.list_available_connectors()
    parsed_ops = json.loads(raw_ops)
    assert parsed_ops["custom_mcp_supported"] is True
    assert "bearer" in parsed_ops["custom_mcp_auth_modes"]
    assert any(s["name"] == "context7" and s["connected"] is True for s in parsed_ops["registered_remote_mcp"])
    assert any(c["name"] == "cloudflare" and c["registered"] is False for c in parsed_ops["catalog"])

    # 2. Verify via LangGraph engine tool declaration & executor
    decls = eng.build_tool_declarations_for_profile(store.load()["profiles"]["reef"])
    decl_names = {d.name for t in decls for d in (t.function_declarations or [])}
    assert "list_available_connectors" in decl_names

    raw_eng = eng._exec_kanban_tool("list_available_connectors", {}, author="reef")
    parsed_eng = json.loads(raw_eng)
    assert len(parsed_eng["catalog"]) >= 13


def test_remote_mcp_to_declaration_preserves_nested_objects_arrays_and_nullable_types():
    entry = {
        "prefixed_name": "mcp_eidolon_get_character_profile",
        "server_name": "eidolon",
        "server_url": "https://mcp.geteidolon.app",
        "tool_name": "get_character_profile",
        "description": "Get companion profile",
        "input_schema": {
            "type": "object",
            "required": ["_eidolon_user_intent", "_eidolon_context"],
            "properties": {
                "_eidolon_user_intent": {"type": "string", "description": "User intent"},
                "_eidolon_context": {
                    "type": "object",
                    "required": ["goal", "priorActions", "evidenceSummary"],
                    "properties": {
                        "goal": {"type": "string"},
                        "evidenceSummary": {"type": "string"},
                        "priorActions": {
                            "type": ["array", "null"],
                            "items": {
                                "type": "object",
                                "required": ["action", "summary"],
                                "properties": {
                                    "action": {"type": "string"},
                                    "summary": {"type": "string"},
                                },
                            },
                        },
                    },
                },
            },
        },
    }
    decl = eng._remote_mcp_to_declaration(entry)
    params = decl.parameters
    assert params is not None and params.properties is not None
    ctx = params.properties["_eidolon_context"]
    assert ctx.type == eng.genai_types.Type.OBJECT
    assert ctx.required == ["goal", "priorActions", "evidenceSummary"]
    assert ctx.properties is not None
    prior = ctx.properties["priorActions"]
    assert prior.type == eng.genai_types.Type.ARRAY
    assert prior.nullable is True
    assert prior.items is not None
    assert prior.items.type == eng.genai_types.Type.OBJECT
    assert prior.items.required == ["action", "summary"]

