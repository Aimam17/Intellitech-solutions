"""YouTube Shorts via the YouTube Data API v3 (OAuth), plus a file-backed stand-in for local runs.

Uploads carry the reference tag ``cf-<publication id>`` so an ambiguous response can be reconciled by looking the
upload up before retrying. Privacy defaults to private until the pilot sign-off (CLIPFLOW_YOUTUBE_PRIVACY).
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from clipflow.integrations.publishers import AmbiguousResponse, Publisher, UploadResult


class FakeYouTube(Publisher):
    """File-backed stand-in so API and worker processes share state."""

    platform = "youtube"

    def __init__(self, state_file: str):
        self.path = Path(state_file)

    def _load(self) -> dict:
        return json.loads(self.path.read_text()) if self.path.exists() else {"videos": {}}

    def _save(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(d))

    def upload(self, req, progress=None):
        d = self._load()
        vid = uuid.uuid4().hex[:11]
        d["videos"][vid] = {"ref": req.reference, "title": req.title, "description": req.description, "tags": req.tags,
                            "privacy": req.privacy,
                            "views": 0, "likes": 0, "comments": 0, "paid_promotion": req.paid_promotion}
        self._save(d)
        return UploadResult(vid, f"https://youtube.com/shorts/{vid}")

    def find_by_reference(self, reference):
        for vid, v in self._load()["videos"].items():
            if v["ref"] == reference:
                return UploadResult(vid, f"https://youtube.com/shorts/{vid}")
        return None

    def is_live(self, platform_id):
        return platform_id in self._load()["videos"]

    def metrics(self, platform_id):
        v = self._load()["videos"].get(platform_id, {})
        return {"views": v.get("views"), "likes": v.get("likes"), "comments": v.get("comments")}

    def set_views(self, platform_id: str, views: int, likes: int = 0) -> None:  # test helper
        d = self._load()
        d["videos"][platform_id].update(views=views, likes=likes)
        self._save(d)


class YouTubePublisher(Publisher):
    """YouTube Data API v3. Token file from scripts/youtube_oauth.py (scopes: upload + readonly)."""

    platform = "youtube"
    SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly"]

    def __init__(self, token_file: str):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        creds = Credentials.from_authorized_user_file(token_file, self.SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        self.yt = build("youtube", "v3", credentials=creds, cache_discovery=False)

    def upload(self, req, progress=None):
        from googleapiclient.errors import HttpError
        from googleapiclient.http import MediaFileUpload

        body = {
            "snippet": {"title": req.title[:100], "description": req.description[:4900], "tags": [*req.tags, req.reference],
                        "categoryId": "24"},
            "status": {"privacyStatus": req.privacy, "selfDeclaredMadeForKids": False},
        }
        if req.paid_promotion:
            # Disclosure is always in the description too. Confirm this field against the current API before relying on it.
            body["paidProductPlacementDetails"] = {"hasPaidProductPlacement": True}
        media = MediaFileUpload(req.path, mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        request = self.yt.videos().insert(part=",".join(body.keys()), body=body, media_body=media)
        try:
            response = None
            while response is None:
                _, response = request.next_chunk()
        except HttpError as e:
            if e.resp.status >= 500:
                raise AmbiguousResponse(str(e)) from e
            raise
        except (TimeoutError, ConnectionError) as e:
            raise AmbiguousResponse(str(e)) from e
        return UploadResult(response["id"], f"https://youtube.com/shorts/{response['id']}")

    def find_by_reference(self, reference):
        ch = self.yt.channels().list(part="contentDetails", mine=True).execute()
        uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        items = self.yt.playlistItems().list(part="contentDetails", playlistId=uploads, maxResults=25).execute()
        ids = [i["contentDetails"]["videoId"] for i in items.get("items", [])]
        if not ids:
            return None
        for v in self.yt.videos().list(part="snippet", id=",".join(ids)).execute().get("items", []):
            if reference in v["snippet"].get("tags", []):
                return UploadResult(v["id"], f"https://youtube.com/shorts/{v['id']}")
        return None

    def is_live(self, platform_id):
        items = self.yt.videos().list(part="status", id=platform_id).execute().get("items", [])
        return bool(items) and items[0]["status"].get("uploadStatus") == "processed"

    def metrics(self, platform_id):
        items = self.yt.videos().list(part="statistics", id=platform_id).execute().get("items", [])
        st = items[0]["statistics"] if items else {}
        return {"views": int(st.get("viewCount", 0)), "likes": int(st.get("likeCount", 0)),
                "comments": int(st.get("commentCount", 0))}
