"""HTTP middleware: request ids, structured access logs, security headers, body size and rate limits."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import defaultdict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from floorflow.config import get_settings

log = logging.getLogger("floorflow.http")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cache-Control": "no-store",  # responses carry customer and project records
    # The dashboard is one self-contained page: inline script/style, same-origin API calls only.
    "Content-Security-Policy": "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                               "connect-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'; "
                               "form-action 'self'",
}


class RateLimiter:
    """Fixed one-minute window per caller. In-process: each API replica enforces its own budget."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[tuple[str, int], int] = defaultdict(int)

    def allow(self, key: str, limit: int, now: float | None = None) -> bool:
        window = int((now or time.time()) // 60)
        with self._lock:
            if len(self._hits) > 50_000:  # drop old windows
                self._hits = defaultdict(int, {k: v for k, v in self._hits.items() if k[1] >= window})
            self._hits[(key, window)] += 1
            return self._hits[(key, window)] <= limit


limiter = RateLimiter()


def _caller(request: Request) -> str:
    settings = get_settings()
    # Unverified here (auth runs later); it only picks a rate-limit bucket. The ALB strips client-sent x-amzn-oidc-*.
    who = request.headers.get("x-amzn-oidc-identity") if settings.auth_mode == "alb" else request.headers.get("X-User-Email")
    portal = request.headers.get("X-Portal-Token")
    if portal:
        who = "portal:" + portal[:16]
    return (who or "").lower() or (request.client.host if request.client else "unknown")


def install(app: FastAPI) -> None:
    @app.middleware("http")
    async def guard(request: Request, call_next):
        settings = get_settings()
        rid = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        request.state.request_id = rid
        start = time.perf_counter()

        length = request.headers.get("content-length")
        limit = (settings.max_upload_mb + 1) * 1024 * 1024  # file plus form overhead
        if length and length.isdigit() and int(length) > limit:
            response = JSONResponse({"detail": "request body too large"}, status_code=413)
        elif request.url.path not in ("/health", "/ready") and not limiter.allow(_caller(request), settings.rate_limit_per_minute):
            response = JSONResponse({"detail": "too many requests"}, status_code=429, headers={"Retry-After": "60"})
        else:
            response = await call_next(request)

        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if settings.is_production:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        response.headers["X-Request-ID"] = rid
        route = getattr(request.scope.get("route"), "path", "unmatched")  # template, never the raw URL
        from floorflow import telemetry

        telemetry.http_observed(request.method, route, response.status_code, time.perf_counter() - start)
        principal = getattr(request.state, "principal", None)
        # Paths and ids only: no query strings (they can hold ids and emails) and no bodies.
        log.info("request", extra={"request_id": rid, "method": request.method, "path": request.url.path,
                                   "status": response.status_code, "ms": round((time.perf_counter() - start) * 1000, 1),
                                   "user": getattr(principal, "email", None)})
        return response
