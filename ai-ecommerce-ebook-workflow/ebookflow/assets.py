"""Storing assets together with their rights record, and the signed download links customers receive."""

from __future__ import annotations

import hashlib
import hmac
import io
import secrets
from datetime import timedelta

from sqlalchemy.orm import Session

from ebookflow import audit
from ebookflow.config import get_settings
from ebookflow.models import Asset, AssetRight, DownloadGrant, OrderLine, utcnow
from ebookflow.storage import DocumentStore, sha256


def save_asset(session: Session, store: DocumentStore, *, tenant_id: str, story_id: str | None, kind: str,
               data: bytes, ext: str, mime: str, actor: str, rights: dict, story_version: int | None = None,
               character_id: str | None = None, meta: dict | None = None, duration_s: float | None = None) -> Asset:
    """``rights``: {origin, provider, model, license_ref, commercial_use, attribution, prompt, source_asset_ids}.
    The prompt itself is not stored with the rights record, only its hash (prompts can be long and change)."""
    digest = sha256(data)
    key = f"{tenant_id}/{story_id or 'library'}/{kind}/{digest[:20]}{ext}"
    store.put(key, data)
    width = height = None
    if mime.startswith("image/"):
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            width, height = img.size
    asset = Asset(tenant_id=tenant_id, story_id=story_id, character_id=character_id, kind=kind, storage_key=key,
                  mime_type=mime, sha256=digest, size_bytes=len(data), width=width, height=height,
                  duration_s=duration_s, story_version=story_version, meta=meta or {}, created_by=actor)
    session.add(asset)
    session.flush()
    prompt = rights.get("prompt")
    session.add(AssetRight(tenant_id=tenant_id, asset_id=asset.id, origin=rights["origin"],
                           provider=rights.get("provider", ""), model=rights.get("model", ""),
                           license_ref=rights.get("license_ref", ""), commercial_use=bool(rights.get("commercial_use")),
                           attribution=rights.get("attribution", ""),
                           prompt_sha256=hashlib.sha256(prompt.encode()).hexdigest() if prompt else None,
                           source_asset_ids=rights.get("source_asset_ids", []), recorded_by=actor,
                           verified_by=rights.get("verified_by")))
    session.flush()
    return asset


# ---------------------------------------------------------------------------------------------- downloads
def _hash(token: str) -> str:
    return hmac.new(get_settings().download_secret.encode(), token.encode(), hashlib.sha256).hexdigest()


def issue_download(session: Session, line: OrderLine) -> str:
    """A random token for one paid order line. Only its keyed hash is stored; the link expires and is capped."""
    token = secrets.token_urlsafe(32)
    session.add(DownloadGrant(tenant_id=line.tenant_id, order_line_id=line.id, token_hash=_hash(token),
                              expires_at=utcnow() + timedelta(days=get_settings().download_link_days)))
    session.flush()
    audit.record(session, line.tenant_id, "agent:shopify", "download.issued", "order_line", line.id)
    return f"{get_settings().public_base_url.rstrip('/')}/d/{token}"


def find_grant(session: Session, token: str) -> DownloadGrant | None:
    from sqlalchemy import select

    if len(token) < 20:
        return None
    return session.scalar(select(DownloadGrant).where(DownloadGrant.token_hash == _hash(token)))
