"""Identity providers/whoami, cross-tenant Federation peers/invites/delegation, and Webhook routes."""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("reef.federation")

_webhook_dispatch_callback: Callable[..., Awaitable[dict[str, Any]]] | None = None


def register_webhook_dispatcher(fn: Callable[..., Awaitable[dict[str, Any]]]) -> None:
    global _webhook_dispatch_callback
    _webhook_dispatch_callback = fn

from audit import record_audit_event
from auth import list_identity_providers_public, mint_profile_identity_jwt
from federation import (
    accept_peering_invite,
    create_peering_invite,
    find_trusted_peer,
    list_federation_peers,
    revoke_federation_peer,
    verify_webhook_hmac,
)
from routers.deps import (
    now_ms as _now_ms,
    request_base_tenant_id as _request_base_tenant_id,
    request_tenant_id as _request_tenant_id,
    require_tenant_admin as _require_tenant_admin,
    resolve_public_base as _resolve_public_base,
)
from state_store import store

router = APIRouter()

@router.get("/api/identity/providers")
async def api_identity_providers():
    return list_identity_providers_public()


@router.get("/api/identity/whoami")
async def api_identity_whoami(request: Request, profile: str = Query("reef")):
    base_tenant = _request_base_tenant_id(request)
    eff_tenant = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    sub = str(getattr(auth_ctx, "subject", None) or "operator")
    email = getattr(auth_ctx, "email", None)
    state = store.load(tenant_id=eff_tenant)
    bp_id = str((state.get("active_blueprint") or {}).get("id") or "software-factory")
    pjwt = mint_profile_identity_jwt(
        tenant_id=eff_tenant,
        dept_id=eff_tenant,
        sponsor_sub=sub,
        profile_name=profile,
        blueprint_id=bp_id,
    )
    return {
        "human": {
            "sub": sub,
            "email": email,
            "base_tenant_id": base_tenant,
            "roles": list(getattr(auth_ctx, "roles", ()) or ()),
        },
        "active_department_id": eff_tenant,
        "fleet_client_id": f"reef-fleet-{eff_tenant}",
        "blueprint_id": bp_id,
        "profile_jwt_claims": pjwt["claims"],
    }


# --- Sprint C: Federated Department Peering & Signed HMAC Webhooks ---


@router.get("/api/federation/peers")
async def api_list_federation_peers(request: Request):
    tenant_id = _request_tenant_id(request)
    base_url = _resolve_public_base(request)
    return {
        "tenant_id": tenant_id,
        "agent_card_url": f"{base_url}/.well-known/agent.json",
        "webhook_base_url": f"{base_url}/api/webhooks/{tenant_id}",
        "peers": list_federation_peers(tenant_id),
    }


