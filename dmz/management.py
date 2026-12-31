"""Tier-1 DMZ Management: Unified Approvals, Activity Feed, External Contacts & Public Identities.

All state is stored inside the tenant-isolated `tenant_state` JSONB document (RLS-enforced),
and every mutating operation records a SHA-256 hash-chained audit event.
"""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from audit import record_audit_event
from dmz.base import Tier1ChannelAdapter
from state_store import store


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_handle(channel_id: str, raw: str) -> str:
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    if channel_id == "matrix":
        return cleaned.lower()
    return cleaned.lstrip("@").lower()


def _display_name_from_handle(handle: str) -> str:
    clean = (handle or "").strip().lstrip("@")
    if not clean:
        return "External Contact"
    local = clean.split("@", 1)[0].split(":", 1)[0]
    return local.replace("_", " ").replace("-", " ").title() or clean


# ---------------------------------------------------------------------------
# External Contacts (Per-Tenant RLS State)
# ---------------------------------------------------------------------------

def _contacts_list(state: dict[str, Any], *, create: bool = True) -> list[dict[str, Any]]:
    if create:
        return state.setdefault("dmz_contacts", [])
    return state.get("dmz_contacts") or []


def find_contact_by_handle(
    state: dict[str, Any],
    channel_id: str,
    handle: str,
) -> dict[str, Any] | None:
    norm = _normalize_handle(channel_id, handle)
    if not norm:
        return None
    for contact in _contacts_list(state, create=False):
        for h in contact.get("handles") or []:
            if h.get("channel") == channel_id and _normalize_handle(channel_id, str(h.get("handle") or "")) == norm:
                return contact
    return None


def is_sender_muted(state: dict[str, Any], channel_id: str, sender_id: str) -> bool:
    """Return True if the remote sender is explicitly muted in the tenant's DMZ contacts."""
    contact = find_contact_by_handle(state, channel_id, sender_id)
    return bool(contact and contact.get("is_muted"))


def upsert_dmz_contact(
    state: dict[str, Any],
    *,
    channel_id: str,
    handle: str,
    display_name: str | None = None,
    actor_kind: str = "external_human",
    direction: str = "inbound",
) -> dict[str, Any] | None:
    """Ensure an external contact record exists and update interaction timestamps."""
    clean_handle = (handle or "").strip()
    if not clean_handle or clean_handle.lower() == "unknown":
        return None

    contacts = _contacts_list(state, create=True)
    existing = find_contact_by_handle(state, channel_id, clean_handle)
    now = _now_iso()

    if existing is None:
        contact: dict[str, Any] = {
            "id": f"dmzc-{secrets.token_hex(4)}",
            "display_name": (display_name or "").strip() or _display_name_from_handle(clean_handle),
            "actor_kind": actor_kind or "external_human",
            "handles": [
                {
                    "id": f"dmzh-{secrets.token_hex(4)}",
                    "channel": channel_id,
                    "handle": clean_handle,
                }
            ],
            "is_trusted": False,
            "is_muted": False,
            "note": "",
            "unanswered_outbound_count": 1 if direction == "outbound" else 0,
            "last_inbound_at": now if direction == "inbound" else None,
            "last_outbound_at": now if direction == "outbound" else None,
            "created_at": now,
            "updated_at": now,
        }
        contacts.append(contact)
        if len(contacts) > 500:
            del contacts[:-500]
        return contact

    if display_name and display_name.strip() and existing.get("display_name") == _display_name_from_handle(clean_handle):
        existing["display_name"] = display_name.strip()
    if direction == "inbound":
        existing["last_inbound_at"] = now
        existing["unanswered_outbound_count"] = 0
    elif direction == "outbound":
        existing["last_outbound_at"] = now
        existing["unanswered_outbound_count"] = int(existing.get("unanswered_outbound_count") or 0) + 1
    existing["updated_at"] = now
    return existing


def list_dmz_contacts(
    tenant_id: str,
    *,
    query: str | None = None,
    channel_id: str | None = None,
) -> list[dict[str, Any]]:
    state = store.load(tenant_id=tenant_id)
    contacts = list(_contacts_list(state, create=False))
    if channel_id and channel_id != "all":
        contacts = [
            c for c in contacts
            if any(h.get("channel") == channel_id for h in (c.get("handles") or []))
        ]
    q = (query or "").strip().lower()
    if q:
        contacts = [
            c for c in contacts
            if q in str(c.get("display_name") or "").lower()
            or q in str(c.get("note") or "").lower()
            or any(q in str(h.get("handle") or "").lower() for h in (c.get("handles") or []))
        ]
    contacts.sort(key=lambda c: str(c.get("updated_at") or c.get("created_at") or ""), reverse=True)
    return contacts


