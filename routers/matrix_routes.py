"""Matrix Commons (Tier-1 DMZ Federated Group Chat) management & HITL approval routes."""

from __future__ import annotations

import os
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request

from audit import record_audit_event
from commons_bridge import get_commons_federation_mode, get_commons_reply_mode
from matrix_bridge import (
    generate_matrix_agent_draft,
    get_matrix_base_url,
    get_matrix_bot_user_id,
    get_matrix_e2ee_status,
    ingest_matrix_event,
    is_matrix_configured,
    join_matrix_room,
    send_matrix_room_message,
    sync_matrix_rooms,
)
from routers.deps import (
    request_tenant_id as _request_tenant_id,
    require_tenant_admin as _require_tenant_admin,
)
from state_store import store

router = APIRouter()


def _resolve_matrix_token(body_token: str | None = None) -> str:
    return (body_token or os.getenv("GLASSREEF_MATRIX_TOKEN", "")).strip()


@router.get("/api/matrix/status")
async def api_matrix_status(request: Request):
    tenant_id = _request_tenant_id(request)
    state = store.load(tenant_id=tenant_id)
    matrix_state = state.get("matrix") or {}
    drafts = matrix_state.get("drafts") or []
    pending = [d for d in drafts if d.get("status") == "pending_approval"]
    return {
        "ok": True,
        "configured": is_matrix_configured(),
        "matrix_url": get_matrix_base_url() or None,
        "bot_user_id": get_matrix_bot_user_id() or None,
        **get_matrix_e2ee_status(),
        "reply_mode": get_commons_reply_mode(),
        "federation_mode": get_commons_federation_mode(),
        "next_batch": matrix_state.get("next_batch"),
        "pending_drafts": pending,
        "pending_invites": list(matrix_state.get("pending_invites") or []),
        "total_drafts": len(drafts),
    }