@router.post("/api/federation/invites")
async def api_create_peering_invite(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    base_url = _resolve_public_base(request)
    inv = create_peering_invite(
        inviter_tenant_id=tenant_id,
        inviter_name=str(body.get("name") or tenant_id),
        scopes=body.get("scopes") if isinstance(body.get("scopes"), list) else None,
        agent_card_url=f"{base_url}/.well-known/agent.json",
    )
    record_audit_event(
        tenant_id=tenant_id,
        dept_id=tenant_id,
        actor_type="human",
        actor_id=str(getattr(auth_ctx, "email", None) or "operator"),
        sponsor_sub=getattr(auth_ctx, "subject", None),
        event_type="peer.invite",
        target=inv["invite_id"],
        risk_tier="destructive",
        decision="allow",
        metadata={"scopes": inv["scopes"]},
    )
    return {"ok": True, **inv}


@router.post("/api/federation/invites/accept")
async def api_accept_peering_invite(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    body = await request.json()
    token = str(body.get("invite_token") or body.get("inviteToken") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="invite_token is required.")
    try:
        res = accept_peering_invite(
            accepter_tenant_id=tenant_id,
            accepter_name=str(body.get("name") or tenant_id),
            invite_token=token,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    peer_tid = res["peer"]["peer_tenant_id"]
    for tid in (tenant_id, peer_tid):
        record_audit_event(
            tenant_id=tid,
            dept_id=tid,
            actor_type="human",
            actor_id=str(getattr(auth_ctx, "email", None) or "operator"),
            sponsor_sub=getattr(auth_ctx, "subject", None),
            event_type="peer.grant",
            target=peer_tid if tid == tenant_id else tenant_id,
            risk_tier="destructive",
            decision="allow",
            metadata={"scopes": res["peer"]["scopes"]},
        )
    return res


@router.delete("/api/federation/peers/{peer_id:path}")
async def api_revoke_federation_peer(peer_id: str, request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    revoked = revoke_federation_peer(tenant_id, peer_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="Peer not found.")
    record_audit_event(
        tenant_id=tenant_id,
        dept_id=tenant_id,
        actor_type="human",
        actor_id=str(getattr(auth_ctx, "email", None) or "operator"),
        sponsor_sub=getattr(auth_ctx, "subject", None),
        event_type="peer.revoke",
        target=peer_id,
        risk_tier="destructive",
        decision="allow",
    )
    return {"ok": True, "revoked": peer_id}


@router.post("/api/federation/delegate")
async def api_federation_delegate(request: Request):
    caller_tenant = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    body = await request.json()
    target_tenant = str(body.get("target_tenant") or body.get("targetTenant") or "").strip()
    message = str(body.get("message") or "").strip()
    if not target_tenant or not message:
        raise HTTPException(status_code=400, detail="target_tenant and message are required.")

    peer = find_trusted_peer(target_tenant, caller_tenant, required_scope="a2a:intake")
    if peer is None:
        # Record denied delegation in CALLER's own ledger only — never pollute target_tenant's ledger (M3)
        logger.warning("Denied untrusted A2A delegation caller=%s target=%s", caller_tenant, target_tenant)
        record_audit_event(
            tenant_id=caller_tenant,
            dept_id=caller_tenant,
            actor_type="agent",
            actor_id=f"fleet:{caller_tenant}",
            sponsor_sub=getattr(auth_ctx, "subject", None),
            event_type="a2a.delegate",
            target=f"{caller_tenant}->{target_tenant}",
            risk_tier="write",
            decision="deny",
            metadata={"reason": "peer_not_trusted"},
        )
        raise HTTPException(status_code=403, detail={"error": "peer_not_trusted", "caller": caller_tenant, "target": target_tenant})

    # Record allowed A2A delegation with identical W3C trace_id in BOTH caller and target audit ledgers
    task_id = f"fed-{secrets.token_hex(4)}"
    ev_caller = record_audit_event(
        tenant_id=caller_tenant,
        dept_id=caller_tenant,
        actor_type="agent",
        actor_id=f"fleet:{caller_tenant}",
        sponsor_sub=getattr(auth_ctx, "subject", None),
        event_type="a2a.delegate",
        target=f"{caller_tenant}->{target_tenant}",
        risk_tier="write",
        decision="allow",
        metadata={"task_id": task_id, "message_preview": message[:120]},
    )
    ev_target = record_audit_event(
        tenant_id=target_tenant,
        dept_id=target_tenant,
        actor_type="a2a_peer",
        actor_id=caller_tenant,
        sponsor_sub=getattr(auth_ctx, "subject", None),
        event_type="a2a.delegate",
        target=f"{caller_tenant}->{target_tenant}",
        risk_tier="write",
        decision="allow",
        metadata={"task_id": task_id, "message_preview": message[:120]},
    )

    # Create a bounded intake card on the target department's primary board
    target_state = store.load(tenant_id=target_tenant)
    first_board = next(iter((target_state.get("boards") or {}).values()), None)
    created_card_id = None
    if first_board is not None:
        created_card_id = f"A2A-{secrets.token_hex(2).upper()}"
        now = _now_ms()
        first_board.setdefault("tasks", []).append({
            "id": created_card_id,
            "title": f"[A2A from {caller_tenant}] {message[:80]}",
            "body": f"Federated A2A request (`{task_id}`, trace `{ev_target['trace_id']}`):\n\n{message}",
            "status": "backlog",
            "assignee": "reef",
            "priority": "medium",
            "comments": [],
            "created_at": now,
            "updated_at": now,
        })
        store.save(target_state, tenant_id=target_tenant)

    return {
        "ok": True,
        "task_id": task_id,
        "caller_tenant": caller_tenant,
        "target_tenant": target_tenant,
        "trace_id": ev_caller["trace_id"],
        "created_card_id": created_card_id,
        "intra_owner": bool(peer.get("intra_owner", False)),
    }


@router.post("/api/webhooks/{target_tenant}/{route_name}")
async def api_inbound_signed_webhook(target_tenant: str, route_name: str, request: Request):
    raw_body = await request.body()
    peer_tenant = (request.headers.get("x-webhook-peer") or "").strip()
    ts_hdr = request.headers.get("x-webhook-timestamp")
    sig_hdr = request.headers.get("x-webhook-signature")

    peer = find_trusted_peer(target_tenant, peer_tenant, required_scope="webhook:inbound") if peer_tenant else None
    if not peer or not peer.get("webhook_secret"):
        # Log unauthenticated webhook rejections server-side; never write into target_tenant's audit ledger (M3)
        logger.warning(
            "Rejected inbound webhook target_tenant=%s route=%s peer=%s reason=untrusted_webhook_peer",
            target_tenant,
            route_name,
            peer_tenant or "unknown",
        )
        raise HTTPException(status_code=403, detail={"error": "untrusted_webhook_peer"})

    valid, reason = verify_webhook_hmac(str(peer["webhook_secret"]), ts_hdr, raw_body, sig_hdr)
    if not valid:
        logger.warning(
            "Rejected inbound webhook target_tenant=%s route=%s peer=%s reason=%s",
            target_tenant,
            route_name,
            peer_tenant,
            reason,
        )
        raise HTTPException(status_code=401, detail={"error": reason})

    delivery_id = f"whd_{secrets.token_hex(6)}"
    payload: dict[str, Any] = {}
    if raw_body:
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
            if isinstance(parsed, dict):
                payload = parsed
            else:
                payload = {"data": parsed}
        except Exception:
            payload = {"raw_body": raw_body.decode("utf-8", errors="replace")[:2000]}

    ev = record_audit_event(
        tenant_id=target_tenant,
        dept_id=target_tenant,
        actor_type="webhook",
        actor_id=peer_tenant,
        event_type="webhook.receive",
        target=route_name,
        risk_tier="write",
        decision="allow",
        metadata={"delivery_id": delivery_id, "bytes": len(raw_body)},
    )

    # M8: Dispatch verified inbound webhook into a real Kanban intake card
    target_state = store.load(tenant_id=target_tenant)
    board = (
        target_state.get("boards", {}).get(str(payload.get("board") or ""))
        or next(iter((target_state.get("boards") or {}).values()), None)
    )
    created_card_id: str | None = None
    board_slug: str | None = None
    dispatched = False
    dispatch_job_id: str | None = None
    auto_dispatch = bool(payload.get("auto_dispatch")) or route_name.strip().lower() in {"dispatch", "auto", "ready"}
    assignee = str(payload.get("assignee") or "reef").strip() or "reef"
    if board is not None:
        board_slug = str(board.get("slug") or "glassreef")
        created_card_id = f"WH-{secrets.token_hex(3).upper()}"
        now = _now_ms()
        title = str(payload.get("title") or payload.get("subject") or f"Webhook {route_name} from {peer_tenant}")[:140]
        body_text = str(
            payload.get("body")
            or payload.get("message")
            or json.dumps(payload, indent=2)[:2000]
        )
        card_status = "ready" if auto_dispatch else "todo"
        board.setdefault("tasks", []).append(
            {
                "id": created_card_id,
                "title": title,
                "body": f"Inbound signed webhook (`{delivery_id}`, route `{route_name}`, peer `{peer_tenant}`, trace `{ev['trace_id']}`):\n\n{body_text}",
                "status": card_status,
                "assignee": assignee,
                "priority": str(payload.get("priority") or "medium"),
                "comments": [],
                "created_at": now,
                "updated_at": now,
            }
        )
        store.save(target_state, tenant_id=target_tenant)
        if auto_dispatch and _webhook_dispatch_callback is not None:
            try:
                disp = await _webhook_dispatch_callback(
                    tenant_id=target_tenant,
                    board_slug=board_slug,
                    task_id=created_card_id,
                    assignee=assignee,
                    sponsor_sub=f"webhook:{peer_tenant}",
                )
                dispatched = bool(disp.get("dispatched"))
                dispatch_job_id = disp.get("dispatch_job_id")
            except Exception as exc:
                logger.warning("Failed to dispatch webhook card %s: %s", created_card_id, exc)

    return JSONResponse(
        {
            "ok": True,
            "delivery_id": delivery_id,
            "route": route_name,
            "trace_id": ev["trace_id"],
            "created_card_id": created_card_id,
            "dispatched": dispatched,
            "dispatch_job_id": dispatch_job_id,
        },
        status_code=202,
    )