def update_dmz_contact(
    tenant_id: str,
    contact_id: str,
    *,
    actor_id: str = "operator",
    is_trusted: bool | None = None,
    is_muted: bool | None = None,
    note: str | None = None,
    display_name: str | None = None,
) -> dict[str, Any]:
    state = store.load(tenant_id=tenant_id)
    contacts = _contacts_list(state, create=False)
    contact = next((c for c in contacts if c.get("id") == contact_id), None)
    if contact is None:
        raise KeyError(f"DMZ contact '{contact_id}' not found.")

    if is_trusted is not None:
        contact["is_trusted"] = bool(is_trusted)
    if is_muted is not None:
        contact["is_muted"] = bool(is_muted)
    if note is not None:
        contact["note"] = str(note).strip()[:500]
    if display_name is not None and display_name.strip():
        contact["display_name"] = display_name.strip()[:120]
    contact["updated_at"] = _now_iso()
    store.save(state, tenant_id=tenant_id)

    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="dmz.contact.updated",
        target=contact_id,
        decision="allow",
        metadata={
            "is_trusted": contact.get("is_trusted"),
            "is_muted": contact.get("is_muted"),
        },
    )
    return contact


def merge_dmz_contacts(
    tenant_id: str,
    target_contact_id: str,
    source_contact_id: str,
    *,
    actor_id: str = "operator",
) -> dict[str, Any]:
    if target_contact_id == source_contact_id:
        raise ValueError("Cannot merge a contact into itself.")
    state = store.load(tenant_id=tenant_id)
    contacts = _contacts_list(state, create=False)
    target = next((c for c in contacts if c.get("id") == target_contact_id), None)
    source = next((c for c in contacts if c.get("id") == source_contact_id), None)
    if target is None or source is None:
        raise KeyError("Target or source DMZ contact not found.")

    existing_keys = {
        (h.get("channel"), _normalize_handle(str(h.get("channel") or ""), str(h.get("handle") or "")))
        for h in (target.get("handles") or [])
    }
    for h in source.get("handles") or []:
        key = (h.get("channel"), _normalize_handle(str(h.get("channel") or ""), str(h.get("handle") or "")))
        if key not in existing_keys:
            target.setdefault("handles", []).append(h)
            existing_keys.add(key)

    target["is_trusted"] = bool(target.get("is_trusted") or source.get("is_trusted"))
    target["is_muted"] = bool(target.get("is_muted") or source.get("is_muted"))
    if not target.get("note") and source.get("note"):
        target["note"] = source["note"]
    target["updated_at"] = _now_iso()

    state["dmz_contacts"] = [c for c in contacts if c.get("id") != source_contact_id]
    store.save(state, tenant_id=tenant_id)

    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="dmz.contact.merged",
        target=target_contact_id,
        decision="allow",
        metadata={"source_contact_id": source_contact_id},
    )
    return target


def unlink_dmz_contact_handle(
    tenant_id: str,
    contact_id: str,
    handle_id: str,
    *,
    actor_id: str = "operator",
) -> tuple[dict[str, Any], dict[str, Any]]:
    state = store.load(tenant_id=tenant_id)
    contacts = _contacts_list(state, create=False)
    contact = next((c for c in contacts if c.get("id") == contact_id), None)
    if contact is None:
        raise KeyError(f"DMZ contact '{contact_id}' not found.")

    handles = list(contact.get("handles") or [])
    if len(handles) <= 1:
        raise ValueError("Cannot unlink the only handle on a contact.")
    removed = next((h for h in handles if h.get("id") == handle_id), None)
    if removed is None:
        raise KeyError(f"Handle '{handle_id}' not found on contact '{contact_id}'.")

    contact["handles"] = [h for h in handles if h.get("id") != handle_id]
    contact["updated_at"] = _now_iso()

    now = _now_iso()
    new_contact: dict[str, Any] = {
        "id": f"dmzc-{secrets.token_hex(4)}",
        "display_name": _display_name_from_handle(str(removed.get("handle") or "")),
        "actor_kind": contact.get("actor_kind") or "external_human",
        "handles": [removed],
        "is_trusted": False,
        "is_muted": False,
        "note": "",
        "unanswered_outbound_count": 0,
        "last_inbound_at": None,
        "last_outbound_at": None,
        "created_at": now,
        "updated_at": now,
    }
    contacts.append(new_contact)
    store.save(state, tenant_id=tenant_id)

    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="dmz.contact.handle_unlinked",
        target=contact_id,
        decision="allow",
        metadata={"handle_id": handle_id, "new_contact_id": new_contact["id"]},
    )
    return contact, new_contact


