"""Integrations against mocked versions of each service's real API."""

import json
from urllib.parse import parse_qs

import httpx
import pytest

from clipflow.engines.clipping_adapter import OpenShortsEngine
from clipflow.integrations import instagram, tiktok
from clipflow.integrations.publishers import AmbiguousResponse, UploadRequest


def test_openshorts_adapter_follows_its_upload_process_status_flow(tmp_path):
    video = tmp_path / "licensed.mp4"
    video.write_bytes(b"\x00" * 1000)
    calls, polls = [], {"n": 0}

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path))
        if req.url.path == "/api/uploads":
            assert json.loads(req.content)["filename"] == "licensed.mp4"
            return httpx.Response(200, json={"upload_id": "u1", "upload_url": "http://os:8000/api/uploads/u1", "method": "PUT"})
        if req.url.path == "/api/uploads/u1":
            assert req.method == "PUT" and len(req.content) == 1000
            return httpx.Response(200, json={"upload_id": "u1", "bytes": 1000})
        if req.url.path == "/api/process":
            body = json.loads(req.content)
            assert body["upload_id"] == "u1" and body["acknowledged"] is True and req.headers["X-Gemini-Key"] == "g"
            return httpx.Response(200, json={"job_id": "j1", "status": "queued"})
        if req.url.path == "/api/status/j1":
            polls["n"] += 1
            if polls["n"] < 2:
                return httpx.Response(200, json={"status": "processing", "logs": []})
            return httpx.Response(200, json={"status": "completed", "result": {"clips": [
                {"start": 12.3, "end": 37.9, "video_url": "/videos/j1/a.mp4"}, {"start": 80, "end": 110}]}})
        return httpx.Response(404)

    eng = OpenShortsEngine("http://os:8000", gemini_key="g", poll_s=0, http=httpx.Client(transport=httpx.MockTransport(handler)))
    out = eng.propose(str(video), [], 200)
    assert [(i.start, i.end) for i in out] == [(12.3, 37.9), (80.0, 110.0)] and out[0].confidence > out[1].confidence
    assert calls[:3] == [("POST", "/api/uploads"), ("PUT", "/api/uploads/u1"), ("POST", "/api/process")]


def _graph(status_seq, published=None):
    state = {"status": list(status_seq), "posted": []}

    def handler(req: httpx.Request):
        path = req.url.path.split("/v26.0/")[1]
        if req.method == "POST" and path == "17841/media":
            form = parse_qs(req.content.decode())
            assert form["media_type"] == ["REELS"] and form["video_url"][0].startswith("https://")
            return httpx.Response(200, json={"id": "c1"})
        if req.method == "GET" and path == "c1":
            return httpx.Response(200, json={"status_code": state["status"].pop(0) if len(state["status"]) > 1 else state["status"][0]})
        if req.method == "POST" and path == "17841/media_publish":
            state["posted"].append(parse_qs(req.content.decode())["creation_id"][0])
            return httpx.Response(200, json={"id": "m1"})
        if req.method == "GET" and path == "m1":
            return httpx.Response(200, json={"permalink": "https://www.instagram.com/reel/abc/"})
        if req.method == "GET" and path == "17841/media":
            return httpx.Response(200, json={"data": published or []})
        return httpx.Response(404)

    pub = instagram.InstagramPublisher("17841", "tok", http=httpx.Client(transport=httpx.MockTransport(handler)), poll_s=0)
    return pub, state


REQ = UploadRequest(reference="cf-1", path="/x.mp4", title="Creator: big moment", description="Creator: big moment\n\n#ad",
                    media_url="https://r2.example/out/x.mp4?sig=1")


def test_instagram_reels_flow():
    pub, state = _graph(["IN_PROGRESS", "IN_PROGRESS", "FINISHED"])
    progress = {}
    res = pub.upload(REQ, progress)
    assert progress == {"container_id": "c1"} and state["posted"] == ["c1"]
    assert res.platform_id == "m1" and res.url == "https://www.instagram.com/reel/abc/"
    with pytest.raises(RuntimeError, match="public media URL"):
        pub.upload(UploadRequest(reference="r", path="/x", title="t", description="d"))


def test_instagram_reconcile_after_lost_reply():
    pub, state = _graph(["FINISHED"])
    assert pub.reconcile("cf-1", {"container_id": "c1"}, REQ).platform_id == "m1"   # ready: publish now
    pub2, _ = _graph(["PUBLISHED"], published=[{"id": "m9", "permalink": "https://ig/p/9", "caption": "Creator: big moment ..."}])
    assert pub2.reconcile("cf-1", {"container_id": "c1"}, REQ).platform_id == "m9"   # already live: found, not reposted
    pub3, _ = _graph(["ERROR"])
    with pytest.raises(RuntimeError, match="ERROR"):
        pub3.upload(REQ, {"container_id": "c1"})


def test_instagram_timeout_is_ambiguous():
    def handler(req):
        raise httpx.ReadTimeout("slow")

    pub = instagram.InstagramPublisher("17841", "tok", http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(AmbiguousResponse):
        pub.upload(REQ, {})


def test_tiktok_export_package_carries_disclosure():
    pkg = tiktok.export_package(storage_key="out/a.mp4", title="Big moment", description="desc", hashtags=["#a"],
                                disclosure="#ad Paid clip", duration_s=31)
    assert pkg.caption.startswith("#ad Paid clip Big moment")
    assert any("disclosure" in n for n in pkg.notes) and any("Creator Rewards" in n for n in pkg.notes)