@router.post("/api/matrix/sync")
async def api_matrix_sync(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    base_url = get_matrix_base_url()
    if not base_url:
        raise HTTPException(status_code=501, detail="GLASSREEF_MATRIX_URL is not configured.")
    body = await request.json() if await request.body() else {}
    token = _resolve_matrix_token(body.get("access_token"))
    if not token:
        raise HTTPException(status_code=400, detail="GLASSREEF_MATRIX_TOKEN (or access_token) is required.")
    target_profile = str(body.get("profile") or "chief_of_staff")
    state = store.load(tenant_id=tenant_id)
    since = (state.get("matrix") or {}).get("next_batch")

    next_batch, events = await sync_matrix_rooms(base_url=base_url, access_token=token, since=since)
    results = [
        ingest_matrix_event(tenant_id, room_id, ev, target_profile=target_profile)
        for room_id, ev in events
    ]
    if next_batch:
        state = store.load(tenant_id=tenant_id)
        matrix_state = state.setdefault(
            "matrix",
            {"next_batch": None, "drafts": [], "rate_limits": {}, "thread_bot_hops": {}},
        )
        matrix_state["next_batch"] = next_batch
        store.save(state, tenant_id=tenant_id)
    return {"ok": True, "fetched": len(events), "next_batch": next_batch, "results": results}


@router.post("/api/matrix/drafts/{draft_id}/generate")
async def api_matrix_generate_draft(draft_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    actor_id = getattr(request.state, "auth", None).user_id if getattr(request.state, "auth", None) else "operator"
    try:
        draft = await generate_matrix_agent_draft(tenant_id, draft_id, actor_id=actor_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Matrix agent draft generation failed: {exc}") from exc
    return {"ok": True, "draft": draft}


@router.post("/api/matrix/drafts/{draft_id}/approve")
async def api_matrix_approve_draft(draft_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    base_url = get_matrix_base_url()
    if not base_url:
        raise HTTPException(status_code=501, detail="GLASSREEF_MATRIX_URL is not configured.")
    body = await request.json() if await request.body() else {}
    token = _resolve_matrix_token(body.get("access_token"))
    if not token:
        raise HTTPException(status_code=400, detail="GLASSREEF_MATRIX_TOKEN (or access_token) is required.")

    state = store.load(tenant_id=tenant_id)
    drafts = (state.get("matrix") or {}).get("drafts") or []
    draft = next((d for d in drafts if d.get("id") == draft_id), None)
    if not draft:
        raise HTTPException(status_code=404, detail="Matrix draft not found.")
    if draft.get("status") != "pending_approval":
        raise HTTPException(status_code=409, detail=f"Draft is already '{draft.get('status')}'.")

    reply_text = str(body.get("text") or draft.get("draft_text") or "").strip()
    if not reply_text:
        raise HTTPException(status_code=400, detail="Reply text cannot be empty.")

    sent = await send_matrix_room_message(
        base_url=base_url,
        access_token=token,
        room_id=str(draft.get("room_id") or ""),
        body_text=reply_text,
        in_reply_to_event_id=draft.get("in_reply_to_event_id"),
    )
    draft["status"] = "posted"
    draft["posted_event_id"] = sent.get("event_id")
    draft["posted_at"] = datetime.now(timezone.utc).isoformat()
    draft["draft_text"] = reply_text
    store.save(state, tenant_id=tenant_id)

    actor_id = getattr(request.state, "auth", None).user_id if getattr(request.state, "auth", None) else "operator"
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="matrix.reply.approved_and_posted",
        target=draft_id,
        card_id=draft.get("card_id"),
        decision="allow",
        metadata={"room_id": draft.get("room_id"), "posted_event_id": sent.get("event_id")},
    )
    return {"ok": True, "draft": draft, "posted": sent}


@router.post("/api/matrix/drafts/{draft_id}/reject")
async def api_matrix_reject_draft(draft_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    state = store.load(tenant_id=tenant_id)
    drafts = (state.get("matrix") or {}).get("drafts") or []
    draft = next((d for d in drafts if d.get("id") == draft_id), None)
    if not draft:
        raise HTTPException(status_code=404, detail="Matrix draft not found.")
    draft["status"] = "rejected"
    draft["rejected_at"] = datetime.now(timezone.utc).isoformat()
    store.save(state, tenant_id=tenant_id)

    actor_id = getattr(request.state, "auth", None).user_id if getattr(request.state, "auth", None) else "operator"
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="matrix.reply.rejected",
        target=draft_id,
        card_id=draft.get("card_id"),
        decision="deny",
        metadata={"room_id": draft.get("room_id"), "in_reply_to_event_id": draft.get("in_reply_to_event_id")},
    )
    return {"ok": True, "draft": draft}


@router.post("/api/matrix/send")
async def api_matrix_send_message(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    base_url = get_matrix_base_url()
    if not base_url:
        raise HTTPException(status_code=501, detail="GLASSREEF_MATRIX_URL is not configured.")
    body = await request.json()
    token = _resolve_matrix_token(body.get("access_token"))
    room_id = str(body.get("room_id") or "").strip()
    text = str(body.get("text") or "").strip()
    if not token or not room_id or not text:
        raise HTTPException(
            status_code=400,
            detail="access_token (or GLASSREEF_MATRIX_TOKEN), room_id, and text are required.",
        )
    sent = await send_matrix_room_message(
        base_url=base_url,
        access_token=token,
        room_id=room_id,
        body_text=text,
        in_reply_to_event_id=body.get("in_reply_to_event_id"),
    )
    actor_id = getattr(request.state, "auth", None).user_id if getattr(request.state, "auth", None) else "operator"
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="matrix.message.sent",
        target=str(sent.get("event_id") or room_id),
        decision="allow",
        metadata={"room_id": room_id, "encrypted": bool(sent.get("encrypted"))},
    )
    return {"ok": True, "posted": sent}


@router.post("/api/matrix/rooms/join")
async def api_matrix_join_room(request: Request):
    """Explicitly join a Matrix room or accept an invite to a private E2EE room (human admin only)."""
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    base_url = get_matrix_base_url()
    if not base_url:
        raise HTTPException(status_code=501, detail="GLASSREEF_MATRIX_URL is not configured.")
    body = await request.json()
    profile = (body.get("profile") or "").strip().lower() or None
    from dmz.adapters.matrix import MatrixAdapter, get_matrix_profile_user_id
    from dmz.engine import clear_pending_matrix_invite

    token = MatrixAdapter().resolve_send_token(profile=profile, override_token=body.get("access_token"))
    room_id = str(body.get("room_id") or body.get("room_alias") or "").strip()
    if not token or not room_id:
        raise HTTPException(
            status_code=400,
            detail="access_token (or GLASSREEF_MATRIX_TOKEN) and room_id (or room_alias) are required.",
        )
    joined = await join_matrix_room(
        base_url=base_url,
        access_token=token,
        room_id_or_alias=room_id,
        user_id=get_matrix_profile_user_id(profile) or None,
    )
    resolved_room = str(joined.get("room_id") or room_id)
    clear_pending_matrix_invite(tenant_id, resolved_room, profile=profile)
    clear_pending_matrix_invite(tenant_id, room_id, profile=profile)
    joined.pop("backfill_events", None)
    actor_id = getattr(request.state, "auth", None).user_id if getattr(request.state, "auth", None) else "operator"
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="matrix.room.joined",
        target=resolved_room,
        decision="allow",
        metadata={
            "room_id": resolved_room,
            "profile": profile or "chief_of_staff",
            "e2ee_enabled": bool(joined.get("e2ee_enabled")),
        },
    )
    return {"ok": True, "joined": joined}
