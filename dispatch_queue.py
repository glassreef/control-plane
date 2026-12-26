"""Cloud-portable durable Kanban dispatch queue abstraction.

Backends:
1. `CloudTasksDispatchQueue` (GCP Cloud Run): Enqueues an HTTP POST task to
   `{PUBLIC_BASE_URL}/internal/dispatch/{job_id}` so Cloud Run keeps `--cpu-throttling`
   (zero idle CPU billing), gives every card a dedicated request lifecycle, and enforces
   queue-level concurrency + exponential backoff retries.
2. `LocalWorkerDispatchQueue` (Docker Compose / Self-Hosted / Unit Tests): Runs jobs
   in a bounded `asyncio.Semaphore` worker pool backed by Postgres `kanban_dispatch_jobs`
   (or an in-memory registry when Postgres is disabled in unit tests).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import httpx

from auth import is_oidc_enabled
from db import (
    claim_dispatch_job_pg,
    complete_dispatch_job_pg,
    enqueue_dispatch_job_pg,
    heartbeat_dispatch_job_pg,
    is_postgres_enabled,
    list_dispatch_jobs_pg,
    reclaim_stale_dispatch_jobs_pg,
)
from vault import get_vault_master_key

logger = logging.getLogger("reef.dispatch")

CLOUD_TASKS_QUEUE = os.getenv("CLOUD_TASKS_QUEUE", "").strip()
PUBLIC_BASE_URL = os.getenv("GLASSREEF_PUBLIC_BASE_URL", "").strip().rstrip("/")
MAX_CONCURRENT_DISPATCHES = max(1, int(os.getenv("GLASSREEF_MAX_CONCURRENT_DISPATCHES", "5")))
DISPATCH_LEASE_SECONDS = max(60, int(os.getenv("GLASSREEF_DISPATCH_LEASE_SECONDS", "300")))

# In-memory fallback store used ONLY when DATABASE_URL is unset (unit tests / local dev without PG)
_mem_jobs: dict[str, dict[str, Any]] = {}
_mem_active_keys: set[str] = set()
_local_semaphore: asyncio.Semaphore | None = None


def _dispatch_secret() -> bytes:
    raw = (
        os.getenv("GLASSREEF_DISPATCH_SECRET", "").strip()
        or os.getenv("WS_TICKET_SECRET", "").strip()
        or os.getenv("GLASSREEF_VAULT_KEY", "").strip()
        or get_vault_master_key()
    )
    if not raw:
        if is_oidc_enabled():
            raise RuntimeError(
                "GLASSREEF_DISPATCH_SECRET (or WS_TICKET_SECRET / GLASSREEF_VAULT_KEY / GLASSREEF_VAULT_MASTER_KEY) "
                "is required when OIDC authentication is enabled"
            )
        raw = "reef-dev-dispatch-secret-change-me"
    return raw.encode("utf-8")


def sign_dispatch_job(job_id: str, tenant_id: str) -> str:
    msg = f"{tenant_id}|{job_id}".encode("utf-8")
    return hmac.new(_dispatch_secret(), msg, hashlib.sha256).hexdigest()


def verify_dispatch_signature(job_id: str, tenant_id: str, signature: str | None) -> bool:
    if not signature or not job_id or not tenant_id:
        return False
    expected = sign_dispatch_job(job_id, tenant_id)
    return hmac.compare_digest(expected, signature.strip())


def _get_local_semaphore() -> asyncio.Semaphore:
    global _local_semaphore
    if _local_semaphore is None:
        _local_semaphore = asyncio.Semaphore(MAX_CONCURRENT_DISPATCHES)
    return _local_semaphore


def _get_gcp_access_token() -> str:
    """Obtain an OAuth2 access token from ADC / GCE metadata server for Cloud Tasks REST API."""
    import google.auth
    from google.auth.transport.requests import Request as GoogleAuthRequest

    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not creds.valid:
        creds.refresh(GoogleAuthRequest())
    return str(creds.token)


async def _enqueue_cloud_task(
    *,
    job_id: str,
    tenant_id: str,
    public_base_url: str,
    queue_path: str,
) -> bool:
    target_url = f"{public_base_url.rstrip('/')}/internal/dispatch/{job_id}"
    sig = sign_dispatch_job(job_id, tenant_id)
    payload = {
        "task": {
            "httpRequest": {
                "httpMethod": "POST",
                "url": target_url,
                "headers": {
                    "Content-Type": "application/json",
                    "X-GlassReef-Tenant-Id": tenant_id,
                    "X-GlassReef-Dispatch-Sig": sig,
                },
            }
        }
    }
    token = await asyncio.to_thread(_get_gcp_access_token)
    api_url = f"https://cloudtasks.googleapis.com/v2/{queue_path.lstrip('/')}/tasks"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            api_url,
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
        )
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"Cloud Tasks enqueue failed ({resp.status_code}): {resp.text[:300]}")
    return True


def create_durable_job(
    *,
    tenant_id: str,
    board_slug: str,
    task_id: str,
    assigned_profile: str,
    sponsor_sub: str | None = None,
    max_attempts: int = 3,
    job_kind: str = "kanban_card",
) -> tuple[dict[str, Any] | None, bool]:
    """Persist a durable dispatch job (Postgres RLS when enabled, in-memory fallback for unit tests)."""
    if is_postgres_enabled():
        return enqueue_dispatch_job_pg(
            tenant_id=tenant_id,
            board_slug=board_slug,
            task_id=task_id,
            assigned_profile=assigned_profile,
            sponsor_sub=sponsor_sub,
            max_attempts=max_attempts,
            job_kind=job_kind,
        )
    key = f"{tenant_id}:{board_slug}:{task_id.upper()}"
    if key in _mem_active_keys:
        existing = next(
            (
                j
                for j in _mem_jobs.values()
                if j["tenant_id"] == tenant_id
                and j["board_slug"] == board_slug
                and j["task_id"].upper() == task_id.upper()
                and j["status"] in ("queued", "running")
            ),
            None,
        )
        return existing, False
    job_id = f"dj-{secrets.token_hex(6)}"
    now = int(time.time() * 1000)
    job = {
        "job_id": job_id,
        "tenant_id": tenant_id,
        "board_slug": board_slug,
        "task_id": task_id,
        "job_kind": job_kind,
        "assigned_profile": assigned_profile,
        "sponsor_sub": sponsor_sub,
        "status": "queued",
        "attempts": 0,
        "max_attempts": max_attempts,
        "created_at": now,
        "updated_at": now,
    }
    _mem_jobs[job_id] = job
    _mem_active_keys.add(key)
    return job, True


def claim_durable_job(tenant_id: str, job_id: str) -> dict[str, Any] | None:
    if is_postgres_enabled():
        return claim_dispatch_job_pg(
            tenant_id=tenant_id,
            job_id=job_id,
            lease_seconds=DISPATCH_LEASE_SECONDS,
        )
    job = _mem_jobs.get(job_id)
    if not job or job["tenant_id"] != tenant_id or job["status"] != "queued":
        return None
    job["status"] = "running"
    job["attempts"] = int(job.get("attempts", 0)) + 1
    job["updated_at"] = int(time.time() * 1000)
    return dict(job)


def heartbeat_durable_job(tenant_id: str, job_id: str) -> bool:
    if is_postgres_enabled():
        return heartbeat_dispatch_job_pg(
            tenant_id=tenant_id,
            job_id=job_id,
            lease_seconds=DISPATCH_LEASE_SECONDS,
        )
    job = _mem_jobs.get(job_id)
    if job and job["tenant_id"] == tenant_id and job["status"] == "running":
        job["updated_at"] = int(time.time() * 1000)
        return True
    return False


def complete_durable_job(
    tenant_id: str,
    job_id: str,
    status: str,
    last_error: str | None = None,
) -> bool:
    if is_postgres_enabled():
        return complete_dispatch_job_pg(
            tenant_id=tenant_id,
            job_id=job_id,
            status=status,
            last_error=last_error,
        )
    job = _mem_jobs.get(job_id)
    if not job or job["tenant_id"] != tenant_id:
        return False
    job["status"] = status
    job["last_error"] = last_error
    job["updated_at"] = int(time.time() * 1000)
    key = f"{tenant_id}:{job['board_slug']}:{job['task_id'].upper()}"
    _mem_active_keys.discard(key)
    return True


def reclaim_stale_jobs(tenant_id: str) -> list[dict[str, Any]]:
    if is_postgres_enabled():
        return reclaim_stale_dispatch_jobs_pg(tenant_id)
    return []


def list_durable_jobs(tenant_id: str, limit: int = 50) -> list[dict[str, Any]]:
    if is_postgres_enabled():
        return list_dispatch_jobs_pg(tenant_id, limit=limit)
    return [dict(j) for j in _mem_jobs.values() if j["tenant_id"] == tenant_id][-limit:]


async def trigger_existing_job(
    *,
    job_id: str,
    tenant_id: str,
    public_base_url: str,
    local_executor: Callable[[str, str], Awaitable[None]],
) -> bool:
    """Trigger Cloud Tasks (or local bounded worker) for an already-persisted queued job."""
    queue_path = os.getenv("CLOUD_TASKS_QUEUE", CLOUD_TASKS_QUEUE).strip()
    base = (public_base_url or PUBLIC_BASE_URL).strip().rstrip("/")
    if queue_path and base:
        try:
            await _enqueue_cloud_task(
                job_id=job_id,
                tenant_id=tenant_id,
                public_base_url=base,
                queue_path=queue_path,
            )
            return True
        except Exception as exc:
            logger.warning("Cloud Tasks enqueue failed for %s (%s); falling back to local worker", job_id, exc)

    async def _bounded_run() -> None:
        async with _get_local_semaphore():
            await local_executor(tenant_id, job_id)

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_bounded_run())
    except RuntimeError:
        return False
    return True


async def enqueue_and_trigger_dispatch(
    *,
    tenant_id: str,
    board_slug: str,
    task_id: str,
    assigned_profile: str,
    sponsor_sub: str | None,
    public_base_url: str,
    local_executor: Callable[[str, str], Awaitable[None]],
    job_kind: str = "kanban_card",
) -> tuple[dict[str, Any] | None, bool]:
    """Durably enqueue a Kanban or Cron Routine dispatch job and trigger Cloud Tasks or local worker."""
    if os.getenv("GLASSREEF_DISABLE_AUTO_DISPATCH", "").lower() in ("1", "true", "yes"):
        return None, False

    job, created = create_durable_job(
        tenant_id=tenant_id,
        board_slug=board_slug,
        task_id=task_id,
        assigned_profile=assigned_profile,
        sponsor_sub=sponsor_sub,
        job_kind=job_kind,
    )
    if not job or not created:
        return job, False

    triggered = await trigger_existing_job(
        job_id=job["job_id"],
        tenant_id=tenant_id,
        public_base_url=public_base_url,
        local_executor=local_executor,
    )
    return job, triggered


# ---------------------------------------------------------------------------
# Lightweight 5-field Cron Matcher (zero external dependencies)
# ---------------------------------------------------------------------------

def _cron_field_matches(field: str, value: int, *, min_val: int, max_val: int) -> bool:
    field = field.strip()
    if field == "*":
        return True
    for part in field.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            base, step_str = part.split("/", 1)
            try:
                step = max(1, int(step_str))
            except ValueError:
                continue
        else:
            base = part

        if base == "*":
            if (value - min_val) % step == 0:
                return True
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            try:
                lo, hi = int(lo_s), int(hi_s)
            except ValueError:
                continue
            if lo <= value <= hi and (value - lo) % step == 0:
                return True
        else:
            try:
                num = int(base)
            except ValueError:
                continue
            if num == 7 and max_val == 6:
                num = 0
            if value == num:
                return True
    return False


def _extract_cron_expr(schedule: Any) -> str:
    if isinstance(schedule, dict):
        kind = str(schedule.get("kind") or "").lower()
        if kind == "interval":
            mins = max(1, int(schedule.get("minutes") or 60))
            return f"*/{mins} * * * *" if mins < 60 else f"0 */{max(1, mins // 60)} * * *"
        return str(schedule.get("expr") or schedule.get("display") or "").strip()
    raw = str(schedule or "").strip()
    presets = {
        "@hourly": "0 * * * *",
        "@daily": "0 8 * * *",
        "@midnight": "0 0 * * *",
        "@weekly": "0 8 * * 1",
    }
    return presets.get(raw.lower(), raw)


def cron_matches_minute(schedule: Any, dt: datetime) -> bool:
    """Return True if a 5-field cron schedule matches `dt` (UTC)."""
    expr = _extract_cron_expr(schedule)
    parts = expr.split()
    if len(parts) != 5:
        return False
    minute_f, hour_f, dom_f, month_f, dow_f = parts
    # Python weekday(): Mon=0..Sun=6 -> cron dow: Sun=0, Mon=1..Sat=6
    cron_dow = (dt.weekday() + 1) % 7
    return (
        _cron_field_matches(minute_f, dt.minute, min_val=0, max_val=59)
        and _cron_field_matches(hour_f, dt.hour, min_val=0, max_val=23)
        and _cron_field_matches(dom_f, dt.day, min_val=1, max_val=31)
        and _cron_field_matches(month_f, dt.month, min_val=1, max_val=12)
        and _cron_field_matches(dow_f, cron_dow, min_val=0, max_val=6)
    )


def find_due_cron_bucket(schedule: Any, now_utc: datetime | None = None, window_minutes: int = 5) -> str | None:
    """Check the last `window_minutes` minutes ending at `now_utc`; return the matching `YYYY-MM-DDTHH:MM` bucket."""
    ref = (now_utc or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
    for offset in range(max(1, window_minutes)):
        candidate = ref - timedelta(minutes=offset)
        if cron_matches_minute(schedule, candidate):
            return candidate.strftime("%Y-%m-%dT%H:%M")
    return None
