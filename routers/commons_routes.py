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
    get_commons_profile_tokens,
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


def _resolve_commons_token(
    request: Request,
    body_token: str | None = None,
    profile: str | None = None,
) -> str:
    if body_token and str(body_token).strip():
        return str(body_token).strip()
    tokens = get_commons_profile_tokens()
    if profile:
        prof_tok = tokens.get(profile.strip().lower())
        if prof_tok:
            return prof_tok
    return tokens.get("chief_of_staff") or (next(iter(tokens.values()), "") if tokens else "") or os.getenv("GLASSREEF_COMMONS_TOKEN", "").strip()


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
        "configured_profiles": list(get_commons_profile_tokens().keys()),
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
    explicit_token = (body.get("access_token") or "").strip()
    explicit_profile = (body.get("profile") or "").strip().lower()

    if explicit_token:
        targets = [(explicit_profile or "chief_of_staff", explicit_token)]
    else:
        profile_tokens = get_commons_profile_tokens()
        if explicit_profile and explicit_profile in profile_tokens:
            targets = [(explicit_profile, profile_tokens[explicit_profile])]
        else:
            targets = list(profile_tokens.items())

    if not targets:
        raise HTTPException(status_code=400, detail="GLASSREEF_COMMONS_TOKEN (or GLASSREEF_COMMONS_TOKENS_JSON) is required.")

    total_fetched = 0
    all_results: list[dict] = []
    for prof, tok in targets:
        state = store.load(tenant_id=tenant_id)
        commons_state = state.get("commons") or {}
        per_prof_since = (commons_state.get("last_notification_ids") or {}).get(prof)
        since_id = per_prof_since or (commons_state.get("last_notification_id") if prof == "chief_of_staff" else None)
        notifs = await poll_commons_mentions(base_url=base_url, access_token=tok, since_id=since_id)
        total_fetched += len(notifs)
        for n in notifs:
            all_results.append(ingest_commons_notification(tenant_id, n, target_profile=prof))
        if notifs:
            newest_id = str(notifs[0].get("id") or "")
            if newest_id:
                st2 = store.load(tenant_id=tenant_id)
                cs2 = st2.setdefault("commons", {})
                cs2.setdefault("last_notification_ids", {})[prof] = newest_id
                store.save(st2, tenant_id=tenant_id)
    return {"ok": True, "fetched": total_fetched, "profiles_synced": [p for p, _ in targets], "results": all_results}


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
    state = store.load(tenant_id=tenant_id)
    drafts = (state.get("commons") or {}).get("drafts") or []
    draft = next((d for d in drafts if d.get("id") == draft_id), None)
    if not draft:
        raise HTTPException(status_code=404, detail="Commons draft not found.")
    if draft.get("status") != "pending_approval":
        raise HTTPException(status_code=409, detail=f"Draft is already '{draft.get('status')}'.")

    token = _resolve_commons_token(request, body.get("access_token"), profile=draft.get("target_profile"))
    if not token:
        raise HTTPException(status_code=400, detail="GLASSREEF_COMMONS_TOKEN (or access_token) is required.")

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
    token = _resolve_commons_token(request, body.get("access_token"), profile=body.get("profile"))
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
