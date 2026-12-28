"""Tests for multi-cloud AzureBlobStore (WORM) and KubernetesJobSandboxRunner adapters."""

from __future__ import annotations

import base64
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from adapters import (
    AzureBlobStore,
    KubernetesJobSandboxRunner,
    MemoryBlobStore,
    SandboxJobSpec,
    get_blob_store,
    get_sandbox_runner,
    register_blob_store,
    unregister_blob_store,
)
from adapters import blob_store as blob_store_mod
from adapters import sandbox as sandbox_mod


@pytest.fixture(autouse=True)
def _clean_multicloud_env(monkeypatch):
    for k in (
        "GLASSREEF_EVIDENCE_BACKEND",
        "GLASSREEF_AZURE_STORAGE_ACCOUNT",
        "GLASSREEF_AZURE_CONTAINER",
        "GLASSREEF_AZURE_STORAGE_KEY",
        "GLASSREEF_AZURE_SAS_TOKEN",
        "GLASSREEF_AZURE_BLOB_ENDPOINT",
        "GLASSREEF_AZURE_WORM_RETENTION_DAYS",
        "GLASSREEF_AZURE_WORM_MODE",
        "GLASSREEF_SANDBOX_BACKEND",
        "GLASSREEF_K8S_API_URL",
        "GLASSREEF_K8S_TOKEN",
        "GLASSREEF_K8S_SANDBOX_NAMESPACE",
        "GLASSREEF_K8S_SANDBOX_IMAGE",
        "GLASSREEF_K8S_SANDBOX_RUNTIME_CLASS",
        "GCS_BUCKET",
        "GLASSREEF_S3_BUCKET",
    ):
        monkeypatch.delenv(k, raising=False)
    yield
    unregister_blob_store("test_mem_k8s")


def test_azure_blob_store_shared_key_and_worm_headers(monkeypatch):
    fake_key = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
    monkeypatch.setenv("GLASSREEF_EVIDENCE_BACKEND", "azure")
    monkeypatch.setenv("GLASSREEF_AZURE_STORAGE_ACCOUNT", "glassreefprod")
    monkeypatch.setenv("GLASSREEF_AZURE_CONTAINER", "evidence-worm")
    monkeypatch.setenv("GLASSREEF_AZURE_STORAGE_KEY", fake_key)
    monkeypatch.setenv("GLASSREEF_AZURE_WORM_RETENTION_DAYS", "30")
    monkeypatch.setenv("GLASSREEF_AZURE_WORM_MODE", "Locked")

    store = get_blob_store()
    assert isinstance(store, AzureBlobStore)
    assert store.backend_name == "azure"

    captured_puts: list[dict] = []

    def fake_put(url, *, content=None, headers=None):
        captured_puts.append({"url": url, "content": content, "headers": dict(headers or {})})
        return httpx.Response(201, request=httpx.Request("PUT", url))

    def fake_get(url, *, headers=None):
        if url.endswith("missing.json"):
            return httpx.Response(404, request=httpx.Request("GET", url))
        return httpx.Response(200, content=b'{"ok":true}', request=httpx.Request("GET", url))

    mock_client = MagicMock()
    mock_client.__enter__.return_value.put = fake_put
    mock_client.__enter__.return_value.get = fake_get
    monkeypatch.setattr(blob_store_mod.httpx, "Client", lambda **_kw: mock_client)

    store.ensure_ready()
    uri = store.put_bytes("tenants/reef-default/audit/batch-1.jsonl", b'{"ev":1}\n', content_type="application/x-ndjson")
    assert uri == "azblob://glassreefprod/evidence-worm/tenants/reef-default/audit/batch-1.jsonl"
    assert len(captured_puts) == 2

    put_hdrs = captured_puts[1]["headers"]
    assert put_hdrs["Authorization"].startswith("SharedKey glassreefprod:")
    assert put_hdrs["x-ms-blob-type"] == "BlockBlob"
    assert put_hdrs["x-ms-immutability-policy-mode"] == "Locked"
    assert "x-ms-immutability-policy-until-date" in put_hdrs

    assert store.get_bytes("tenants/reef-default/audit/batch-1.jsonl") == b'{"ok":true}'
    assert store.get_bytes("missing.json") is None


