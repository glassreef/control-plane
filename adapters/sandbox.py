"""Pluggable `SandboxRunner` interface for isolated verification & command execution.

Built-in adapters:
- `LocalSubprocessSandboxRunner`: Local scrubbed subprocess (fail-closed unless `GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX=true`)
- `CloudRunSandboxRunner`: GCP Cloud Run v2 Job (lazy `google.auth` import + `GcsBlobStore`)

Custom adapters (e.g. Kubernetes Jobs, AWS Fargate, Docker) can be registered via
`register_sandbox_runner()` or loaded at startup via `GLASSREEF_SANDBOX_BACKEND=pkg.mod:ClassName`.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from threading import Lock
from typing import Any

import httpx

from adapters.blob_store import GcsBlobStore, LocalFileBlobStore

logger = logging.getLogger("reef.adapters.sandbox")

_SPEC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")
_REGISTRY_LOCK = Lock()
_CUSTOM_RUNNERS: dict[str, SandboxRunner] = {}

_SAFE_LOCAL_SANDBOX_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "TERM",
    "SHELL",
    "PYTHONPATH",
    "VIRTUAL_ENV",
)


@dataclass(frozen=True)
class SandboxJobSpec:
    """Normalized execution spec passed to any `SandboxRunner`."""

    run_id: str
    tenant_id: str
    command: str
    result_blob: str
    repo_url: str = ""
    git_ref: str = "main"
    timeout_seconds: int = 180


def is_unsafe_local_sandbox_allowed() -> bool:
    """Fail-closed gate: local subprocess sandbox requires explicit opt-in."""
    return os.getenv("GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def build_scrubbed_sandbox_env(*, tenant_id: str, run_id: str) -> dict[str, str]:
    """Minimal allowlisted environment for local dev sandboxes — zero control-plane secrets."""
    env = {k: os.environ[k] for k in _SAFE_LOCAL_SANDBOX_ENV_KEYS if k in os.environ}
    env["GLASSREEF_SANDBOX_RUN_ID"] = run_id
    env["GLASSREEF_SANDBOX_TENANT_ID"] = tenant_id
    return env


class SandboxRunner(ABC):
    """Narrow execution boundary for isolated sandbox verification jobs."""

    @property
    @abstractmethod
    def backend_name(self) -> str: ...

    @abstractmethod
    async def launch(self, spec: SandboxJobSpec) -> dict[str, Any]: ...

    @abstractmethod
    def get_result(self, *, tenant_id: str, run_id: str, result_blob: str) -> dict[str, Any]: ...


class LocalSubprocessSandboxRunner(SandboxRunner):
    """Local dev subprocess runner with fail-closed opt-in and scrubbed environment."""

    @property
    def backend_name(self) -> str:
        return "local"

    def _evidence_dir(self) -> str:
        return os.getenv("GLASSREEF_EVIDENCE_DIR", "/var/lib/reef/evidence")

    async def launch(self, spec: SandboxJobSpec) -> dict[str, Any]:
        if not is_unsafe_local_sandbox_allowed():
            return {
                "ok": False,
                "status_code": 501,
                "runId": spec.run_id,
                "tenantId": spec.tenant_id,
                "error": (
                    "Local subprocess sandbox is disabled by default "
                    "(set GLASSREEF_SANDBOX_BACKEND=cloud_run with GCS_BUCKET, or "
                    "GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX=true for local development)."
                ),
            }
        started = time.monotonic()
        proc = await asyncio.create_subprocess_shell(
            spec.command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=build_scrubbed_sandbox_env(tenant_id=spec.tenant_id, run_id=spec.run_id),
        )
        try:
            out_b, err_b = await asyncio.wait_for(
                proc.communicate(), timeout=min(spec.timeout_seconds, 120)
            )
            exit_code = int(proc.returncode or 0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            out_b, err_b = b"", b"Sandbox command timed out"
            exit_code = 124
        duration_ms = int((time.monotonic() - started) * 1000)
        artifact = {
            "run_id": spec.run_id,
            "tenant_id": spec.tenant_id,
            "command": spec.command,
            "exit_code": exit_code,
            "status": "passed" if exit_code == 0 else "failed",
            "duration_ms": duration_ms,
            "stdout": out_b.decode("utf-8", errors="replace")[:8192],
            "stderr": err_b.decode("utf-8", errors="replace")[:8192],
            "backend": "local",
        }
        blob_store = LocalFileBlobStore(self._evidence_dir())
        result_uri = blob_store.put_bytes(
            spec.result_blob,
            json.dumps(artifact, indent=2).encode("utf-8"),
            content_type="application/json",
        )
        return {
            "ok": True,
            "runId": spec.run_id,
            "tenantId": spec.tenant_id,
            "jobName": "local-sandbox",
            "status": artifact["status"],
            "resultUri": result_uri,
            "resultBlob": spec.result_blob,
            "artifact": artifact,
        }

    def get_result(self, *, tenant_id: str, run_id: str, result_blob: str) -> dict[str, Any]:
        blob_store = LocalFileBlobStore(self._evidence_dir())
        raw = blob_store.get_bytes(result_blob)
        if raw is None:
            return {"ok": True, "runId": run_id, "tenantId": tenant_id, "status": "running"}
        data = json.loads(raw.decode("utf-8"))
        return {
            "ok": True,
            "runId": run_id,
            "tenantId": tenant_id,
            "status": data.get("status", "completed"),
            "artifact": data,
        }


class CloudRunSandboxRunner(SandboxRunner):
    """Google Cloud Run v2 Job sandbox runner with lazy `google.auth` import & `GcsBlobStore`."""

    @property
    def backend_name(self) -> str:
        return "cloud_run"

    async def launch(self, spec: SandboxJobSpec) -> dict[str, Any]:
        import google.auth
        import google.auth.transport.requests

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        auth_req = google.auth.transport.requests.Request()
        creds.refresh(auth_req)
        token = str(creds.token)

        gcp_project = os.getenv("GLASSREEF_GCP_PROJECT", os.getenv("GCP_PROJECT_ID", ""))
        gcp_region = os.getenv("GLASSREEF_GCP_REGION", os.getenv("GCP_REGION", "us-central1"))
        job_name = os.getenv("GLASSREEF_SANDBOX_JOB_NAME", os.getenv("SANDBOX_JOB_NAME", "reef-sandbox-runner"))
        gcs_bucket = os.getenv("GCS_BUCKET", "").strip()

        url = (
            f"https://run.googleapis.com/v2/projects/{gcp_project}/locations/{gcp_region}"
            f"/jobs/{job_name}:run"
        )
        env_overrides = [
            {"name": "GLASSREEF_SANDBOX_RUN_ID", "value": spec.run_id},
            {"name": "GLASSREEF_SANDBOX_TENANT_ID", "value": spec.tenant_id},
            {"name": "GLASSREEF_SANDBOX_CMD", "value": spec.command},
            {"name": "GLASSREEF_SANDBOX_REPO_URL", "value": spec.repo_url},
            {"name": "GLASSREEF_SANDBOX_REF", "value": spec.git_ref},
            {"name": "GLASSREEF_SANDBOX_TIMEOUT_SECONDS", "value": str(spec.timeout_seconds)},
            {"name": "GCS_BUCKET", "value": gcs_bucket},
            {"name": "GLASSREEF_SANDBOX_RESULT_BLOB", "value": spec.result_blob},
        ]
        body = {
            "overrides": {
                "containerOverrides": [{"env": env_overrides}],
                "taskCount": 1,
                "timeout": f"{max(60, spec.timeout_seconds + 60)}s",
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
                "runId": spec.run_id,
                "error": f"Cloud Run Job launch failed (HTTP {resp.status_code}): {resp.text[:300]}",
            }

        op = resp.json()
        meta = op.get("metadata") or {}
        return {
            "ok": True,
            "runId": spec.run_id,
            "tenantId": spec.tenant_id,
            "jobName": job_name,
            "executionName": meta.get("name") or op.get("name"),
            "status": "running",
            "resultUri": f"gs://{gcs_bucket}/{spec.result_blob}",
            "resultBlob": spec.result_blob,
        }

    def get_result(self, *, tenant_id: str, run_id: str, result_blob: str) -> dict[str, Any]:
        gcs_bucket = os.getenv("GCS_BUCKET", "").strip()
        if not gcs_bucket:
            return {"ok": False, "runId": run_id, "error": "GCS_BUCKET is not configured"}
        blob_store = GcsBlobStore(gcs_bucket)
        raw = blob_store.get_bytes(result_blob)
        if raw is None:
            return {"ok": True, "runId": run_id, "tenantId": tenant_id, "status": "running"}
        data = json.loads(raw.decode("utf-8"))
        return {
            "ok": True,
            "runId": run_id,
            "tenantId": tenant_id,
            "status": data.get("status", "completed"),
            "artifact": data,
        }


def register_sandbox_runner(name: str, runner: SandboxRunner) -> None:
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("SandboxRunner name cannot be empty.")
    with _REGISTRY_LOCK:
        _CUSTOM_RUNNERS[key] = runner


def unregister_sandbox_runner(name: str) -> bool:
    key = (name or "").strip().lower()
    with _REGISTRY_LOCK:
        return _CUSTOM_RUNNERS.pop(key, None) is not None


def _load_sandbox_spec(spec: str) -> SandboxRunner | None:
    if not _SPEC_RE.match(spec):
        logger.warning("Ignoring invalid SandboxRunner plugin spec: %r", spec)
        return None
    mod_path, attr = spec.split(":", 1)
    mod = importlib.import_module(mod_path)
    target = getattr(mod, attr)
    inst = target() if callable(target) else target
    if not isinstance(inst, SandboxRunner):
        raise TypeError(f"{spec} did not return a SandboxRunner instance")
    return inst


def get_sandbox_runner(backend_override: str | None = None) -> SandboxRunner:
    """Resolve the active `SandboxRunner` from `GLASSREEF_SANDBOX_BACKEND` or registered custom runners."""
    backend = (
        backend_override
        if backend_override is not None
        else os.getenv("GLASSREEF_SANDBOX_BACKEND", "")
    ).strip()
    low = backend.lower()

    if low:
        with _REGISTRY_LOCK:
            custom = _CUSTOM_RUNNERS.get(low)
        if custom is not None:
            return custom
        if ":" in backend:
            loaded = _load_sandbox_spec(backend)
            if loaded is not None:
                return loaded
        if low in {"local", "subprocess"}:
            return LocalSubprocessSandboxRunner()
        if low == "cloud_run":
            return CloudRunSandboxRunner()

    if not os.getenv("GCS_BUCKET", "").strip():
        return LocalSubprocessSandboxRunner()
    return CloudRunSandboxRunner()
