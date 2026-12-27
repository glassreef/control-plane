"""Sandbox jobs, factory pipeline, blueprints/bootstrap, audit/proof bundles, and usage analytics routes."""

from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from audit import (
    build_card_proof_bundle,
    export_audit_batch_to_gcs,
    list_audit_events,
    record_audit_event,
)
from blueprints import (
    STARTER_BLUEPRINTS,
    apply_blueprint_to_state,
    blueprint_to_yaml,
    parse_blueprint_text,
    run_blueprint_architect_interview,
)
from factory_pipeline import import_factory_incident, verify_sandbox_run_for_card
from langgraph_engine import FAST_MODEL, MANAGED_AGENT_ID
from routers.deps import (
    request_tenant_id as _request_tenant_id,
    require_human_member as _require_human_member,
    require_tenant_admin as _require_tenant_admin,
)
from sandbox_jobs import get_sandbox_job_result, launch_sandbox_job
from state_store import store

router = APIRouter()

@router.post("/api/sandbox/jobs")
async def api_launch_sandbox_job(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    command = str(body.get("command") or "").strip()
    if not command:
        raise HTTPException(status_code=400, detail="command is required")
    res = await launch_sandbox_job(
        tenant_id=tenant_id,
        command=command,
        repo_url=str(body.get("repoUrl") or body.get("repo_url") or "").strip(),
        git_ref=str(body.get("gitRef") or body.get("git_ref") or "main").strip() or "main",
        timeout_seconds=int(body.get("timeoutSeconds") or 180),
    )
    auth_ctx = getattr(request.state, "auth", None)
    record_audit_event(
        tenant_id=tenant_id,
        actor_type="human",
        actor_id=str(getattr(auth_ctx, "email", None) or "operator"),
        sponsor_sub=getattr(auth_ctx, "subject", None),
        event_type="sandbox.run",
        target=command[:120],
        risk_tier="write",
        decision="allow" if res.get("ok") else "deny",
        artifact_uri=res.get("artifact_uri"),
        metadata={"run_id": res.get("run_id"), "status": res.get("status")},
    )
    return JSONResponse(res, status_code=202 if res.get("ok") else int(res.get("status_code") or 502))


@router.get("/api/sandbox/jobs/{run_id}")
async def api_get_sandbox_job(run_id: str, request: Request):
    tenant_id = _request_tenant_id(request)
    return get_sandbox_job_result(tenant_id=tenant_id, run_id=run_id)


# --- Software Factory Learning (Incidents, Inert Proposals & Sandbox QA Verification) ---


@router.get("/api/factory/incidents")
async def api_list_factory_incidents(request: Request):
    tenant_id = _request_tenant_id(request)
    state = store.load()
    items = [i for i in state.get("factory_incidents", []) if i.get("tenant_id", "reef-default") == tenant_id]
    return {"tenantId": tenant_id, "incidents": items}


@router.post("/api/factory/incidents")
async def api_import_factory_incident(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    title = str(body.get("title") or "").strip()
    symptom = str(body.get("symptom") or "").strip()
    if not title or not symptom:
        raise HTTPException(status_code=400, detail="title and symptom are required")
    res = import_factory_incident(
        tenant_id=tenant_id,
        title=title,
        symptom=symptom,
        category=str(body.get("category") or "implementation"),
        improvement_class=str(body.get("improvement_class") or "regression_test"),
        origin=str(body.get("origin") or "operator"),
        evidence=body.get("evidence") if isinstance(body.get("evidence"), list) else None,
        hypothesis=str(body.get("hypothesis") or ""),
        task_id=body.get("task_id"),
    )
    return {"ok": True, **res}


@router.get("/api/factory/proposals")
async def api_list_factory_proposals(request: Request):
    tenant_id = _request_tenant_id(request)
    state = store.load()
    items = [p for p in state.get("factory_proposals", []) if p.get("tenant_id", "reef-default") == tenant_id]
    return {"tenantId": tenant_id, "proposals": items}


@router.post("/api/factory/qa/verify")
async def api_factory_qa_verify(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    body = await request.json()
    command = str(body.get("command") or "").strip()
    task_id = str(body.get("taskId") or body.get("task_id") or "").strip() or None
    auth_ctx = getattr(request.state, "auth", None)
    actor_id = (getattr(auth_ctx, "email", None) or getattr(auth_ctx, "subject", None) or "operator") if auth_ctx else "operator"
    record_audit_event(
        tenant_id=tenant_id,
        dept_id=tenant_id,
        actor_type="human",
        actor_id=str(actor_id),
        event_type="sandbox.qa_verify",
        target=task_id or "sandbox",
        risk_tier="high",
        decision="allow",
        metadata={"command_preview": command[:160]},
    )
    res = await verify_sandbox_run_for_card(
        tenant_id=tenant_id,
        run_id=str(body.get("runId") or body.get("run_id") or "").strip() or None,
        task_id=task_id,
        command=command,
        repo_url=str(body.get("repoUrl") or body.get("repo_url") or "").strip(),
        git_ref=str(body.get("gitRef") or body.get("git_ref") or "main").strip() or "main",
    )
    if not res.get("ok") and res.get("status_code") == 501:
        return JSONResponse(res, status_code=501)
    return res


@router.get("/api/tenant/blueprints")
async def get_tenant_blueprints():
    state = store.load()
    active = state.get("active_blueprint") or STARTER_BLUEPRINTS["software-factory"]
    starter_packs = [
        {
            "id": bp["id"],
            "name": bp["name"],
            "tagline": bp["tagline"],
            "default_workspace_mode": bp["default_workspace_mode"],
            "gate_policy": bp["gate_policy"],
            "profile_count": len(bp["profiles"]),
            "board_count": len(bp["boards"]),
            "skill_count": len(bp["skills"]),
            "cron_count": len(bp["cron_jobs"]),
            "profiles": [{"name": p["name"], "display_name": p["display_name"], "description": p["description"]} for p in bp["profiles"]],
            "boards": [{"slug": b["slug"], "name": b["name"], "columns": b["columns"]} for b in bp["boards"]],
            "yaml": blueprint_to_yaml(bp),
        }
        for bp in STARTER_BLUEPRINTS.values()
    ]
    return {
        "active_blueprint": active,
        "active_yaml": blueprint_to_yaml(active),
        "starter_packs": starter_packs,
    }


@router.post("/api/tenant/bootstrap")
async def bootstrap_tenant_blueprint(request: Request):
    _require_tenant_admin(request)
    body = await request.json()
    preset_id = str(body.get("preset_id") or body.get("presetId") or "").strip()
    raw_yaml = body.get("yaml")
    raw_bp = body.get("blueprint")

    if preset_id:
        bp = STARTER_BLUEPRINTS.get(preset_id)
        if not bp:
            raise HTTPException(status_code=404, detail=f"Unknown starter blueprint preset: {preset_id}")
    elif isinstance(raw_yaml, str) and raw_yaml.strip():
        try:
            bp = parse_blueprint_text(raw_yaml)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid blueprint YAML: {exc}") from exc
    elif isinstance(raw_bp, dict):
        bp = raw_bp
    else:
        raise HTTPException(status_code=400, detail="Provide `preset_id`, `yaml`, or `blueprint`.")

    state = store.load()
    try:
        result = apply_blueprint_to_state(state, bp)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    store.save(state)
    auth_ctx = getattr(request.state, "auth", None)
    record_audit_event(
        tenant_id=_request_tenant_id(request),
        actor_type="human",
        actor_id=str(getattr(auth_ctx, "email", None) or "operator"),
        sponsor_sub=getattr(auth_ctx, "subject", None),
        event_type="blueprint.apply",
        target=str(result["active_blueprint"].get("id") or "custom"),
        risk_tier="destructive",
        decision="allow",
        metadata={"summary": result["summary"]},
    )
    return {"ok": True, **result}


@router.get("/api/audit/events")
async def api_list_audit_events(
    request: Request,
    limit: int = Query(100, ge=1, le=500),
    event_type: str | None = Query(None),
    card_id: str | None = Query(None),
    trace_id: str | None = Query(None),
    decision: str | None = Query(None),
    format: str = Query("json"),
):
    tenant_id = _request_tenant_id(request)
    res = list_audit_events(
        tenant_id,
        limit=limit,
        event_type=event_type,
        card_id=card_id,
        trace_id=trace_id,
        decision=decision,
    )
    if format.lower() == "ndjson":
        lines = "\n".join(json.dumps(ev, default=str) for ev in res["events"])
        return PlainTextResponse(lines + ("\n" if lines else ""), media_type="application/x-ndjson")
    return res


@router.post("/api/audit/export/gcs")
async def api_export_audit_gcs(request: Request):
    _require_tenant_admin(request)
    tenant_id = _request_tenant_id(request)
    return export_audit_batch_to_gcs(tenant_id)


@router.get("/api/proof/bundle/{card_id}")
async def api_get_card_proof_bundle(card_id: str, request: Request):
    tenant_id = _request_tenant_id(request)
    state = store.load()
    return build_card_proof_bundle(tenant_id, card_id, state)




@router.post("/api/tenant/blueprint/interview")
async def blueprint_architect_interview(request: Request):
    _require_human_member(request)
    body = await request.json()
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise HTTPException(status_code=400, detail="`messages` array is required.")
    return await run_blueprint_architect_interview(messages)


@router.get("/api/analytics/usage")
async def get_usage():
    state = store.load()
    u = state.get("usage", {})
    return {
        "period_days": 30,
        "totals": {
            "total_sessions": u.get("total_sessions", 1),
            "total_estimated_cost": u.get("total_estimated_cost", 0.0),
            "total_actual_cost": u.get("total_estimated_cost", 0.0),
        },
        "daily": [],
        "by_model": [
            {"model": FAST_MODEL, "turns": u.get("total_turns", 0)},
            {"model": MANAGED_AGENT_ID, "turns": 0},
        ],
        "skills": {},
    }