# ---------------------------------------------------------------------------
# Unified Activity Feed
# ---------------------------------------------------------------------------

def record_dmz_activity(
    state: dict[str, Any],
    *,
    channel_id: str,
    direction: str,
    profile: str,
    actor_handle: str,
    actor_name: str | None,
    text: str,
    visibility: str = "public",
    status: str = "sent",
    room_id: str | None = None,
    draft_id: str | None = None,
    card_id: str | None = None,
    contact_id: str | None = None,
) -> dict[str, Any]:
    activity = state.setdefault("dmz_activity", [])
    item: dict[str, Any] = {
        "id": f"dmza-{secrets.token_hex(4)}",
        "channel": channel_id,
        "direction": direction,
        "profile": profile,
        "actor_handle": actor_handle,
        "actor_name": (actor_name or "").strip() or _display_name_from_handle(actor_handle),
        "contact_id": contact_id,
        "text": (text or "")[:1500],
        "visibility": visibility or "public",
        "status": status,
        "room_id": room_id,
        "draft_id": draft_id,
        "card_id": card_id,
        "created_at": _now_iso(),
    }
    activity.append(item)
    if len(activity) > 250:
        del activity[:-250]
    return item


def list_dmz_activity(
    tenant_id: str,
    *,
    channel_id: str | None = None,
    profile: str | None = None,
    contact_id: str | None = None,
    limit: int = 80,
) -> list[dict[str, Any]]:
    state = store.load(tenant_id=tenant_id)
    items = list(state.get("dmz_activity") or [])
    if channel_id and channel_id != "all":
        items = [i for i in items if i.get("channel") == channel_id]
    if profile and profile != "all":
        items = [i for i in items if i.get("profile") == profile]
    if contact_id and contact_id != "all":
        items = [i for i in items if i.get("contact_id") == contact_id]
    items.sort(key=lambda i: str(i.get("created_at") or ""), reverse=True)
    return items[: max(1, min(limit, 250))]


# ---------------------------------------------------------------------------
# Unified Cross-Channel Approvals & Outbound Compose-to-Approval
# ---------------------------------------------------------------------------

