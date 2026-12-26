"""Authenticated symmetric encryption (Fernet AES-128-CBC + HMAC-SHA256) for per-tenant OAuth tokens.

- Master key comes from `GLASSREEF_VAULT_MASTER_KEY` (mounted from GCP Secret Manager `reef-vault-master-key`).
- Never logs or returns raw plaintext tokens in API list responses.
- Provides deterministic token preview masking (e.g. `ghp_••••9a2f`) for UI display.
"""

from __future__ import annotations

import base64
import hashlib
import os
from functools import lru_cache
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


def get_vault_master_key() -> str:
    raw = os.getenv("GLASSREEF_VAULT_MASTER_KEY", "").strip()
    if raw:
        return raw
    key_file = os.getenv("GLASSREEF_VAULT_MASTER_KEY_FILE", "").strip()
    if key_file:
        p = Path(key_file)
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    return ""


@lru_cache(maxsize=4)
def _fernet_for_key(key_str: str) -> Fernet:
    return Fernet(key_str.encode("utf-8"))


def validate_vault_key() -> None:
    raw = get_vault_master_key()
    if raw:
        try:
            _fernet_for_key(raw)
        except (ValueError, TypeError) as exc:
            raise RuntimeError(
                "Invalid GLASSREEF_VAULT_MASTER_KEY: must be a 44-character urlsafe base64-encoded 32-byte Fernet key"
            ) from exc
        return
    from auth import is_oidc_enabled

    if is_oidc_enabled():
        raise RuntimeError(
            "GLASSREEF_VAULT_MASTER_KEY (or GLASSREEF_VAULT_MASTER_KEY_FILE) is required when OIDC authentication is enabled"
        )


def _get_fernet() -> Fernet:
    raw = get_vault_master_key()
    if raw:
        try:
            return _fernet_for_key(raw)
        except (ValueError, TypeError) as exc:
            raise RuntimeError(
                "Invalid GLASSREEF_VAULT_MASTER_KEY: must be a 44-character urlsafe base64-encoded 32-byte Fernet key"
            ) from exc
    from auth import is_oidc_enabled

    if is_oidc_enabled():
        raise RuntimeError(
            "GLASSREEF_VAULT_MASTER_KEY (or GLASSREEF_VAULT_MASTER_KEY_FILE) is required when OIDC authentication is enabled"
        )
    # Local dev fallback only when OIDC is disabled and GLASSREEF_VAULT_MASTER_KEY is unset
    derived = base64.urlsafe_b64encode(hashlib.sha256(b"reef-dev-ephemeral-vault-key").digest()).decode("utf-8")
    return _fernet_for_key(derived)


def is_managed_vault_key() -> bool:
    return bool(get_vault_master_key())


def encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        return ""
    return _get_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str | None) -> str:
    if not ciphertext:
        return ""
    try:
        return _get_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Unable to decrypt vault secret (key mismatch or corrupted ciphertext)") from exc


def mask_token(plaintext: str) -> str:
    s = plaintext.strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••" + s[-2:]
    return f"{s[:4]}••••{s[-4:]}"
