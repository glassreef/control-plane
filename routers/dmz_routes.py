"""Unified Tier-1 DMZ Channel API routes (`/api/dmz/*`).

Protocol-agnostic endpoints for any registered `Tier1ChannelAdapter`
(ActivityPub / GoToSocial, Matrix / Tuwunel, or custom social/group-chat adapters).
All mutating routes enforce `require_tenant_admin` (rejecting both non-admin
members and `actor_type="agent"` service-account tokens with HTTP 403).
"""

from __future__ import annotations

from typing import NoReturn

import httpx
from fastapi import APIRouter, HTTPException, Request

from dmz.engine import (
    approve_dmz_draft,
    generate_dmz_agent_draft,
    get_dmz_channel_status,
    reject_dmz_draft,
    send_dmz_message,
    sync_dmz_channel,
)
from dmz.management import (
    compose_dmz_draft,
    list_dmz_activity,
    list_dmz_approvals,
    list_dmz_contacts,
    list_dmz_identities,
    merge_dmz_contacts,
    unlink_dmz_contact_handle,
    update_dmz_contact,
    update_dmz_identity,
    upsert_dmz_contact,
)
from dmz.registry import get_dmz_adapter, list_dmz_adapters
from state_store import store
from routers.deps import (
    request_tenant_id as _request_tenant_id,
    require_tenant_admin as _require_tenant_admin,
)

router = APIRouter()


