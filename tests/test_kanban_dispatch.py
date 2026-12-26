"""Tests for durable Kanban auto-dispatcher (Postgres outbox + Cloud Tasks / Local worker)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

import dispatch_queue as dq
import main as app_main


@pytest.mark.asyncio
async def test_kanban_create_ready_auto_dispatches_to_review():
    fake_reply = "Implemented OAuth callback check and verified 12/12 unit tests passing."
    with patch.object(app_main, "run_fast_langgraph_chat", new=AsyncMock(return_value=fake_reply)) as mock_chat:
        transport = ASGITransport(app=app_main.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.post(
                "/api/plugins/kanban/tasks?board=glassreef",
                json={
                    "title": "Auto-dispatch test card",
                    "body": "Verify auto-dispatch transitions ready -> running -> review.",
                    "status": "ready",
                    "assignee": "factory-runner",
                },
            )
            assert res.status_code == 200
            data = res.json()
            assert data["dispatched"] is True
            assert data["dispatch_job_id"].startswith("dj-")
            task_id = data["task"]["id"]

            for _ in range(30):
                await asyncio.sleep(0.05)
                chk = await client.get(f"/api/plugins/kanban/tasks/{task_id}?board=glassreef")
                if chk.status_code == 200 and chk.json()["task"]["status"] == "review":
                    break

            final = await client.get(f"/api/plugins/kanban/tasks/{task_id}?board=glassreef")
            assert final.status_code == 200
            task = final.json()["task"]
            assert task["status"] == "review"
            assert "12/12 unit tests" in task.get("latest_summary", "")
            assert any("12/12 unit tests" in c.get("body", "") for c in task.get("comments", []))
            assert mock_chat.await_count >= 1

            jobs_resp = await client.get("/api/plugins/kanban/dispatch/jobs")
            assert jobs_resp.status_code == 200
            assert any(j["job_id"] == data["dispatch_job_id"] and j["status"] == "succeeded" for j in jobs_resp.json()["jobs"])

            await client.delete(f"/api/plugins/kanban/tasks/{task_id}?board=glassreef")


@pytest.mark.asyncio
async def test_kanban_sweep_and_internal_worker_hmac_guard():
    fake_reply = "Executed via internal Cloud Tasks worker callback."
    with patch.object(app_main, "run_fast_langgraph_chat", new=AsyncMock(return_value=fake_reply)):
        transport = ASGITransport(app=app_main.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Internal worker rejects missing/invalid HMAC signature
            bad = await client.post(
                "/internal/dispatch/dj-fake123",
                headers={"X-GlassReef-Tenant-Id": "reef-default", "X-GlassReef-Dispatch-Sig": "invalid"},
            )
            assert bad.status_code == 401

            # 2. Stage card in ready without auto-dispatch, create durable job, invoke worker with valid HMAC
            res = await client.post(
                "/api/plugins/kanban/tasks?board=glassreef",
                json={
                    "title": "Internal worker test card",
                    "body": "Run via /internal/dispatch/{job_id}.",
                    "status": "ready",
                    "auto_dispatch": False,
                },
            )
            assert res.status_code == 200
            assert res.json()["dispatched"] is False
            task_id = res.json()["task"]["id"]

            job, created = dq.create_durable_job(
                tenant_id="reef-default",
                board_slug="glassreef",
                task_id=task_id,
                assigned_profile="factory-runner",
                sponsor_sub="test@reef.local",
            )
            assert created and job is not None
            sig = dq.sign_dispatch_job(job["job_id"], "reef-default")

            worker_resp = await client.post(
                f"/internal/dispatch/{job['job_id']}",
                headers={"X-GlassReef-Tenant-Id": "reef-default", "X-GlassReef-Dispatch-Sig": sig},
            )
            assert worker_resp.status_code == 200
            assert worker_resp.json()["status"] == "succeeded"

            final = await client.get(f"/api/plugins/kanban/tasks/{task_id}?board=glassreef")
            assert final.json()["task"]["status"] == "review"

            await client.delete(f"/api/plugins/kanban/tasks/{task_id}?board=glassreef")


@pytest.mark.asyncio
async def test_cron_ticker_evaluates_due_routine_and_delivers_to_inbox(monkeypatch):
    monkeypatch.setenv("GLASSREEF_SCHEDULER_TOKEN", "test-sched-secret")
    fake_reply = "Routine inbox report: all 5 services healthy."
    with patch.object(app_main, "run_fast_langgraph_chat", new=AsyncMock(return_value=fake_reply)):
        transport = ASGITransport(app=app_main.app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Ticker rejects missing token
            unauth = await client.post("/internal/cron/tick")
            assert unauth.status_code == 401

            # 2. Create a routine scheduled every minute (`* * * * *`)
            created = await client.post(
                "/api/cron/jobs",
                json={
                    "name": "Every Minute Health Check",
                    "schedule": "* * * * *",
                    "profile": "reef",
                    "prompt": "Summarize system health.",
                },
            )
            assert created.status_code == 200
            cron_id = created.json()["job"]["id"]

            # 3. Fire ticker -> should enqueue & run once
            tick1 = await client.post(
                "/internal/cron/tick",
                headers={"X-GlassReef-Scheduler-Token": "test-sched-secret"},
            )
            assert tick1.status_code == 200
            dispatched = tick1.json()["dispatched_routines"]
            assert any(d["cron_id"] == cron_id for d in dispatched)

            # 4. Immediate second tick in same minute -> deduped via last_scheduled_bucket
            tick2 = await client.post(
                "/internal/cron/tick",
                headers={"X-GlassReef-Scheduler-Token": "test-sched-secret"},
            )
            assert tick2.status_code == 200
            assert not any(d["cron_id"] == cron_id for d in tick2.json()["dispatched_routines"])

            # Wait for background routine execution to land in Routine Inbox
            for _ in range(30):
                await asyncio.sleep(0.05)
                jobs = (await client.get("/api/cron/jobs")).json()["jobs"]
                match = next((j for j in jobs if j["id"] == cron_id), None)
                if match and match.get("last_status") == "completed":
                    break

            jobs = (await client.get("/api/cron/jobs")).json()["jobs"]
            match = next(j for j in jobs if j["id"] == cron_id)
            assert match["last_status"] == "completed"
            assert "all 5 services healthy" in match.get("last_output", "")

            await client.delete(f"/api/cron/jobs/{cron_id}")
