"""GCP Cloud Run Jobs client for ephemeral GlassReef Software Factory test sandboxes.

Uses Cloud Run's Application Default Credentials (metadata server) to trigger
`reef-sandbox-runner` executions with per-run env overrides and reads structured
JSON proof artifacts from GCS.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

import google.auth
import google.auth.transport.requests
import httpx
from google.cloud import storage

GCP_PROJECT = os.getenv("GLASSREEF_GCP_PROJECT", "")
GCP_REGION = os.getenv("GLASSREEF_GCP_REGION", "us-central1")
SANDBOX_JOB_NAME = os.getenv("GLASSREEF_SANDBOX_JOB_NAME", "reef-sandbox-runner")
GCS_BUCKET = os.getenv("GCS_BUCKET", "").strip()
SANDBOX_BACKEND = os.getenv("GLASSREEF_SANDBOX_BACKEND", "").strip().lower()
EVIDENCE_DIR = os.getenv("GLASSREEF_EVIDENCE_DIR", "/var/lib/reef/evidence").strip()


def _use_local_sandbox() -> bool:
    backend = os.getenv("GLASSREEF_SANDBOX_BACKEND", SANDBOX_BACKEND).strip().lower()
    if backend == "local":
        return True
    if backend == "cloud_run":
        return False
    return not bool(os.getenv("GCS_BUCKET", GCS_BUCKET).strip())


def _is_unsafe_local_sandbox_allowed() -> bool:
    return os.getenv("GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX", "").strip().lower() in {"1", "true", "yes"}


_SAFE_SANDBOX_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)


def _build_scrubbed_sandbox_env(*, tenant_id: str, run_id: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _SAFE_SANDBOX_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["GLASSREEF_SANDBOX_RUN_ID"] = run_id
    env["GLASSREEF_SANDBOX_TENANT_ID"] = tenant_id
    return env


def _get_gcp_access_token() -> str:
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    auth_req = google.auth.transport.requests.Request()
    creds.refresh(auth_req)
    return str(creds.token)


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

    if _use_local_sandbox():
        if not _is_unsafe_local_sandbox_allowed():
            return {
                "ok": False,
                "status_code": 501,
                "runId": run_id,
                "tenantId": tenant_id,
                "error": (
                    "Local subprocess sandbox is disabled by default "
                    "(set GLASSREEF_SANDBOX_BACKEND=cloud_run with GCS_BUCKET, or "
                    "GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX=true for local development)."
                ),
            }
        started = time.monotonic()
        proc = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_build_scrubbed_sandbox_env(tenant_id=tenant_id, run_id=run_id),
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=min(timeout_seconds, 120))
            exit_code = int(proc.returncode or 0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            out_b, err_b = b"", b"Sandbox command timed out"
            exit_code = 124
        duration_ms = int((time.monotonic() - started) * 1000)
        artifact = {
            "run_id": run_id,
            "tenant_id": tenant_id,
            "command": command,
            "exit_code": exit_code,
            "status": "passed" if exit_code == 0 else "failed",
            "duration_ms": duration_ms,
            "stdout": out_b.decode("utf-8", errors="replace")[:8192],
            "stderr": err_b.decode("utf-8", errors="replace")[:8192],
            "backend": "local",
        }
        target = Path(os.getenv("GLASSREEF_EVIDENCE_DIR", EVIDENCE_DIR)) / result_blob
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(artifact, indent=2), encoding="utf-8")
        return {
            "ok": True,
            "runId": run_id,
            "tenantId": tenant_id,
            "jobName": "local-sandbox",
            "status": artifact["status"],
            "resultUri": f"file://{target}",
            "resultBlob": result_blob,
            "artifact": artifact,
        }

    token = _get_gcp_access_token()

    url = (
        f"https://run.googleapis.com/v2/projects/{GCP_PROJECT}/locations/{GCP_REGION}"
        f"/jobs/{SANDBOX_JOB_NAME}:run"
    )
    env_overrides = [
        {"name": "GLASSREEF_SANDBOX_RUN_ID", "value": run_id},
        {"name": "GLASSREEF_SANDBOX_TENANT_ID", "value": tenant_id},
        {"name": "GLASSREEF_SANDBOX_CMD", "value": command},
        {"name": "GLASSREEF_SANDBOX_REPO_URL", "value": repo_url},
        {"name": "GLASSREEF_SANDBOX_REF", "value": git_ref},
        {"name": "GLASSREEF_SANDBOX_TIMEOUT_SECONDS", "value": str(timeout_seconds)},
        {"name": "GCS_BUCKET", "value": GCS_BUCKET},
        {"name": "GLASSREEF_SANDBOX_RESULT_BLOB", "value": result_blob},
    ]
    body = {
        "overrides": {
            "containerOverrides": [{"env": env_overrides}],
            "taskCount": 1,
            "timeout": f"{max(60, timeout_seconds + 60)}s",
        }
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            url,
            json=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
    if resp.status_code not in (200, 201, 202):
        return {
            "ok": False,
            "runId": run_id,
            "error": f"Cloud Run Job launch failed (HTTP {resp.status_code}): {resp.text[:300]}",
        }

    op = resp.json()
    meta = op.get("metadata") or {}
    return {
        "ok": True,
        "runId": run_id,
        "tenantId": tenant_id,
        "jobName": SANDBOX_JOB_NAME,
        "executionName": meta.get("name") or op.get("name"),
        "status": "running",
        "resultUri": f"gs://{GCS_BUCKET}/{result_blob}",
        "resultBlob": result_blob,
    }


def get_sandbox_job_result(*, tenant_id: str, run_id: str) -> dict[str, Any]:
    blob_path = f"sandboxes/{tenant_id}/{run_id}.json"
    if _use_local_sandbox():
        target = Path(os.getenv("GLASSREEF_EVIDENCE_DIR", EVIDENCE_DIR)) / blob_path
        if not target.exists():
            return {
                "ok": True,
                "runId": run_id,
                "tenantId": tenant_id,
                "status": "running",
                "artifact": None,
            }
        artifact = json.loads(target.read_text(encoding="utf-8"))
        return {
            "ok": True,
            "runId": run_id,
            "tenantId": tenant_id,
            "status": artifact.get("status", "completed"),
            "artifact": artifact,
        }
    bucket_name = os.getenv("GCS_BUCKET", GCS_BUCKET).strip()
    client = storage.Client()
    blob = client.bucket(bucket_name).blob(blob_path)
    if not blob.exists():
        return {
            "ok": True,
            "runId": run_id,
            "tenantId": tenant_id,
            "status": "running",
            "artifact": None,
        }
    artifact = json.loads(blob.download_as_text())
    return {
        "ok": True,
        "runId": run_id,
        "tenantId": tenant_id,
        "status": artifact.get("status", "completed"),
        "artifact": artifact,
    }
