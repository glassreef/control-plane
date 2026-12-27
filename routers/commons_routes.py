"""Reef Commons (Tier-1 DMZ ActivityPub / GoToSocial) management & HITL approval routes."""

from __future__ import annotations

import os
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request

from audit import record_audit_event
from commons_bridge import (
    generate_commons_agent_draft,
    get_commons_base_url,
    get_commons_federation_mode,
    get_commons_reply_mode,
    ingest_commons_notification,
    is_commons_configured,
    poll_commons_mentions,
    post_commons_status,
)
from routers.deps import (
    request_tenant_id as _request_tenant_id,
    require_tenant_admin as _require_tenant_admin,
)
from state_store import store

router = APIRouter()


def _resolve_commons_token(request: Request, body_token: str | None = None) -> str:
    return (body_token or os.getenv("GLASSREEF_COMMONS_TOKEN", "")).strip()


@router.get("/api/commons/status")
async def api_commons_status(request: Request):
    tenant_id = _request_tenant_id(request)
    state = store.load(tenant_id=tenant_id)
    commons_state = state.get("commons") or {}
    drafts = commons_state.get("drafts") or []
    pending = [d for d in drafts if d.get("status") == "pending_approval"]
    return {
        "ok": True,
        "configured": is_commons_configured(),
        "commons_url": get_commons_base_url() or None,
        "reply_mode": get_commons_reply_mode(),
        "federation_mode": get_commons_federation_mode(),
        "pending_drafts": pending,
        "total_drafts": len(drafts),
    }


@router.post("/api/commons/sync")
async def api_commons_sync(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    base_url = get_commons_base_url()
    if not base_url:
        raise HTTPException(status_code=501, detail="GLASSREEF_COMMONS_URL is not configured.")
    body = await request.json() if await request.body() else {}
    token = _resolve_commons_token(request, body.get("access_token"))
    if not token:
        raise HTTPException(status_code=400, detail="GLASSREEF_COMMONS_TOKEN (or access_token) is required.")
    target_profile = str(body.get("profile") or "chief_of_staff")
    state = store.load(tenant_id=tenant_id)
    since_id = (state.get("commons") or {}).get("last_notification_id")
    notifs = await poll_commons_mentions(base_url=base_url, access_token=token, since_id=since_id)
    results = [ingest_commons_notification(tenant_id, n, target_profile=target_profile) for n in notifs]
    return {"ok": True, "fetched": len(notifs), "results": results}


@router.post("/api/commons/drafts/{draft_id}/generate")
async def api_commons_generate_draft(draft_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    actor_id = getattr(request.state, "auth", None).user_id if getattr(request.state, "auth", None) else "operator"
    try:
        draft = await generate_commons_agent_draft(tenant_id, draft_id, actor_id=actor_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Agent draft generation failed: {exc}") from exc
    return {"ok": True, "draft": draft}


@router.post("/api/commons/drafts/{draft_id}/approve")
async def api_commons_approve_draft(draft_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    base_url = get_commons_base_url()
    if not base_url:
        raise HTTPException(status_code=501, detail="GLASSREEF_COMMONS_URL is not configured.")
    body = await request.json() if await request.body() else {}
    token = _resolve_commons_token(request, body.get("access_token"))
    if not token:
        raise HTTPException(status_code=400, detail="GLASSREEF_COMMONS_TOKEN (or access_token) is required.")

    state = store.load(tenant_id=tenant_id)
    drafts = (state.get("commons") or {}).get("drafts") or []
    draft = next((d for d in drafts if d.get("id") == draft_id), None)
    if not draft:
        raise HTTPException(status_code=404, detail="Commons draft not found.")
    if draft.get("status") != "pending_approval":
        raise HTTPException(status_code=409, detail=f"Draft is already '{draft.get('status')}'.")

    reply_text = str(body.get("text") or draft.get("draft_text") or "").strip()
    if not reply_text:
        raise HTTPException(status_code=400, detail="Reply text cannot be empty.")

    posted = await post_commons_status(
        base_url=base_url,
        access_token=token,
        status_text=reply_text,
        in_reply_to_id=draft.get("in_reply_to_id"),
        visibility=str(draft.get("visibility") or "public"),
    )
    draft["status"] = "posted"
    draft["posted_status_id"] = posted.get("id")
    draft["posted_at"] = datetime.now(timezone.utc).isoformat()
    draft["draft_text"] = reply_text
    store.save(state, tenant_id=tenant_id)

    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=getattr(request.state, "auth", None).user_id if getattr(request.state, "auth", None) else "operator",
        event_type="commons.reply.approved_and_posted",
        target=draft_id,
        card_id=draft.get("card_id"),
        decision="allow",
        metadata={"posted_status_id": posted.get("id"), "in_reply_to_id": draft.get("in_reply_to_id")},
    )
    return {"ok": True, "draft": draft, "posted": posted}


@router.post("/api/commons/drafts/{draft_id}/reject")
async def api_commons_reject_draft(draft_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    state = store.load(tenant_id=tenant_id)
    drafts = (state.get("commons") or {}).get("drafts") or []
    draft = next((d for d in drafts if d.get("id") == draft_id), None)
    if not draft:
        raise HTTPException(status_code=404, detail="Commons draft not found.")
    draft["status"] = "rejected"
    draft["rejected_at"] = datetime.now(timezone.utc).isoformat()
    store.save(state, tenant_id=tenant_id)
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=getattr(request.state, "auth", None).user_id if getattr(request.state, "auth", None) else "operator",
        event_type="commons.reply.rejected",
        target=draft_id,
        card_id=draft.get("card_id"),
        decision="deny",
        metadata={"in_reply_to_id": draft.get("in_reply_to_id")},
    )
    return {"ok": True, "draft": draft}


@router.post("/api/commons/post")
async def api_commons_post_status(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    base_url = get_commons_base_url()
    if not base_url:
        raise HTTPException(status_code=501, detail="GLASSREEF_COMMONS_URL is not configured.")
    body = await request.json()
    token = _resolve_commons_token(request, body.get("access_token"))
    status_text = str(body.get("text") or "").strip()
    if not token or not status_text:
        raise HTTPException(status_code=400, detail="Both access_token (or GLASSREEF_COMMONS_TOKEN) and text are required.")
    posted = await post_commons_status(
        base_url=base_url,
        access_token=token,
        status_text=status_text,
        in_reply_to_id=body.get("in_reply_to_id"),
        visibility=str(body.get("visibility") or "public"),
    )
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=getattr(request.state, "auth", None).user_id if getattr(request.state, "auth", None) else "operator",
        event_type="commons.status.posted",
        target=str(posted.get("id") or "commons_status"),
        decision="allow",
        metadata={"visibility": body.get("visibility") or "public"},
    )
    return {"ok": True, "posted": posted}
