"""Instagram Reels through the Instagram Graph API (content publishing).

Flow: create a REELS container from a public video URL (a short-lived presigned R2/S3 link), wait until the
container's status_code is FINISHED, publish it, then read the permalink. Requires an Instagram professional
account, the ``instagram_business_content_publish`` permission and verified Meta app access; until then the
account stays on the manual queue (policies/platforms.yaml).
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx

from clipflow.integrations.publishers import AmbiguousResponse, Publisher, UploadRequest, UploadResult


class InstagramPublisher(Publisher):
    platform = "instagram"

    def __init__(self, ig_user_id: str, access_token: str, version: str = "v26.0", http: httpx.Client | None = None,
                 poll_s: float = 5.0, max_wait_s: float = 600.0):
        self.user, self.base = ig_user_id, f"https://graph.facebook.com/{version}"
        self.http = http or httpx.Client(timeout=60)
        self.headers = {"Authorization": f"Bearer {access_token}"}
        self.poll_s, self.max_wait_s = poll_s, max_wait_s

    @classmethod
    def from_token_file(cls, path: str, version: str) -> InstagramPublisher:
        d = json.loads(Path(path).read_text())
        return cls(d["ig_user_id"], d["access_token"], version)

    def _post(self, path: str, data: dict) -> dict:
        try:
            r = self.http.post(f"{self.base}/{path}", data=data, headers=self.headers)
        except (httpx.TimeoutException, httpx.NetworkError) as e:
            raise AmbiguousResponse(str(e)) from e
        if r.status_code >= 500:
            raise AmbiguousResponse(f"HTTP {r.status_code}")
        r.raise_for_status()
        return r.json()

    def _get(self, path: str, fields: str) -> dict:
        r = self.http.get(f"{self.base}/{path}", params={"fields": fields}, headers=self.headers)
        r.raise_for_status()
        return r.json()

    def _wait_finished(self, container_id: str) -> None:
        waited = 0.0
        while True:
            status = self._get(container_id, "status_code").get("status_code")
            if status == "FINISHED":
                return
            if status in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Instagram container {container_id} is {status}")
            if waited >= self.max_wait_s:
                raise AmbiguousResponse(f"container {container_id} still {status} after {waited:.0f}s")
            time.sleep(self.poll_s)
            waited += self.poll_s

    def _publish(self, container_id: str) -> UploadResult:
        media_id = self._post(f"{self.user}/media_publish", {"creation_id": container_id})["id"]
        link = self._get(media_id, "permalink").get("permalink") or f"https://www.instagram.com/reel/{media_id}"
        return UploadResult(media_id, link)

    def upload(self, req: UploadRequest, progress: dict | None = None) -> UploadResult:
        if not req.media_url:
            raise RuntimeError("Instagram publishing needs a public media URL: use S3/R2 storage (presigned links)")
        progress = progress if progress is not None else {}
        if not progress.get("container_id"):
            caption = req.description if req.title in req.description else f"{req.title}\n\n{req.description}"
            c = self._post(f"{self.user}/media", {"media_type": "REELS", "video_url": req.media_url,
                                                  "caption": caption[:2200], "share_to_feed": "true"})
            progress["container_id"] = c["id"]
        self._wait_finished(progress["container_id"])
        return self._publish(progress["container_id"])

    def reconcile(self, reference, progress, req=None):
        """Resume from the saved container: publish it if it is ready, or report it already published."""
        cid = (progress or {}).get("container_id")
        if not cid:
            return None
        status = self._get(cid, "status_code").get("status_code")
        if status == "FINISHED":
            return self._publish(cid)
        if status == "PUBLISHED":
            # The publish call went through but the reply was lost: find the post by its caption.
            caption_start = ((req.title if req else "") or "")[:60]
            for m in self._get(f"{self.user}/media", "id,permalink,caption").get("data", [])[:10]:
                if caption_start and (m.get("caption") or "").startswith(caption_start):
                    return UploadResult(m["id"], m.get("permalink") or "")
        return None

    def find_by_reference(self, reference):
        return None  # Instagram has no tags to search; reconcile() uses the saved container instead

    def is_live(self, platform_id):
        return bool(self._get(platform_id, "id").get("id"))

    def metrics(self, platform_id):
        d = self._get(platform_id, "like_count,comments_count")
        return {"likes": d.get("like_count"), "comments": d.get("comments_count"), "views": None}


class FakeInstagram(Publisher):
    platform = "instagram"

    def __init__(self, state_file: str):
        self.path = Path(state_file)

    def _load(self):
        return json.loads(self.path.read_text()) if self.path.exists() else {"media": {}}

    def upload(self, req, progress=None):
        d = self._load()
        mid = uuid.uuid4().hex[:15]
        d["media"][mid] = {"ref": req.reference, "caption": req.description, "url": req.media_url}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(d))
        return UploadResult(mid, f"https://www.instagram.com/reel/{mid}")

    def find_by_reference(self, reference):
        for mid, m in self._load()["media"].items():
            if m["ref"] == reference:
                return UploadResult(mid, f"https://www.instagram.com/reel/{mid}")
        return None

    def is_live(self, platform_id):
        return platform_id in self._load()["media"]

    def metrics(self, platform_id):
        return {"views": None, "likes": 0, "comments": 0}