def test_azure_blob_store_sas_and_custom_endpoint(monkeypatch):
    store = AzureBlobStore(
        account="devstoreaccount1",
        container="evidence",
        sas_token="?sv=2023-11-03&sig=abc",
        endpoint="http://127.0.0.1:10000/devstoreaccount1",
    )
    url = store._build_url("evidence/a.json")
    assert url == "http://127.0.0.1:10000/devstoreaccount1/evidence/a.json?sv=2023-11-03&sig=abc"
    hdrs = store._request_headers(method="GET", resource_path="evidence/a.json")
    assert "Authorization" not in hdrs


def test_k8s_sandbox_runner_manifest_security_hardening(monkeypatch):
    monkeypatch.setenv("GLASSREEF_SANDBOX_BACKEND", "k8s")
    monkeypatch.setenv("GLASSREEF_K8S_SANDBOX_NAMESPACE", "glassreef-sandbox")
    monkeypatch.setenv("GLASSREEF_K8S_SANDBOX_RUNTIME_CLASS", "kata")

    runner = get_sandbox_runner()
    assert isinstance(runner, KubernetesJobSandboxRunner)
    assert runner.backend_name == "k8s"

    spec = SandboxJobSpec(
        run_id="run_ABC_123",
        tenant_id="reef-default",
        command="pytest -q",
        result_blob="sandboxes/reef-default/run_ABC_123.json",
        timeout_seconds=90,
    )
    manifest = runner.build_job_manifest(spec)
    assert manifest["apiVersion"] == "batch/v1"
    assert manifest["kind"] == "Job"
    assert manifest["metadata"]["namespace"] == "glassreef-sandbox"
    assert manifest["spec"]["backoffLimit"] == 0
    assert manifest["spec"]["activeDeadlineSeconds"] == 90
    assert manifest["spec"]["ttlSecondsAfterFinished"] == 300

    pod_spec = manifest["spec"]["template"]["spec"]
    assert pod_spec["automountServiceAccountToken"] is False
    assert pod_spec["runtimeClassName"] == "kata"
    assert pod_spec["securityContext"]["runAsNonRoot"] is True
    assert pod_spec["containers"][0]["securityContext"]["allowPrivilegeEscalation"] is False
    assert pod_spec["containers"][0]["securityContext"]["capabilities"]["drop"] == ["ALL"]


@pytest.mark.asyncio
async def test_k8s_sandbox_runner_launch_and_get_result(monkeypatch):
    runner = KubernetesJobSandboxRunner()
    spec = SandboxJobSpec(
        run_id="run-42",
        tenant_id="reef-default",
        command="echo hello",
        result_blob="sandboxes/reef-default/run-42.json",
    )

    # Without K8s credentials, fails closed with 501
    monkeypatch.setattr(runner, "_k8s_config", lambda: ("", "", True))
    no_creds = await runner.launch(spec)
    assert no_creds["ok"] is False
    assert no_creds["status_code"] == 501

    # With K8s API URL + token, submits batch/v1 Job
    monkeypatch.setattr(runner, "_k8s_config", lambda: ("https://k8s.internal:6443", "sa-jwt-tok", True))
    fake_resp = httpx.Response(
        201,
        json={"metadata": {"name": "reef-sbx-run-42"}},
        request=httpx.Request("POST", "https://k8s.internal:6443/apis/batch/v1/namespaces/default/jobs"),
    )
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value.post = AsyncMock(return_value=fake_resp)
    monkeypatch.setattr(sandbox_mod.httpx, "AsyncClient", lambda **_kw: mock_client)

    launched = await runner.launch(spec)
    assert launched["ok"] is True
    assert launched["backend"] == "k8s"
    assert launched["jobName"] == "reef-sbx-run-42"

    # get_result reads from active BlobStore
    mem = MemoryBlobStore()
    register_blob_store("test_mem_k8s", mem)
    monkeypatch.setenv("GLASSREEF_EVIDENCE_BACKEND", "test_mem_k8s")

    pending = runner.get_result(tenant_id="reef-default", run_id="run-42", result_blob=spec.result_blob)
    assert pending["status"] == "running"

    mem.put_bytes(spec.result_blob, json.dumps({"status": "passed", "exit_code": 0}).encode("utf-8"))
    done = runner.get_result(tenant_id="reef-default", run_id="run-42", result_blob=spec.result_blob)
    assert done["status"] == "passed"
    assert done["artifact"]["exit_code"] == 0
