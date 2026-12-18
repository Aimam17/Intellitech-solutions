"""Private media storage: local disk for the pilot, or S3 / Cloudflare R2 (S3 API with an endpoint URL).

Keys are laid out by retention class so lifecycle rules can expire them: ``raw/`` (3-7 days),
``work/`` (24-48 hours), ``out/`` (30-90 days).
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from pathlib import Path

from clipflow.shared.config import Settings


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Storage(ABC):
    @abstractmethod
    def put_file(self, key: str, path: str) -> str: ...

    @abstractmethod
    def local_path(self, key: str) -> str:
        """A local file path for reading (downloads to a temp file for remote storage)."""

    @abstractmethod
    def delete(self, key: str) -> None: ...

    @abstractmethod
    def list(self, prefix: str) -> list[tuple[str, datetime]]: ...

    def presigned_get(self, key: str, expires_s: int = 3600) -> str | None:
        """Time-limited URL for reading the object, or None when the backend cannot issue one (local disk)."""
        return None

    def presigned_put(self, key: str, expires_s: int = 3600) -> str | None:
        return None


class LocalStorage(Storage):
    def __init__(self, root: str):
        self.root = Path(root).resolve()

    def _p(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root not in p.parents:
            raise ValueError("invalid key")
        return p

    def put_file(self, key, path):
        dst = self._p(key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if Path(path).resolve() != dst:
            shutil.copyfile(path, dst)
        dst.chmod(0o600)
        return key

    def local_path(self, key):
        p = self._p(key)
        if not p.exists():
            raise FileNotFoundError(key)
        return str(p)

    def delete(self, key):
        p = self._p(key)
        if p.exists():
            p.unlink()

    def list(self, prefix):
        base = self._p(prefix) if prefix else self.root
        if not base.exists():
            return []
        return [(str(p.relative_to(self.root)), datetime.fromtimestamp(p.stat().st_mtime, UTC).replace(tzinfo=None))
                for p in base.rglob("*") if p.is_file()]


class S3Storage(Storage):
    def __init__(self, bucket: str, endpoint_url: str | None = None):
        import boto3

        self.s3 = boto3.client("s3", endpoint_url=endpoint_url)
        self.bucket, self.endpoint_url = bucket, endpoint_url

    def put_file(self, key, path):
        extra = {} if self.endpoint_url else {"ServerSideEncryption": "AES256"}  # R2 always encrypts at rest
        self.s3.upload_file(path, self.bucket, key, ExtraArgs=extra)
        return key

    def local_path(self, key):
        fd, tmp = tempfile.mkstemp(suffix=Path(key).suffix)
        self.s3.download_file(self.bucket, key, tmp)
        return tmp

    def delete(self, key):
        self.s3.delete_object(Bucket=self.bucket, Key=key)

    def presigned_get(self, key, expires_s=3600):
        return self.s3.generate_presigned_url("get_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires_s)

    def presigned_put(self, key, expires_s=3600):
        return self.s3.generate_presigned_url("put_object", Params={"Bucket": self.bucket, "Key": key}, ExpiresIn=expires_s)

    def list(self, prefix):
        out = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            out += [(o["Key"], o["LastModified"].astimezone(UTC).replace(tzinfo=None)) for o in page.get("Contents", [])]
        return out


def storage_for(settings: Settings) -> Storage:
    if settings.storage_backend == "s3":
        if not settings.s3_bucket:
            raise RuntimeError("CLIPFLOW_S3_BUCKET is required for s3 storage")
        return S3Storage(settings.s3_bucket, settings.s3_endpoint_url)
    return LocalStorage(settings.storage_path)
