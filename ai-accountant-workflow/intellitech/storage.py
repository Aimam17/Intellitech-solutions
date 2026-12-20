"""Document storage and intake checks."""

from __future__ import annotations

import hashlib
import io
import re
from abc import ABC, abstractmethod
from pathlib import Path

MAX_BYTES = 25 * 1024 * 1024
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"

# extension -> (accepted mime types, magic-bytes check)
_ALLOWED = {
    ".pdf": ({"application/pdf"}, lambda b: b.startswith(b"%PDF-")),
    ".png": ({"image/png"}, lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
    ".jpg": ({"image/jpeg"}, lambda b: b.startswith(b"\xff\xd8\xff")),
    ".jpeg": ({"image/jpeg"}, lambda b: b.startswith(b"\xff\xd8\xff")),
    ".csv": ({"text/csv", "application/vnd.ms-excel", "text/plain"}, lambda b: _is_text(b)),
    ".txt": ({"text/plain"}, lambda b: _is_text(b)),
}


class IntakeRejected(Exception):
    pass


def _is_text(data: bytes) -> bool:
    if b"\x00" in data[:4096]:
        return False
    try:
        data[:65536].decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ScannerUnavailable(Exception):
    """The malware scanner could not be reached. Intake fails closed: the file is not accepted."""


def clamav_scan(data: bytes, host: str, port: int, timeout: float = 30.0) -> str | None:
    """Scan with clamd's INSTREAM command. Returns the signature name if infected, else None."""
    import socket
    import struct

    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.sendall(b"zINSTREAM\0")
            for i in range(0, len(data), 1 << 16):
                chunk = data[i:i + (1 << 16)]
                sock.sendall(struct.pack(">I", len(chunk)) + chunk)
            sock.sendall(struct.pack(">I", 0))
            reply = b""
            while not reply.endswith(b"\0"):
                part = sock.recv(4096)
                if not part:
                    break
                reply += part
    except OSError as e:
        raise ScannerUnavailable(f"ClamAV unavailable: {e}") from e
    text = reply.rstrip(b"\0").decode(errors="replace")
    if text.endswith("OK"):
        return None
    if text.endswith("FOUND"):
        return text.split(":", 1)[-1].removesuffix("FOUND").strip()
    raise ScannerUnavailable(f"ClamAV error: {text}")  # e.g. size limit exceeded: fail closed


def scan_for_malware(data: bytes) -> None:
    """Executables are never accepted. Then ClamAV (production) or the EICAR baseline (development)."""
    from intellitech.config import get_settings

    settings = get_settings()
    if data[:2] == b"MZ" or data[:4] == b"\x7fELF":
        raise IntakeRejected("executable content is not accepted")
    if settings.malware_scanner == "clamav":
        # ScannerUnavailable propagates: the API answers 503 and the worker retries with backoff.
        found = clamav_scan(data, settings.clamav_host, settings.clamav_port)
        if found:
            raise IntakeRejected(f"malware detected ({found})")
        return
    if EICAR in data:
        raise IntakeRejected("malware signature detected (EICAR test file)")


def validate_upload(filename: str, mime_type: str, data: bytes) -> str:
    """Return the normalized extension, or raise IntakeRejected."""
    if not data:
        raise IntakeRejected("empty file")
    if len(data) > MAX_BYTES:
        raise IntakeRejected(f"file larger than {MAX_BYTES // (1024 * 1024)} MB")
    ext = Path(filename).suffix.lower()
    if ext not in _ALLOWED:
        raise IntakeRejected(f"file type {ext or '(none)'} is not accepted")
    mimes, magic = _ALLOWED[ext]
    if mime_type and mime_type not in mimes and mime_type != "application/octet-stream":
        raise IntakeRejected(f"declared type {mime_type} does not match {ext}")
    if not magic(data):
        raise IntakeRejected(f"content does not look like a {ext} file")
    scan_for_malware(data)
    return ext


def extract_text(ext: str, data: bytes) -> str | None:
    """Text from a born-digital document. Returns None when OCR is needed (images, scanned PDFs)."""
    if ext in {".csv", ".txt"}:
        return data.decode("utf-8", "replace")
    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
        return text if text.strip() else None
    return None  # images: route to OCR (Textract / Tesseract) -- see README


_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(name: str) -> str:
    return _SAFE.sub("_", name)[:150] or "file"


class DocumentStore(ABC):
    @abstractmethod
    def put(self, key: str, data: bytes) -> str: ...

    @abstractmethod
    def get(self, key: str) -> bytes: ...


class LocalDocumentStore(DocumentStore):
    def __init__(self, root: str):
        self.root = Path(root)

    def put(self, key, data):
        path = (self.root / key).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError("invalid storage key")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o600)
        return str(key)

    def get(self, key):
        return (self.root / key).read_bytes()


class S3DocumentStore(DocumentStore):
    """S3 with SSE-KMS. Requires boto3 and an instance role scoped to the bucket."""

    def __init__(self, bucket: str, kms_key_id: str):
        import boto3

        self.s3 = boto3.client("s3")
        self.bucket = bucket
        self.kms_key_id = kms_key_id

    def put(self, key, data):
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ServerSideEncryption="aws:kms",
                           SSEKMSKeyId=self.kms_key_id)
        return key

    def get(self, key):
        return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
