"""Tests for GlassReef Portability Adapters: OIDC Discovery, BlobStore, DispatchBackend, SandboxRunner."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

import audit
import auth
import dispatch_queue
import main
import sandbox_jobs
from adapters.blob_store import (
    BlobStore,
    LocalFileBlobStore,
    MemoryBlobStore,
    get_blob_store,
    register_blob_store,
    unregister_blob_store,
)
from adapters.dispatch import (
    DispatchBackend,
    get_dispatch_backend,
    register_dispatch_backend,
    unregister_dispatch_backend,
)
from adapters.sandbox import (
    SandboxJobSpec,
    SandboxRunner,
    get_sandbox_runner,
    register_sandbox_runner,
    unregister_sandbox_runner,
)


class FakeAzureBlobStore(BlobStore):
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    @property
    def backend_name(self) -> str:
        return "fake_azure"

    def put_bytes(self, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> str:
        self.objects[key] = bytes(data)
        return f"azblob://evidence/{key}"

    def get_bytes(self, key: str) -> bytes | None:
        return self.objects.get(key)


class FakeSqsDispatcher(DispatchBackend):
    def __init__(self) -> None:
        self.enqueued: list[dict[str, Any]] = []

    @property
    def backend_name(self) -> str:
        return "fake_sqs"

    async def enqueue(self, *, job_id, tenant_id, public_base_url, signature, local_executor) -> bool:
        self.enqueued.append(
            {
                "job_id": job_id,
                "tenant_id": tenant_id,
                "public_base_url": public_base_url,
                "signature": signature,
            }
        )
        return True


class FakeK8sJobRunner(SandboxRunner):
    def __init__(self) -> None:
        self.launched: list[SandboxJobSpec] = []

    @property
    def backend_name(self) -> str:
        return "fake_k8s"

    async def launch(self, spec: SandboxJobSpec) -> dict[str, Any]:
        self.launched.append(spec)
        return {
            "ok": True,
            "runId": spec.run_id,
            "tenantId": spec.tenant_id,
            "jobName": f"k8s-{spec.run_id}",
            "status": "running",
            "resultBlob": spec.result_blob,
        }

    def get_result(self, *, tenant_id: str, run_id: str, result_blob: str) -> dict[str, Any]:
        return {
            "ok": True,
            "runId": run_id,
            "tenantId": tenant_id,
            "status": "passed",
            "artifact": {"exit_code": 0, "backend": "fake_k8s", "result_blob": result_blob},
        }


@pytest.fixture(autouse=True)
def _cleanup_adapters(monkeypatch):
    auth.clear_oidc_discovery_cache()
    for key in (
        "GLASSREEF_OIDC_ISSUER",
        "GLASSREEF_OIDC_INTERNAL_ISSUER",
        "GLASSREEF_OIDC_AUTHORIZE_ENDPOINT",
        "GLASSREEF_OIDC_TOKEN_ENDPOINT",
        "GLASSREEF_OIDC_END_SESSION_ENDPOINT",
        "GLASSREEF_OIDC_DISABLE_DISCOVERY",
        "GLASSREEF_EVIDENCE_BACKEND",
        "GLASSREEF_EVIDENCE_DIR",
        "GLASSREEF_S3_BUCKET",
        "GCS_BUCKET",
        "GLASSREEF_STATE_BUCKET",
        "GLASSREEF_DISPATCH_BACKEND",
        "CLOUD_TASKS_QUEUE",
        "GLASSREEF_SANDBOX_BACKEND",
        "GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX",
        "DATABASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    yield
    auth.clear_oidc_discovery_cache()
    unregister_blob_store("fake_azure")
    unregister_dispatch_backend("fake_sqs")
    unregister_sandbox_runner("fake_k8s")


# --- Plane 1: OIDC Discovery ---


def test_oidc_discovery_rewrites_internal_and_public_hosts(monkeypatch):
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://auth.company.example/realms/glassreef")
    monkeypatch.setenv("GLASSREEF_OIDC_INTERNAL_ISSUER", "http://keycloak:8080/realms/glassreef")

    calls = {"count": 0}

    def _fake_get(url: str, timeout: float = 2.0):
        calls["count"] += 1
        assert url == "http://keycloak:8080/realms/glassreef/.well-known/openid-configuration"
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "authorization_endpoint": "http://keycloak:8080/realms/glassreef/oidc/authorize",
                "token_endpoint": "https://auth.company.example/realms/glassreef/oidc/token",
                "end_session_endpoint": "http://keycloak:8080/realms/glassreef/oidc/end-session",
            },
        )

    monkeypatch.setattr(auth.httpx, "get", _fake_get)

    assert auth.oidc_authorize_endpoint() == "https://auth.company.example/realms/glassreef/oidc/authorize"
    assert auth.oidc_token_endpoint() == "http://keycloak:8080/realms/glassreef/oidc/token"
    assert auth.oidc_end_session_endpoint() == "https://auth.company.example/realms/glassreef/oidc/end-session"
    # Discovery document is TTL-cached (only 1 HTTP call across all 3 resolutions)
    assert calls["count"] == 1


def test_oidc_offline_fallbacks_and_env_overrides(monkeypatch):
    monkeypatch.setenv("GLASSREEF_OIDC_DISABLE_DISCOVERY", "true")

    # Entra ID fallback
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://login.microsoftonline.com/tenant-123/v2.0")
    assert auth.oidc_authorize_endpoint() == "https://login.microsoftonline.com/tenant-123/oauth2/v2.0/authorize"
    assert auth.oidc_token_endpoint() == "https://login.microsoftonline.com/tenant-123/oauth2/v2.0/token"
    assert auth.oidc_end_session_endpoint() == "https://login.microsoftonline.com/tenant-123/oauth2/v2.0/logout"

    # Okta fallback
    monkeypatch.setenv("GLASSREEF_OIDC_ISSUER", "https://corp.okta.com/oauth2/default")
    assert auth.oidc_authorize_endpoint() == "https://corp.okta.com/oauth2/default/v1/authorize"
    assert auth.oidc_token_endpoint() == "https://corp.okta.com/oauth2/default/v1/token"
    assert auth.oidc_end_session_endpoint() == "https://corp.okta.com/oauth2/default/v1/logout"

    # Explicit env override wins over everything
    monkeypatch.setenv("GLASSREEF_OIDC_END_SESSION_ENDPOINT", "https://custom.idp/signout")
    client = TestClient(main.app)
    resp = client.post("/auth/logout", json={})
    assert resp.status_code == 200
    assert resp.json()["end_session_url"].startswith("https://custom.idp/signout?")


# --- Plane 3: Pluggable BlobStore ---


def test_blob_store_local_memory_and_custom_audit_export(monkeypatch, tmp_path):
    local = LocalFileBlobStore(tmp_path)
    uri = local.put_bytes("a/b.txt", b"hello")
    assert uri.startswith("file://")
    assert local.get_bytes("a/b.txt") == b"hello"
    assert local.get_bytes("missing") is None

    mem = MemoryBlobStore()
    assert mem.put_bytes("k", b"v") == "memory://k"
    assert mem.get_bytes("k") == b"v"

    # Custom adapter wired transparently through audit.export_audit_batch_to_gcs()
    fake_azure = FakeAzureBlobStore()
    register_blob_store("fake_azure", fake_azure)
    monkeypatch.setenv("GLASSREEF_EVIDENCE_BACKEND", "fake_azure")
    assert get_blob_store().backend_name == "fake_azure"

    audit.record_audit_event(
        tenant_id="tenant-blob",
        actor_type="human",
        actor_id="owner-1",
        event_type="test.blob.event",
        target="T-1",
        decision="allow",
    )
    exported = audit.export_audit_batch_to_gcs(tenant_id="tenant-blob")
    assert exported["ok"] is True
    assert exported["artifact_uri"].startswith("azblob://evidence/evidence/tenant-blob/")
    assert len(fake_azure.objects) == 2  # jsonl + .manifest.json


# --- Plane 4: Pluggable DispatchBackend & SandboxRunner ---


@pytest.mark.asyncio
async def test_custom_dispatch_backend_invoked_with_hmac_signature(monkeypatch):
    fake_sqs = FakeSqsDispatcher()
    register_dispatch_backend("fake_sqs", fake_sqs)
    monkeypatch.setenv("GLASSREEF_DISPATCH_BACKEND", "fake_sqs")
    assert get_dispatch_backend().backend_name == "fake_sqs"

    async def _noop_exec(_t: str, _j: str) -> None:
        return None

    job, triggered = await dispatch_queue.enqueue_and_trigger_dispatch(
        tenant_id="tenant-sqs",
        board_slug="glassreef",
        task_id="TASK-99",
        assigned_profile="builder",
        sponsor_sub="owner-1",
        public_base_url="https://api.example.test",
        local_executor=_noop_exec,
    )
    assert job is not None
    assert triggered is True
    assert len(fake_sqs.enqueued) == 1
    entry = fake_sqs.enqueued[0]
    assert entry["tenant_id"] == "tenant-sqs"
    assert dispatch_queue.verify_dispatch_signature(entry["job_id"], "tenant-sqs", entry["signature"]) is True


@pytest.mark.asyncio
async def test_sandbox_runner_fail_closed_and_custom_k8s_runner(monkeypatch):
    # Default local runner fails closed without GLASSREEF_ALLOW_UNSAFE_LOCAL_SANDBOX=true
    denied = await sandbox_jobs.launch_sandbox_job(tenant_id="tenant-sbx", command="echo hi")
    assert denied["ok"] is False
    assert denied["status_code"] == 501

    # Custom K8s Job runner plugs in cleanly via GLASSREEF_SANDBOX_BACKEND
    fake_k8s = FakeK8sJobRunner()
    register_sandbox_runner("fake_k8s", fake_k8s)
    monkeypatch.setenv("GLASSREEF_SANDBOX_BACKEND", "fake_k8s")
    assert get_sandbox_runner().backend_name == "fake_k8s"

    res = await sandbox_jobs.launch_sandbox_job(tenant_id="tenant-sbx", command="pytest -q")
    assert res["ok"] is True
    assert res["jobName"].startswith("k8s-sbx-")
    assert len(fake_k8s.launched) == 1

    polled = sandbox_jobs.get_sandbox_job_result(tenant_id="tenant-sbx", run_id=res["runId"])
    assert polled["ok"] is True
    assert polled["status"] == "passed"
    assert polled["artifact"]["backend"] == "fake_k8s"
