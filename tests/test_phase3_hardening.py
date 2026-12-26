"""Phase 3 hardening tests: M1 remote MCP SSRF, M3 audit chain lock/hygiene, M4 Postgres ephemeral state, M9 WS tickets/URL token/login rate limit."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import urllib.parse
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import audit
import db
import main
import mcp_oauth_client as mcp_cli
from routers import federation_routes


# ---------------------------------------------------------------------------
# M1: Remote MCP SSRF Protection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8080/mcp",
        "http://localhost:8080/mcp",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/mcp",
        "http://192.168.1.10/mcp",
        "http://100.64.0.1/mcp",
        "http://[::1]:8080/mcp",
        "http://[::ffff:127.0.0.1]/mcp",
        "http://control-plane.svc.cluster.local/mcp",
        "ftp://example.com/mcp",
        "https://user:pass@example.com/mcp",
    ],
)
def test_m1_validate_remote_mcp_url_blocks_ssrf_targets(bad_url: str, monkeypatch):
    monkeypatch.delenv("GLASSREEF_REMOTE_MCP_ALLOWED_HOSTS", raising=False)
    with pytest.raises(mcp_cli.UnsafeRemoteMcpUrlError):
        mcp_cli.validate_remote_mcp_url(bad_url)


def test_m1_dns_rebinding_and_register_endpoint_reject_private_ip(monkeypatch):
    monkeypatch.delenv("GLASSREEF_REMOTE_MCP_ALLOWED_HOSTS", raising=False)
    monkeypatch.setattr(
        mcp_cli,
        "_resolve_host_ips",
        lambda host, port: [ipaddress.ip_address("10.1.2.3")],
    )
    with pytest.raises(mcp_cli.UnsafeRemoteMcpUrlError):
        mcp_cli.validate_remote_mcp_url("https://rebind.example.com/mcp")

    client = TestClient(main.app)
    resp = client.post("/api/mcp/remote", json={"name": "evil", "url": "https://rebind.example.com/mcp"})
    assert resp.status_code == 400
    assert "blocked" in resp.json()["detail"].lower()


def test_m1_redirect_ssrf_blocked(monkeypatch):
    monkeypatch.delenv("GLASSREEF_REMOTE_MCP_ALLOWED_HOSTS", raising=False)

    def _fake_dns(host: str, port: int):
        if host == "public.example.com":
            return [ipaddress.ip_address("93.184.216.34")]
        return [ipaddress.ip_address("127.0.0.1")]

    monkeypatch.setattr(mcp_cli, "_resolve_host_ips", _fake_dns)

    # 1. Redirect directly to metadata IP
    redir_meta = MagicMock()
    redir_meta.status_code = 302
    redir_meta.headers = {"location": "http://169.254.169.254/latest/meta-data"}
    mock_client_1 = MagicMock()
    mock_client_1.post = AsyncMock(return_value=redir_meta)
    with pytest.raises(mcp_cli.UnsafeRemoteMcpUrlError):
        asyncio.run(mcp_cli._safe_mcp_request(mock_client_1, "POST", "https://public.example.com/mcp", json={}))

    # 2. Redirect to hostname resolving to loopback
    redir_loop = MagicMock()
    redir_loop.status_code = 302
    redir_loop.headers = {"location": "https://sneaky.example.com/mcp"}
    mock_client_2 = MagicMock()
    mock_client_2.post = AsyncMock(return_value=redir_loop)
    with pytest.raises(mcp_cli.UnsafeRemoteMcpUrlError):
        asyncio.run(mcp_cli._safe_mcp_request(mock_client_2, "POST", "https://public.example.com/mcp", json={}))


# ---------------------------------------------------------------------------
# M3: Audit Chain Advisory Lock, Fail-Loud PG Error & Cross-Tenant Hygiene
# ---------------------------------------------------------------------------


def test_m3_audit_acquires_advisory_lock_and_raises_on_pg_failure(monkeypatch):
    executed_sql: list[tuple[str, tuple]] = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=()):
            executed_sql.append((sql, params))

        def fetchone(self):
            return {"event_hash": "GENESIS"}

    class FakeConn:
        def cursor(self):
            return FakeCursor()

    @contextlib.contextmanager
    def fake_tenant_conn(tid):
        yield FakeConn()

    monkeypatch.setattr(audit, "is_postgres_enabled", lambda: True)
    monkeypatch.setattr(audit, "tenant_conn", fake_tenant_conn)

    audit.record_audit_event(
        tenant_id="tenant-lock",
        actor_type="human",
        actor_id="op@example.com",
        event_type="test.lock",
        target="card-1",
    )
    assert any("pg_advisory_xact_lock" in sql for sql, _ in executed_sql)
    lock_idx = next(i for i, (sql, _) in enumerate(executed_sql) if "pg_advisory_xact_lock" in sql)
    select_idx = next(i for i, (sql, _) in enumerate(executed_sql) if "SELECT event_hash" in sql)
    assert lock_idx < select_idx

    # DB failure must raise instead of silently falling back to _MEM_EVENTS
    @contextlib.contextmanager
    def failing_tenant_conn(tid):
        raise RuntimeError("pg down")
        yield  # pragma: no cover

    monkeypatch.setattr(audit, "tenant_conn", failing_tenant_conn)
    audit._MEM_EVENTS.pop("tenant-err", None)
    with pytest.raises(RuntimeError, match="pg down"):
        audit.record_audit_event(
            tenant_id="tenant-err",
            actor_type="human",
            actor_id="op@example.com",
            event_type="test.err",
            target="card-2",
        )
    assert "tenant-err" not in audit._MEM_EVENTS


def test_m3_federation_delegate_and_webhook_do_not_pollute_target_audit_ledger(monkeypatch):
    recorded: list[dict] = []
    monkeypatch.setattr(federation_routes, "record_audit_event", lambda **kw: recorded.append(kw))
    monkeypatch.setattr(federation_routes, "find_trusted_peer", lambda *a, **kw: None)

    client = TestClient(main.app)

    # Untrusted delegate writes ONLY to caller ledger, never target ledger
    resp = client.post(
        "/api/federation/delegate",
        headers={"X-GlassReef-Tenant-Id": "caller-co"},
        json={"target_tenant": "victim-co", "message": "hello"},
    )
    assert resp.status_code == 403
    assert len(recorded) == 1
    assert recorded[0]["tenant_id"] == "caller-co"
    assert recorded[0]["decision"] == "deny"

    # Untrusted webhook writes ZERO audit events to target ledger
    recorded.clear()
    wh_403 = client.post(
        "/api/webhooks/victim-co/build",
        headers={"X-Webhook-Peer": "stranger-co"},
        content=b"{}",
    )
    assert wh_403.status_code == 403
    assert recorded == []

    # Bad HMAC webhook writes ZERO audit events to target ledger
    monkeypatch.setattr(
        federation_routes,
        "find_trusted_peer",
        lambda *a, **kw: {"webhook_secret": "real-secret"},
    )
    wh_401 = client.post(
        "/api/webhooks/victim-co/build",
        headers={
            "X-Webhook-Peer": "peer-co",
            "X-Webhook-Timestamp": "1700000000",
            "X-Webhook-Signature": "sha256=deadbeef",
        },
        content=b"{}",
    )
    assert wh_401.status_code == 401
    assert recorded == []


# ---------------------------------------------------------------------------
# M4: Ephemeral OAuth/PKCE State Persistence & Single-Use Pop
# ---------------------------------------------------------------------------


def test_m4_ephemeral_state_single_use_and_pkce_replay_blocked(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://kc.example.com/realms/glassreef")

    db.put_ephemeral_state("test_flow", "k1", {"tenant_id": "t-1"}, ttl_seconds=60)
    assert db.pop_ephemeral_state("test_flow", "k1") == {"tenant_id": "t-1"}
    assert db.pop_ephemeral_state("test_flow", "k1") is None

    client = TestClient(main.app)
    auth_resp = client.get(
        "/auth/native/authorize",
        params={
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
            "code_challenge_method": "S256",
            "state": "client-st-1",
            "redirect_uri": "http://localhost:5173/callback",
        },
        follow_redirects=False,
    )
    assert auth_resp.status_code == 302
    loc = auth_resp.headers["location"]
    kc_state = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)["state"][0]

    # First callback consumes state
    cb1 = client.get("/auth/oidc/callback", params={"code": "abc", "state": kc_state}, follow_redirects=False)
    assert cb1.status_code == 302
    # Second callback with same state must be rejected as expired/consumed
    cb2 = client.get("/auth/oidc/callback", params={"code": "abc", "state": kc_state}, follow_redirects=False)
    assert cb2.status_code == 400


# ---------------------------------------------------------------------------
# M9: Single-Use WS Tickets, URL Token Rejection & Password Login Rate Limit
# ---------------------------------------------------------------------------


def test_m9_ws_ticket_is_single_use(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    ticket = main._mint_ws_ticket("tenant-ws", "user@example.com")
    assert main._verify_ws_ticket(ticket) == ("tenant-ws", "user@example.com")
    # Replay of the exact same ticket must fail closed
    assert main._verify_ws_ticket(ticket) is None


def test_m9_ws_rejects_query_token_parameter():
    client = TestClient(main.app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/api/ws?token=secret-jwt-should-be-rejected"):
            pass
    assert exc_info.value.code == 4401


def test_m9_password_login_rate_limiting(monkeypatch):
    monkeypatch.setenv("GLASSREEF_PASSWORD_LOGIN_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("GLASSREEF_PASSWORD_LOGIN_WINDOW_SEC", "60")
    main._reset_password_login_rate_limits()

    async def fake_exchange(username: str, password: str):
        raise main.HTTPException(status_code=401, detail="Invalid credentials")

    monkeypatch.setattr(main, "exchange_keycloak_password", fake_exchange)

    client = TestClient(main.app)
    for _ in range(3):
        r = client.post("/auth/password-login", json={"username": "alice", "password": "wrong"})
        assert r.status_code == 401

    r_limited = client.post("/auth/password-login", json={"username": "alice", "password": "wrong"})
    assert r_limited.status_code == 429
    assert int(r_limited.headers["retry-after"]) >= 1
    main._reset_password_login_rate_limits()
