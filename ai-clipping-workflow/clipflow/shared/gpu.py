"""GPU task coordination: jobs hand heavy work to the production (GPU) worker and wait for the result."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from clipflow.shared.models import GpuTask, utcnow
from clipflow.shared.queue import JobContext, PermanentError, Reschedule

MAX_TASK_ATTEMPTS = 3
POLL_S = 10


def await_task(ctx: JobContext, kind: str, inputs: dict) -> dict:
    """Return the task result, creating the task on first call. Raises Reschedule while the GPU works."""
    key = f"gpu_task_{kind}"
    tid = (ctx.payload or {}).get(key)
    if not tid:
        task = GpuTask(kind=kind, job_id=ctx.job.id, inputs=inputs)
        ctx.session.add(task)
        ctx.session.flush()
        ctx.job.payload = {**(ctx.job.payload or {}), key: task.id}  # reassign so the JSON change is saved
        ctx.audit("gpu.task_queued", "gpu_task", task.id, kind=kind)
        raise Reschedule(POLL_S, f"waiting for GPU worker ({kind})", keep_changes=True)
    task = ctx.session.get(GpuTask, tid)
    if task.status == "done":
        return task.result or {}
    if task.status == "failed":
        if task.attempts >= MAX_TASK_ATTEMPTS:
            raise PermanentError(f"GPU {kind} failed {task.attempts} times: {task.error}")
        task.status = "pending"
    if task.status == "claimed" and task.lease_until and task.lease_until < utcnow():
        task.status, task.error = "pending", "lease expired (agent stopped or lost)"
    raise Reschedule(POLL_S, f"waiting for GPU worker ({kind}, {task.status})", keep_changes=True)


def claim(session: Session, agent_id: str, kinds: list[str], lease_s: int) -> GpuTask | None:
    stmt = select(GpuTask).where(GpuTask.status == "pending", GpuTask.kind.in_(kinds)).order_by(GpuTask.created_at).limit(1)
    if session.bind is not None and session.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    task = session.scalar(stmt)
    if task is None:
        return None
    task.status, task.agent_id = "claimed", agent_id
    task.attempts += 1
    task.lease_until = utcnow() + timedelta(seconds=lease_s)
    return task


def outstanding(session: Session) -> int:
    return len(session.scalars(select(GpuTask.id).where(GpuTask.status.in_(["pending", "claimed"]))).all())


def last_activity(session: Session):
    return session.scalar(select(GpuTask.updated_at).order_by(GpuTask.updated_at.desc()).limit(1))
