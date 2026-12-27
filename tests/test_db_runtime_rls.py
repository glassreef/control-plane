"""Unit tests for GLASSREEF_DB_RUNTIME_URL separation, NOBYPASSRLS tenant_conn, and list_active_tenant_ids."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest

import db
import langgraph_checkpointer as lgcp


class _FakeCursor:
    def __init__(self, *, rows: list[dict[str, Any]] | None = None, fail_on: str | None = None):
        self.executed: list[tuple[str, Any]] = []
        self._rows = list(rows or [])
        self._fail_on = fail_on

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        if self._fail_on and self._fail_on in sql:
            raise psycopg.errors.UndefinedFunction("function list_active_tenant_ids() does not exist")

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeConn:
    def __init__(self, cursor: _FakeCursor):
        self.closed = False
        self.broken = False
        self._cursor = cursor

    @contextmanager
    def transaction(self):
        yield self

    def cursor(self, **_kwargs):
        return self._cursor

    def close(self) -> None:
        self.closed = True


def test_runtime_url_precedence_and_postgres_enabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GLASSREEF_DB_RUNTIME_URL", raising=False)
    assert db.get_database_url() == ""
    assert db.get_runtime_database_url() == ""
    assert db.has_dedicated_runtime_db_url() is False
    assert db.is_postgres_enabled() is False

    monkeypatch.setenv("DATABASE_URL", "postgresql://owner:pw@host:5432/reef")
    assert db.get_database_url() == "postgresql://owner:pw@host:5432/reef"
    assert db.get_runtime_database_url() == "postgresql://owner:pw@host:5432/reef"
    assert db.has_dedicated_runtime_db_url() is False
    assert db.is_postgres_enabled() is True
    assert lgcp._database_url() == "postgresql://owner:pw@host:5432/reef"

    monkeypatch.setenv("GLASSREEF_DB_RUNTIME_URL", "postgresql://reef_runtime:pw@host:5432/reef")
    assert db.get_runtime_database_url() == "postgresql://reef_runtime:pw@host:5432/reef"
    assert db.has_dedicated_runtime_db_url() is True
    assert db.is_postgres_enabled() is True
    assert lgcp._database_url() == "postgresql://reef_runtime:pw@host:5432/reef"

    # Runtime-only mode (no owner DATABASE_URL): Postgres is enabled, init_db skips DDL cleanly
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert db.is_postgres_enabled() is True
    assert db.init_db() is False


def test_tenant_conn_sets_local_role_only_on_owner_url(monkeypatch: pytest.MonkeyPatch):
    cur_owner = _FakeCursor()
    conn_owner = _FakeConn(cur_owner)
    monkeypatch.setattr(db, "_checkout_pg_conn", lambda: conn_owner)
    monkeypatch.setattr(db, "_return_pg_conn", lambda _c: None)

    monkeypatch.setenv("DATABASE_URL", "postgresql://owner:pw@host:5432/reef")
    monkeypatch.delenv("GLASSREEF_DB_RUNTIME_URL", raising=False)
    with db.tenant_conn("tenant-alpha"):
        pass
    sqls_owner = [s for s, _ in cur_owner.executed]
    assert "SET LOCAL ROLE reef_tenant_rls" in sqls_owner
    assert any("app.current_tenant_id" in s for s in sqls_owner)

    cur_runtime = _FakeCursor()
    conn_runtime = _FakeConn(cur_runtime)
    monkeypatch.setattr(db, "_checkout_pg_conn", lambda: conn_runtime)
    monkeypatch.setenv("GLASSREEF_DB_RUNTIME_URL", "postgresql://reef_runtime:pw@host:5432/reef")
    with db.tenant_conn("tenant-beta"):
        pass
    sqls_runtime = [s for s, _ in cur_runtime.executed]
    assert "SET LOCAL ROLE reef_tenant_rls" not in sqls_runtime
    assert any("app.current_tenant_id" in s for s in sqls_runtime)
    assert cur_runtime.executed[-1][1] == ("tenant-beta",)


def test_list_all_tenant_ids_uses_security_definer_and_falls_back(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GLASSREEF_DB_RUNTIME_URL", "postgresql://reef_runtime:pw@host:5432/reef")

    cur_ok = _FakeCursor(rows=[{"tenant_id": "reef-a"}, {"tenant_id": "reef-b"}])

    @contextmanager
    def _fake_raw_ok():
        yield _FakeConn(cur_ok)

    monkeypatch.setattr(db, "raw_pg_conn", _fake_raw_ok)
    assert db.list_all_tenant_ids_pg() == ["reef-a", "reef-b"]
    assert any("list_active_tenant_ids()" in s for s, _ in cur_ok.executed)

    cur_fallback = _FakeCursor(
        rows=[{"tenant_id": "reef-legacy"}],
        fail_on="list_active_tenant_ids()",
    )

    @contextmanager
    def _fake_raw_fallback():
        yield _FakeConn(cur_fallback)

    monkeypatch.setattr(db, "raw_pg_conn", _fake_raw_fallback)
    assert db.list_all_tenant_ids_pg() == ["reef-legacy"]
    assert any("SELECT DISTINCT tenant_id FROM tenant_state" in s for s, _ in cur_fallback.executed)


def test_architecture_docs_cover_runtime_url_and_topologies():
    root = Path(__file__).resolve().parent.parent
    arch = (root / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    self_hosting = (root / "docs" / "SELF_HOSTING.md").read_text(encoding="utf-8")

    for token in (
        "GLASSREEF_DB_RUNTIME_URL",
        "list_active_tenant_ids()",
        "A. Shared SaaS",
        "B. Dedicated Control Plane + Shared Postgres",
        "C. Dedicated Stack / Silo",
    ):
        assert token in arch, f"Missing {token!r} in docs/ARCHITECTURE.md"

    assert "GLASSREEF_DB_RUNTIME_URL" in self_hosting
    assert "CREATE ROLE reef_runtime LOGIN NOBYPASSRLS" in self_hosting
