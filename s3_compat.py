"""Zero-dependency AWS SigV4 S3-compatible object storage client (MinIO, AWS S3, R2, GCS Interop)."""

from __future__ import annotations

import hashlib
import hmac
import os
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

import httpx


def _sign(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    return _sign(k_service, "aws4_request")


def _build_s3_request(
    *,
    method: str,
    bucket: str,
    key: str,
    payload: bytes = b"",
    content_type: str | None = None,
) -> tuple[str, dict[str, str]]:
    endpoint = os.getenv("GLASSREEF_S3_ENDPOINT", "").strip().rstrip("/")
    region = os.getenv("GLASSREEF_S3_REGION", "us-east-1").strip() or "us-east-1"
    access_key = (os.getenv("GLASSREEF_S3_ACCESS_KEY") or os.getenv("AWS_ACCESS_KEY_ID") or "").strip()
    secret_key = (os.getenv("GLASSREEF_S3_SECRET_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY") or "").strip()

    encoded_key = quote(key.lstrip("/"), safe="/-_.~")
    if endpoint:
        url = f"{endpoint}/{bucket}/{encoded_key}"
    else:
        url = f"https://{bucket}.s3.{region}.amazonaws.com/{encoded_key}"

    parsed = urlparse(url)
    host = parsed.netloc
    canonical_uri = parsed.path or "/"

    now = datetime.now(timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()

    headers: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if content_type:
        headers["content-type"] = content_type

    signed_keys = sorted(headers.keys())
    canonical_headers = "".join(f"{k}:{headers[k]}\n" for k in signed_keys)
    signed_headers = ";".join(signed_keys)
    canonical_request = "\n".join(
        [method.upper(), canonical_uri, "", canonical_headers, signed_headers, payload_hash]
    )

    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    signature = hmac.new(
        _signing_key(secret_key, date_stamp, region),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    out_headers = {
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    if content_type:
        out_headers["Content-Type"] = content_type
    return url, out_headers


def s3_ensure_bucket(bucket: str) -> None:
    url, headers = _build_s3_request(method="PUT", bucket=bucket, key="")
    # Ignore 200/204/409 (BucketAlreadyOwnedByYou / BucketAlreadyExists)
    httpx.put(url, content=b"", headers=headers, timeout=10.0)


def s3_put_object(bucket: str, key: str, data: bytes | str, content_type: str = "application/octet-stream") -> str:
    payload = data.encode("utf-8") if isinstance(data, str) else data
    url, headers = _build_s3_request(
        method="PUT",
        bucket=bucket,
        key=key,
        payload=payload,
        content_type=content_type,
    )
    resp = httpx.put(url, content=payload, headers=headers, timeout=15.0)
    if resp.status_code == 404 and "NoSuchBucket" in resp.text:
        s3_ensure_bucket(bucket)
        resp = httpx.put(url, content=payload, headers=headers, timeout=15.0)
    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"S3 PUT failed ({resp.status_code}): {resp.text[:250]}")
    return f"s3://{bucket}/{key.lstrip('/')}"


def s3_get_object(bucket: str, key: str) -> bytes | None:
    url, headers = _build_s3_request(method="GET", bucket=bucket, key=key)
    resp = httpx.get(url, headers=headers, timeout=15.0)
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise RuntimeError(f"S3 GET failed ({resp.status_code}): {resp.text[:250]}")
    return resp.content