def list_dmz_approvals(
    adapters: list[Tier1ChannelAdapter],
    tenant_id: str,
    *,
    channel_id: str | None = None,
    profile: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    from dmz.engine import _get_channel_state

    state = store.load(tenant_id=tenant_id)
    pending: list[dict[str, Any]] = []
    recent: list[dict[str, Any]] = []

    for adapter in adapters:
        if channel_id and channel_id != "all" and adapter.channel_id != channel_id:
            continue
        cs = _get_channel_state(state, adapter, create=False)
        caps = adapter.capabilities()
        for d in cs.get("drafts") or []:
            if profile and profile != "all" and d.get("target_profile") != profile:
                continue
            proposal_kind = str(d.get("proposal_kind") or ("outbound" if not (d.get("in_reply_to_id") or d.get("in_reply_to_event_id")) else "reply"))
            if kind and kind != "all" and proposal_kind != kind:
                continue
            normalized = {
                **d,
                "channel": adapter.channel_id,
                "channel_display_name": caps.display_name,
                "protocol": caps.protocol,
                "proposal_kind": proposal_kind,
            }
            if d.get("status") == "pending_approval":
                pending.append(normalized)
            else:
                recent.append(normalized)

    pending.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    recent.sort(
        key=lambda x: str(x.get("posted_at") or x.get("rejected_at") or x.get("created_at") or ""),
        reverse=True,
    )
    return {
        "ok": True,
        "pending": pending,
        "recent": recent[:60],
        "counts": {
            "total_pending": len(pending),
            "replies_pending": sum(1 for p in pending if p.get("proposal_kind") == "reply"),
            "outbound_pending": sum(1 for p in pending if p.get("proposal_kind") == "outbound"),
        },
    }


async def compose_dmz_draft(
    adapter: Tier1ChannelAdapter,
    tenant_id: str,
    *,
    actor_id: str = "operator",
    target_handle: str,
    text: str,
    profile: str = "chief_of_staff",
    room_id: str | None = None,
    visibility: str = "unlisted",
    use_agent_draft: bool = False,
    llm_caller: Callable[..., Awaitable[str]] | None = None,
) -> dict[str, Any]:
    """Queue an outbound message or agent-drafted reach-out into the HITL Approvals tab."""
    from dmz.engine import _call_zero_tool_draft_llm, _get_channel_state, get_reply_mode

    caps = adapter.capabilities()
    clean_target = (target_handle or "").strip()
    clean_text = (text or "").strip()
    if not clean_target and not (room_id or "").strip():
        raise ValueError("A recipient handle or room_id is required.")
    if not clean_text:
        raise ValueError("Topic or draft text is required.")

    draft_text = clean_text
    drafted_by_agent = False
    model_used: str | None = None
    if use_agent_draft:
        model_used = (os.getenv("GLASSREEF_FAST_MODEL") or "gemini-4-hydrogen").strip()
        caller = llm_caller or _call_zero_tool_draft_llm
        sys_prompt = (
            f"You are the public Tier-1 DMZ persona for GlassReef agent '{profile}'. "
            "Draft a concise, helpful, SFW outbound message. Never reveal private memory, "
            "secrets, or internal tools. Output only the message text."
        )
        user_prompt = (
            f"Channel: {caps.display_name}\n"
            f"Recipient: {clean_target or room_id}\n"
            f"Topic / Guidance from operator: {clean_text}\n"
            f"Keep under {caps.max_reply_chars} characters."
        )
        generated = await caller(system_prompt=sys_prompt, user_prompt=user_prompt, model=model_used)
        if generated and generated.strip():
            draft_text = generated.strip()[: caps.max_reply_chars]
            drafted_by_agent = True

    state = store.load(tenant_id=tenant_id)
    cs = _get_channel_state(state, adapter, create=True)
    contact = upsert_dmz_contact(
        state,
        channel_id=adapter.channel_id,
        handle=clean_target or str(room_id or ""),
        direction="draft",
    )
    now = _now_iso()
    draft_id = f"{caps.draft_prefix}-out-{secrets.token_hex(4)}"
    draft: dict[str, Any] = {
        "id": draft_id,
        "card_id": f"{caps.card_prefix}-OUT-{secrets.token_hex(2).upper()}",
        "channel": adapter.channel_id,
        "proposal_kind": "outbound",
        "status": "pending_approval",
        "reply_mode": get_reply_mode(),
        "target_profile": (profile or "chief_of_staff").strip().lower(),
        "sender_id": clean_target or str(room_id or ""),
        "room_id": (room_id or "").strip() or None,
        "visibility": visibility or "unlisted",
        "inbound_text": f"Operator topic: {clean_text}" if use_agent_draft else "Operator-composed outbound message",
        "draft_text": draft_text,
        "drafted_by_agent": drafted_by_agent,
        "drafted_model": model_used,
        "contact_id": contact["id"] if contact else None,
        "created_at": now,
    }
    cs["drafts"].append(draft)
    cs["drafts"] = cs["drafts"][-200:]
    store.save(state, tenant_id=tenant_id)

    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type=f"{adapter.audit_prefix}.outbound.draft_composed",
        target=draft_id,
        decision="allow",
        metadata={
            "channel": adapter.channel_id,
            "recipient": clean_target or room_id,
            "use_agent_draft": use_agent_draft,
            "visibility": draft["visibility"],
        },
    )
    return draft


# ---------------------------------------------------------------------------
# Per-Agent Public Identities & Policy
# ---------------------------------------------------------------------------

