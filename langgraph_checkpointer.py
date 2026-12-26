"""Durable LangGraph checkpointing backed by Neon Postgres (with MemorySaver fallback).

All checkpoint thread IDs are strictly prefixed with `<tenant_id>:` so one tenant
can never read, inspect, or resume another tenant's LangGraph execution state.
"""

from __future__ import annotations

import contextlib
import os
from typing import Any, AsyncIterator

from langgraph.checkpoint.memory import MemorySaver

_MEMORY_SAVER = MemorySaver()
_PG_SETUP_DONE = False


def make_thread_id(tenant_id: str, session_id: str) -> str:
    clean_tenant = (tenant_id or "reef-default").strip()
    clean_session = (session_id or "reef-main").strip()
    if clean_session.startswith(f"{clean_tenant}:"):
        return clean_session
    return f"{clean_tenant}:{clean_session}"


def verify_thread_belongs_to_tenant(thread_id: str, tenant_id: str) -> bool:
    clean_tenant = (tenant_id or "reef-default").strip()
    return bool(thread_id) and thread_id.startswith(f"{clean_tenant}:")


def _database_url() -> str:
    return (os.getenv("DATABASE_URL") or "").strip()


def is_postgres_checkpointing_enabled() -> bool:
    return bool(_database_url())


@contextlib.asynccontextmanager
async def open_async_checkpointer() -> AsyncIterator[Any]:
    """Yield a tenant-ready AsyncPostgresSaver when DATABASE_URL is set, else MemorySaver."""
    global _PG_SETUP_DONE
    db_url = _database_url()
    if not db_url:
        yield _MEMORY_SAVER
        return

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async with AsyncPostgresSaver.from_conn_string(db_url) as saver:
        if not _PG_SETUP_DONE:
            await saver.setup()
            _PG_SETUP_DONE = True
        yield saver


async def list_session_checkpoints(tenant_id: str, session_id: str, limit: int = 10) -> list[dict[str, Any]]:
    """Return recent LangGraph checkpoint summaries for a tenant-scoped session."""
    thread_id = make_thread_id(tenant_id, session_id)
    config = {"configurable": {"thread_id": thread_id}}
    items: list[dict[str, Any]] = []
    async with open_async_checkpointer() as saver:
        async for cp_tuple in saver.alist(config, limit=limit):
            cp = cp_tuple.checkpoint or {}
            meta = cp_tuple.metadata or {}
            items.append(
                {
                    "checkpoint_id": cp.get("id"),
                    "thread_id": thread_id,
                    "ts": cp.get("ts"),
                    "step": meta.get("step"),
                    "source": meta.get("source"),
                    "writes": list((meta.get("writes") or {}).keys()) if isinstance(meta.get("writes"), dict) else [],
                }
            )
    return items
