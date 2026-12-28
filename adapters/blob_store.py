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

import base64
import hashlib
import hmac
import importlib
import logging
import os
import re
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qsl, quote

import httpx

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


class AzureBlobStore(BlobStore):
    """Azure Blob Storage adapter with optional WORM immutability policy (pure REST, zero SDK).

    Supports SharedKey HMAC-SHA256 (`GLASSREEF_AZURE_STORAGE_KEY`) or SAS token
    (`GLASSREEF_AZURE_SAS_TOKEN`), plus `GLASSREEF_AZURE_BLOB_ENDPOINT` for Azurite/sovereign clouds.
    """

    _API_VERSION = "2023-11-03"

    def __init__(
        self,
        *,
        account: str,
        container: str,
        account_key: str = "",
        sas_token: str = "",
        endpoint: str = "",
        worm_retention_days: int = 0,
        worm_mode: str = "Unlocked",
    ) -> None:
        self._account = account.strip()
        self._container = container.strip().strip("/")
        self._account_key = account_key.strip()
        self._sas_token = sas_token.strip().lstrip("?")
        self._endpoint = (endpoint.strip().rstrip("/") or f"https://{self._account}.blob.core.windows.net")
        self._worm_retention_days = max(0, int(worm_retention_days))
        self._worm_mode = "Locked" if worm_mode.strip().lower() == "locked" else "Unlocked"

    @property
    def backend_name(self) -> str:
        return "azure"

    def _build_url(self, resource_path: str, extra_query: str = "") -> str:
        base = f"{self._endpoint}/{resource_path.lstrip('/')}"
        parts = [q for q in (extra_query, self._sas_token) if q]
        return f"{base}?{'&'.join(parts)}" if parts else base

    def _sign_shared_key(
        self,
        *,
        method: str,
        resource_path: str,
        headers: dict[str, str],
        content_length: int | None = None,
        query_string: str = "",
    ) -> str:
        canonical_headers = "".join(
            f"{k.lower()}:{v.strip()}\n"
            for k, v in sorted(headers.items(), key=lambda kv: kv[0].lower())
            if k.lower().startswith("x-ms-")
        )
        canonical_resource = f"/{self._account}/{resource_path.lstrip('/')}"
        if query_string:
            qp: dict[str, list[str]] = {}
            for k, v in parse_qsl(query_string, keep_blank_values=True):
                qp.setdefault(k.lower(), []).append(v)
            for k in sorted(qp):
                canonical_resource += f"\n{k}:{','.join(sorted(qp[k]))}"

        cl = "" if not content_length else str(content_length)
        ct = headers.get("Content-Type", "")
        string_to_sign = (
            f"{method.upper()}\n"
            f"\n"  # Content-Encoding
            f"\n"  # Content-Language
            f"{cl}\n"
            f"\n"  # Content-MD5
            f"{ct}\n"
            f"\n"  # Date (using x-ms-date)
            f"\n"  # If-Modified-Since
            f"\n"  # If-Match
            f"\n"  # If-None-Match
            f"\n"  # If-Unmodified-Since
            f"\n"  # Range
            f"{canonical_headers}"
            f"{canonical_resource}"
        )
        key_bytes = base64.b64decode(self._account_key)
        sig = base64.b64encode(hmac.new(key_bytes, string_to_sign.encode("utf-8"), hashlib.sha256).digest()).decode(
            "ascii"
        )
        return f"SharedKey {self._account}:{sig}"

    def _request_headers(
        self,
        *,
        method: str,
        resource_path: str,
        extra_headers: dict[str, str] | None = None,
        content_length: int | None = None,
        query_string: str = "",
    ) -> dict[str, str]:
        now_rfc1123 = format_datetime(datetime.now(timezone.utc), usegmt=True)
        headers: dict[str, str] = {
            "x-ms-date": now_rfc1123,
            "x-ms-version": self._API_VERSION,
        }
        if extra_headers:
            headers.update(extra_headers)
        if self._account_key and not self._sas_token:
            headers["Authorization"] = self._sign_shared_key(
                method=method,
                resource_path=resource_path,
                headers=headers,
                content_length=content_length,
                query_string=query_string,
            )
        return headers

    def ensure_ready(self) -> None:
        resource_path = self._container
        query = "restype=container"
        headers = self._request_headers(method="PUT", resource_path=resource_path, query_string=query)
        with httpx.Client(timeout=15.0) as client:
            resp = client.put(self._build_url(resource_path, query), headers=headers)
            if resp.status_code not in (201, 409):
                resp.raise_for_status()

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        clean_key = key.lstrip("/")
        encoded_key = quote(clean_key, safe="/")
        resource_path = f"{self._container}/{encoded_key}"
        extra: dict[str, str] = {
            "Content-Type": content_type,
            "Content-Length": str(len(data)),
            "x-ms-blob-type": "BlockBlob",
        }
        if self._worm_retention_days > 0:
            until = datetime.now(timezone.utc) + timedelta(days=self._worm_retention_days)
            extra["x-ms-immutability-policy-until-date"] = format_datetime(until, usegmt=True)
            extra["x-ms-immutability-policy-mode"] = self._worm_mode

        headers = self._request_headers(
            method="PUT",
            resource_path=resource_path,
            extra_headers=extra,
            content_length=len(data),
        )
        with httpx.Client(timeout=20.0) as client:
            resp = client.put(self._build_url(resource_path), content=data, headers=headers)
            resp.raise_for_status()
        return f"azblob://{self._account}/{self._container}/{clean_key}"

    def get_bytes(self, key: str) -> bytes | None:
        clean_key = key.lstrip("/")
        encoded_key = quote(clean_key, safe="/")
        resource_path = f"{self._container}/{encoded_key}"
        headers = self._request_headers(method="GET", resource_path=resource_path)
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(self._build_url(resource_path), headers=headers)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.content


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
    azure_account = os.getenv("GLASSREEF_AZURE_STORAGE_ACCOUNT", "").strip()
    azure_container = os.getenv("GLASSREEF_AZURE_CONTAINER", "").strip()
    evidence_dir = os.getenv("GLASSREEF_EVIDENCE_DIR", "").strip()

    use_azure = (low in {"azure", "azure_blob", "azblob"}) or (
        not low and not gcs_bucket and not s3_bucket and bool(azure_account and azure_container)
    )
    use_gcs = (low == "gcs") or (not low and bool(gcs_bucket))
    use_s3 = (low == "s3") or (not low and not gcs_bucket and bool(s3_bucket))

    if use_azure and azure_account and azure_container:
        worm_days_raw = os.getenv("GLASSREEF_AZURE_WORM_RETENTION_DAYS", "0").strip()
        worm_days = int(worm_days_raw) if worm_days_raw.isdigit() else 0
        return AzureBlobStore(
            account=azure_account,
            container=azure_container,
            account_key=os.getenv("GLASSREEF_AZURE_STORAGE_KEY", ""),
            sas_token=os.getenv("GLASSREEF_AZURE_SAS_TOKEN", ""),
            endpoint=os.getenv("GLASSREEF_AZURE_BLOB_ENDPOINT", ""),
            worm_retention_days=worm_days,
            worm_mode=os.getenv("GLASSREEF_AZURE_WORM_MODE", "Unlocked"),
        )
    if use_s3 and s3_bucket:
        return S3BlobStore(s3_bucket)
    if use_gcs and gcs_bucket:
        return GcsBlobStore(gcs_bucket)
    if evidence_dir or low == "local":
        return LocalFileBlobStore(evidence_dir or "/var/lib/reef/evidence")
    return _DEFAULT_MEMORY_STORE