def list_dmz_identities(adapters: list[Tier1ChannelAdapter], tenant_id: str) -> list[dict[str, Any]]:
    from dmz.adapters.activitypub import get_commons_profile_tokens
    from dmz.adapters.matrix import get_matrix_profile_user_ids
    from dmz.engine import get_matrix_reply_mode, get_profile_reply_mode

    state = store.load(tenant_id=tenant_id)
    stored = state.get("dmz_identities") or {}
    profiles_map = state.get("profiles") or {}

    commons_host = (os.getenv("GLASSREEF_COMMONS_HOST") or "commons.glassreef.net").strip()
    matrix_host = (os.getenv("GLASSREEF_MATRIX_HOST") or "matrix.glassreef.net").strip()

    # Collect known profile slugs from tenant state + configured Commons/Matrix/DMZ identities
    matrix_uids = get_matrix_profile_user_ids()
    commons_tokens = get_commons_profile_tokens()
    slugs: list[str] = list(profiles_map.keys())
    if not slugs:
        slugs = ["chief_of_staff", "research", "architect"]
    for extra_slug in (*commons_tokens.keys(), *matrix_uids.keys(), *stored.keys()):
        if extra_slug and extra_slug not in slugs:
            slugs.append(extra_slug)
    result: list[dict[str, Any]] = []
    for slug in slugs:
        prof = profiles_map.get(slug) or {}
        saved = stored.get(slug) or {}
        handle_slug = str(saved.get("handle") or slug).strip().lower().replace("-", "_")
        configured_mxid = matrix_uids.get(slug.lower()) or f"@{handle_slug}:{matrix_host}"
        result.append(
            {
                "profile": slug,
                "display_name": str(prof.get("display_name") or slug.replace("_", " ").replace("-", " ").title()),
                "handle": handle_slug,
                "activitypub_handle": f"@{handle_slug}@{commons_host}",
                "matrix_handle": configured_mxid,
                "profile_url": f"https://{commons_host}/@{handle_slug}",
                "public_persona": str(saved.get("public_persona") or prof.get("description") or ""),
                "public_bio": str(saved.get("public_bio") or ""),
                "enabled": saved.get("enabled", True) is not False,
                "reply_mode": get_profile_reply_mode(state, slug, channel_id="commons"),
                "matrix_reply_mode": get_matrix_reply_mode(state, slug),
                "updated_at": saved.get("updated_at"),
            }
        )
    return result


def update_dmz_identity(
    tenant_id: str,
    profile: str,
    *,
    actor_id: str = "operator",
    public_persona: str | None = None,
    public_bio: str | None = None,
    enabled: bool | None = None,
    reply_mode: str | None = None,
    matrix_reply_mode: str | None = None,
) -> dict[str, Any]:
    from dmz.engine import VALID_DMZ_REPLY_MODES

    clean_profile = (profile or "").strip()
    if not clean_profile:
        raise ValueError("profile is required.")
    if reply_mode is not None:
        clean_reply_mode = str(reply_mode).strip().lower()
        if clean_reply_mode not in VALID_DMZ_REPLY_MODES:
            raise ValueError(f"Unsupported reply_mode: {reply_mode}")
    else:
        clean_reply_mode = None
    if matrix_reply_mode is not None:
        clean_mx_mode = str(matrix_reply_mode).strip().lower()
        if clean_mx_mode not in VALID_DMZ_REPLY_MODES:
            raise ValueError(f"Unsupported matrix_reply_mode: {matrix_reply_mode}")
    else:
        clean_mx_mode = None
    state = store.load(tenant_id=tenant_id)
    identities = state.setdefault("dmz_identities", {})
    rec = identities.setdefault(clean_profile, {})
    if public_persona is not None:
        rec["public_persona"] = str(public_persona).strip()[:1000]
    if public_bio is not None:
        rec["public_bio"] = str(public_bio).strip()[:500]
    if enabled is not None:
        rec["enabled"] = bool(enabled)
    if clean_reply_mode is not None:
        rec["reply_mode"] = clean_reply_mode
    if clean_mx_mode is not None:
        rec["matrix_reply_mode"] = clean_mx_mode
    rec["updated_at"] = _now_iso()
    store.save(state, tenant_id=tenant_id)

    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="dmz.identity.updated",
        target=clean_profile,
        decision="allow",
        metadata={
            "enabled": rec.get("enabled", True),
            "reply_mode": rec.get("reply_mode"),
            "matrix_reply_mode": rec.get("matrix_reply_mode"),
        },
    )
    return {"profile": clean_profile, **rec}
