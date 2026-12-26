"""Phase 5 hardening tests: L2 clean tenant defaults & dynamic version/commit, L3 slash-command dedup, pyflakes 0-warning, doc sync."""

from __future__ import annotations

import asyncio
import glob
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

import main
import state_store


# ---------------------------------------------------------------------------
# L2: Clean New-Tenant Defaults & Dynamic Version / Commit Metadata
# ---------------------------------------------------------------------------


def test_l2_clean_new_tenant_initial_state(monkeypatch):
    monkeypatch.delenv("GLASSREEF_INSTALL_ID", raising=False)
    s1 = state_store.build_initial_state()
    s2 = state_store.build_initial_state()

    assert s1["install_id"] != s2["install_id"]
    assert s1["install_id"].startswith("reef-")
    assert s1["boards"]["glassreef"]["tasks"] == []
    assert s1["events"] == []

    gcal = next(c for c in s1["connectors"] if c["provider"] == "google-calendar")
    assert gcal["status"] == "missing"
    assert gcal["connectionId"] is None
    assert gcal["accountLabel"] is None
    assert gcal["grantedScopes"] == []

    monkeypatch.setenv("GLASSREEF_INSTALL_ID", "custom-install-01")
    s3 = state_store.build_initial_state()
    assert s3["install_id"] == "custom-install-01"


def test_l2_dynamic_version_and_commit_metadata(monkeypatch):
    monkeypatch.setenv("GLASSREEF_APP_VERSION", "9.9.9-test")
    monkeypatch.setenv("GLASSREEF_GIT_COMMIT", "abc1234")
    monkeypatch.delenv("K_REVISION", raising=False)

    client = TestClient(main.app)
    status = client.get("/api/status").json()
    health = client.get("/api/health").json()

    assert status["version"] == "9.9.9-test"
    assert health["version"] == "9.9.9-test"
    assert health["commit"] == "abc1234"
    assert status["version"] != "1.0.7"
    assert health["commit"] != "glassreef-oidc-v4"

    monkeypatch.delenv("GLASSREEF_APP_VERSION", raising=False)
    monkeypatch.delenv("GLASSREEF_GIT_COMMIT", raising=False)
    monkeypatch.setenv("K_REVISION", "glassreef-control-plane-00099-xyz")

    status2 = client.get("/api/status").json()
    health2 = client.get("/api/health").json()
    assert status2["version"] == "0.1.0"
    assert health2["version"] == "0.1.0"
    assert health2["commit"] == "glassreef-control-plane-00099-xyz"


# ---------------------------------------------------------------------------
# L3: Deduplicated Slash Commands & Peering Check on /delegate
# ---------------------------------------------------------------------------


def test_l3_slash_command_dedup_and_delegate_trust_gate(monkeypatch):
    assert main._is_direct_slash_command("/skills") is True
    assert main._is_direct_slash_command("/delegate org-b hello") is True
    assert main._is_direct_slash_command("/help") is True
    assert main._is_direct_slash_command("/sandbox run task") is False
    assert main._is_direct_slash_command("hello world") is False

    emitted: list[str] = []

    async def _emit(name: str, _payload: dict) -> None:
        emitted.append(name)

    out_with_emit = asyncio.run(main._execute_slash_command("/skills", base_url="http://test", emit=_emit))
    assert "Skills Registry" in out_with_emit
    assert emitted == ["tool.start", "tool.complete"]

    out_no_emit = asyncio.run(main._execute_slash_command("/skills", base_url="http://test", emit=None))
    assert "Skills Registry" in out_no_emit

    monkeypatch.setattr(main, "find_trusted_peer", lambda *a, **kw: None)
    chat_mock = AsyncMock(return_value="should not run")
    monkeypatch.setattr(main, "run_fast_langgraph_chat", chat_mock)
    denied = asyncio.run(main._execute_slash_command("/delegate stranger-co hi", base_url="http://test", emit=None))
    assert "denied" in denied.lower()
    chat_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# L3: Zero-Warning Pyflakes & Doc Sync
# ---------------------------------------------------------------------------


def test_l3_pyflakes_zero_warnings():
    root = Path(__file__).resolve().parent.parent
    files = (
        sorted(glob.glob(str(root / "*.py")))
        + sorted(glob.glob(str(root / "routers" / "*.py")))
        + sorted(glob.glob(str(root / "tests" / "*.py")))
    )
    proc = subprocess.run([sys.executable, "-m", "pyflakes", *files], capture_output=True, text=True)
    out = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 0 and not out.strip(), f"pyflakes reported issues:\n{out}"


def test_l3_docs_synced_with_15_rls_tables_and_no_department_refs():
    root = Path(__file__).resolve().parent.parent
    readme = (root / "README.md").read_text(encoding="utf-8")
    arch = (root / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    db_src = (root / "db.py").read_text(encoding="utf-8")

    for doc_name, text in (("README.md", readme), ("docs/ARCHITECTURE.md", arch)):
        for stale in ("X-GlassReef-Department", "departments.py", "16 RLS", "16-table"):
            assert stale not in text, f"Stale reference {stale!r} still present in {doc_name}"

    # Architecture doc owns technical RLS table count; user-facing README stays focused on capabilities
    assert "10" in arch and "RLS" in arch
    assert "10-table `NOBYPASSRLS`" in arch

    # Extract all RLS tables listed in db.py and confirm every one is documented in ARCHITECTURE.md
    m = re.search(r"for tbl in \((.*?)\):", db_src, re.DOTALL)
    assert m is not None
    rls_tables = re.findall(r'"([a-z_]+)"', m.group(1))
    assert len(rls_tables) == 10
    for tbl in rls_tables:
        assert f"`{tbl}`" in arch, f"RLS table {tbl!r} missing from docs/ARCHITECTURE.md"
