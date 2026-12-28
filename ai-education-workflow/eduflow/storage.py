"""Document storage and intake checks (scanned tests, photos of homework, digital work, curriculum documents).

Malware scanning: "clamav" scans synchronously through clamd; "guardduty" relies on GuardDuty Malware
Protection for S3, which tags each uploaded object, and the document agent waits for a clean tag before any
text is extracted or shown; "basic" (development) only knows the EICAR test string.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from abc import ABC, abstractmethod
from pathlib import Path
from xml.etree import ElementTree

MAX_BYTES = 50 * 1024 * 1024
GUARDDUTY_TAG = "GuardDutyMalwareScanStatus"
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"

# extension -> (accepted mime types, magic-bytes check)
_ALLOWED = {
    ".pdf": ({"application/pdf"}, lambda b: b.startswith(b"%PDF-")),
    ".png": ({"image/png"}, lambda b: b.startswith(b"\x89PNG\r\n\x1a\n")),
    ".jpg": ({"image/jpeg"}, lambda b: b.startswith(b"\xff\xd8\xff")),
    ".jpeg": ({"image/jpeg"}, lambda b: b.startswith(b"\xff\xd8\xff")),
    ".docx": ({"application/vnd.openxmlformats-officedocument.wordprocessingml.document"}, lambda b: _is_docx(b)),
    ".csv": ({"text/csv", "application/vnd.ms-excel", "text/plain"}, lambda b: _is_text(b)),
    ".txt": ({"text/plain"}, lambda b: _is_text(b)),
    ".md": ({"text/markdown", "text/plain"}, lambda b: _is_text(b)),
    ".py": ({"text/x-python", "text/plain"}, lambda b: _is_text(b)),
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


def _is_docx(data: bytes) -> bool:
    """A Word document without macros (vbaProject.bin) or embedded objects."""
    if not data.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = set(z.namelist())
    except zipfile.BadZipFile:
        return False
    if "word/document.xml" not in names:
        return False
    return not any(n.endswith("vbaProject.bin") or n.startswith("word/embeddings/") for n in names)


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
    from eduflow.config import get_settings

    settings = get_settings()
    if data[:2] == b"MZ" or data[:4] == b"\x7fELF":
        raise IntakeRejected("executable content is not accepted")
    if settings.malware_scanner == "guardduty":
        return  # scanned asynchronously in S3; see DocumentStore.malware_status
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
    from eduflow.config import get_settings

    limit = min(MAX_BYTES, get_settings().max_upload_mb * 1024 * 1024)
    if len(data) > limit:
        raise IntakeRejected(f"file larger than {limit // (1024 * 1024)} MB")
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


def extract_text(ext: str, data: bytes, parser: str = "pypdf") -> str | None:
    """Text from a born-digital document. Returns None when OCR is needed (images, scanned PDFs).

    ``parser="docling"`` uses Docling (``pip install .[docling]``, MIT licensed) for PDF and DOCX, which keeps
    tables and multi-column layouts (lesson plans, question banks) in reading order. PyMuPDF is not used: its AGPL
    licence does not suit a hosted SaaS without a commercial licence."""
    if parser == "docling" and ext in {".pdf", ".docx"}:
        from docling.datamodel.base_models import DocumentStream
        from docling.document_converter import DocumentConverter

        result = DocumentConverter().convert(DocumentStream(name=f"document{ext}", stream=io.BytesIO(data)))
        text = result.document.export_to_markdown()
        return text if text.strip() else None
    if ext in {".csv", ".txt", ".md", ".py"}:
        return data.decode("utf-8", "replace")
    if ext == ".docx":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            root = ElementTree.fromstring(z.read("word/document.xml"))  # noqa: S314 - zip member, no DTD/entities
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        paragraphs = ["".join(t.text or "" for t in p.iter(f"{ns}t")) for p in root.iter(f"{ns}p")]
        text = "\n".join(p for p in paragraphs if p.strip())
        return text or None
    if ext == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        text = "\n".join((page.extract_text() or "") for page in reader.pages)
        return text if text.strip() else None
    return None  # images and scans: services/ocr.py


_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(name: str) -> str:
    return _SAFE.sub("_", name)[:150] or "file"


class DocumentStore(ABC):
    @abstractmethod
    def put(self, key: str, data: bytes) -> str: ...

    @abstractmethod
    def get(self, key: str) -> bytes: ...

    @abstractmethod
    def malware_status(self, key: str) -> str | None: ...

    @abstractmethod
    def delete(self, key: str) -> None: ...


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

    def malware_status(self, key) -> str | None:
        return "NO_THREATS_FOUND"  # local files are scanned synchronously at intake

    def delete(self, key) -> None:
        (self.root / key).unlink(missing_ok=True)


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

    def malware_status(self, key) -> str | None:
        """GuardDuty Malware Protection result tag: NO_THREATS_FOUND, THREATS_FOUND, UNSUPPORTED,
        ACCESS_DENIED, FAILED, or None while the scan is still running."""
        tags = self.s3.get_object_tagging(Bucket=self.bucket, Key=key)["TagSet"]
        return next((t["Value"] for t in tags if t["Key"] == GUARDDUTY_TAG), None)

    def delete(self, key) -> None:
        self.s3.delete_object(Bucket=self.bucket, Key=key)
