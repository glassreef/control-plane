"""Unified Tier-1 DMZ Channel API routes (`/api/dmz/*`).

Protocol-agnostic endpoints for any registered `Tier1ChannelAdapter`
(ActivityPub / GoToSocial, Matrix / Tuwunel, or custom social/group-chat adapters).
All mutating routes enforce `require_tenant_admin` (rejecting both non-admin
members and `actor_type="agent"` service-account tokens with HTTP 403).
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from dmz.engine import (
    approve_dmz_draft,
    generate_dmz_agent_draft,
    get_dmz_channel_status,
    reject_dmz_draft,
    send_dmz_message,
    sync_dmz_channel,
)
from dmz.registry import get_dmz_adapter, list_dmz_adapters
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
        raise HTTPException(status_code=502, detail=f"DMZ sync failed: {exc}") from exc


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
        raise HTTPException(status_code=502, detail=f"DMZ publish failed: {exc}") from exc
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
        raise HTTPException(status_code=502, detail=f"DMZ send failed: {exc}") from exc
    return {"ok": True, "posted": posted}
