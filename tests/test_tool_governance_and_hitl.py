"""Tests for per-profile tool governance, durable LangGraph HITL interrupt/resume, and dynamic remote MCP binding."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import langgraph_engine as eng
import mcp_oauth_client as mcp_cli
from state_store import _ACTIVE_TENANT_CTX, set_active_tenant_id, store


def test_per_profile_tool_policy_and_deny_override() -> None:
    qa_profile = {"name": "factory-qa", "is_orchestrator": False}
    reef_profile = {"name": "reef", "is_orchestrator": True}
    custom_profile = {
        "name": "custom-ops",
        "allowed_tools": ["*"],
        "denied_tools": ["create_profile", "mcp_danger_*"],
    }

    assert eng.is_tool_allowed_for_profile(qa_profile, "submit_qa_verdict") is True
    assert eng.is_tool_allowed_for_profile(qa_profile, "list_cards") is True
    assert eng.is_tool_allowed_for_profile(qa_profile, "create_profile") is False
    assert eng.is_tool_allowed_for_profile(qa_profile, "submit_evidence") is False
    assert eng.is_tool_allowed_for_profile(qa_profile, "create_card") is False

    assert eng.is_tool_allowed_for_profile(reef_profile, "create_profile") is True
    assert eng.is_tool_allowed_for_profile(reef_profile, "github_list_repos") is True

    # Deny always overrides wildcard allow
    assert eng.is_tool_allowed_for_profile(custom_profile, "list_cards") is True
    assert eng.is_tool_allowed_for_profile(custom_profile, "create_profile") is False
    assert eng.is_tool_allowed_for_profile(custom_profile, "mcp_danger_drop_db") is False

    qa_tools = eng.build_tool_declarations_for_profile(qa_profile)
    qa_names = {d.name for d in qa_tools[0].function_declarations}
    assert "submit_qa_verdict" in qa_names
    assert "create_profile" not in qa_names
    assert "submit_evidence" not in qa_names


def test_durable_hitl_interrupt_and_resume_with_tenant_isolation() -> None:
    audit_calls: list[dict] = []
    mem_state: dict[str, dict] = {
        "reef-default": {"approvals": [], "cron_jobs": [], "profiles": {}, "boards": {}},
        "reef-partner": {"approvals": [], "cron_jobs": [], "profiles": {}, "boards": {}},
    }

    def fake_load():
        from state_store import get_active_tenant_id

        return mem_state[get_active_tenant_id()]

    def fake_save(st):
        from state_store import get_active_tenant_id

        mem_state[get_active_tenant_id()] = st

    async def _run() -> None:
        tok_default = set_active_tenant_id("reef-default")
        try:
            with (
                patch.object(store, "load", side_effect=fake_load),
                patch.object(store, "save", side_effect=fake_save),
                patch.object(eng, "record_audit_event", side_effect=lambda **kw: audit_calls.append(kw)),
                patch("langgraph_checkpointer._database_url", return_value=""),
            ):
                started = await eng.start_durable_approval_graph(
                    profile_name="reef",
                    tool_name="create_cron_job",
                    arguments={"name": "Nightly Audit", "schedule": "0 2 * * *", "prompt": "Check Federation Audit"},
                    summary="Create nightly audit cron",
                    risk_tier="medium",
                )
                assert started["ok"] is True
                assert started["status"] == "interrupted"
                aid = started["approval"]["id"]
                assert started["approval"]["thread_id"] == f"reef-default:hitl-{aid}"
                assert len(mem_state["reef-default"]["cron_jobs"]) == 0

                # Partner tenant cannot resume reef-default's approval
                tok_partner = set_active_tenant_id("reef-partner")
                try:
                    forbidden = await eng.resume_durable_approval_graph(aid, "allow_once", "partner@reef.example.com")
                    assert forbidden["ok"] is False
                finally:
                    _ACTIVE_TENANT_CTX.reset(tok_partner)

                # Same tenant resumes the paused checkpoint and executes create_cron_job
                resumed = await eng.resume_durable_approval_graph(aid, "allow_once", "demo@reef.example.com")
                assert resumed["ok"] is True
                assert resumed["status"] == "approved"
                assert resumed["execution_result"]["approved"] is True
                assert resumed["execution_result"]["created_job"]["name"] == "Nightly Audit"
                assert len(mem_state["reef-default"]["cron_jobs"]) == 1
                assert len(audit_calls) == 1
                assert audit_calls[0]["event_type"] == "hitl.approval.resumed"
                assert audit_calls[0]["decision"] == "allow"
        finally:
            _ACTIVE_TENANT_CTX.reset(tok_default)

    asyncio.run(_run())


def test_dynamic_remote_mcp_discovery_and_audited_call() -> None:
    secret_tok = "mcp_secret_token_999"
    audit_calls: list[dict] = []

    list_resp = MagicMock()
    list_resp.status_code = 200
    list_resp.headers = {"content-type": "application/json"}
    list_resp.json.return_value = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "tools": [
                {
                    "name": "list_issues",
                    "description": "List Linear issues",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"team": {"type": "string", "description": "Team key"}},
                        "required": ["team"],
                    },
                }
            ]
        },
    }

    call_resp = MagicMock()
    call_resp.status_code = 200
    call_resp.headers = {"content-type": "application/json"}
    call_resp.json.return_value = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": "LIN-101: Ship GlassReef"}]},
    }

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.post.side_effect = [list_resp, call_resp]

    async def _run() -> None:
        mcp_cli._REMOTE_TOOLS_CACHE.clear()
        with (
            patch.object(
                mcp_cli,
                "list_remote_mcp_servers",
                return_value=[{"name": "linear", "url": "https://mcp.linear.app/mcp"}],
            ),
            patch.object(
                mcp_cli,
                "get_connector_token_decrypted",
                return_value={"accessToken": secret_tok},
            ),
            patch.object(
                mcp_cli,
                "_resolve_host_ips",
                return_value=[__import__("ipaddress").ip_address("93.184.216.34")],
            ),
            patch.object(mcp_cli.httpx, "AsyncClient", return_value=mock_client),
            patch("audit.record_audit_event", side_effect=lambda **kw: audit_calls.append(kw)),
        ):
            tools = await mcp_cli.discover_remote_mcp_tools("reef-default", ttl_sec=0.0)
            assert len(tools) == 1
            assert tools[0]["prefixed_name"] == "mcp_linear_list_issues"

            decl = eng._remote_mcp_to_declaration(tools[0])
            assert decl.name == "mcp_linear_list_issues"

            out = await mcp_cli.call_remote_mcp_tool(
                tenant_id="reef-default",
                server_name="linear",
                server_url="https://mcp.linear.app/mcp",
                tool_name="list_issues",
                arguments={"team": "GLASSREEF"},
                author="reef",
            )
            assert "LIN-101" in out
            assert secret_tok not in out
            assert len(audit_calls) == 1
            assert audit_calls[0]["event_type"] == "connector.mcp.call"
            assert audit_calls[0]["decision"] == "allow"
            assert secret_tok not in json.dumps(audit_calls[0])

    asyncio.run(_run())
