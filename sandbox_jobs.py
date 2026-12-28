"""Pluggable ephemeral verification sandbox facade.

Delegates execution and artifact retrieval to the active `SandboxRunner` adapter
in `adapters/sandbox.py` (Local Subprocess with fail-closed opt-in, GCP Cloud Run Jobs,
or a custom Kubernetes Job / AWS Fargate adapter).
"""

from __future__ import annotations

import os
import secrets
from typing import Any

from adapters.sandbox import (
    SandboxJobSpec,
    build_scrubbed_sandbox_env as _build_scrubbed_sandbox_env,
    get_sandbox_runner,
    is_unsafe_local_sandbox_allowed as _is_unsafe_local_sandbox_allowed,
)

GCP_PROJECT = os.getenv("GLASSREEF_GCP_PROJECT", "")
GCP_REGION = os.getenv("GLASSREEF_GCP_REGION", "us-central1")
SANDBOX_JOB_NAME = os.getenv("GLASSREEF_SANDBOX_JOB_NAME", "reef-sandbox-runner")
GCS_BUCKET = os.getenv("GCS_BUCKET", "").strip()
SANDBOX_BACKEND = os.getenv("GLASSREEF_SANDBOX_BACKEND", "").strip().lower()
EVIDENCE_DIR = os.getenv("GLASSREEF_EVIDENCE_DIR", "/var/lib/reef/evidence").strip()


def _use_local_sandbox() -> bool:
    return get_sandbox_runner().backend_name == "local"


async def launch_sandbox_job(
    *,
    tenant_id: str,
    command: str,
    repo_url: str = "",
    git_ref: str = "main",
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    run_id = f"sbx-{secrets.token_hex(6)}"
    result_blob = f"sandboxes/{tenant_id}/{run_id}.json"
    spec = SandboxJobSpec(
        run_id=run_id,
        tenant_id=tenant_id,
        command=command,
        result_blob=result_blob,
        repo_url=repo_url,
        git_ref=git_ref,
        timeout_seconds=timeout_seconds,
    )
    runner = get_sandbox_runner()
    return await runner.launch(spec)


def get_sandbox_job_result(*, tenant_id: str, run_id: str) -> dict[str, Any]:
    result_blob = f"sandboxes/{tenant_id}/{run_id}.json"
    runner = get_sandbox_runner()
    return runner.get_result(tenant_id=tenant_id, run_id=run_id, result_blob=result_blob)


__all__ = [
    "EVIDENCE_DIR",
    "GCP_PROJECT",
    "GCP_REGION",
    "GCS_BUCKET",
    "SANDBOX_BACKEND",
    "SANDBOX_JOB_NAME",
    "SandboxJobSpec",
    "_build_scrubbed_sandbox_env",
    "_is_unsafe_local_sandbox_allowed",
    "_use_local_sandbox",
    "get_sandbox_job_result",
    "launch_sandbox_job",
]
