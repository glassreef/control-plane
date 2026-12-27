"""Black-box HTTP smoke & unit acceptance tests for GlassReef Control Plane (M5 / R8).

Covers C1 (sandbox isolation), C2/M6 (explicit tenant scoping), C3 (strict OIDC redirect_uri
allowlist), H1/H2/M5 (approvals, logger, A2A JSON-RPC errors), H7 (OAuth XSS escaping and
/sandbox/authorize removal), and H8 (Fernet vault keys, unified MCP_TOKEN, startup secrets).
Zero external network, Postgres, or Keycloak dependencies.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import audit
import auth
import db
import dispatch_queue
import main
import routers.connectors_routes as connectors_routes
import routers.deps as deps
import sandbox_jobs
import vault
from state_store import get_active_tenant_id, store


@pytest.fixture(autouse=True)
def _isolated_env_and_state(monkeypatch, tmp_path):
    """Isolate auth, database, and local state path per test."""
    for key in (
        "DATABASE_URL",
        "GLASSREEF_OIDC_ISSUER",
        "GLASSREEF_OIDC_FEDERATED_ISSUERS",
        "GLASSREEF_OIDC_AUDIENCE",
        "GLASSREEF_OIDC_CLIENT_ID",
        "GLASSREEF_OIDC_JWKS_URL",
        "GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX",
        "GLASSREEF_SANDBOX_BACKEND",
        "GCS_BUCKET",
        "GLASSREEF_WEB_PUBLIC_URL",
        "GLASSREEF_ALLOWED_REDIRECT_URIS",
        "GLASSREEF_VAULT_MASTER_KEY",
        "GLASSREEF_VAULT_MASTER_KEY_FILE",
        "GLASSREEF_PROFILE_JWT_SECRET",
        "GLASSREEF_DISPATCH_SECRET",
        "WS_TICKET_SECRET",
        "GLASSREEF_VAULT_KEY",
        "GLASSREEF_MCP_TOKEN",
        "GLASSREEF_SCHEDULER_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(store, "_local_path", tmp_path / "state.json")
    monkeypatch.setenv("GLASSREEF_EVIDENCE_DIR", str(tmp_path / "evidence"))
    vault._fernet_for_key.cache_clear()
    yield
    vault._fernet_for_key.cache_clear()


# ---------------------------------------------------------------------------
# C1: Local Sandbox Isolation
# ---------------------------------------------------------------------------


def test_c1_local_sandbox_disabled_by_default_returns_501(monkeypatch, tmp_path):
    monkeypatch.setenv("GLASSREEF_SANDBOX_BACKEND", "local")
    evidence_dir = tmp_path / "evidence"
    monkeypatch.setenv("GLASSREEF_EVIDENCE_DIR", str(evidence_dir))

    spawn_spy = MagicMock()
    monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn_spy)

    client = TestClient(main.app)
    resp = client.post(
        "/api/sandbox/jobs",
        json={"command": "echo should-not-run"},
        headers={"X-GlassReef-Tenant-Id": "tenant-c1"},
    )
    assert resp.status_code == 501
    body = resp.json()
    assert body["ok"] is False
    assert "disabled" in body["error"].lower()
    assert spawn_spy.call_count == 0
    assert not evidence_dir.exists() or list(evidence_dir.rglob("*")) == []

    # Explicit falsey opt-out values and /api/factory/qa/verify must also fail closed with 501
    for falsey in ("0", "false", "no"):
        monkeypatch.setenv("GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX", falsey)
        r_sbx = client.post("/api/sandbox/jobs", json={"command": "echo no"})
        assert r_sbx.status_code == 501
        r_qa = client.post("/api/factory/qa/verify", json={"command": "echo no"})
        assert r_qa.status_code == 501
        assert spawn_spy.call_count == 0


def test_c1_local_sandbox_scrubs_secrets_when_explicitly_enabled(monkeypatch, tmp_path):
    monkeypatch.setenv("GLASSREEF_SANDBOX_BACKEND", "local")
    monkeypatch.setenv("GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX", "true")
    monkeypatch.setenv("GLASSREEF_EVIDENCE_DIR", str(tmp_path / "evidence"))

    sensitive_vars = {
        "DATABASE_URL": "postgresql://user:pass@localhost/secretdb",
        "GLASSREEF_VAULT_MASTER_KEY": Fernet.generate_key().decode("utf-8"),
        "GOOGLE_API_KEY": "AIza-fake-test-secret-0001",
        "GLASSREEF_MCP_TOKEN": "mcp-secret-token-value",
        "GLASSREEF_DISPATCH_SECRET": "dispatch-secret-value",
        "WS_TICKET_SECRET": "ws-ticket-secret-value",
        "GLASSREEF_PROFILE_JWT_SECRET": "profile-jwt-secret-value",
        "GLASSREEF_SCHEDULER_TOKEN": "scheduler-secret-value",
    }
    for k, v in sensitive_vars.items():
        monkeypatch.setenv(k, v)

    # Prevent audit_event from attempting a TCP Postgres connection because DATABASE_URL is set.
    monkeypatch.setattr(audit, "is_postgres_enabled", lambda: False)

    client = TestClient(main.app)
    resp = client.post(
        "/api/sandbox/jobs",
        json={"command": "env"},
        headers={"X-GlassReef-Tenant-Id": "tenant-scrub"},
    )
    assert resp.status_code == 202
    data = resp.json()
    assert data["ok"] is True
    assert data["tenantId"] == "tenant-scrub"
    assert data["artifact"]["status"] == "passed"

    env_lines = data["artifact"]["stdout"].splitlines()
    parsed_env = dict(line.split("=", 1) for line in env_lines if "=" in line)

    for secret_key, secret_val in sensitive_vars.items():
        assert secret_key not in parsed_env
        assert secret_val not in data["artifact"]["stdout"]

    assert "PATH" in parsed_env
    assert parsed_env.get("GLASSREEF_SANDBOX_RUN_ID") == data["runId"]
    assert parsed_env.get("GLASSREEF_SANDBOX_TENANT_ID") == "tenant-scrub"

    # Also verify helper directly preserves safe vars while omitting secrets
    scrubbed = sandbox_jobs._build_scrubbed_sandbox_env(tenant_id="t1", run_id="sbx-1")
    assert "PATH" in scrubbed
    assert scrubbed["GLASSREEF_SANDBOX_RUN_ID"] == "sbx-1"
    assert scrubbed["GLASSREEF_SANDBOX_TENANT_ID"] == "t1"
    for secret_key in sensitive_vars:
        assert secret_key not in scrubbed


# ---------------------------------------------------------------------------
# C2 / M6: Explicit Tenant Scoping
# ---------------------------------------------------------------------------


def test_c2_db_memory_and_session_helpers_require_explicit_tenant_id():
    with pytest.raises(TypeError):
        db.add_memory_entry("reef", "facts", "hello")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        db.list_memories()  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        db.search_memories("hello")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        db.append_session_event("s1", "reef", "evt", {})  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        db.seed_initial_memories()  # type: ignore[call-arg]

    for bad_tenant in ("", "   ", None):
        with pytest.raises(ValueError):
            db.add_memory_entry("reef", "facts", "hello", tenant_id=bad_tenant)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            db.list_memories(tenant_id=bad_tenant)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            db.search_memories("hello", tenant_id=bad_tenant)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            db.append_session_event("s1", "reef", "evt", {}, tenant_id=bad_tenant)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            db.seed_initial_memories(bad_tenant)  # type: ignore[arg-type]


def test_c2_memory_search_and_internal_cron_respect_explicit_tenant_context(monkeypatch):
    seen_search_tenants: list[str] = []

    def fake_search(query: str, tenant_id: str, profile_name: str | None = None, limit: int = 6):
        seen_search_tenants.append(tenant_id)
        return [{"id": "m1", "tenant_id": tenant_id, "content": query}]

    monkeypatch.setattr(main, "search_memories", fake_search)

    client = TestClient(main.app)
    r_a = client.get("/api/memory/search?q=glassreef", headers={"X-GlassReef-Tenant-Id": "tenant-alpha"})
    r_b = client.get("/api/memory/search?q=glassreef", headers={"X-GlassReef-Tenant-Id": "tenant-beta"})

    assert r_a.status_code == 200
    assert r_a.json()["tenantId"] == "tenant-alpha"
    assert r_b.status_code == 200
    assert r_b.json()["tenantId"] == "tenant-beta"
    assert seen_search_tenants == ["tenant-alpha", "tenant-beta"]

    # /internal/cron/{job}/run requires scheduler token and binds active tenant context
    monkeypatch.setenv("GLASSREEF_SCHEDULER_TOKEN", "sched-tok-smoke")
    seen_cron_tenants: list[tuple[str, str]] = []

    def fake_export(tenant_id: str):
        seen_cron_tenants.append((tenant_id, get_active_tenant_id()))
        return {"exported": 0}

    monkeypatch.setattr(main, "export_audit_batch_to_gcs", fake_export)

    unauth = client.post("/internal/cron/audit-gcs-flush/run", json={"tenant_id": "tenant-cron-1"})
    assert unauth.status_code == 401

    cron_res = client.post(
        "/internal/cron/audit-gcs-flush/run",
        json={"tenant_id": "tenant-cron-1"},
        headers={"X-GlassReef-Scheduler-Token": "sched-tok-smoke"},
    )
    assert cron_res.status_code == 200
    assert cron_res.json()["ok"] is True
    assert seen_cron_tenants == [("tenant-cron-1", "tenant-cron-1")]

    # Concurrent ContextVar tenant isolation across asyncio.gather tasks
    from state_store import _ACTIVE_TENANT_CTX, set_active_tenant_id

    async def _worker(tid: str) -> list[str]:
        tok = set_active_tenant_id(tid)
        try:
            observed = [get_active_tenant_id()]
            await asyncio.sleep(0.005)
            observed.append(get_active_tenant_id())
            return observed
        finally:
            _ACTIVE_TENANT_CTX.reset(tok)

    async def _run_concurrent() -> None:
        a, b = await asyncio.gather(_worker("tenant-A"), _worker("tenant-B"))
        assert a == ["tenant-A", "tenant-A"]
        assert b == ["tenant-B", "tenant-B"]

    asyncio.run(_run_concurrent())


# ---------------------------------------------------------------------------
# C3: Strict OIDC redirect_uri Allowlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_redirect_uri",
    [
        "https://evil.com/cb",
        "HTTPS://EVIL.COM/cb",
        "http://localhost.evil.com/cb",
        "http://evil.localhost/cb",
        "http://127.0.0.1.evil.com/cb",
        "http://localhost:@evil.com/cb",
        "http://user:pass@localhost/cb",
        "http://localhost:0/cb",
        "http://localhost:65536/cb",
        "http://localhost\\@evil.com",
        "http://localhost/cb#frag",
        "http://localhost/cb\nHost:evil",
        "https://web.example.com.evil.com/cb",
        "https://web.example.com/app2",
        "http://[::1]:4173/cb",
        "javascript:alert(1)",
        "http://169.254.169.254/",
        "glassreef://unconfigured/cb",
    ],
)
def test_c3_oidc_authorize_rejects_disallowed_redirect_uris(monkeypatch, bad_redirect_uri: str):
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")
    monkeypatch.setenv("GLASSREEF_WEB_PUBLIC_URL", "https://web.example.com/app")
    client = TestClient(main.app)

    resp = client.get(
        "/auth/native/authorize",
        params={
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256",
            "state": "state-123",
            "redirect_uri": bad_redirect_uri,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400


def test_c3_oidc_authorize_rejects_non_s256_challenge_method(monkeypatch):
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")
    client = TestClient(main.app)

    resp = client.get(
        "/auth/native/authorize",
        params={
            "code_challenge": "plain-challenge",
            "code_challenge_method": "plain",
            "state": "state-123",
            "redirect_uri": "http://localhost:5173/callback",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 400
    assert "S256" in resp.json()["detail"]


def test_c3_oidc_authorize_allows_loopback_configured_public_and_explicit_allowlist(monkeypatch):
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")
    monkeypatch.setenv("GLASSREEF_WEB_PUBLIC_URL", "https://web.reef.example.com/portal")
    monkeypatch.setenv("GLASSREEF_ALLOWED_REDIRECT_URIS", "glassreef://auth/callback")
    client = TestClient(main.app)

    allowed_uris = [
        "http://localhost:5173/callback",
        "http://127.0.0.1:4173/cb",
        "https://web.reef.example.com/portal/cb",
        "glassreef://auth/callback",
    ]
    for uri in allowed_uris:
        resp = client.get(
            "/auth/native/authorize",
            params={
                "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
                "code_challenge_method": "S256",
                "state": "state-ok",
                "redirect_uri": uri,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302, f"Expected 302 for {uri}, got {resp.status_code}: {resp.text}"
        assert resp.headers["location"].startswith("https://kc.example.com/realms/glassreef/protocol/openid-connect/auth")

    # Path prefix outside configured GLASSREEF_WEB_PUBLIC_URL path must still be rejected
    outside_path = client.get(
        "/auth/native/authorize",
        params={
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256",
            "state": "state-bad-path",
            "redirect_uri": "https://web.reef.example.com/other/cb",
        },
        follow_redirects=False,
    )
    assert outside_path.status_code == 400


# ---------------------------------------------------------------------------
# H1, H2, M5: Approvals Endpoints, Logger, and A2A JSON-RPC Error Handling
# ---------------------------------------------------------------------------


def test_h1_h2_m5_approvals_logger_and_a2a_jsonrpc(monkeypatch):
    assert isinstance(main.logger, logging.Logger)
    main.logger.info("http smoke logger check")

    client = TestClient(main.app)

    # Empty & malformed JSON on /api/approvals/request must return 400 without NameError/500
    empty_req = client.post("/api/approvals/request", content=b"", headers={"Content-Type": "application/json"})
    assert empty_req.status_code == 400

    bad_req = client.post("/api/approvals/request", content=b"{bad json", headers={"Content-Type": "application/json"})
    assert bad_req.status_code == 400

    # Valid approval request -> interrupted -> decide (deny)
    ok_req = client.post(
        "/api/approvals/request",
        json={"profile": "reef", "tool_name": "create_cron_job", "arguments": {"name": "smoke"}, "risk_tier": "medium"},
    )
    assert ok_req.status_code == 200
    req_data = ok_req.json()
    assert req_data["ok"] is True
    assert req_data["status"] == "interrupted"
    approval_id = req_data["approval"]["id"]

    dec_res = client.post(f"/api/approvals/{approval_id}/decide", json={"decision": "deny"})
    assert dec_res.status_code == 200
    assert dec_res.json()["ok"] is True
    assert dec_res.json()["status"] == "denied"

    # Malformed / empty JSON on nonexistent approval ID -> 404 without NameError/500
    missing_empty = client.post("/api/approvals/appr-missing/decide", content=b"")
    assert missing_empty.status_code == 404

    missing_bad = client.post("/api/approvals/appr-missing/decide", content=b"{not-json")
    assert missing_bad.status_code == 404

    # /a2a JSON-RPC error handling
    unknown_method = client.post(
        "/a2a",
        json={"jsonrpc": "2.0", "id": "rpc-1", "method": "tasks/nonexistent", "params": {}},
    )
    assert unknown_method.status_code == 400
    err_body = unknown_method.json()
    assert err_body["jsonrpc"] == "2.0"
    assert err_body["id"] == "rpc-1"
    assert err_body["error"]["code"] == -32601

    malformed_a2a = client.post("/a2a", content=b"{bad", headers={"Content-Type": "application/json"})
    assert malformed_a2a.status_code == 400
    assert malformed_a2a.json()["error"]["code"] == -32700


# ---------------------------------------------------------------------------
# H7: OAuth XSS Escaping & /sandbox/authorize Removal
# ---------------------------------------------------------------------------


def test_h7_oauth_callback_escapes_xss_and_sandbox_authorize_returns_404(monkeypatch):
    client = TestClient(main.app)
    xss_payload = "<script>alert(1)</script>"

    # Provider OAuth error query param escaping
    gh_err = client.get("/oauth/callback/github", params={"error": xss_payload})
    assert gh_err.status_code == 400
    assert "<script>" not in gh_err.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in gh_err.text

    # Provider OAuth exception path escaping
    monkeypatch.setattr(
        connectors_routes,
        "complete_live_provider_oauth",
        AsyncMock(side_effect=RuntimeError(xss_payload)),
    )
    gh_exc = client.get("/oauth/callback/github", params={"code": "c", "state": "s"})
    assert gh_exc.status_code == 400
    assert "<script>" not in gh_exc.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in gh_exc.text

    # Remote MCP OAuth error query param & exception escaping
    mcp_err = client.get("/oauth/callback/mcp/linear", params={"error": xss_payload})
    assert mcp_err.status_code == 400
    assert "<script>" not in mcp_err.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in mcp_err.text

    monkeypatch.setattr(
        connectors_routes,
        "complete_remote_mcp_oauth",
        AsyncMock(side_effect=RuntimeError(xss_payload)),
    )
    mcp_exc = client.get("/oauth/callback/mcp/linear", params={"code": "c", "state": "s"})
    assert mcp_exc.status_code == 400
    assert "<script>" not in mcp_exc.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in mcp_exc.text

    # /sandbox/authorize and /api/connectors/sandbox/authorize must be removed (404)
    assert client.get("/sandbox/authorize").status_code == 404
    assert client.get("/api/connectors/sandbox/authorize").status_code == 404


def test_remote_mcp_oauth_accepts_snake_case_return_url_and_web_fallback(monkeypatch):
    client = TestClient(main.app)
    captured: list[str] = []

    async def fake_start_remote_mcp_oauth(**kwargs):
        captured.append(kwargs["return_url"])
        return {"ok": True, "authorizeUrl": "https://mcp.example.com/oauth/authorize"}

    monkeypatch.setattr(connectors_routes, "start_remote_mcp_oauth", fake_start_remote_mcp_oauth)
    monkeypatch.setenv("GLASSREEF_WEB_PUBLIC_URL", "https://reef.glassreef.app")

    # 1. snake_case `return_url` (sent by cloud-studio-client.ts) must be honored
    r1 = client.post(
        "/api/mcp/remote/sentry/oauth/start",
        json={"return_url": "https://reef.glassreef.app/settings"},
    )
    assert r1.status_code == 200
    assert captured[-1] == "https://reef.glassreef.app/settings"

    # 2. camelCase `returnUrl` continues to work
    r2 = client.post(
        "/api/mcp/remote/sentry/oauth/start",
        json={"returnUrl": "https://reef.glassreef.app/governance"},
    )
    assert r2.status_code == 200
    assert captured[-1] == "https://reef.glassreef.app/governance"

    # 3. Omitted returnUrl defaults to GLASSREEF_WEB_PUBLIC_URL/ instead of API-host `/`
    r3 = client.post("/api/mcp/remote/sentry/oauth/start", json={})
    assert r3.status_code == 200
    assert captured[-1] == "https://reef.glassreef.app/"

    # 4. Callback with relative `/` returnUrl resolves against GLASSREEF_WEB_PUBLIC_URL
    monkeypatch.setattr(
        connectors_routes,
        "complete_remote_mcp_oauth",
        AsyncMock(return_value={"ok": True, "returnUrl": "/"}),
    )
    cb = client.get(
        "/oauth/callback/mcp/sentry",
        params={"code": "ok-code", "state": "ok-state"},
        follow_redirects=False,
    )
    assert cb.status_code == 302
    assert cb.headers["location"] == "https://reef.glassreef.app/"


# ---------------------------------------------------------------------------
# H8: Fernet Keys, Unified MCP_TOKEN, & OIDC Startup Secret Validation
# ---------------------------------------------------------------------------


def test_h8_unified_mcp_token_and_oidc_startup_secret_validation(monkeypatch, tmp_path):
    assert main.MCP_TOKEN == deps.MCP_TOKEN
    assert isinstance(main.MCP_TOKEN, str) and len(main.MCP_TOKEN) > 0

    # Invalid 33-char Fernet key fails fast even before OIDC check
    monkeypatch.setenv("GLASSREEF_VAULT_MASTER_KEY", "A" * 33)
    with pytest.raises(RuntimeError, match="44-character"):
        vault.validate_vault_key()
    with pytest.raises(RuntimeError, match="44-character"):
        main.validate_startup_secrets()

    # With OIDC enabled and no secrets configured, all secret helpers & startup validation fail fast
    monkeypatch.delenv("GLASSREEF_VAULT_MASTER_KEY", raising=False)
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")

    with pytest.raises(RuntimeError):
        main.validate_startup_secrets()
    with pytest.raises(RuntimeError):
        vault.validate_vault_key()
    with pytest.raises(RuntimeError):
        vault.encrypt_secret("secret-val")
    with pytest.raises(RuntimeError):
        auth.mint_profile_identity_jwt(
            tenant_id="t1",
            dept_id="eng",
            sponsor_sub="user@example.com",
            profile_name="reef",
        )
    with pytest.raises(RuntimeError):
        dispatch_queue._dispatch_secret()
    with pytest.raises(RuntimeError):
        main._ws_ticket_secret()

    # Valid 44-char Fernet key via env satisfies all checks
    valid_key = Fernet.generate_key().decode("utf-8")
    assert len(valid_key) == 44
    monkeypatch.setenv("GLASSREEF_VAULT_MASTER_KEY", valid_key)
    vault._fernet_for_key.cache_clear()

    main.validate_startup_secrets()
    vault.validate_vault_key()
    ct = vault.encrypt_secret("oauth-tok-123")
    assert vault.decrypt_secret(ct) == "oauth-tok-123"
    minted = auth.mint_profile_identity_jwt(
        tenant_id="t1",
        dept_id="eng",
        sponsor_sub="user@example.com",
        profile_name="reef",
    )
    assert minted["token"]
    # M8: Derived purpose keys are non-empty, domain-separated from each other, and distinct from the raw vault master key.
    assert dispatch_queue._dispatch_secret() != valid_key.encode("utf-8")
    assert main._ws_ticket_secret() != valid_key.encode("utf-8")
    assert dispatch_queue._dispatch_secret() != main._ws_ticket_secret()

    # Valid 44-char Fernet key via GLASSREEF_VAULT_MASTER_KEY_FILE also succeeds
    monkeypatch.delenv("GLASSREEF_VAULT_MASTER_KEY", raising=False)
    key_file = Path(tmp_path) / "vault_master.key"
    key_file.write_text(valid_key + "\n", encoding="utf-8")
    monkeypatch.setenv("GLASSREEF_VAULT_MASTER_KEY_FILE", str(key_file))
    vault._fernet_for_key.cache_clear()

    assert vault.get_vault_master_key() == valid_key
    main.validate_startup_secrets()
    assert vault.decrypt_secret(vault.encrypt_secret("file-key-ok")) == "file-key-ok"
