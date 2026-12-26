"""Unit tests for read-only GitHub agent tools in langgraph_engine.py."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import langgraph_engine as eng


def _mock_response(status_code: int, payload: object) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = json.dumps(payload)
    return resp


def test_github_list_repos_not_connected_denies_and_audits() -> None:
    audit_calls: list[dict] = []

    with (
        patch.object(eng, "get_active_tenant_id", return_value="reef-partner"),
        patch.object(eng, "get_connector_token_decrypted", return_value=None),
        patch.object(eng, "record_audit_event", side_effect=lambda **kw: audit_calls.append(kw)),
    ):
        raw = eng._exec_kanban_tool("github_list_repos", {"org": "glassreef"}, author="reef")

    data = json.loads(raw)
    assert data["error"] == "github_not_connected"
    assert len(audit_calls) == 1
    assert audit_calls[0]["tenant_id"] == "reef-partner"
    assert audit_calls[0]["event_type"] == "connector.github.read"
    assert audit_calls[0]["decision"] == "deny"
    assert audit_calls[0]["risk_tier"] == "read"


def test_github_list_repos_connected_returns_summary_without_leaking_token() -> None:
    secret_token = "gho_SUPER_SECRET_TOKEN_123456"
    audit_calls: list[dict] = []
    fake_repos = [
        {
            "full_name": "glassreef/reef-platform",
            "private": True,
            "description": "GlassReef Control Plane",
            "language": "TypeScript",
            "default_branch": "main",
            "open_issues_count": 2,
            "updated_at": "2026-12-25T12:00:00Z",
            "html_url": "https://github.com/glassreef/reef-platform",
        }
    ]

    with (
        patch.object(eng, "get_active_tenant_id", return_value="reef-default"),
        patch.object(
            eng,
            "get_connector_token_decrypted",
            return_value={"accessToken": secret_token, "accountLabel": "reef-bot"},
        ),
        patch.object(eng.httpx, "get", return_value=_mock_response(200, fake_repos)) as mock_get,
        patch.object(eng, "record_audit_event", side_effect=lambda **kw: audit_calls.append(kw)),
    ):
        raw = eng._exec_kanban_tool("github_list_repos", {"org": "glassreef", "limit": 5}, author="reef")

    assert secret_token not in raw
    data = json.loads(raw)
    assert data["org"] == "glassreef"
    assert data["count"] == 1
    assert data["repos"][0]["full_name"] == "glassreef/reef-platform"
    assert mock_get.call_args.args[0] == "https://api.github.com/orgs/glassreef/repos"
    assert len(audit_calls) == 1
    assert audit_calls[0]["decision"] == "allow"
    assert secret_token not in json.dumps(audit_calls[0])


def test_github_list_prs_and_issues_filters_prs_and_validates_repo() -> None:
    secret_token = "gho_ANOTHER_SECRET"
    audit_calls: list[dict] = []

    with (
        patch.object(eng, "get_active_tenant_id", return_value="reef-default:gtm"),
        patch.object(
            eng,
            "get_connector_token_decrypted",
            side_effect=lambda provider, tenant_id: (
                {"accessToken": secret_token, "accountLabel": "reef-bot"}
                if tenant_id == "reef-default"
                else None
            ),
        ),
        patch.object(
            eng.httpx,
            "get",
            side_effect=[
                _mock_response(
                    200,
                    [
                        {
                            "number": 42,
                            "title": "Add Federation",
                            "state": "open",
                            "draft": False,
                            "user": {"login": "reef-bot"},
                            "head": {"ref": "feat/federation"},
                            "base": {"ref": "main"},
                            "updated_at": "2026-12-25T10:00:00Z",
                            "html_url": "https://github.com/glassreef/reef-platform/pull/42",
                        }
                    ],
                ),
                _mock_response(
                    200,
                    [
                        {
                            "number": 42,
                            "title": "PR disguised as issue",
                            "state": "open",
                            "pull_request": {"url": "https://api.github.com/repos/glassreef/reef-platform/pulls/42"},
                        },
                        {
                            "number": 7,
                            "title": "Real bug issue",
                            "state": "open",
                            "user": {"login": "reef-bot"},
                            "labels": [{"name": "bug"}],
                            "comments": 3,
                            "updated_at": "2026-12-25T11:00:00Z",
                            "html_url": "https://github.com/glassreef/reef-platform/issues/7",
                        },
                    ],
                ),
            ],
        ),
        patch.object(eng, "record_audit_event", side_effect=lambda **kw: audit_calls.append(kw)),
    ):
        pr_raw = eng._exec_kanban_tool(
            "github_list_pull_requests", {"repo": "glassreef/reef-platform"}, author="factory-qa"
        )
        issue_raw = eng._exec_kanban_tool(
            "github_list_issues", {"repo": "glassreef/reef-platform"}, author="factory-qa"
        )
        bad_raw = eng._exec_kanban_tool("github_list_issues", {"repo": "not-a-valid-repo"}, author="factory-qa")

    pr_data = json.loads(pr_raw)
    assert pr_data["count"] == 1
    assert pr_data["pull_requests"][0]["number"] == 42

    issue_data = json.loads(issue_raw)
    assert issue_data["count"] == 1
    assert issue_data["issues"][0]["number"] == 7
    assert issue_data["issues"][0]["labels"] == ["bug"]

    bad_data = json.loads(bad_raw)
    assert "Invalid repo format" in bad_data["error"]
    assert len(audit_calls) == 2
    assert all(secret_token not in json.dumps(a) for a in audit_calls)


def test_ws_ticket_roundtrip_and_tamper_rejection() -> None:
    import main as cp_main

    ticket = cp_main._mint_ws_ticket("reef-partner", "partner@reef.example.com")
    assert cp_main._verify_ws_ticket(ticket) == ("reef-partner", "partner@reef.example.com")
    # Tampering signature or payload must fail closed
    assert cp_main._verify_ws_ticket(ticket + "x") is None
    assert cp_main._verify_ws_ticket("not-a-ticket") is None

