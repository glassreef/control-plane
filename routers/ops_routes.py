"""Operational status routes (OpenTelemetry exporter status and relational DB stats)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from db import get_relational_db_stats
from otel import init_otel
from routers.deps import request_tenant_id as _request_tenant_id

router = APIRouter()


@router.get("/api/otel/status")
async def api_otel_status():
    return init_otel()


@router.get("/api/admin/db/stats")
async def api_db_stats(request: Request):
    return get_relational_db_stats(_request_tenant_id(request))
