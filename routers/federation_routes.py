"""Identity providers/whoami, cross-tenant Federation peers/invites/delegation, and Webhook routes."""

from __future__ import annotations

import json
import logging
import os
import secrets
import time
from typing import Any, Awaitable, Callable

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("reef.federation")

_webhook_dispatch_callback: Callable[..., Awaitable[dict[str, Any]]] | None = None


def register_webhook_dispatcher(fn: Callable[..., Awaitable[dict[str, Any]]]) -> None:
    global _webhook_dispatch_callback
    _webhook_dispatch_callback = fn

from audit import record_audit_event
from auth import (
    list_agent_keycloak_identities,
    list_identity_providers_public,
    mint_keycloak_agent_token,
    mint_profile_identity_jwt,
)
from federation import (
    accept_peering_invite,
    create_peering_invite,
    decode_remote_invite_token,
    encode_remote_invite_token,
    find_trusted_peer,
    list_federation_peers,
    redeem_remote_peering_invite,
    register_remote_peer,
    revoke_federation_peer,
    sign_webhook_payload,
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


@router.get("/api/identity/agents")
async def api_identity_agents():
    return list_agent_keycloak_identities()


@router.post("/api/identity/agents/{profile}/token")
async def api_identity_mint_agent_token(profile: str, request: Request):
    _require_tenant_admin(request)
    tok = await mint_keycloak_agent_token(profile)
    # Return verified claims metadata (omit raw token unless explicitly requested by admin for testing)
    return {
        "ok": True,
        "client_id": tok["client_id"],
        "actor_type": tok["actor_type"],
        "agent_profile": tok["agent_profile"],
        "subject": tok["subject"],
        "tenant_id": tok["tenant_id"],
        "roles": tok["roles"],
        "issuer": tok["issuer"],
        "expires_at": tok["expires_at"],
    }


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


@router.get("/api/federation/peers/{peer_id}/agents")
async def api_get_federation_peer_agents(peer_id: str, request: Request):
    """Fetch a trusted peer's live /.well-known/agent.json roster for War Room display."""
    tenant_id = _request_tenant_id(request)
    peers = list_federation_peers(tenant_id)
    peer = next((p for p in peers if p.get("peer_id") == peer_id or p.get("peer_tenant_id") == peer_id), None)
    if peer is None:
        raise HTTPException(status_code=404, detail="Federation peer not found.")
    card_url = str(peer.get("agent_card_url") or "").strip()
    if not card_url:
        return {"ok": True, "peer_id": peer["peer_id"], "peer_name": peer["peer_name"], "agents": [], "skills": []}

    from mcp_oauth_client import UnsafeRemoteMcpUrlError, validate_remote_mcp_url

    try:
        card_url = validate_remote_mcp_url(card_url, extra_allowed_hosts_env="GLASSREEF_FEDERATION_ALLOWED_HOSTS")
    except UnsafeRemoteMcpUrlError as exc:
        raise HTTPException(status_code=400, detail=f"Blocked unsafe peer agent_card_url: {exc}") from exc

    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            resp = await client.get(card_url)
            resp.raise_for_status()
            card = resp.json()
    except Exception as exc:
        return {
            "ok": False,
            "peer_id": peer["peer_id"],
            "peer_name": peer["peer_name"],
            "agent_card_url": card_url,
            "error": str(exc)[:180],
            "agents": [],
            "skills": [],
        }

    agents = card.get("agents") if isinstance(card.get("agents"), list) else []
    if not agents:
        # Backwards-compatible fallback for peers running v0.3.0/v0.3.1 Agent Cards without `agents`
        agents = [
            {
                "profile": "reef",
                "display_name": str(card.get("name") or peer["peer_name"]),
                "role": "Chief of Staff (Remote Peer)",
            }
        ]
    skills = [
        {"id": str(s.get("id") or s.get("name") or ""), "name": str(s.get("name") or ""), "description": str(s.get("description") or "")}
        for s in (card.get("skills") or [])
        if isinstance(s, dict)
    ]
    return {
        "ok": True,
        "peer_id": peer["peer_id"],
        "peer_name": peer["peer_name"],
        "agent_card_url": card_url,
        "agents": agents,
        "skills": skills,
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
    return {
        "ok": True,
        **inv,
        "inviter_url": base_url,
        "remote_invite_token": encode_remote_invite_token(base_url, inv["invite_token"]) if base_url else None,
    }


@router.post("/api/federation/invites/redeem")
async def api_redeem_remote_peering_invite(request: Request):
    """Cross-server invite redemption endpoint called by a remote GlassReef server."""
    body = await request.json()
    token = str(body.get("invite_token") or "").strip()
    peer_tenant_id = str(body.get("peer_tenant_id") or "").strip()
    peer_name = str(body.get("peer_name") or peer_tenant_id).strip()
    peer_url = str(body.get("peer_url") or "").strip().rstrip("/")
    if not token or not peer_tenant_id:
        raise HTTPException(status_code=400, detail="invite_token and peer_tenant_id are required.")
    if peer_url:
        from mcp_oauth_client import UnsafeRemoteMcpUrlError, validate_remote_mcp_url

        try:
            peer_url = validate_remote_mcp_url(
                peer_url,
                resolve_dns=False,
                extra_allowed_hosts_env="GLASSREEF_FEDERATION_ALLOWED_HOSTS",
            ).rstrip("/")
        except UnsafeRemoteMcpUrlError as exc:
            raise HTTPException(status_code=400, detail=f"Blocked unsafe peer_url: {exc}") from exc
    try:
        res = redeem_remote_peering_invite(
            invite_token=token,
            peer_tenant_id=peer_tenant_id,
            peer_name=peer_name,
            peer_url=peer_url,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    record_audit_event(
        tenant_id=res["inviter_tenant_id"],
        dept_id=res["inviter_tenant_id"],
        actor_type="federation_peer",
        actor_id=res["assigned_peer_key"],
        event_type="peer.grant.remote",
        target=res["assigned_peer_key"],
        risk_tier="destructive",
        decision="allow",
        metadata={"peer_url": peer_url, "scopes": res["scopes"]},
    )
    return res


@router.post("/api/federation/invites/accept")
async def api_accept_peering_invite(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    body = await request.json()
    token = str(body.get("invite_token") or body.get("inviteToken") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="invite_token is required.")

    # Support cross-server peering via `reefpeer_remote.<b64>` or explicit `inviter_url`
    decoded_remote = decode_remote_invite_token(token)
    inviter_url = str(body.get("inviter_url") or (decoded_remote[0] if decoded_remote else "")).strip().rstrip("/")
    raw_token = decoded_remote[1] if decoded_remote else token
    local_base_url = _resolve_public_base(request).rstrip("/")

    if inviter_url and inviter_url != local_base_url:
        from mcp_oauth_client import UnsafeRemoteMcpUrlError, validate_remote_mcp_url

        try:
            inviter_url = validate_remote_mcp_url(inviter_url, extra_allowed_hosts_env="GLASSREEF_FEDERATION_ALLOWED_HOSTS").rstrip("/")
        except UnsafeRemoteMcpUrlError as exc:
            raise HTTPException(status_code=400, detail=f"Blocked unsafe inviter_url: {exc}") from exc
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
                resp = await client.post(
                    f"{inviter_url}/api/federation/invites/redeem",
                    json={
                        "invite_token": raw_token,
                        "peer_tenant_id": tenant_id,
                        "peer_name": str(body.get("name") or tenant_id),
                        "peer_url": local_base_url,
                    },
                )
                if resp.status_code >= 400:
                    raise HTTPException(status_code=400, detail=f"Remote invite redeem failed: {resp.text[:200]}")
                remote = resp.json()
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Could not reach inviter server {inviter_url}: {exc}") from exc

        peer_obj = register_remote_peer(
            local_tenant_id=tenant_id,
            remote_tenant_id=str(remote["inviter_tenant_id"]),
            remote_name=str(remote.get("inviter_name") or remote["inviter_tenant_id"]),
            remote_url=inviter_url,
            scopes=list(remote.get("scopes") or []),
            webhook_secret=str(remote["webhook_secret"]),
        )
        record_audit_event(
            tenant_id=tenant_id,
            dept_id=tenant_id,
            actor_type="human",
            actor_id=str(getattr(auth_ctx, "email", None) or "operator"),
            sponsor_sub=getattr(auth_ctx, "subject", None),
            event_type="peer.grant.remote",
            target=peer_obj["peer_tenant_id"],
            risk_tier="destructive",
            decision="allow",
            metadata={"inviter_url": inviter_url, "scopes": peer_obj["scopes"]},
        )
        return {
            "ok": True,
            "mode": "cross_server",
            "peer": peer_obj,
            "assigned_peer_key": remote.get("assigned_peer_key"),
            "webhook_secret": remote["webhook_secret"],
        }

    try:
        res = accept_peering_invite(
            accepter_tenant_id=tenant_id,
            accepter_name=str(body.get("name") or tenant_id),
            invite_token=raw_token,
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

    valid, reason = verify_webhook_hmac(
        str(peer["webhook_secret"]),
        ts_hdr,
        raw_body,
        sig_hdr,
        nonce=request.headers.get("x-webhook-nonce"),
    )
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

    # H4: Always quarantine inbound peer webhooks in `triage` with `source=peer_webhook` and `human_triaged=False`.
    # External peers may NEVER choose `ready`, pick an arbitrary privileged assignee, or auto-dispatch an agent.
    from gates import evaluate_creation

    target_state = store.load(tenant_id=target_tenant)
    board = next(iter((target_state.get("boards") or {}).values()), None)
    created_card_id: str | None = None
    dispatched = False
    dispatch_job_id: str | None = None
    requested_assignee = str(payload.get("assignee") or "").strip()
    assignee = "reef"
    if board is not None:
        created_card_id = f"WH-{secrets.token_hex(3).upper()}"
        now = _now_ms()
        title = str(payload.get("title") or payload.get("subject") or f"Webhook {route_name} from {peer_tenant}")[:140]
        body_text = str(
            payload.get("body")
            or payload.get("message")
            or json.dumps(payload, indent=2)[:2000]
        )
        new_task: dict[str, Any] = {
            "id": created_card_id,
            "title": title,
            "body": (
                f"[UNTRUSTED PEER WEBHOOK — `delivery_id={delivery_id}`, route `{route_name}`, "
                f"peer `{peer_tenant}`, trace `{ev['trace_id']}`"
                + (f", requested_assignee `{requested_assignee}`" if requested_assignee else "")
                + f"]\n\n{body_text}"
            ),
            "status": "triage",
            "source": "peer_webhook",
            "untrusted": True,
            "human_triaged": False,
            "peer_tenant": peer_tenant,
            "assignee": assignee,
            "priority": str(payload.get("priority") or "medium"),
            "comments": [],
            "created_at": now,
            "updated_at": now,
        }
        gate_policy = (target_state.get("active_blueprint") or {}).get("gate_policy")
        gate = evaluate_creation(new_task, gate_policy=gate_policy)
        if not gate.allowed:
            raise HTTPException(status_code=422, detail={"error": "gate_violation", "violations": list(gate.violations)})
        board.setdefault("tasks", []).append(new_task)
        store.save(target_state, tenant_id=target_tenant)

    return JSONResponse(
        {
            "ok": True,
            "delivery_id": delivery_id,
            "route": route_name,
            "trace_id": ev["trace_id"],
            "created_card_id": created_card_id,
            "status": "triage",
            "quarantined": True,
            "dispatched": dispatched,
            "dispatch_job_id": dispatch_job_id,
        },
        status_code=202,
    )


# --- Tier-2 Federated War Rooms (Signed Peer-to-Peer Group Chat) ---


@router.post("/api/federation/rooms/{target_tenant}/{room_id}/messages")
async def api_federation_room_receive(target_tenant: str, room_id: str, request: Request):
    """Receive an HMAC-SHA256 signed Federated War Room message from a trusted peer Reef."""
    raw_body = await request.body()
    peer_key = (request.headers.get("x-webhook-peer") or "").strip()
    ts_hdr = request.headers.get("x-webhook-timestamp")
    sig_hdr = request.headers.get("x-webhook-signature")
    if not peer_key:
        raise HTTPException(status_code=401, detail="X-Webhook-Peer header is required.")

    peer = find_trusted_peer(target_tenant, peer_key, required_scope="webhook:inbound")
    if peer is None:
        raise HTTPException(status_code=403, detail="Peer is not trusted for federated room delivery.")

    ok, reason = verify_webhook_hmac(
        str(peer.get("webhook_secret") or ""),
        ts_hdr,
        raw_body,
        sig_hdr,
        nonce=request.headers.get("x-webhook-nonce"),
    )
    if not ok:
        raise HTTPException(status_code=401, detail=f"Invalid peer signature ({reason}).")

    import re as _re

    if not _re.fullmatch(r"[A-Za-z0-9._:-]{1,80}", room_id or ""):
        raise HTTPException(status_code=400, detail="Invalid federated room_id format.")

    payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    sender = str(payload.get("sender") or peer_key).strip()
    text = str(payload.get("text") or "").strip()[:4000]
    if not text:
        raise HTTPException(status_code=400, detail="Message text is required.")

    msg_id = f"fmsg_{secrets.token_hex(6)}"
    now = _now_ms()
    state = store.load(tenant_id=target_tenant)
    rooms = state.setdefault("rooms", [])
    max_federated_rooms = max(1, int(os.getenv("GLASSREEF_MAX_FEDERATED_ROOMS", "50")))
    if isinstance(rooms, list):
        room = next((r for r in rooms if isinstance(r, dict) and r.get("id") == room_id), None)
        if room is None:
            fed_count = sum(1 for r in rooms if isinstance(r, dict) and r.get("federated"))
            if fed_count >= max_federated_rooms:
                raise HTTPException(status_code=429, detail="Maximum federated room count reached for tenant.")
            room = {
                "id": room_id,
                "room_id": room_id,
                "name": str(payload.get("room_name") or room_id)[:120],
                "federated": True,
                "members": [{"member_id": "reef", "profile": "reef", "handle": "reef", "display_name": "Chief of Staff"}],
                "messages": [],
                "created_at": now,
            }
            rooms.append(room)
    else:
        if room_id not in rooms:
            fed_count = sum(1 for r in rooms.values() if isinstance(r, dict) and r.get("federated"))
            if fed_count >= max_federated_rooms:
                raise HTTPException(status_code=429, detail="Maximum federated room count reached for tenant.")
        room = rooms.setdefault(
            room_id,
            {
                "id": room_id,
                "room_id": room_id,
                "name": str(payload.get("room_name") or room_id)[:120],
                "federated": True,
                "members": [{"member_id": "reef", "profile": "reef", "handle": "reef", "display_name": "Chief of Staff"}],
                "messages": [],
                "created_at": now,
            },
        )
    msg_obj = {
        "id": msg_id,
        "author": sender,
        "role": "federated_peer",
        "source": "federated_peer",
        "peer": peer_key,
        "content": text,
        "ts": now,
    }
    room.setdefault("messages", []).append(msg_obj)
    room_events = state.setdefault("room_events", {})
    ev_list = room_events.setdefault(room_id, [])
    next_seq = (int(ev_list[-1].get("seq") or 0) if ev_list else 0) + 1
    now_ms = int(time.time() * 1000)
    ev_list.append(
        {
            "room_id": room_id,
            "seq": next_seq,
            "event_id": msg_id,
            "kind": "agent_message",
            "actor": {
                "kind": "agent",
                "id": peer_key,
                "profile": peer_key,
                "display_name": f"{sender} ({peer.get('peer_name') or peer_key})",
            },
            "payload": {"thread_id": "main", "text": text, "source": "federated_peer"},
            "created_at": now_ms,
        }
    )
    room["latest_seq"] = next_seq
    room["updated_at"] = now_ms
    store.save(state, tenant_id=target_tenant)

    record_audit_event(
        tenant_id=target_tenant,
        dept_id=target_tenant,
        actor_type="federation_peer",
        actor_id=peer_key,
        event_type="federation.room.message_received",
        target=f"{room_id}:{msg_id}",
        risk_tier="write",
        decision="allow",
        metadata={"sender": sender, "room_id": room_id},
    )
    return {"ok": True, "room_id": room_id, "message": msg_obj}


@router.post("/api/federation/rooms/{room_id}/send")
async def api_federation_room_send(room_id: str, request: Request):
    """Sign and send a War Room message to a trusted remote peer Reef."""
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    auth_ctx = getattr(request.state, "auth", None)
    body = await request.json()
    peer_tenant_id = str(body.get("peer_tenant_id") or "").strip()
    target_url = str(body.get("target_url") or "").strip().rstrip("/")
    target_tenant = str(body.get("target_tenant") or "reef-default").strip()
    text = str(body.get("text") or "").strip()
    sender = str(body.get("sender") or getattr(auth_ctx, "email", None) or f"operator@{tenant_id}").strip()
    if not peer_tenant_id or not text:
        raise HTTPException(status_code=400, detail="peer_tenant_id and text are required.")

    peers = list_federation_peers(tenant_id, include_secret=True)
    peer = next((p for p in peers if p.get("peer_tenant_id") == peer_tenant_id), None)
    if peer is None:
        raise HTTPException(status_code=404, detail=f"Trusted peer '{peer_tenant_id}' not found.")

    if not target_url:
        card_url = str(peer.get("agent_card_url") or "")
        if "/.well-known/agent.json" in card_url:
            target_url = card_url.split("/.well-known/agent.json", 1)[0].rstrip("/")
    if not target_url:
        raise HTTPException(status_code=400, detail="target_url is required for this peer.")

    from mcp_oauth_client import UnsafeRemoteMcpUrlError, validate_remote_mcp_url

    try:
        target_url = validate_remote_mcp_url(target_url, extra_allowed_hosts_env="GLASSREEF_FEDERATION_ALLOWED_HOSTS").rstrip("/")
    except UnsafeRemoteMcpUrlError as exc:
        raise HTTPException(status_code=400, detail=f"Blocked unsafe target_url: {exc}") from exc

    local_base = _resolve_public_base(request).rstrip("/")
    my_peer_key = str(body.get("my_peer_key") or "")
    if not my_peer_key and local_base:
        import urllib.parse
        host = urllib.parse.urlparse(local_base).netloc.lower()
        my_peer_key = f"{tenant_id}@{host}" if host else tenant_id
    elif not my_peer_key:
        my_peer_key = tenant_id

    payload_bytes = json.dumps(
        {"sender": sender, "text": text, "room_name": str(body.get("room_name") or room_id)},
        separators=(",", ":"),
    ).encode("utf-8")
    ts_str, sig_str = sign_webhook_payload(str(peer.get("webhook_secret") or ""), payload_bytes)

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            resp = await client.post(
                f"{target_url}/api/federation/rooms/{target_tenant}/{room_id}/messages",
                content=payload_bytes,
                headers={
                    "Content-Type": "application/json",
                    "X-Webhook-Peer": my_peer_key,
                    "X-Webhook-Timestamp": ts_str,
                    "X-Webhook-Signature": sig_str,
                    "X-Webhook-Nonce": secrets.token_hex(12),
                },
            )
            resp.raise_for_status()
            remote_res = resp.json()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed delivering federated room message: {exc}") from exc

    record_audit_event(
        tenant_id=tenant_id,
        dept_id=tenant_id,
        actor_type="human",
        actor_id=sender,
        event_type="federation.room.message_sent",
        target=f"{peer_tenant_id}:{room_id}",
        risk_tier="write",
        decision="allow",
        metadata={"target_url": target_url, "room_id": room_id},
    )
    return {"ok": True, "delivered": remote_res}


