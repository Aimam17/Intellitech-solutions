"""Smoke test a deployed clipflow instance end to end, up to the human review queue.

    python scripts/smoke_test.py --api http://127.0.0.1:8000 --key $CLIPFLOW_API_KEY

Uses a generated test video (no third-party footage) and a dedicated "smoke" brand, creator and license
tagged ``smoketest``, so it never touches real brands. It checks readiness, ingestion, detection, rendering
(on whichever production worker is configured) and the review queue, then rejects the clip and deactivates
the smoke brand. Nothing is published.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from datetime import date, timedelta

import httpx

TRANSCRIPT = [
    {"start": 0, "end": 8, "text": "smoke test: walking down to the pier"},
    {"start": 8, "end": 14, "text": "he says he can jump the railing"},
    {"start": 14, "end": 19, "text": "no way he actually did it [laughter]"},
    {"start": 19, "end": 30, "text": "okay that was the smoke test, carry on"},
]


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--api", default="http://127.0.0.1:8000")
    p.add_argument("--key", default=None)
    p.add_argument("--timeout", type=int, default=900, help="seconds to wait for a rendered clip")
    a = p.parse_args()
    h = {"X-API-Key": a.key} if a.key else {}
    c = httpx.Client(base_url=a.api, headers=h, timeout=120)

    def step(name, ok, detail=""):
        print(f"[{'ok' if ok else 'FAIL'}] {name} {detail}")
        if not ok:
            sys.exit(1)

    r = c.get("/ready")
    step("ready", r.status_code == 200, json.dumps(r.json().get("checks", {})))
    step("metrics", c.get("/metrics").status_code == 200)

    brands = {b["slug"]: b for b in c.get("/api/brands").json()}
    brand = brands.get("smoke-test") or c.post("/api/brands", json={"name": "Smoke test", "slug": "smoke-test",
                                                                    "tags": ["smoketest"], "active": True}).json()
    c.patch(f"/api/brands/{brand['id']}", params={"active": True})
    creator = next((x for x in c.get("/api/creators").json() if x["name"] == "clipflow smoke test"), None) or \
        c.post("/api/creators", json={"name": "clipflow smoke test", "tags": ["smoketest"]}).json()
    right = c.post("/api/rights", json={
        "creator_id": creator["id"], "platforms": ["youtube"], "commercial_use": False, "campaign_use": False,
        "starts_on": str(date.today() - timedelta(days=1)), "expires_on": str(date.today() + timedelta(days=1)),
        "evidence_ref": "smoke-test: generated footage, no third-party rights", "recorded_by": "smoke-test"}).json()

    with tempfile.TemporaryDirectory() as tmp:
        src = f"{tmp}/smoke.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        f"testsrc2=size=1280x720:rate=30:duration=30,drawtext=text='smoke {time.time():.0f}':fontsize=48:x=40:y=40",
                        "-f", "lavfi", "-i", "sine=frequency=330:duration=30,volume='if(between(t,14,19),1.0,0.04)':eval=frame",
                        "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", src], check=True)
        with open(src, "rb") as fh:
            r = c.post("/api/sources", data={"creator_id": creator["id"], "right_id": right["id"], "title": "smoke",
                                             "tags": json.dumps(["smoketest"]), "transcript": json.dumps(TRANSCRIPT)},
                       files={"file": ("smoke.mp4", fh, "video/mp4")})
    step("ingest", r.status_code == 202, r.text[:200])

    deadline, clip = time.time() + a.timeout, None
    while time.time() < deadline and clip is None:
        for cl in c.get("/api/clips").json():
            if cl["creator"] == "clipflow smoke test":
                clip = cl
        time.sleep(5)
    step("detect + render + QC", clip is not None and clip["qc"]["passed"],
         f"{clip['duration_s']}s, {clip['qc'].get('lufs')} LUFS, tracking={clip['qc']['render'].get('tracking')}" if clip else "timed out")
    step("video downloadable", c.get(f"/api/clips/{clip['id']}/video").status_code == 200)

    r = c.post(f"/api/clips/{clip['id']}/review", json={"reviewer": "smoke-test", "approve": False, "notes": "smoke test"})
    step("review queue (rejected, nothing published)", r.status_code == 200)
    c.post(f"/api/rights/{right['id']}/dispute", json={"by": "smoke-test", "claim": "smoke test cleanup"})
    c.patch(f"/api/brands/{brand['id']}", params={"active": False})
    print("smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
