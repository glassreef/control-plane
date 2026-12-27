"""Registry for Tier-1 DMZ Channel Adapters."""

from __future__ import annotations

import importlib
import logging
import os
import re
from threading import Lock

from dmz.base import Tier1ChannelAdapter

logger = logging.getLogger("reef.dmz_registry")

_REGISTRY_LOCK = Lock()
_ADAPTERS: dict[str, Tier1ChannelAdapter] = {}
_INITIALIZED = False

_CHANNEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SPEC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")


def register_dmz_adapter(adapter: Tier1ChannelAdapter) -> None:
    """Register (or replace) a Tier-1 DMZ channel adapter by its `channel_id`."""
    cid = (adapter.channel_id or "").strip().lower()
    if not _CHANNEL_ID_RE.match(cid):
        raise ValueError(f"Invalid DMZ channel_id '{cid}': must match {_CHANNEL_ID_RE.pattern}")
    with _REGISTRY_LOCK:
        _ADAPTERS[cid] = adapter


def unregister_dmz_adapter(channel_id: str) -> bool:
    """Remove a registered Tier-1 DMZ adapter (primarily for tests/lifecycle)."""
    cid = (channel_id or "").strip().lower()
    with _REGISTRY_LOCK:
        return _ADAPTERS.pop(cid, None) is not None


def _ensure_builtins_loaded() -> None:
    global _INITIALIZED
    if _INITIALIZED:
        return
    with _REGISTRY_LOCK:
        if _INITIALIZED:
            return
        from dmz.adapters.activitypub import ActivityPubAdapter
        from dmz.adapters.matrix import MatrixAdapter

        _ADAPTERS.setdefault("commons", ActivityPubAdapter())
        _ADAPTERS.setdefault("matrix", MatrixAdapter())
        _INITIALIZED = True
    load_extra_dmz_adapters()


def load_extra_dmz_adapters(raw_spec: str | None = None) -> list[str]:
    """Optionally load operator-configured adapters from `GLASSREEF_DMZ_EXTRA_ADAPTERS`.

    Format: comma-separated `module.path:ClassName` or `module.path:factory_fn`.
    Startup/operator-env only — never exposed to tenant input.
    """
    spec_str = (raw_spec if raw_spec is not None else os.getenv("GLASSREEF_DMZ_EXTRA_ADAPTERS", "")).strip()
    if not spec_str:
        return []
    loaded: list[str] = []
    for item in [part.strip() for part in spec_str.split(",") if part.strip()]:
        if not _SPEC_RE.match(item):
            logger.warning("Skipping invalid GLASSREEF_DMZ_EXTRA_ADAPTERS entry: %r", item)
            continue
        mod_path, attr_name = item.split(":", 1)
        try:
            mod = importlib.import_module(mod_path)
            target = getattr(mod, attr_name)
            instance = target() if callable(target) else target
            if not isinstance(instance, Tier1ChannelAdapter):
                raise TypeError(f"{item} did not return a Tier1ChannelAdapter instance")
            register_dmz_adapter(instance)
            loaded.append(instance.channel_id)
        except Exception as exc:
            logger.warning("Failed to load extra DMZ adapter %s: %s", item, exc)
    return loaded


def get_dmz_adapter(channel_id: str) -> Tier1ChannelAdapter:
    """Look up a registered adapter by `channel_id`, raising `KeyError` if unknown."""
    _ensure_builtins_loaded()
    cid = (channel_id or "").strip().lower()
    with _REGISTRY_LOCK:
        adapter = _ADAPTERS.get(cid)
    if adapter is None:
        raise KeyError(f"Unknown Tier-1 DMZ channel '{channel_id}'.")
    return adapter


def list_dmz_adapters() -> list[Tier1ChannelAdapter]:
    """Return all registered Tier-1 DMZ adapters in registration order."""
    _ensure_builtins_loaded()
    with _REGISTRY_LOCK:
        return list(_ADAPTERS.values())
