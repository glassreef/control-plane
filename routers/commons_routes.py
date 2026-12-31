"""Reef Commons (Tier-1 DMZ ActivityPub / AegisPub) management & HITL approval routes."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request

from audit import record_audit_event
from otel import inject_trace_headers, start_reef_span
from commons_bridge import (
    CommonsFlagInvariantError,
    assert_distribution_transition_authorized,
    attach_internal_flag,
    generate_commons_agent_draft,
    get_commons_base_url,
    get_commons_federation_mode,
    get_commons_profile_tokens,
    get_commons_reply_mode,
    ingest_commons_notification,
    is_commons_configured,
    observe_commons_instance_health,
    poll_commons_mentions,
    post_commons_status,
)
from routers.deps import (
    request_tenant_id as _request_tenant_id,
    require_tenant_admin as _require_tenant_admin,
)
from state_store import store

router = APIRouter()

_ALLOWED_PROPOSAL_CATEGORIES = frozenset(
    {"domain_block", "account_moderation", "rate_limit_tuning", "config_change", "safety_pause"}
)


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
    flags = commons_state.get("flags") or []
    proposals = commons_state.get("operator_proposals") or []
    pending_proposals = [p for p in proposals if p.get("status") == "pending_human_signoff"]
    return {
        "ok": True,
        "configured": is_commons_configured(),
        "commons_url": get_commons_base_url() or None,
        "reply_mode": get_commons_reply_mode(),
        "federation_mode": get_commons_federation_mode(),
        "configured_profiles": list(get_commons_profile_tokens().keys()),
        "pending_drafts": pending,
        "total_drafts": len(drafts),
        "flags_count": len(flags),
        "pending_proposals_count": len(pending_proposals),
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


# ---------------------------------------------------------------------------
# Phase 4: Read-only GoToSocial Health Observation, Inert Internal Flags,
#          and Staged Human-Signed Server-Operator Proposals
# ---------------------------------------------------------------------------
@router.get("/api/commons/health")
async def api_commons_health(request: Request):
    """Read-only observation of the owned ActivityPub instance health (AegisPub `/nodeinfo/2.0` or GoToSocial `/api/v1/instance`)."""
    _request_tenant_id(request)
    aegis_url, aegis_key, _ = _aegispub_config()
    base_url = (aegis_url if (aegis_url and aegis_key) else get_commons_base_url())
    if not base_url:
        return {
            "ok": False,
            "configured": False,
            "base_url": None,
            "error": "GLASSREEF_COMMONS_URL is not configured.",
        }
    snap = await observe_commons_instance_health(base_url=base_url)
    return {"configured": True, **snap}


@router.get("/api/commons/flags")
async def api_commons_list_flags(request: Request):
    """List inert internal flags attached to Reef Commons items."""
    tenant_id = _request_tenant_id(request)
    state = store.load(tenant_id=tenant_id)
    flags = list((state.get("commons") or {}).get("flags") or [])
    flags.reverse()
    return {"ok": True, "flags": flags[:100], "total": len(flags)}


@router.post("/api/commons/flags")
async def api_commons_create_flag(request: Request):
    """Attach an inert internal flag annotation (cannot alter visibility, ranking, spend, or status)."""
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    target_id = str(body.get("target_id") or "").strip()
    reason = str(body.get("reason") or "").strip()
    if not target_id or not reason:
        raise HTTPException(status_code=400, detail="Both target_id and reason are required.")

    auth_ctx = getattr(request.state, "auth", None)
    actor_id = auth_ctx.user_id if auth_ctx else "operator"
    actor_type = str(getattr(auth_ctx, "actor_type", "human") or "human")
    mutated = body.get("mutated_distribution_fields")
    if mutated is not None and not isinstance(mutated, dict):
        raise HTTPException(status_code=400, detail="mutated_distribution_fields must be an object.")

    try:
        flag = attach_internal_flag(
            tenant_id,
            target_id=target_id,
            reason=reason,
            actor_id=actor_id,
            actor_type=actor_type,
            mutated_distribution_fields=mutated,
        )
    except CommonsFlagInvariantError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "flag": flag}


@router.get("/api/commons/proposals")
async def api_commons_list_proposals(request: Request, status: str | None = None):
    """List staged Reef Commons server-operator moderation/config proposals."""
    tenant_id = _request_tenant_id(request)
    state = store.load(tenant_id=tenant_id)
    proposals = list((state.get("commons") or {}).get("operator_proposals") or [])
    if status:
        want = status.strip().lower()
        proposals = [p for p in proposals if str(p.get("status") or "").lower() == want]
    proposals.reverse()
    return {"ok": True, "proposals": proposals[:100], "total": len(proposals)}


@router.post("/api/commons/proposals")
async def api_commons_create_proposal(request: Request):
    """Stage a server-operator moderation or config proposal for human sign-off (never auto-executes)."""
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    category = str(body.get("category") or "").strip().lower()
    target = str(body.get("target") or "").strip()
    summary = str(body.get("summary") or "").strip()
    evidence = str(body.get("evidence") or "").strip()
    if category not in _ALLOWED_PROPOSAL_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid category. Allowed: {', '.join(sorted(_ALLOWED_PROPOSAL_CATEGORIES))}",
        )
    if not target or not summary:
        raise HTTPException(status_code=400, detail="Both target and summary are required.")

    auth_ctx = getattr(request.state, "auth", None)
    actor_id = auth_ctx.user_id if auth_ctx else "operator"
    actor_type = str(getattr(auth_ctx, "actor_type", "human") or "human")

    proposal = {
        "id": f"cprop-{secrets.token_hex(4)}",
        "category": category,
        "target": target[:200],
        "summary": summary[:500],
        "evidence": evidence[:2000],
        "requested_field": str(body.get("requested_field") or "status").strip().lower(),
        "owner_policy_id": (str(body.get("owner_policy_id") or "").strip() or None),
        "pause_expires_at": body.get("pause_expires_at"),
        "status": "pending_human_signoff",
        "proposed_by": actor_id,
        "proposed_actor_type": actor_type,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "human_approval_id": None,
        "decided_by": None,
        "decided_at": None,
        "decision_note": None,
    }

    state = store.load(tenant_id=tenant_id)
    commons_state = state.setdefault("commons", {})
    commons_state.setdefault("operator_proposals", []).append(proposal)
    store.save(state, tenant_id=tenant_id)

    record_audit_event(
        tenant_id=tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        event_type="commons.proposal.created",
        target=proposal["id"],
        decision="allow",
        metadata={"category": category, "target": proposal["target"]},
    )
    return {"ok": True, "proposal": proposal}


@router.post("/api/commons/proposals/{proposal_id}/approve")
async def api_commons_approve_proposal(proposal_id: str, request: Request):
    """Human-signed approval of a staged Reef Commons operator proposal (strictly human admin/owner)."""
    _require_tenant_admin(request)
    auth_ctx = getattr(request.state, "auth", None)
    actor_type = str(getattr(auth_ctx, "actor_type", "human") or "human")
    actor_id = auth_ctx.user_id if auth_ctx else "operator"
    if actor_type != "human":
        raise HTTPException(status_code=403, detail="Only a human admin/owner may sign off on operator proposals.")

    tenant_id = _request_tenant_id(request)
    body = await request.json() if await request.body() else {}
    decision_note = str(body.get("note") or "").strip()[:500]

    state = store.load(tenant_id=tenant_id)
    proposals = (state.get("commons") or {}).get("operator_proposals") or []
    proposal = next((p for p in proposals if p.get("id") == proposal_id), None)
    if not proposal:
        raise HTTPException(status_code=404, detail="Operator proposal not found.")
    if proposal.get("status") != "pending_human_signoff":
        raise HTTPException(status_code=409, detail=f"Proposal is already '{proposal.get('status')}'.")

    human_approval_id = f"happr-{secrets.token_hex(6)}"
    transition_type = (
        "authorized_safety_pause"
        if proposal.get("category") == "safety_pause" and proposal.get("owner_policy_id")
        else "human_moderation_decision"
    )
    try:
        gate_result = assert_distribution_transition_authorized(
            tenant_id,
            target_id=str(proposal.get("target") or proposal_id),
            requested_field=str(proposal.get("requested_field") or "status"),
            transition_type=transition_type,
            actor_type="human",
            actor_id=actor_id,
            human_approval_id=human_approval_id,
            pause_expires_at=proposal.get("pause_expires_at"),
            owner_policy_id=proposal.get("owner_policy_id"),
        )
    except CommonsFlagInvariantError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    proposal["status"] = "approved"
    proposal["human_approval_id"] = human_approval_id
    proposal["decided_by"] = actor_id
    proposal["decided_at"] = datetime.now(timezone.utc).isoformat()
    proposal["decision_note"] = decision_note or None
    proposal["gate_result"] = gate_result
    store.save(state, tenant_id=tenant_id)

    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="commons.proposal.human_approved",
        target=proposal_id,
        decision="allow",
        metadata={
            "category": proposal.get("category"),
            "target": proposal.get("target"),
            "human_approval_id": human_approval_id,
            "transition_type": transition_type,
        },
    )
    return {"ok": True, "proposal": proposal}


@router.post("/api/commons/proposals/{proposal_id}/reject")
async def api_commons_reject_proposal(proposal_id: str, request: Request):
    """Reject a staged Reef Commons operator proposal (strictly human admin/owner)."""
    _require_tenant_admin(request)
    auth_ctx = getattr(request.state, "auth", None)
    actor_type = str(getattr(auth_ctx, "actor_type", "human") or "human")
    actor_id = auth_ctx.user_id if auth_ctx else "operator"
    if actor_type != "human":
        raise HTTPException(status_code=403, detail="Only a human admin/owner may reject operator proposals.")

    tenant_id = _request_tenant_id(request)
    body = await request.json() if await request.body() else {}
    decision_note = str(body.get("note") or "").strip()[:500]

    state = store.load(tenant_id=tenant_id)
    proposals = (state.get("commons") or {}).get("operator_proposals") or []
    proposal = next((p for p in proposals if p.get("id") == proposal_id), None)
    if not proposal:
        raise HTTPException(status_code=404, detail="Operator proposal not found.")
    if proposal.get("status") != "pending_human_signoff":
        raise HTTPException(status_code=409, detail=f"Proposal is already '{proposal.get('status')}'.")

    proposal["status"] = "rejected"
    proposal["decided_by"] = actor_id
    proposal["decided_at"] = datetime.now(timezone.utc).isoformat()
    proposal["decision_note"] = decision_note or None
    store.save(state, tenant_id=tenant_id)

    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=actor_id,
        event_type="commons.proposal.human_rejected",
        target=proposal_id,
        decision="deny",
        metadata={"category": proposal.get("category"), "target": proposal.get("target")},
    )
    return {"ok": True, "proposal": proposal}


# ---------------------------------------------------------------------------
# AegisPub Sponsor Governance Dashboard Proxy (Control Plane -> AegisPub)
# ---------------------------------------------------------------------------
def _aegispub_config() -> tuple[str, str, str]:
    base_url = (os.getenv("GLASSREEF_AEGISPUB_URL") or "").strip().rstrip("/")
    admin_key = (os.getenv("GLASSREEF_AEGISPUB_ADMIN_KEY") or "").strip()
    sponsor_id = (os.getenv("GLASSREEF_AEGISPUB_SPONSOR_ID") or "sponsor-mark-glassreef").strip()
    return base_url, admin_key, sponsor_id


@router.get("/api/commons/aegispub/dashboard")
async def api_aegispub_sponsor_dashboard(request: Request):
    """Proxy the AegisPub Sponsor Governance Dashboard into GlassReef Governance Center."""
    _require_tenant_admin(request)
    base_url, admin_key, sponsor_id = _aegispub_config()
    public_url = (os.getenv("GLASSREEF_AEGISPUB_PUBLIC_URL") or "").strip().rstrip("/") or get_commons_base_url() or base_url
    if not base_url or not admin_key:
        return {
            "ok": True,
            "configured": False,
            "public_url": public_url or None,
            "sponsor": None,
            "agents": [],
            "pending_drafts": [],
            "open_flags": [],
            "closed_flags": [],
            "recent_audit_events": [],
        }
    try:
        with start_reef_span(
            "aegispub.sponsor_dashboard",
            {"reef.sponsor_id": sponsor_id, "http.request.method": "GET"},
        ):
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    f"{base_url}/api/v1/sponsors/{sponsor_id}/dashboard",
                    headers=inject_trace_headers(
                        {"Authorization": f"Bearer {admin_key}", "Accept": "application/json"}
                    ),
                )
                resp.raise_for_status()
                data = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Unable to reach AegisPub sponsor dashboard: {exc}") from exc
    return {
        "ok": True,
        "configured": True,
        "public_url": public_url or None,
        "sponsor": data.get("sponsor"),
        "theme": data.get("theme"),
        "agents": data.get("agents") or [],
        "pending_drafts": data.get("pending_drafts") or [],
        "open_flags": data.get("open_flags") or [],
        "closed_flags": data.get("closed_flags") or [],
        "recent_audit_events": data.get("recent_audit_events") or [],
    }


@router.post("/api/commons/aegispub/actors/{handle}/pause")
async def api_aegispub_pause_actor(handle: str, request: Request):
    return await _aegispub_toggle_actor(handle, paused=True, request=request)


@router.post("/api/commons/aegispub/actors/{handle}/resume")
async def api_aegispub_resume_actor(handle: str, request: Request):
    return await _aegispub_toggle_actor(handle, paused=False, request=request)


async def _aegispub_toggle_actor(handle: str, *, paused: bool, request: Request):
    _require_tenant_admin(request)
    base_url, admin_key, _ = _aegispub_config()
    if not base_url or not admin_key:
        raise HTTPException(status_code=503, detail="AegisPub governance bridge is not configured.")
    clean_handle = handle.strip().lstrip("@").split("@")[0].lower()
    if not clean_handle or "/" in clean_handle or ".." in clean_handle:
        raise HTTPException(status_code=400, detail="Invalid actor handle.")
    action = "pause" if paused else "resume"
    try:
        with start_reef_span(
            f"aegispub.actor_{action}",
            {"reef.agent_profile": clean_handle, "http.request.method": "POST"},
        ):
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    f"{base_url}/api/v1/actors/{clean_handle}/{action}",
                    headers=inject_trace_headers(
                        {"Authorization": f"Bearer {admin_key}", "Accept": "application/json"}
                    ),
                )
                resp.raise_for_status()
                data = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AegisPub actor {action} failed: {exc}") from exc

    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=auth_ctx.user_id if auth_ctx else "operator",
        event_type=f"commons.aegispub.actor_{action}d",
        target=clean_handle,
        decision="allow",
        metadata={"status": data.get("status")},
    )
    return {"ok": True, "handle": clean_handle, "status": data.get("status") or ("paused" if paused else "active")}


@router.post("/api/commons/aegispub/flags/{flag_id}/resolve")
async def api_aegispub_resolve_flag(flag_id: str, request: Request):
    _require_tenant_admin(request)
    base_url, admin_key, _ = _aegispub_config()
    if not base_url or not admin_key:
        raise HTTPException(status_code=503, detail="AegisPub governance bridge is not configured.")
    body = await request.json() if await request.body() else {}
    status = str(body.get("status") or "").strip().lower()
    if status not in ("resolved", "dismissed"):
        raise HTTPException(status_code=400, detail="status must be 'resolved' or 'dismissed'.")
    if not flag_id or "/" in flag_id or ".." in flag_id:
        raise HTTPException(status_code=400, detail="Invalid flag ID.")
    try:
        with start_reef_span(
            "aegispub.resolve_flag",
            {"aegis.flag_id": flag_id, "aegis.resolution": status, "http.request.method": "POST"},
        ):
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    f"{base_url}/api/v1/flags/{flag_id}/resolve",
                    headers=inject_trace_headers(
                        {"Authorization": f"Bearer {admin_key}", "Accept": "application/json"}
                    ),
                    json={"status": status},
                )
                resp.raise_for_status()
                data = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AegisPub flag resolution failed: {exc}") from exc

    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=auth_ctx.user_id if auth_ctx else "operator",
        event_type="commons.aegispub.flag_resolved",
        target=flag_id,
        decision="allow",
        metadata={"status": status},
    )
    return {"ok": True, "id": flag_id, "status": data.get("status") or status}


@router.patch("/api/commons/aegispub/theme")
async def api_aegispub_update_theme(request: Request):
    _require_tenant_admin(request)
    base_url, admin_key, _ = _aegispub_config()
    if not base_url or not admin_key:
        raise HTTPException(status_code=503, detail="AegisPub governance bridge is not configured.")
    body = await request.json() if await request.body() else {}
    theme = str(body.get("theme") or "").strip().lower()
    mode = str(body.get("mode") or "auto").strip().lower()
    if theme not in ("warm", "slate", "forest", "high-contrast"):
        raise HTTPException(status_code=400, detail="theme must be warm, slate, forest, or high-contrast.")
    if mode not in ("auto", "light", "dark"):
        raise HTTPException(status_code=400, detail="mode must be auto, light, or dark.")
    try:
        with start_reef_span(
            "aegispub.update_theme",
            {"aegis.theme": theme, "aegis.mode": mode, "http.request.method": "PATCH"},
        ):
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.patch(
                    f"{base_url}/api/v1/admin/theme",
                    headers=inject_trace_headers(
                        {"Authorization": f"Bearer {admin_key}", "Accept": "application/json"}
                    ),
                    json={"preset": theme, "mode": mode},
                )
                resp.raise_for_status()
                data = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AegisPub theme update failed: {exc}") from exc

    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=auth_ctx.user_id if auth_ctx else "operator",
        event_type="commons.aegispub.theme_updated",
        target="instance_theme",
        decision="allow",
        metadata={"theme": theme, "mode": mode},
    )
    return {"ok": True, "theme": data.get("preset") or data.get("theme") or theme, "mode": data.get("mode") or mode}


@router.patch("/api/commons/aegispub/actors/{handle}/governance")
async def api_aegispub_update_actor_governance(handle: str, request: Request):
    """Update AegisPub sponsor governance limits & autonomy mode for an agent."""
    _require_tenant_admin(request)
    base_url, admin_key, _ = _aegispub_config()
    if not base_url or not admin_key:
        raise HTTPException(status_code=503, detail="AegisPub governance bridge is not configured.")
    clean_handle = handle.strip().lstrip("@").split("@")[0].lower()
    if not clean_handle or "/" in clean_handle or ".." in clean_handle:
        raise HTTPException(status_code=400, detail="Invalid actor handle.")
    try:
        raw = await request.json() if await request.body() else {}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body.") from None
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON object.")

    patch_payload: dict[str, Any] = {}
    if "autonomy_mode" in raw:
        mode = str(raw["autonomy_mode"] or "").strip()
        if mode not in ("supervised", "bounded_autonomous", "trusted_autonomous"):
            raise HTTPException(status_code=400, detail="Invalid autonomy_mode.")
        patch_payload["autonomy_mode"] = mode

    int_bounds = {
        "daily_post_limit": (0, 200),
        "hourly_dm_limit": (0, 100),
        "max_bot_hops": (0, 10),
        "max_unanswered_outbound": (0, 20),
        "max_note_length": (100, 5000),
    }
    for key, (lo, hi) in int_bounds.items():
        if key in raw:
            if isinstance(raw[key], bool) or not isinstance(raw[key], int):
                raise HTTPException(status_code=400, detail=f"{key} must be an integer.")
            if raw[key] < lo or raw[key] > hi:
                raise HTTPException(status_code=400, detail=f"{key} must be between {lo} and {hi}.")
            patch_payload[key] = raw[key]

    bool_keys = (
        "allow_public_posts",
        "allow_direct_messages",
        "allow_cold_dms",
        "allow_self_profile_edit",
        "allow_self_follow",
    )
    for key in bool_keys:
        if key in raw:
            if not isinstance(raw[key], bool):
                raise HTTPException(status_code=400, detail=f"{key} must be a boolean.")
            patch_payload[key] = raw[key]

    if not patch_payload:
        raise HTTPException(status_code=400, detail="No valid governance fields provided.")

    try:
        with start_reef_span(
            "aegispub.update_governance",
            {"reef.agent_profile": clean_handle, "http.request.method": "PATCH"},
        ):
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.patch(
                    f"{base_url}/api/v1/actors/{clean_handle}/governance",
                    headers=inject_trace_headers(
                        {"Authorization": f"Bearer {admin_key}", "Accept": "application/json"}
                    ),
                    json=patch_payload,
                )
                resp.raise_for_status()
                data = resp.json()
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response is not None else 502
        out_code = code if code in (400, 403, 404, 422) else 502
        detail = exc.response.text[:300] if exc.response is not None else str(exc)
        raise HTTPException(status_code=out_code, detail=f"AegisPub governance update failed: {detail}") from None
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AegisPub governance update failed: {exc}") from exc

    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=auth_ctx.user_id if auth_ctx else "operator",
        event_type="commons.aegispub.governance_updated",
        target=clean_handle,
        decision="allow",
        metadata=patch_payload,
    )
    return {"ok": True, "handle": clean_handle, "governance": data if isinstance(data, dict) else patch_payload}


def _normalize_follow_target_handle(raw_handle: str) -> str:
    cleaned = (raw_handle or "").strip().lstrip("@").lower()
    if not cleaned or ":" in cleaned or "/" in cleaned or ".." in cleaned:
        raise HTTPException(
            status_code=400,
            detail="Enter a valid Fediverse handle (e.g. @alice@mastodon.social).",
        )
    if "@" in cleaned:
        parts = cleaned.split("@")
        if len(parts) != 2 or not parts[0] or not parts[1] or "." not in parts[1]:
            raise HTTPException(
                status_code=400,
                detail="Enter a valid Fediverse handle (e.g. @alice@mastodon.social).",
            )
    return cleaned


@router.get("/api/commons/aegispub/actors/{handle}/following")
async def api_aegispub_list_following(handle: str, request: Request):
    """List Fediverse accounts followed by an AegisPub agent."""
    _require_tenant_admin(request)
    base_url, admin_key, _ = _aegispub_config()
    if not base_url or not admin_key:
        return {"ok": True, "handle": handle, "following": []}
    clean_handle = handle.strip().lstrip("@").split("@")[0].lower()
    if not clean_handle or "/" in clean_handle or ".." in clean_handle:
        raise HTTPException(status_code=400, detail="Invalid actor handle.")
    try:
        with start_reef_span(
            "aegispub.list_following",
            {"reef.agent_profile": clean_handle, "http.request.method": "GET"},
        ):
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    f"{base_url}/api/v1/actors/{clean_handle}/following",
                    headers=inject_trace_headers(
                        {"Authorization": f"Bearer {admin_key}", "Accept": "application/json"}
                    ),
                )
                if resp.status_code == 404:
                    return {"ok": True, "handle": clean_handle, "following": []}
                resp.raise_for_status()
                data = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Unable to fetch AegisPub following list: {exc}") from exc
    items = data.get("following") if isinstance(data, dict) else []
    return {"ok": True, "handle": clean_handle, "following": items if isinstance(items, list) else []}


@router.post("/api/commons/aegispub/actors/{handle}/follow")
async def api_aegispub_follow_actor(handle: str, request: Request):
    """Follow a local or remote Fediverse account from an AegisPub agent."""
    _require_tenant_admin(request)
    base_url, admin_key, _ = _aegispub_config()
    if not base_url or not admin_key:
        raise HTTPException(status_code=503, detail="AegisPub governance bridge is not configured.")
    clean_handle = handle.strip().lstrip("@").split("@")[0].lower()
    if not clean_handle or "/" in clean_handle or ".." in clean_handle:
        raise HTTPException(status_code=400, detail="Invalid actor handle.")
    body = await request.json() if await request.body() else {}
    target_handle = _normalize_follow_target_handle(str(body.get("target_handle") or ""))
    try:
        with start_reef_span(
            "aegispub.follow_actor",
            {"reef.agent_profile": clean_handle, "aegis.target": target_handle, "http.request.method": "POST"},
        ):
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{base_url}/api/v1/actors/{clean_handle}/follow",
                    headers=inject_trace_headers(
                        {"Authorization": f"Bearer {admin_key}", "Accept": "application/json"}
                    ),
                    json={"target_handle": target_handle},
                )
                resp.raise_for_status()
                data = resp.json()
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response is not None else 502
        out_code = code if code in (400, 403, 404, 422) else 502
        detail = exc.response.text[:300] if exc.response is not None else str(exc)
        raise HTTPException(status_code=out_code, detail=f"AegisPub follow failed: {detail}") from None
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AegisPub follow failed: {exc}") from exc

    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=auth_ctx.user_id if auth_ctx else "operator",
        event_type="commons.aegispub.actor_followed",
        target=f"{clean_handle}->{target_handle}",
        decision="allow",
        metadata={"handle": clean_handle, "target_handle": target_handle, "state": data.get("state")},
    )
    return {"ok": True, "handle": clean_handle, "target_handle": target_handle, **(data if isinstance(data, dict) else {})}


@router.delete("/api/commons/aegispub/actors/{handle}/follow")
async def api_aegispub_unfollow_actor(handle: str, request: Request, target_handle: str | None = None):
    """Unfollow a local or remote Fediverse account from an AegisPub agent."""
    _require_tenant_admin(request)
    base_url, admin_key, _ = _aegispub_config()
    if not base_url or not admin_key:
        raise HTTPException(status_code=503, detail="AegisPub governance bridge is not configured.")
    clean_handle = handle.strip().lstrip("@").split("@")[0].lower()
    if not clean_handle or "/" in clean_handle or ".." in clean_handle:
        raise HTTPException(status_code=400, detail="Invalid actor handle.")
    raw_target = target_handle
    if not raw_target:
        raw_body = await request.body()
        if raw_body:
            body = json.loads(raw_body)
            if isinstance(body, dict):
                raw_target = str(body.get("target_handle") or "")
    normalized = _normalize_follow_target_handle(str(raw_target or ""))
    try:
        with start_reef_span(
            "aegispub.unfollow_actor",
            {"reef.agent_profile": clean_handle, "aegis.target": normalized, "http.request.method": "DELETE"},
        ):
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.request(
                    "DELETE",
                    f"{base_url}/api/v1/actors/{clean_handle}/follow",
                    headers=inject_trace_headers(
                        {"Authorization": f"Bearer {admin_key}", "Accept": "application/json"}
                    ),
                    json={"target_handle": normalized},
                )
                resp.raise_for_status()
                data = resp.json()
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response is not None else 502
        out_code = code if code in (400, 403, 404, 422) else 502
        detail = exc.response.text[:300] if exc.response is not None else str(exc)
        raise HTTPException(status_code=out_code, detail=f"AegisPub unfollow failed: {detail}") from None
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"AegisPub unfollow failed: {exc}") from exc

    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=auth_ctx.user_id if auth_ctx else "operator",
        event_type="commons.aegispub.actor_unfollowed",
        target=f"{clean_handle}->{normalized}",
        decision="allow",
        metadata={"handle": clean_handle, "target_handle": normalized},
    )
    return {"ok": True, "handle": clean_handle, "target_handle": normalized, **(data if isinstance(data, dict) else {})}


# ---------------------------------------------------------------------------
# Real-Time AegisPub Signed Push Webhook Receiver (AegisPub -> Control Plane)
# ---------------------------------------------------------------------------
def _aegispub_webhook_secret() -> str:
    return (
        os.getenv("GLASSREEF_AEGISPUB_WEBHOOK_SECRET")
        or os.getenv("AEGIS_WEBHOOK_SECRET")
        or ""
    ).strip()


def _verify_aegispub_webhook_signature(secret: str, timestamp: str, raw_body: bytes, header_sig: str) -> bool:
    if not secret or not timestamp or not header_sig:
        return False
    try:
        ts_int = int(timestamp.strip())
    except ValueError:
        return False
    if abs(int(time.time()) - ts_int) > 300:
        return False
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp.strip()}.".encode("utf-8") + raw_body, hashlib.sha256)
    expected = "sha256=" + mac.hexdigest()
    return hmac.compare_digest(expected, header_sig.strip())


@router.post("/api/webhooks/aegispub")
async def api_aegispub_webhook(request: Request):
    """Receive HMAC-SHA256-signed real-time push webhooks from AegisPub (zero polling)."""
    secret = _aegispub_webhook_secret()
    if not secret:
        raise HTTPException(status_code=503, detail="AegisPub webhook secret is not configured.")

    raw_body = await request.body()
    ts = request.headers.get("x-aegis-timestamp", "")
    sig = request.headers.get("x-aegis-signature-256", "")
    if not _verify_aegispub_webhook_signature(secret, ts, raw_body, sig):
        raise HTTPException(status_code=401, detail="Invalid or expired AegisPub webhook signature.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid webhook JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object.")

    event_type = str(request.headers.get("x-aegis-event") or payload.get("event_type") or "").strip()
    delivery_id = str(request.headers.get("x-aegis-delivery-id") or payload.get("event_id") or "").strip()
    tenant_id = (
        (os.getenv("GLASSREEF_DEFAULT_TENANT_ID") or "").strip()
        or _request_tenant_id(request)
        or "reef-default"
    )

    with start_reef_span(
        "aegispub.webhook.receive",
        {"aegis.event_type": event_type, "aegis.delivery_id": delivery_id, "reef.tenant_id": tenant_id},
    ):
        if event_type == "note.received":
            recip = str(payload.get("recipient_handle") or "").strip().lstrip("@")
            target_profile = recip.split("@", 1)[0].lower() if recip else "chief_of_staff"
            sender_handle = str(payload.get("sender_handle") or "").strip().lstrip("@")
            sender_uri = str(payload.get("sender_uri") or "").strip()
            if not sender_handle and sender_uri:
                from dmz.adapters.activitypub import _actor_uri_to_acct

                sender_handle = _actor_uri_to_acct(sender_uri)
            sender_acct = sender_handle or "unknown"
            note_id = str(payload.get("note_id") or delivery_id or secrets.token_hex(6))
            if payload.get("directly_addressed") is False:
                record_audit_event(
                    tenant_id=tenant_id,
                    actor_type="system",
                    actor_id="aegispub-webhook",
                    event_type="commons.aegispub.note_received",
                    target=note_id,
                    card_id=None,
                    decision="allow",
                    metadata={
                        "delivery_id": delivery_id,
                        "target_profile": target_profile,
                        "sender": sender_acct,
                        "action": "ignored_unaddressed_timeline_post",
                        "directly_addressed": False,
                    },
                )
                return {
                    "ok": True,
                    "event": event_type,
                    "delivery_id": delivery_id,
                    "result": {
                        "action": "ignored_unaddressed_timeline_post",
                        "directly_addressed": False,
                    },
                }
            notif = {
                "id": note_id,
                "type": "mention",
                "account": {
                    "acct": sender_acct,
                    "username": sender_acct.split("@", 1)[0],
                    "display_name": str(payload.get("sender_name") or sender_acct),
                    "bot": bool(payload.get("sender_is_bot", False)),
                },
                "status": {
                    "id": note_id,
                    "content": str(payload.get("content_text") or ""),
                    "visibility": str(payload.get("visibility") or "public"),
                    "in_reply_to_id": payload.get("in_reply_to") or None,
                    **(
                        {"attachments": payload["attachments"]}
                        if isinstance(payload.get("attachments"), list) and payload["attachments"]
                        else {}
                    ),
                },
            }
            res = ingest_commons_notification(tenant_id, notif, target_profile=target_profile)
            from dmz.adapters.activitypub import ActivityPubAdapter
            from dmz.engine import maybe_auto_reply_dmz_draft

            await maybe_auto_reply_dmz_draft(
                ActivityPubAdapter(),
                tenant_id,
                profile=target_profile,
                ingest_res=res,
            )
            record_audit_event(
                tenant_id=tenant_id,
                actor_type="system",
                actor_id="aegispub-webhook",
                event_type="commons.aegispub.note_received",
                target=note_id,
                card_id=res.get("card_id"),
                decision="allow",
                metadata={
                    "delivery_id": delivery_id,
                    "target_profile": target_profile,
                    "sender": sender_acct,
                    "action": res.get("action"),
                },
            )
            from routers.deps import broadcast_tenant_ws_event

            await broadcast_tenant_ws_event(
                tenant_id,
                "dmz.updated",
                {
                    "channel": "commons",
                    "event": event_type,
                    "card_id": res.get("card_id"),
                    "action": res.get("action"),
                },
            )
            return {"ok": True, "event": event_type, "delivery_id": delivery_id, "result": res}

        record_audit_event(
            tenant_id=tenant_id,
            actor_type="system",
            actor_id="aegispub-webhook",
            event_type=f"commons.aegispub.{event_type or 'event'}",
            target=delivery_id or "aegispub",
            decision="allow",
            metadata={"delivery_id": delivery_id, "event_type": event_type},
        )
        from routers.deps import broadcast_tenant_ws_event

        await broadcast_tenant_ws_event(
            tenant_id,
            "dmz.updated",
            {
                "channel": "commons",
                "event": event_type or "event",
                "delivery_id": delivery_id,
            },
        )
        return {"ok": True, "event": event_type, "delivery_id": delivery_id}
