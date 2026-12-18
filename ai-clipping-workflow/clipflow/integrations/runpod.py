"""RunPod REST API v2 (v1 was retired on 1 December 2026): start and stop one pre-created GPU pod.

The pod runs the clipflow image with ``python -m clipflow.gpu_agent`` and pulls work from the control plane.
Stopping a pod releases the GPU; only its volume disk is billed while stopped.
"""

from __future__ import annotations

from datetime import datetime

import httpx


class RunPodClient:
    def __init__(self, api_key: str, base_url: str = "https://api.runpod.io/v2", http: httpx.Client | None = None):
        self.base = base_url.rstrip("/")
        self.http = http or httpx.Client(timeout=30)
        self.headers = {"Authorization": f"Bearer {api_key}"}

    def get_pod(self, pod_id: str) -> dict:
        r = self.http.get(f"{self.base}/pods/{pod_id}", headers=self.headers)
        r.raise_for_status()
        return r.json()

    def action(self, pod_id: str, action: str, stop_at: datetime | None = None) -> dict:
        body: dict = {"action": action}
        if stop_at is not None and action == "start":  # hard stop as a safety net against runaway cost
            body["stopAt"] = stop_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        r = self.http.post(f"{self.base}/pods/{pod_id}/action", json=body, headers=self.headers)
        if r.status_code == 409:  # not valid for the pod's current status (e.g. already starting)
            return {"status": "conflict", "detail": r.text}
        r.raise_for_status()
        return r.json() if r.content else {}
