"""HTTPS endpoints for GPU agents (bearer-token auth). Exposed publicly via Caddy so a rented pod can reach them.

Agents get only what one task needs: a source download, upload targets for its outputs, and a place to post
the result. With S3/R2 storage these are short-lived presigned URLs; with local storage the files stream
through these endpoints.
"""

from __future__ import annotations

import tempfile
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from clipflow.integrations.storage import storage_for
from clipflow.shared import audit, gpu
from clipflow.shared.config import get_settings
from clipflow.shared.database import get_session
from clipflow.shared.models import GpuTask, utcnow
from clipflow.shared.security import require_gpu_agent

router = APIRouter(prefix="/internal/gpu", dependencies=[Depends(require_gpu_agent)], include_in_schema=False)
UPLOAD_NAMES = {"out": "out_key", "ass": "ass_key"}


class ClaimIn(BaseModel):
    agent_id: str
    kinds: list[str] = ["render", "transcribe"]


class HeartbeatIn(BaseModel):
    agent_id: str


class CompleteIn(BaseModel):
    agent_id: str
    result: dict


class FailIn(BaseModel):
    agent_id: str
    error: str


def _task(s: Session, task_id: str, agent_id: str | None = None) -> GpuTask:
    t = s.get(GpuTask, task_id)
    if t is None:
        raise HTTPException(404, "task not found")
    if agent_id is not None and (t.status != "claimed" or t.agent_id != agent_id):
        raise HTTPException(409, "task is not claimed by this agent")
    return t


@router.post("/claim")
def claim(body: ClaimIn, request: Request, s: Session = Depends(get_session)):
    settings = get_settings()
    t = gpu.claim(s, body.agent_id, body.kinds, settings.gpu_task_lease_s)
    if t is None:
        return Response(status_code=204)
    st = storage_for(settings)
    base = str(request.base_url).rstrip("/")
    src = st.presigned_get(t.inputs["source_key"]) or f"{base}/internal/gpu/tasks/{t.id}/source"
    uploads = {}
    for name, key_field in UPLOAD_NAMES.items():
        if key_field in t.inputs:
            uploads[name] = st.presigned_put(t.inputs[key_field]) or f"{base}/internal/gpu/tasks/{t.id}/files/{name}"
    audit.record(s, f"agent:{body.agent_id}", "gpu.task_claimed", "gpu_task", t.id, kind=t.kind, attempt=t.attempts)
    return {"id": t.id, "kind": t.kind, "inputs": t.inputs, "source_url": src, "upload_urls": uploads,
            "lease_s": settings.gpu_task_lease_s, "presigned": st.presigned_get("x") is not None}


@router.get("/tasks/{task_id}/source")
def source(task_id: str, s: Session = Depends(get_session)):
    t = _task(s, task_id)
    if t.status != "claimed":
        raise HTTPException(409, "task is not claimed")
    return FileResponse(storage_for(get_settings()).local_path(t.inputs["source_key"]))


@router.put("/tasks/{task_id}/files/{name}")
async def upload(task_id: str, name: str, request: Request, s: Session = Depends(get_session)):
    t = _task(s, task_id)
    if t.status != "claimed" or name not in UPLOAD_NAMES or UPLOAD_NAMES[name] not in t.inputs:
        raise HTTPException(409, "unexpected upload")
    with tempfile.NamedTemporaryFile(delete=False) as tmp:
        async for chunk in request.stream():
            tmp.write(chunk)
        path = tmp.name
    try:
        storage_for(get_settings()).put_file(t.inputs[UPLOAD_NAMES[name]], path)
    finally:
        Path(path).unlink(missing_ok=True)
    return {"ok": True}


@router.post("/tasks/{task_id}/heartbeat")
def heartbeat(task_id: str, body: HeartbeatIn, s: Session = Depends(get_session)):
    t = _task(s, task_id, body.agent_id)
    t.lease_until = utcnow() + timedelta(seconds=get_settings().gpu_task_lease_s)
    return {"lease_until": t.lease_until.isoformat()}


@router.post("/tasks/{task_id}/complete")
def complete(task_id: str, body: CompleteIn, s: Session = Depends(get_session)):
    t = _task(s, task_id, body.agent_id)
    if t.kind == "render":
        missing = {"qc", "info", "sha256", "phash"} - set(body.result)
        if missing:
            raise HTTPException(422, f"result missing {sorted(missing)}")
    t.status, t.result, t.error = "done", body.result, None
    audit.record(s, f"agent:{body.agent_id}", "gpu.task_done", "gpu_task", t.id, kind=t.kind)
    return {"ok": True}


@router.post("/tasks/{task_id}/fail")
def fail(task_id: str, body: FailIn, s: Session = Depends(get_session)):
    t = _task(s, task_id, body.agent_id)
    t.status, t.error = "failed", body.error[:2000]
    audit.record(s, f"agent:{body.agent_id}", "gpu.task_failed", "gpu_task", t.id, error=t.error)
    return {"ok": True}

