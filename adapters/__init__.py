"""Pluggable Portability Adapters for GlassReef Control Plane.

Provides narrow, swappable interfaces for the non-wire-standard integration planes:
- `BlobStore` (`adapters/blob_store.py`): S3 / RustFS / MinIO / R2, GCS, Local, Memory, or custom (Azure Blob)
- `DispatchBackend` (`adapters/dispatch.py`): Local Async (`SKIP LOCKED`), GCP Cloud Tasks, or custom (AWS SQS / Azure Service Bus)
- `SandboxRunner` (`adapters/sandbox.py`): Local Subprocess (fail-closed), GCP Cloud Run Jobs, or custom (K8s Jobs / AWS Fargate)
"""

from adapters.blob_store import (
    AzureBlobStore,
    BlobStore,
    GcsBlobStore,
    LocalFileBlobStore,
    MemoryBlobStore,
    S3BlobStore,
    get_blob_store,
    register_blob_store,
    unregister_blob_store,
)
from adapters.dispatch import (
    CloudTasksDispatcher,
    DispatchBackend,
    LocalAsyncDispatcher,
    get_dispatch_backend,
    register_dispatch_backend,
    unregister_dispatch_backend,
)
from adapters.sandbox import (
    CloudRunSandboxRunner,
    KubernetesJobSandboxRunner,
    LocalSubprocessSandboxRunner,
    SandboxJobSpec,
    SandboxRunner,
    get_sandbox_runner,
    register_sandbox_runner,
    unregister_sandbox_runner,
)

__all__ = [
    "AzureBlobStore",
    "BlobStore",
    "CloudRunSandboxRunner",
    "CloudTasksDispatcher",
    "DispatchBackend",
    "GcsBlobStore",
    "KubernetesJobSandboxRunner",
    "LocalAsyncDispatcher",
    "LocalFileBlobStore",
    "LocalSubprocessSandboxRunner",
    "MemoryBlobStore",
    "S3BlobStore",
    "SandboxJobSpec",
    "SandboxRunner",
    "get_blob_store",
    "get_dispatch_backend",
    "get_sandbox_runner",
    "register_blob_store",
    "register_dispatch_backend",
    "register_sandbox_runner",
    "unregister_blob_store",
    "unregister_dispatch_backend",
    "unregister_sandbox_runner",
]
