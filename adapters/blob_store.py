"""Pluggable `BlobStore` interface for Evidence Lake & Sandbox Artifacts.

Built-in adapters:
- `S3BlobStore`: AWS S3, RustFS, MinIO, Cloudflare R2 (via `s3_compat.py`)
- `GcsBlobStore`: Google Cloud Storage (lazy `google.cloud.storage` import)
- `LocalFileBlobStore`: Local filesystem (`file://`)
- `MemoryBlobStore`: In-memory store for tests / ephemeral dev

Custom adapters (e.g. Azure Blob Storage) can be registered in Python via
`register_blob_store()` or loaded at startup via `GLASSREEF_EVIDENCE_BACKEND=pkg.mod:ClassName`.
"""

from __future__ import annotations

import importlib
import logging
import os
import re
from abc import ABC, abstractmethod
from pathlib import Path
from threading import Lock

logger = logging.getLogger("reef.adapters.blob_store")

_SPEC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")
_REGISTRY_LOCK = Lock()
_CUSTOM_STORES: dict[str, BlobStore] = {}


class BlobStore(ABC):
    """Narrow object-storage boundary for audit evidence batches & sandbox artifacts."""

    @property
    @abstractmethod
    def backend_name(self) -> str: ...

    @abstractmethod
    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Persist `data` under `key` and return its canonical URI."""

    @abstractmethod
    def get_bytes(self, key: str) -> bytes | None:
        """Read bytes for `key`, or return `None` if absent."""

    def ensure_ready(self) -> None:
        """Optional bucket/directory initialization hook."""


class S3BlobStore(BlobStore):
    """S3-compatible BlobStore (AWS S3, RustFS, MinIO, Cloudflare R2)."""

    def __init__(self, bucket: str) -> None:
        self._bucket = bucket.strip()

    @property
    def backend_name(self) -> str:
        return "s3"

    def ensure_ready(self) -> None:
        from s3_compat import s3_ensure_bucket

        s3_ensure_bucket(self._bucket)

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        from s3_compat import s3_put_object

        return s3_put_object(self._bucket, key, data, content_type=content_type)

    def get_bytes(self, key: str) -> bytes | None:
        from s3_compat import s3_get_object

        return s3_get_object(self._bucket, key)


class GcsBlobStore(BlobStore):
    """Google Cloud Storage BlobStore with lazy SDK import."""

    def __init__(self, bucket: str) -> None:
        self._bucket = bucket.strip()

    @property
    def backend_name(self) -> str:
        return "gcs"

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        from google.cloud import storage

        client = storage.Client()
        bucket = client.bucket(self._bucket)
        bucket.blob(key).upload_from_string(data, content_type=content_type)
        return f"gs://{self._bucket}/{key}"

    def get_bytes(self, key: str) -> bytes | None:
        from google.cloud import storage

        client = storage.Client()
        blob = client.bucket(self._bucket).blob(key)
        if not blob.exists():
            return None
        return blob.download_as_bytes()


class LocalFileBlobStore(BlobStore):
    """Local filesystem BlobStore writing under `root_dir`."""

    def __init__(self, root_dir: str | Path) -> None:
        self._root = Path(root_dir)

    @property
    def backend_name(self) -> str:
        return "local"

    def ensure_ready(self) -> None:
        self._root.mkdir(parents=True, exist_ok=True)

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        target = self._root / key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return f"file://{target}"

    def get_bytes(self, key: str) -> bytes | None:
        target = self._root / key
        if not target.exists():
            return None
        return target.read_bytes()


class MemoryBlobStore(BlobStore):
    """In-memory BlobStore for unit tests and ephemeral dev."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._objects: dict[str, bytes] = {}

    @property
    def backend_name(self) -> str:
        return "memory"

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        with self._lock:
            self._objects[key] = bytes(data)
        return f"memory://{key}"

    def get_bytes(self, key: str) -> bytes | None:
        with self._lock:
            val = self._objects.get(key)
            return bytes(val) if val is not None else None


_DEFAULT_MEMORY_STORE = MemoryBlobStore()


def register_blob_store(name: str, store_impl: BlobStore) -> None:
    """Register a custom `BlobStore` implementation under `name`."""
    key = (name or "").strip().lower()
    if not key:
        raise ValueError("BlobStore name cannot be empty.")
    with _REGISTRY_LOCK:
        _CUSTOM_STORES[key] = store_impl


def unregister_blob_store(name: str) -> bool:
    key = (name or "").strip().lower()
    with _REGISTRY_LOCK:
        return _CUSTOM_STORES.pop(key, None) is not None


def _load_blob_store_spec(spec: str) -> BlobStore | None:
    if not _SPEC_RE.match(spec):
        logger.warning("Ignoring invalid BlobStore plugin spec: %r", spec)
        return None
    mod_path, attr = spec.split(":", 1)
    mod = importlib.import_module(mod_path)
    target = getattr(mod, attr)
    inst = target() if callable(target) else target
    if not isinstance(inst, BlobStore):
        raise TypeError(f"{spec} did not return a BlobStore instance")
    return inst


def get_blob_store(backend_override: str | None = None) -> BlobStore:
    """Resolve the active `BlobStore` from env vars or registered custom backends."""
    backend = (
        backend_override
        if backend_override is not None
        else os.getenv("GLASSREEF_EVIDENCE_BACKEND", "")
    ).strip()
    low = backend.lower()

    if low:
        with _REGISTRY_LOCK:
            custom = _CUSTOM_STORES.get(low)
        if custom is not None:
            return custom
        if ":" in backend:
            loaded = _load_blob_store_spec(backend)
            if loaded is not None:
                return loaded

    gcs_bucket = (os.getenv("GCS_BUCKET") or os.getenv("GLASSREEF_STATE_BUCKET") or "").strip()
    s3_bucket = os.getenv("GLASSREEF_S3_BUCKET", "").strip()
    evidence_dir = os.getenv("GLASSREEF_EVIDENCE_DIR", "").strip()

    use_gcs = (low == "gcs") or (not low and bool(gcs_bucket))
    use_s3 = (low == "s3") or (not low and not gcs_bucket and bool(s3_bucket))

    if use_s3 and s3_bucket:
        return S3BlobStore(s3_bucket)
    if use_gcs and gcs_bucket:
        return GcsBlobStore(gcs_bucket)
    if evidence_dir or low == "local":
        return LocalFileBlobStore(evidence_dir or "/var/lib/reef/evidence")
    return _DEFAULT_MEMORY_STORE
