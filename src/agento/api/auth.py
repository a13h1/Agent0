"""Localhost authentication bootstrap and Host/Origin/Bearer hardening middleware."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

AUTH_COOKIE_NAME = "agento_auth"


def load_or_create_auth_token(token_path: Path) -> str:
    """Load existing local auth token or generate a new 256-bit token with 0600 permissions."""
    token_path.parent.mkdir(parents=True, exist_ok=True)
    if token_path.exists():
        existing = token_path.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            return existing

    token = secrets.token_urlsafe(32)
    fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (token + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return token


def _is_loopback_host(host_header: str, *, allow_testserver: bool) -> bool:
    if not host_header:
        return False
    # Strip optional port
    hostname = host_header.split(":")[0].strip().lower()
    allowed = {"127.0.0.1", "localhost"}
    if allow_testserver:
        allowed.add("testserver")
    return hostname in allowed


def _is_loopback_origin(origin_header: str, *, allow_testserver: bool) -> bool:
    parsed = urlparse(origin_header.strip())
    if parsed.scheme not in ("http", "https"):
        return False
    hostname = (parsed.hostname or "").lower()
    allowed = {"127.0.0.1", "localhost"}
    if allow_testserver:
        allowed.add("testserver")
    return hostname in allowed


class LocalhostSecurityMiddleware(BaseHTTPMiddleware):
    """Prevents DNS rebinding, cross-origin localhost abuse, and unauthorized API access."""

    def __init__(
        self,
        app: object,
        *,
        auth_token: str,
        allow_testserver: bool = False,
    ) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._auth_token = auth_token
        self._allow_testserver = allow_testserver

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # 1. Host header check (blocks DNS rebinding attacks)
        host = request.headers.get("host", "")
        if not _is_loopback_host(host, allow_testserver=self._allow_testserver):
            return JSONResponse(
                status_code=403,
                content={"detail": f"Forbidden Host header: {host}"},
            )

        # 2. Origin check on mutating methods (blocks cross-site localhost requests)
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if origin is not None and not _is_loopback_origin(
                origin, allow_testserver=self._allow_testserver
            ):
                return JSONResponse(
                    status_code=403,
                    content={"detail": f"Forbidden cross-origin request: {origin}"},
                )

        # 3. Auth enforcement on /api/* endpoints
        if request.url.path.startswith("/api/") and not self._is_authenticated(request):
            return JSONResponse(
                status_code=401,
                content={"detail": "Unauthorized: missing or invalid local auth token."},
            )

        return await call_next(request)

    def _is_authenticated(self, request: Request) -> bool:
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            presented = auth_header[7:].strip()
            if secrets.compare_digest(presented, self._auth_token):
                return True

        cookie_token = request.cookies.get(AUTH_COOKIE_NAME)
        return bool(cookie_token and secrets.compare_digest(cookie_token, self._auth_token))
