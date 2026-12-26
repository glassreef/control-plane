"""Ephemeral Cloud Run Job test sandbox runner for GlassReef Software Factory.

Clones a target git repo (or runs an inline verification command) inside an
isolated ephemeral container, captures exit code + stdout/stderr + timing, and
writes a structured JSON proof artifact to GCS for the Control Plane and Proof Engine.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

from google.cloud import storage


def _upload_result(bucket_name: str, blob_path: str, payload: dict) -> None:
    if not bucket_name or not blob_path:
        return
    client = storage.Client()
    blob = client.bucket(bucket_name).blob(blob_path)
    blob.upload_from_string(json.dumps(payload, indent=2), content_type="application/json")


def main() -> int:
    run_id = os.getenv("GLASSREEF_SANDBOX_RUN_ID", f"run-{int(time.time())}")
    tenant_id = os.getenv("GLASSREEF_SANDBOX_TENANT_ID", "reef-default")
    repo_url = os.getenv("GLASSREEF_SANDBOX_REPO_URL", "").strip()
    git_ref = os.getenv("GLASSREEF_SANDBOX_REF", "main").strip() or "main"
    cmd = os.getenv("GLASSREEF_SANDBOX_CMD", "python3 --version && pytest --version").strip()
    timeout_s = int(os.getenv("GLASSREEF_SANDBOX_TIMEOUT_SECONDS", "180"))
    bucket_name = os.getenv("GCS_BUCKET", "").strip()
    result_blob = os.getenv("GLASSREEF_SANDBOX_RESULT_BLOB", f"sandboxes/{tenant_id}/{run_id}.json").strip()

    started_at = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    clone_log = ""
    exit_code = 0
    stdout = ""
    stderr = ""

    with tempfile.TemporaryDirectory(prefix="reef-sandbox-") as workdir:
        cwd = workdir
        if repo_url:
            clone_proc = subprocess.run(
                ["git", "clone", "--depth", "1", "--branch", git_ref, repo_url, os.path.join(workdir, "repo")],
                capture_output=True,
                text=True,
                timeout=90,
            )
            clone_log = (clone_proc.stdout + "\n" + clone_proc.stderr).strip()
            if clone_proc.returncode != 0:
                exit_code = clone_proc.returncode
                stderr = f"git clone failed:\n{clone_log}"
            else:
                cwd = os.path.join(workdir, "repo")

        if exit_code == 0:
            try:
                proc = subprocess.run(
                    ["/bin/sh", "-lc", cmd],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                )
                exit_code = proc.returncode
                stdout = proc.stdout[-16000:]
                stderr = proc.stderr[-16000:]
            except subprocess.TimeoutExpired as exc:
                exit_code = 124
                stdout = (exc.stdout or "")[-8000:] if isinstance(exc.stdout, str) else ""
                stderr = f"Command timed out after {timeout_s}s"

    duration_ms = int((time.monotonic() - t0) * 1000)
    artifact = {
        "run_id": run_id,
        "tenant_id": tenant_id,
        "repo_url": repo_url or None,
        "git_ref": git_ref if repo_url else None,
        "command": cmd,
        "status": "passed" if exit_code == 0 else "failed",
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "started_at": started_at,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "stdout": stdout,
        "stderr": stderr,
        "clone_log": clone_log[:2000] if clone_log else None,
    }
    _upload_result(bucket_name, result_blob, artifact)
    print(json.dumps({"run_id": run_id, "status": artifact["status"], "exit_code": exit_code, "duration_ms": duration_ms}))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
