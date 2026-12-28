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

from adapters.blob_store import GcsBlobStore, LocalFileBlobStore, get_blob_store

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


class KubernetesJobSandboxRunner(SandboxRunner):
    """Native Kubernetes `batch/v1` Job sandbox runner (EKS, AKS, GKE, OrbStack, k3s).

    Supports Firecracker / gVisor microVM isolation via `GLASSREEF_K8S_SANDBOX_RUNTIME_CLASS`
    (e.g. `kata`, `gvisor`, `firecracker`) and stores results via the configured `BlobStore`.
    """

    _SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    _SA_CA_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"

    @property
    def backend_name(self) -> str:
        return "k8s"

    def _k8s_config(self) -> tuple[str, str, str | bool]:
        api_url = (os.getenv("GLASSREEF_K8S_API_URL") or "").strip().rstrip("/")
        if not api_url:
            host = os.getenv("KUBERNETES_SERVICE_HOST", "").strip()
            port = os.getenv("KUBERNETES_SERVICE_PORT", "443").strip()
            if host:
                api_url = f"https://{host}:{port}"
        token = (os.getenv("GLASSREEF_K8S_TOKEN") or "").strip()
        if not token and os.path.exists(self._SA_TOKEN_PATH):
            with open(self._SA_TOKEN_PATH, "r", encoding="utf-8") as fh:
                token = fh.read().strip()
        verify: str | bool = self._SA_CA_PATH if os.path.exists(self._SA_CA_PATH) else True
        return api_url, token, verify

    def build_job_manifest(self, spec: SandboxJobSpec) -> dict[str, Any]:
        namespace = (os.getenv("GLASSREEF_K8S_SANDBOX_NAMESPACE") or "default").strip()
        image = (os.getenv("GLASSREEF_K8S_SANDBOX_IMAGE") or "python:3.12-slim").strip()
        cpu_limit = (os.getenv("GLASSREEF_K8S_SANDBOX_CPU_LIMIT") or "1").strip()
        mem_limit = (os.getenv("GLASSREEF_K8S_SANDBOX_MEMORY_LIMIT") or "1Gi").strip()
        runtime_class = (os.getenv("GLASSREEF_K8S_SANDBOX_RUNTIME_CLASS") or "").strip()

        safe_run = re.sub(r"[^a-z0-9-]", "-", spec.run_id.lower()).strip("-")[:48] or "run"
        job_name = f"reef-sbx-{safe_run}"[:63].rstrip("-")

        pod_spec: dict[str, Any] = {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 1000,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "sandbox",
                    "image": image,
                    "command": ["sh", "-lc", spec.command],
                    "env": [
                        {"name": "GLASSREEF_SANDBOX_RUN_ID", "value": spec.run_id},
                        {"name": "GLASSREEF_SANDBOX_TENANT_ID", "value": spec.tenant_id},
                        {"name": "GLASSREEF_SANDBOX_REPO_URL", "value": spec.repo_url},
                        {"name": "GLASSREEF_SANDBOX_REF", "value": spec.git_ref},
                        {"name": "GLASSREEF_SANDBOX_RESULT_BLOB", "value": spec.result_blob},
                    ],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "resources": {
                        "requests": {"cpu": "100m", "memory": "128Mi"},
                        "limits": {"cpu": cpu_limit, "memory": mem_limit},
                    },
                }
            ],
        }
        if runtime_class:
            pod_spec["runtimeClassName"] = runtime_class

        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": job_name,
                "namespace": namespace,
                "labels": {
                    "app.kubernetes.io/part-of": "glassreef",
                    "app.kubernetes.io/component": "sandbox-job",
                    "glassreef.dev/run-id": safe_run,
                },
            },
            "spec": {
                "backoffLimit": 0,
                "activeDeadlineSeconds": max(30, int(spec.timeout_seconds)),
                "ttlSecondsAfterFinished": 300,
                "template": {"spec": pod_spec},
            },
        }

    async def launch(self, spec: SandboxJobSpec) -> dict[str, Any]:
        api_url, token, verify = self._k8s_config()
        if not api_url or not token:
            return {
                "ok": False,
                "status_code": 501,
                "runId": spec.run_id,
                "tenantId": spec.tenant_id,
                "error": (
                    "Kubernetes API credentials not available (run inside K8s with a ServiceAccount "
                    "or set GLASSREEF_K8S_API_URL and GLASSREEF_K8S_TOKEN)."
                ),
            }

        manifest = self.build_job_manifest(spec)
        namespace = manifest["metadata"]["namespace"]
        job_name = manifest["metadata"]["name"]
        url = f"{api_url}/apis/batch/v1/namespaces/{namespace}/jobs"
        async with httpx.AsyncClient(timeout=20.0, verify=verify) as client:
            resp = await client.post(
                url,
                json=manifest,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
        if resp.status_code not in (200, 201, 202):
            return {
                "ok": False,
                "runId": spec.run_id,
                "tenantId": spec.tenant_id,
                "error": f"Kubernetes Job launch failed (HTTP {resp.status_code}): {resp.text[:300]}",
            }
        return {
            "ok": True,
            "runId": spec.run_id,
            "tenantId": spec.tenant_id,
            "jobName": job_name,
            "namespace": namespace,
            "runtimeClass": manifest["spec"]["template"]["spec"].get("runtimeClassName"),
            "status": "running",
            "resultBlob": spec.result_blob,
            "backend": "k8s",
        }

    def get_result(self, *, tenant_id: str, run_id: str, result_blob: str) -> dict[str, Any]:
        blob_store = get_blob_store()
        raw = blob_store.get_bytes(result_blob)
        if raw is None:
            return {"ok": True, "runId": run_id, "tenantId": tenant_id, "status": "running", "backend": "k8s"}
        data = json.loads(raw.decode("utf-8"))
        return {
            "ok": True,
            "runId": run_id,
            "tenantId": tenant_id,
            "status": data.get("status", "completed"),
            "artifact": data,
            "backend": "k8s",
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
        if low in {"k8s", "kubernetes", "k8s_job"}:
            return KubernetesJobSandboxRunner()

    if not os.getenv("GCS_BUCKET", "").strip():
        return LocalSubprocessSandboxRunner()
    return CloudRunSandboxRunner()
