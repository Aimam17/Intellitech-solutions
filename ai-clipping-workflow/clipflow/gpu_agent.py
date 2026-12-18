"""Production (GPU) worker agent.

Runs on a machine with a GPU — your own, or a RunPod pod the control plane starts on demand — and pulls
render/transcription work over HTTPS:

    CLIPFLOW_AGENT_API_URL=https://clips.example.com CLIPFLOW_GPU_AGENT_TOKEN=... python -m clipflow.gpu_agent

It holds no database, storage or platform credentials: only the agent token, plus per-task URLs.
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
import tempfile
import time
from pathlib import Path

import httpx

from clipflow.engines import production_task

log = logging.getLogger("clipflow.gpu_agent")


class Agent:
    def __init__(self, api_url: str, token: str, agent_id: str | None = None, http: httpx.Client | None = None,
                 encoder: str | None = None, face_model: str | None = None, whisper_model: str = "large-v3-turbo"):
        self.api = api_url.rstrip("/")
        self.http = http or httpx.Client(timeout=httpx.Timeout(60, read=600))
        self.headers = {"Authorization": f"Bearer {token}"}
        self.agent_id = agent_id or f"{socket.gethostname()}-{os.getpid()}"
        self.encoder = encoder or os.environ.get("CLIPFLOW_VIDEO_ENCODER", "h264_nvenc")
        self.face_model = face_model or os.environ.get("CLIPFLOW_MEDIAPIPE_FACE_MODEL", "/opt/models/blaze_face_short_range.tflite")
        self.whisper_model = whisper_model

    def _url(self, u: str) -> str:
        return u if u.startswith("http") else self.api + u

    def _auth(self, url: str) -> dict:
        # Our own endpoints need the token; presigned storage URLs must not receive it.
        return self.headers if url.startswith(self.api) else {}

    def run_once(self) -> bool:
        """Claim and process one task. Returns False when there was nothing to do."""
        r = self.http.post(f"{self.api}/internal/gpu/claim", json={"agent_id": self.agent_id}, headers=self.headers)
        if r.status_code == 204:
            return False
        r.raise_for_status()
        task = r.json()
        log.info("claimed %s task %s", task["kind"], task["id"])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / ("source" + Path(task["inputs"]["source_key"]).suffix)
                with self.http.stream("GET", self._url(task["source_url"]), headers=self._auth(task["source_url"])) as resp:
                    resp.raise_for_status()
                    with open(src, "wb") as fh:
                        for chunk in resp.iter_bytes():
                            fh.write(chunk)
                if task["kind"] == "render":
                    done = production_task.run_render(str(src), task["inputs"], tmp, encoder=self.encoder,
                                                      face_model=self.face_model)
                    for name, path in (("out", done["out_path"]), ("ass", done["ass_path"])):
                        url = task["upload_urls"][name]
                        with open(path, "rb") as fh:
                            self.http.put(self._url(url), content=fh.read(), headers=self._auth(url)).raise_for_status()
                    result = done["result"]
                elif task["kind"] == "transcribe":
                    result = production_task.run_transcribe(str(src), task["inputs"], self.whisper_model)
                else:
                    raise ValueError(f"unknown task kind {task['kind']}")
            self.http.post(f"{self.api}/internal/gpu/tasks/{task['id']}/complete",
                           json={"agent_id": self.agent_id, "result": result}, headers=self.headers).raise_for_status()
        except Exception as e:  # report and move on; the control plane decides whether to retry
            log.exception("task %s failed", task["id"])
            self.http.post(f"{self.api}/internal/gpu/tasks/{task['id']}/fail",
                           json={"agent_id": self.agent_id, "error": f"{type(e).__name__}: {e}"}, headers=self.headers)
        return True

    def run_forever(self, idle_sleep: float = 5.0) -> None:
        while True:
            try:
                if not self.run_once():
                    time.sleep(idle_sleep)
            except httpx.HTTPError as e:
                log.warning("control plane unreachable: %s", e)
                time.sleep(idle_sleep * 3)


def main() -> None:
    p = argparse.ArgumentParser(description="clipflow GPU agent")
    p.add_argument("--api-url", default=os.environ.get("CLIPFLOW_AGENT_API_URL"))
    p.add_argument("--token", default=os.environ.get("CLIPFLOW_GPU_AGENT_TOKEN"))
    p.add_argument("--once", action="store_true")
    a = p.parse_args()
    if not a.api_url or not a.token:
        p.error("CLIPFLOW_AGENT_API_URL and CLIPFLOW_GPU_AGENT_TOKEN are required")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    agent = Agent(a.api_url, a.token)
    agent.run_once() if a.once else agent.run_forever()


if __name__ == "__main__":
    main()
