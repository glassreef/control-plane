"""Pluggable `DispatchBackend` interface for Kanban & Cron Routine execution.

Built-in adapters:
- `LocalAsyncDispatcher`: Bounded `asyncio.Semaphore` worker over Postgres `SKIP LOCKED`
- `CloudTasksDispatcher`: GCP Cloud Tasks HTTP push queue (lazy `google.auth` import)

Custom adapters (e.g. AWS SQS, Azure Service Bus) can be registered via
`register_dispatch_backend()` or loaded at startup via `GLASSREEF_DISPATCH_BACKEND=pkg.mod:ClassName`.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import re
from abc import ABC, abstractmethod
from threading import Lock
from typing import Awaitable, Callable

import httpx

logger = logging.getLogger("reef.adapters.dispatch")

_SPEC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")
_REGISTRY_LOCK = Lock()
_CUSTOM_BACKENDS: dict[str, DispatchBackend] = {}
_LOCAL_SEMAPHORE: asyncio.Semaphore | None = None


def _get_local_semaphore() -> asyncio.Semaphore:
    global _LOCAL_SEMAPHORE
    if _LOCAL_SEMAPHORE is None:
        max_conc = max(1, int(os.getenv("GLASSREEF_MAX_CONCURRENT_DISPATCHES", "5")))
        _LOCAL_SEMAPHORE = asyncio.Semaphore(max_conc)
    return _LOCAL_SEMAPHORE


class DispatchBackend(ABC):
    """Narrow trigger boundary for durably queued dispatch jobs."""

    @property
    @abstractmethod
    def backend_name(self) -> str: ...

    @abstractmethod
    async def enqueue(
        self,
        *,
        job_id: str,
        tenant_id: str,
        public_base_url: str,
        signature: str,
        local_executor: Callable[[str, str], Awaitable[None]],
    ) -> bool:
        """Schedule execution of an already-persisted durable dispatch job."""


class LocalAsyncDispatcher(DispatchBackend):
    """In-process bounded async dispatcher backed by Postgres `SKIP LOCKED`."""

    @property
    def backend_name(self) -> str:
        return "local"

    async def enqueue(
        self,
        *,
        job_id: str,
        tenant_id: str,
        public_base_url: str,
        signature: str,
        local_executor: Callable[[str, str], Awaitable[None]],
    ) -> bool:
        async def _bounded_run() -> None:
            async with _get_local_semaphore():
                await local_executor(tenant_id, job_id)

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(_bounded_run())
        except RuntimeError:
            return False
        return True


class CloudTasksDispatcher(DispatchBackend):
    """Google Cloud Tasks HTTP push dispatcher with lazy `google.auth` import & local fallback."""

    def __init__(self, queue_path: str | None = None) -> None:
        self._queue_path = queue_path
        self._fallback = LocalAsyncDispatcher()

    @property
    def backend_name(self) -> str:
        return "cloud_tasks"

    async def enqueue(
        self,
        *,
        job_id: str,
        tenant_id: str,
        public_base_url: str,
        signature: str,
        local_executor: Callable[[str, str], Awaitable[None]],
    ) -> bool:
        import base64

        queue_path = (self._queue_path or os.getenv("CLOUD_TASKS_QUEUE", "")).strip()
        base = (public_base_url or os.getenv("GLASSREEF_PUBLIC_BASE_URL", "")).strip().rstrip("/")
        if queue_path and base:
            try:
                import google.auth
                import google.auth.transport.requests

                creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
                auth_req = google.auth.transport.requests.Request()
                creds.refresh(auth_req)
                token = str(creds.token)

                payload = json.dumps({"job_id": job_id, "tenant_id": tenant_id}).encode("utf-8")
                target_url = f"{base}/internal/dispatch/execute"
                task_body = {
                    "task": {
                        "httpRequest": {
                            "httpMethod": "POST",
                            "url": target_url,
                            "headers": {
                                "Content-Type": "application/json",
                                "X-GlassReef-Dispatch-Signature": signature,
                                "X-GlassReef-Tenant-Id": tenant_id,
                            },
                            "body": base64.b64encode(payload).decode("ascii"),
                        }
                    }
                }
                url = f"https://cloudtasks.googleapis.com/v2/{queue_path}/tasks"
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(
                        url,
                        json=task_body,
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    )
                if resp.status_code in (200, 201):
                    return True
                raise RuntimeError(f"Cloud Tasks HTTP {resp.status_code}: {resp.text[:240]}")
            except Exception as exc:
                logger.warning("Cloud Tasks enqueue failed for %s (%s); falling back to local worker", job_id, exc)

        return await self._fallback.enqueue(
            job_id=job_id,
            tenant_id=tenant_id,
            public_base_url=public_base_url,
            signature=signature,
            local_executor=local_executor,
        )


def register_dispatch_backend(name: str, backend: DispatchBackend) -> None:
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("DispatchBackend name cannot be empty.")
    with _REGISTRY_LOCK:
        _CUSTOM_BACKENDS[key] = backend


def unregister_dispatch_backend(name: str) -> bool:
    key = (name or "").strip().lower()
    with _REGISTRY_LOCK:
        return _CUSTOM_BACKENDS.pop(key, None) is not None


def _load_dispatch_spec(spec: str) -> DispatchBackend | None:
    if not _SPEC_RE.match(spec):
        logger.warning("Ignoring invalid DispatchBackend plugin spec: %r", spec)
        return None
    mod_path, attr = spec.split(":", 1)
    mod = importlib.import_module(mod_path)
    target = getattr(mod, attr)
    inst = target() if callable(target) else target
    if not isinstance(inst, DispatchBackend):
        raise TypeError(f"{spec} did not return a DispatchBackend instance")
    return inst


def get_dispatch_backend(backend_override: str | None = None) -> DispatchBackend:
    """Resolve the active `DispatchBackend` from `GLASSREEF_DISPATCH_BACKEND` or Cloud Tasks env."""
    backend = (
        backend_override
        if backend_override is not None
        else os.getenv("GLASSREEF_DISPATCH_BACKEND", "")
    ).strip()
    low = backend.lower()

    if low:
        with _REGISTRY_LOCK:
            custom = _CUSTOM_BACKENDS.get(low)
        if custom is not None:
            return custom
        if ":" in backend:
            loaded = _load_dispatch_spec(backend)
            if loaded is not None:
                return loaded
        if low == "local":
            return LocalAsyncDispatcher()
        if low == "cloud_tasks":
            return CloudTasksDispatcher()

    if os.getenv("CLOUD_TASKS_QUEUE", "").strip():
        return CloudTasksDispatcher()
    return LocalAsyncDispatcher()
