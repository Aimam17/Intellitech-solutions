"""The agent-check harness (build plan phase 0): it must pass on the current code and catch real problems."""

import logging
import os

import pytest

from recruitops import agentcheck


@pytest.fixture
def isolated_env():
    saved = os.environ.copy()
    yield
    os.environ.clear()
    os.environ.update(saved)
    from recruitops.config import get_settings

    get_settings.cache_clear()


def test_every_built_agent_passes(tmp_path, isolated_env):
    report = agentcheck.run(out_dir=str(tmp_path))
    statuses = {a["agent"]: a["status"] for a in report["agents"]}
    assert report["walk_errors"] == [] and report["log_lines_checked"] > 0
    assert {a for a, s in statuses.items() if s == "failed"} == set()
    assert {a for a, s in statuses.items() if s == "not built yet"} == set()  # all 15 agents built
    assert len(statuses) == 15 and set(statuses.values()) == {"passed"}
    discovery = next(a for a in report["agents"] if a["agent"] == "discovery")
    assert any(c["name"].startswith("refused for a Starter agency") and c["ok"] for c in discovery["checks"])
    assert (tmp_path / "agent-check.md").read_text().startswith("# Agent check (fake model)")


def test_a_name_in_the_logs_fails_the_check(tmp_path, isolated_env, monkeypatch):
    from recruitops.agents import base

    original = base.AgentContext.candidate

    def leaky(self, cid=None):
        c = original(self, cid)
        if c is not None:
            logging.getLogger("recruitops.agents").warning("working on %s", c.email)  # the mistake we must catch
        return c

    monkeypatch.setattr(base.AgentContext, "candidate", leaky)
    report = agentcheck.run(["qualification"], out_dir=None)
    qual = report["agents"][0]
    assert qual["status"] == "failed"
    assert any(c["name"] == "no names or email addresses in logs" and not c["ok"] for c in qual["checks"])


def test_signoff_needs_a_live_pass_and_a_name(tmp_path):
    import json

    log = tmp_path / "log.md"
    report = {"model": "fake", "generated_at": "2027-01-04T10:00:00Z",
              "agents": [{"agent": "intake", "status": "passed"}, {"agent": "brief", "status": "failed"}]}
    path = tmp_path / "agent-check.json"
    path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="--live"):
        agentcheck.signoff(str(path), ["intake"], "Dana Lee", log=log)
    path.write_text(json.dumps({**report, "model": "live"}))
    with pytest.raises(ValueError, match="brief"):
        agentcheck.signoff(str(path), ["intake", "brief"], "Dana Lee", log=log)
    with pytest.raises(ValueError, match="--by"):
        agentcheck.signoff(str(path), ["intake"], " ", log=log)
    rows = agentcheck.signoff(str(path), ["intake"], "Dana Lee", "read all outputs | fine", log=log)
    assert len(rows) == 1 and "| intake | Dana Lee |" in rows[0] and "read all outputs / fine" in rows[0]
    assert agentcheck.verified(log) == {"intake"}
