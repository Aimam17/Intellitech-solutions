"""Production (GPU) worker: agent round trip over HTTPS, auth, lease recovery, RunPod autoscaling and cost."""

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from clipflow.gpu_agent import Agent
from clipflow.shared.config import get_settings
from clipflow.shared.database import session_scope
from clipflow.shared.models import GpuSession, GpuTask, JobExecution, OperationalCost, utcnow
from clipflow.shared.queue import dispatch, drain
from tests.conftest import ingest, setup_world


def _gpu_env(monkeypatch, backend="agent"):
    monkeypatch.setenv("CLIPFLOW_GPU_BACKEND", backend)
    monkeypatch.setenv("CLIPFLOW_GPU_AGENT_TOKEN", "agent-token")
    get_settings.cache_clear()


def _wake_waiting():
    with session_scope() as s:
        for j in s.scalars(select(JobExecution).where(JobExecution.status == "pending")):
            j.next_run_at = utcnow()


def test_agent_renders_over_https(client, source_video, monkeypatch):
    _gpu_env(monkeypatch)
    w = setup_world(client, campaign=False)
    ingest(client, w, source_video)
    drain(force_due=True)
    with session_scope() as s:
        task = s.scalar(select(GpuTask))
        assert task.kind == "render" and task.status == "pending"
    assert client.get("/api/clips").json() == []                     # nothing rendered by the control plane

    assert client.post("/internal/gpu/claim", json={"agent_id": "x"}).status_code == 401
    agent = Agent("http://testserver", "agent-token", agent_id="gpu-1", http=client, encoder="libx264")
    assert agent.run_once() is True
    assert agent.run_once() is False                                  # queue empty
    _wake_waiting()
    drain(force_due=True)
    clips = client.get("/api/clips").json()
    assert len(clips) == 1 and clips[0]["qc"]["passed"] and clips[0]["qc"]["width"] == 1080
    assert client.get(f"/api/clips/{clips[0]['id']}/video").status_code == 200   # agent upload landed in storage


def test_expired_lease_is_requeued(client, source_video, monkeypatch):
    _gpu_env(monkeypatch)
    w = setup_world(client, campaign=False)
    ingest(client, w, source_video)
    drain(force_due=True)
    r = client.post("/internal/gpu/claim", json={"agent_id": "dead-agent"}, headers={"Authorization": "Bearer agent-token"})
    assert r.status_code == 200
    with session_scope() as s:
        s.scalar(select(GpuTask)).lease_until = utcnow() - timedelta(seconds=1)
    _wake_waiting()
    drain()
    with session_scope() as s:
        t = s.scalar(select(GpuTask))
        assert t.status == "pending" and "lease expired" in t.error


class FakeRunPod:
    def __init__(self, *a, **k):
        pass

    state = {"status": "EXITED", "cost": 0.44, "actions": []}

    def get_pod(self, pod_id):
        return {"id": pod_id, "status": self.state["status"], "cost": self.state["cost"]}

    def action(self, pod_id, action, stop_at=None):
        self.state["actions"].append(action)
        self.state["status"] = {"start": "RUNNING", "stop": "EXITED"}[action]
        return {}


def test_runpod_autoscale_starts_stops_and_costs(monkeypatch):
    _gpu_env(monkeypatch, "runpod")
    monkeypatch.setenv("CLIPFLOW_RUNPOD_API_KEY", "k")
    monkeypatch.setenv("CLIPFLOW_RUNPOD_POD_ID", "pod-1")
    get_settings.cache_clear()
    FakeRunPod.state.update(status="EXITED", actions=[])
    monkeypatch.setattr("clipflow.integrations.runpod.RunPodClient", FakeRunPod)

    def tick(key):
        with session_scope() as s:
            dispatch(s, "master.gpu_autoscale", {}, key=key)
        drain()
        with session_scope() as s:
            return s.scalar(select(JobExecution).where(JobExecution.idempotency_key == key)).result

    assert tick("t0")["action"] == "none"                                       # nothing waiting: stays off
    with session_scope() as s:
        j = dispatch(s, "master.budget_check", {}, key="dummy")
        s.flush()
        s.add(GpuTask(kind="render", job_id=j.id, inputs={"source_key": "raw/x.mp4"}))
    assert tick("t1")["action"] == "start" and FakeRunPod.state["actions"] == ["start"]
    with session_scope() as s:
        s.scalar(select(GpuTask)).status = "done"
        s.scalar(select(GpuTask)).updated_at = utcnow() - timedelta(minutes=30)
        s.scalar(select(GpuSession)).started_at = utcnow() - timedelta(hours=2)
    assert tick("t2")["action"] == "stop" and FakeRunPod.state["actions"] == ["start", "stop"]
    with session_scope() as s:
        sess = s.scalar(select(GpuSession))
        assert sess.stopped_at and Decimal("0.87") <= sess.cost_usd <= Decimal("0.89")   # ~2h x $0.44
        assert s.scalar(select(OperationalCost).where(OperationalCost.category == "gpu")).amount == sess.cost_usd
