"""Sandboxed execution of student programs against the teacher's tests.

The trusted side keeps the expected results: the student's program only receives the test *calls* (inputs), runs
them, and returns what it produced; the comparison happens here. A program cannot pass hidden tests by printing
"passed", and cannot read the expected values.

Runners:
* ``local`` (development only; production refuses it): a child Python process in isolated mode with CPU, memory,
  file-size, open-file and process limits, an empty environment and a throwaway working directory.
* ``ecs`` (production): a one-shot Fargate task in a security group with no internet egress and no secrets; its
  trusted wrapper (``eduflow-sandbox``) fetches the input from S3, runs the same child with the same limits and an
  empty environment (so the program cannot reach the task's credentials), and writes the outputs back to S3.
* ``off``: programming questions go to the teacher.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

HARNESS = r'''
import json, sys
data = json.loads(sys.stdin.read())
ns = {"__name__": "student"}
out = {"loaded": True, "results": []}
try:
    exec(compile(data["code"], "student.py", "exec"), ns)
except BaseException as e:
    out = {"loaded": False, "error": f"{type(e).__name__}: {e}"[:300], "results": []}
if out["loaded"]:
    for call in data["calls"]:
        try:
            value = eval(compile(call, "test", "eval"), ns)
            out["results"].append({"ok": True, "repr": repr(value)[:2000]})
        except BaseException as e:
            out["results"].append({"ok": False, "error": f"{type(e).__name__}: {e}"[:300]})
sys.__stdout__.write("\n@@EDUFLOW@@" + json.dumps(out))
'''


@dataclass
class TestResult:
    call: str
    passed: bool
    detail: str


@dataclass
class RunResult:
    status: str  # ok, error, timeout, unavailable, pending
    tests: list[TestResult]
    message: str = ""

    @property
    def passed(self) -> int:
        return sum(t.passed for t in self.tests)


def _limits(cpu_seconds: int, memory_mb: int):  # pragma: no cover - runs in the child
    def apply():
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
        resource.setrlimit(resource.RLIMIT_AS, (memory_mb * 1024 * 1024, memory_mb * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (16, 16))
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0)) if os.getuid() != 0 else None
        os.setsid()

    return apply


def execute(code: str, calls: list[str], timeout: int = 5, memory_mb: int = 256) -> dict:
    """Run the child process with limits. Used by the local runner and by the ECS task's wrapper."""
    with tempfile.TemporaryDirectory(prefix="eduflow-sbx-") as tmp:
        harness = Path(tmp) / "harness.py"
        harness.write_text(HARNESS)
        try:
            proc = subprocess.run([sys.executable, "-I", "-S", str(harness)], input=json.dumps({"code": code, "calls": calls}),
                                  capture_output=True, text=True, timeout=timeout, cwd=tmp, env={},
                                  preexec_fn=_limits(timeout, memory_mb))
        except subprocess.TimeoutExpired:
            return {"status": "timeout"}
    marker = proc.stdout.rfind("\n@@EDUFLOW@@")
    if marker < 0 and proc.returncode in (-24, -9, 152, 137):  # SIGXCPU / SIGKILL: CPU or memory limit
        return {"status": "timeout", "message": "the program used too much time or memory"}
    if marker < 0:
        return {"status": "error", "message": (proc.stderr or "no output")[-300:]}
    try:
        return {"status": "ok", **json.loads(proc.stdout[marker + len("\n@@EDUFLOW@@"):])}
    except json.JSONDecodeError:
        return {"status": "error", "message": "unreadable output"}


def _value(text: str):
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return text


def _expected(expected):
    """Teachers write expected values as Python literals ("5", "[1, 2]", "'hi'") or plain text ("hi")."""
    return _value(expected) if isinstance(expected, str) else expected


def compare(tests: list[dict], raw: dict) -> RunResult:
    """Score the child's outputs against the expected values (kept on the trusted side)."""
    if raw.get("status") != "ok":
        return RunResult(raw.get("status", "error"), [TestResult(t["call"], False, raw.get("status", "error")) for t in tests],
                         raw.get("message", ""))
    if not raw.get("loaded"):
        return RunResult("error", [TestResult(t["call"], False, "program did not run") for t in tests], raw.get("error", ""))
    out = []
    for t, r in zip(tests, raw.get("results", []), strict=False):
        if not r.get("ok"):
            out.append(TestResult(t["call"], False, r.get("error", "error")))
            continue
        passed = _value(r["repr"]) == _expected(t["expected"])
        out.append(TestResult(t["call"], passed, "passed" if passed else f"returned {r['repr'][:80]}"))
    out += [TestResult(t["call"], False, "not run") for t in tests[len(out):]]
    return RunResult("ok", out)


class LocalRunner:
    name = "local"

    def __init__(self, timeout: int, memory_mb: int):
        self.timeout, self.memory_mb = timeout, memory_mb

    def run(self, run_id: str, code: str, tests: list[dict]) -> RunResult:
        return compare(tests, execute(code, [t["call"] for t in tests], self.timeout, self.memory_mb))


class OffRunner:
    name = "off"

    def run(self, run_id, code, tests):
        return RunResult("unavailable", [], "code execution is turned off; the teacher grades this question")


class EcsRunner:
    """Start the isolated task once per run and collect its output on a later attempt (the job reschedules)."""

    name = "ecs"

    def __init__(self, settings, ecs=None, s3=None):
        import boto3

        self.s = settings
        self.ecs = ecs or boto3.client("ecs", region_name=settings.aws_region)
        self.s3 = s3 or boto3.client("s3", region_name=settings.aws_region)

    def run(self, run_id, code, tests):
        out_key, in_key = f"sandbox/out/{run_id}.json", f"sandbox/in/{run_id}.json"
        try:
            body = self.s3.get_object(Bucket=self.s.s3_bucket, Key=out_key)["Body"].read()
            return compare(tests, json.loads(body))
        except self.s3.exceptions.NoSuchKey:
            pass
        try:
            self.s3.head_object(Bucket=self.s.s3_bucket, Key=in_key)
            return RunResult("pending", [], "running")
        except Exception:  # noqa: BLE001, S110 - not started yet
            pass
        self.s3.put_object(Bucket=self.s.s3_bucket, Key=in_key, ServerSideEncryption="aws:kms", SSEKMSKeyId=self.s.s3_kms_key_id,
                           Body=json.dumps({"code": code, "calls": [t["call"] for t in tests]}).encode())
        self.ecs.run_task(cluster=self.s.sandbox_cluster, taskDefinition=self.s.sandbox_task_definition, launchType="FARGATE",
                          networkConfiguration={"awsvpcConfiguration": {"subnets": self.s.sandbox_subnets.split(","),
                                                                        "securityGroups": [self.s.sandbox_security_group],
                                                                        "assignPublicIp": "DISABLED"}},
                          overrides={"containerOverrides": [{"name": "sandbox", "environment": [
                              {"name": "EDUFLOW_SANDBOX_RUN_ID", "value": run_id}]}]})
        return RunResult("pending", [], "started")
