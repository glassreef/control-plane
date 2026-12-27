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

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

_VAULT_CIPHERTEXT_VERSION_PREFIX = "v1:"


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


def get_vault_previous_keys() -> list[str]:
    """Optional comma-separated retired Fernet keys for seamless key rotation (M8)."""
    raw = os.getenv("GLASSREEF_VAULT_PREVIOUS_KEYS", "").strip()
    if not raw:
        return []
    return [k.strip() for k in raw.split(",") if k.strip()]


@lru_cache(maxsize=8)
def _fernet_for_key(key_str: str) -> Fernet:
    return Fernet(key_str.encode("utf-8"))


def derive_purpose_key(purpose: str, *, explicit_env: str, dev_fallback: str) -> bytes:
    """Return a dedicated key for `purpose`, or HKDF-SHA256-derive one from the vault master key (M8).

    Eliminates sharing raw key material across MCP signing, Profile JWTs, WS tickets, and dispatch HMACs.
    """
    explicit = os.getenv(explicit_env, "").strip()
    if explicit:
        return explicit.encode("utf-8")
    master = get_vault_master_key()
    if master:
        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=f"glassreef:{purpose}:v1".encode("utf-8"),
        )
        return hkdf.derive(master.encode("utf-8"))
    from auth import is_oidc_enabled

    if is_oidc_enabled():
        raise RuntimeError(
            f"{explicit_env} or GLASSREEF_VAULT_MASTER_KEY is required for '{purpose}' when OIDC is enabled"
        )
    return dev_fallback.encode("utf-8")


def validate_vault_key() -> None:
    raw = get_vault_master_key()
    if raw:
        try:
            _fernet_for_key(raw)
        except (ValueError, TypeError) as exc:
            raise RuntimeError(
                "Invalid GLASSREEF_VAULT_MASTER_KEY: must be a 44-character urlsafe base64-encoded 32-byte Fernet key"
            ) from exc
        for prev in get_vault_previous_keys():
            try:
                _fernet_for_key(prev)
            except (ValueError, TypeError) as exc:
                raise RuntimeError(
                    "Invalid key in GLASSREEF_VAULT_PREVIOUS_KEYS: must be a 44-character urlsafe base64 Fernet key"
                ) from exc
        return
    from auth import is_oidc_enabled

    if is_oidc_enabled():
        raise RuntimeError(
            "GLASSREEF_VAULT_MASTER_KEY (or GLASSREEF_VAULT_MASTER_KEY_FILE) is required when OIDC authentication is enabled"
        )


def _get_fernet() -> Fernet | MultiFernet:
    raw = get_vault_master_key()
    if raw:
        try:
            primary = _fernet_for_key(raw)
        except (ValueError, TypeError) as exc:
            raise RuntimeError(
                "Invalid GLASSREEF_VAULT_MASTER_KEY: must be a 44-character urlsafe base64-encoded 32-byte Fernet key"
            ) from exc
        prev_keys = get_vault_previous_keys()
        if prev_keys:
            return MultiFernet([primary, *(_fernet_for_key(k) for k in prev_keys)])
        return primary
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
    token = _get_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")
    return f"{_VAULT_CIPHERTEXT_VERSION_PREFIX}{token}"


def decrypt_secret(ciphertext: str | None) -> str:
    if not ciphertext:
        return ""
    raw = ciphertext[len(_VAULT_CIPHERTEXT_VERSION_PREFIX):] if ciphertext.startswith(_VAULT_CIPHERTEXT_VERSION_PREFIX) else ciphertext
    try:
        return _get_fernet().decrypt(raw.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Unable to decrypt vault secret (key mismatch or corrupted ciphertext)") from exc


def mask_token(plaintext: str) -> str:
    s = plaintext.strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••" + s[-2:]
    return f"{s[:4]}••••{s[-4:]}"