def _resolve_adapter_or_404(channel_id: str):
    try:
        return get_dmz_adapter(channel_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _actor_id(request: Request) -> str:
    auth_ctx = getattr(request.state, "auth", None)
    return auth_ctx.user_id if auth_ctx else "operator"


_PASSTHROUGH_UPSTREAM_STATUSES = frozenset({400, 403, 404, 409, 422, 429})


def _extract_upstream_http_detail(response: httpx.Response) -> str:
    """Extract a concise human-readable error/reason from an upstream HTTP error response."""
    try:
        payload = response.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        err = str(
            payload.get("error")
            or payload.get("message")
            or payload.get("detail")
            or ""
        ).strip()
        reason = str(payload.get("reason") or payload.get("code") or "").strip()
        if err and reason and reason not in err:
            return f"{err} ({reason})"
        if err or reason:
            return err or reason
    text = (response.text or "").strip()
    if text:
        return text[:300]
    return f"HTTP {response.status_code}"


def _raise_upstream_dmz_error(action: str, exc: Exception) -> NoReturn:
    """Translate upstream httpx errors into actionable HTTPExceptions instead of opaque 502s."""
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        upstream_status = exc.response.status_code
        detail = _extract_upstream_http_detail(exc.response)
        if upstream_status in _PASSTHROUGH_UPSTREAM_STATUSES:
            raise HTTPException(
                status_code=upstream_status,
                detail=f"{action} rejected by upstream ({upstream_status}): {detail}",
            ) from exc
        raise HTTPException(
            status_code=502,
            detail=f"{action} failed (upstream {upstream_status}): {detail}",
        ) from exc
    raise HTTPException(status_code=502, detail=f"{action} failed: {exc}") from exc


@router.get("/api/dmz/channels")
async def api_dmz_list_channels(request: Request):
    """List all registered Tier-1 DMZ channels with capabilities, status, and pending counts."""
    tenant_id = _request_tenant_id(request)
    channels = []
    for adapter in list_dmz_adapters():
        st = get_dmz_channel_status(adapter, tenant_id)
        channels.append(
            {
                "channel_id": st["channel_id"],
                "capabilities": st["capabilities"],
                "configured": st["configured"],
                "metadata": st["metadata"],
                "reply_mode": st["reply_mode"],
                "federation_mode": st["federation_mode"],
                "pending_count": len(st["pending_drafts"]),
                "total_drafts": st["total_drafts"],
            }
        )
    return {"ok": True, "channels": channels}


@router.get("/api/dmz/{channel_id}/status")
async def api_dmz_channel_status(channel_id: str, request: Request):
    adapter = _resolve_adapter_or_404(channel_id)
    tenant_id = _request_tenant_id(request)
    return get_dmz_channel_status(adapter, tenant_id)


@router.post("/api/dmz/{channel_id}/sync")
async def api_dmz_channel_sync(channel_id: str, request: Request):
    _require_tenant_admin(request)
    adapter = _resolve_adapter_or_404(channel_id)
    if not adapter.is_configured():
        raise HTTPException(
            status_code=501,
            detail=f"Tier-1 DMZ channel '{adapter.channel_id}' is not configured.",
        )
    tenant_id = _request_tenant_id(request)
    body = await request.json() if await request.body() else {}
    try:
        return await sync_dmz_channel(
            adapter,
            tenant_id,
            profile=(body.get("profile") or "").strip() or None,
            access_token=(body.get("access_token") or "").strip() or None,
            limit=int(body.get("limit") or 20),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        _raise_upstream_dmz_error("DMZ sync", exc)


@router.post("/api/dmz/{channel_id}/drafts/{draft_id}/generate")
async def api_dmz_generate_draft(channel_id: str, draft_id: str, request: Request):
    _require_tenant_admin(request)
    adapter = _resolve_adapter_or_404(channel_id)
    tenant_id = _request_tenant_id(request)
    try:
        draft = await generate_dmz_agent_draft(
            adapter,
            tenant_id,
            draft_id,
            actor_id=_actor_id(request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Agent draft generation failed: {exc}") from exc
    return {"ok": True, "draft": draft}


@router.post("/api/dmz/{channel_id}/drafts/{draft_id}/approve")
async def api_dmz_approve_draft(channel_id: str, draft_id: str, request: Request):
    _require_tenant_admin(request)
    adapter = _resolve_adapter_or_404(channel_id)
    if not adapter.is_configured():
        raise HTTPException(
            status_code=501,
            detail=f"Tier-1 DMZ channel '{adapter.channel_id}' is not configured.",
        )
    tenant_id = _request_tenant_id(request)
    body = await request.json() if await request.body() else {}
    try:
        draft, posted = await approve_dmz_draft(
            adapter,
            tenant_id,
            draft_id,
            actor_id=_actor_id(request),
            text=body.get("text"),
            access_token=body.get("access_token"),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        status = 409 if "already" in str(exc).lower() else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except Exception as exc:
        _raise_upstream_dmz_error("DMZ publish", exc)
    return {"ok": True, "draft": draft, "posted": posted}


@router.post("/api/dmz/{channel_id}/drafts/{draft_id}/reject")
async def api_dmz_reject_draft(channel_id: str, draft_id: str, request: Request):
    _require_tenant_admin(request)
    adapter = _resolve_adapter_or_404(channel_id)
    tenant_id = _request_tenant_id(request)
    try:
        draft = reject_dmz_draft(
            adapter,
            tenant_id,
            draft_id,
            actor_id=_actor_id(request),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "draft": draft}


@router.post("/api/dmz/{channel_id}/send")
async def api_dmz_send_message(channel_id: str, request: Request):
    _require_tenant_admin(request)
    adapter = _resolve_adapter_or_404(channel_id)
    if not adapter.is_configured():
        raise HTTPException(
            status_code=501,
            detail=f"Tier-1 DMZ channel '{adapter.channel_id}' is not configured.",
        )
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    try:
        posted = await send_dmz_message(
            adapter,
            tenant_id,
            actor_id=_actor_id(request),
            text=str(body.get("text") or ""),
            profile=(body.get("profile") or "").strip() or None,
            room_id=(body.get("room_id") or "").strip() or None,
            visibility=str(body.get("visibility") or "public"),
            in_reply_to_id=body.get("in_reply_to_id") or body.get("in_reply_to_event_id"),
            access_token=body.get("access_token"),
        )
    except (ValueError, PermissionError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        _raise_upstream_dmz_error("DMZ send", exc)
    return {"ok": True, "posted": posted}


# ---------------------------------------------------------------------------
# Unified DMZ Management Routes (Approvals, Compose, Activity, Contacts, Identities)
# ---------------------------------------------------------------------------

@router.get("/api/dmz/approvals")
async def api_dmz_list_approvals(
    request: Request,
    channel_id: str | None = None,
    profile: str | None = None,
    kind: str | None = None,
):
    tenant_id = _request_tenant_id(request)
    return list_dmz_approvals(
        list_dmz_adapters(),
        tenant_id,
        channel_id=channel_id,
        profile=profile,
        kind=kind,
    )


@router.post("/api/dmz/{channel_id}/drafts/compose")
async def api_dmz_compose_draft(channel_id: str, request: Request):
    _require_tenant_admin(request)
    adapter = _resolve_adapter_or_404(channel_id)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    try:
        draft = await compose_dmz_draft(
            adapter,
            tenant_id,
            actor_id=_actor_id(request),
            target_handle=str(body.get("target_handle") or body.get("recipient") or ""),
            text=str(body.get("text") or ""),
            profile=str(body.get("profile") or "chief_of_staff"),
            room_id=(body.get("room_id") or "").strip() or None,
            visibility=str(body.get("visibility") or "unlisted"),
            use_agent_draft=bool(body.get("use_agent_draft")),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Outbound draft compose failed: {exc}") from exc
    return {"ok": True, "draft": draft}


@router.post("/api/dmz/{channel_id}/drafts/{draft_id}/mute")
async def api_dmz_mute_draft_sender(channel_id: str, draft_id: str, request: Request):
    _require_tenant_admin(request)
    adapter = _resolve_adapter_or_404(channel_id)
    tenant_id = _request_tenant_id(request)
    try:
        draft = reject_dmz_draft(adapter, tenant_id, draft_id, actor_id=_actor_id(request))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    sender_handle = str(draft.get("sender_id") or draft.get("sender_acct") or draft.get("sender_mxid") or "")
    st = store.load(tenant_id=tenant_id)
    contact = upsert_dmz_contact(st, channel_id=adapter.channel_id, handle=sender_handle, direction="inbound")
    store.save(st, tenant_id=tenant_id)
    if contact:
        contact = update_dmz_contact(
            tenant_id,
            contact["id"],
            actor_id=_actor_id(request),
            is_muted=True,
        )
    return {"ok": True, "draft": draft, "contact": contact}


@router.get("/api/dmz/activity")
async def api_dmz_list_activity(
    request: Request,
    channel_id: str | None = None,
    profile: str | None = None,
    contact_id: str | None = None,
    limit: int = 80,
):
    tenant_id = _request_tenant_id(request)
    items = list_dmz_activity(
        tenant_id,
        channel_id=channel_id,
        profile=profile,
        contact_id=contact_id,
        limit=limit,
    )
    return {"ok": True, "items": items}


@router.get("/api/dmz/contacts")
async def api_dmz_list_contacts(
    request: Request,
    q: str | None = None,
    channel_id: str | None = None,
):
    tenant_id = _request_tenant_id(request)
    contacts = list_dmz_contacts(tenant_id, query=q, channel_id=channel_id)
    return {"ok": True, "contacts": contacts}


@router.patch("/api/dmz/contacts/{contact_id}")
async def api_dmz_update_contact(contact_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    try:
        contact = update_dmz_contact(
            tenant_id,
            contact_id,
            actor_id=_actor_id(request),
            is_trusted=body.get("is_trusted") if "is_trusted" in body else None,
            is_muted=body.get("is_muted") if "is_muted" in body else None,
            note=body.get("note") if "note" in body else None,
            display_name=body.get("display_name") if "display_name" in body else None,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "contact": contact}


@router.post("/api/dmz/contacts/{target_id}/merge")
async def api_dmz_merge_contacts(target_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    source_id = str(body.get("source_contact_id") or "").strip()
    if not source_id:
        raise HTTPException(status_code=400, detail="source_contact_id is required.")
    try:
        contact = merge_dmz_contacts(tenant_id, target_id, source_id, actor_id=_actor_id(request))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "contact": contact}


@router.post("/api/dmz/contacts/{contact_id}/unlink/{handle_id}")
async def api_dmz_unlink_contact_handle(contact_id: str, handle_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    try:
        updated, created = unlink_dmz_contact_handle(
            tenant_id, contact_id, handle_id, actor_id=_actor_id(request)
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "contact": updated, "new_contact": created}


@router.get("/api/dmz/identities")
async def api_dmz_list_identities(request: Request):
    tenant_id = _request_tenant_id(request)
    return {"ok": True, "identities": list_dmz_identities(list_dmz_adapters(), tenant_id)}


@router.patch("/api/dmz/identities/{profile}")
async def api_dmz_update_identity(profile: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    try:
        identity = update_dmz_identity(
            tenant_id,
            profile,
            actor_id=_actor_id(request),
            public_persona=body.get("public_persona") if "public_persona" in body else None,
            public_bio=body.get("public_bio") if "public_bio" in body else None,
            enabled=body.get("enabled") if "enabled" in body else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "identity": identity}
