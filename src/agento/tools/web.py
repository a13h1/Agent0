"""SSRF-protected public HTTP GET tool tagged CLOUD_OK and UNTRUSTED_EXTERNAL."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Callable
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import BaseModel, ConfigDict, Field

from agento.domain.errors import SSRFBlockedError
from agento.domain.security import RiskTier, Sensitivity, TrustLevel
from agento.tools.registry import ToolDefinition, ToolRegistry

HostResolver = Callable[[str], list[str]]

_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_WS_RE = re.compile(r"\s+")


def default_dns_resolver(hostname: str) -> list[str]:
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0])
        if ip_str not in ips:
            ips.append(ip_str)
    return ips


def _is_disallowed_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_url(url: str, *, resolver: HostResolver = default_dns_resolver) -> str:
    """Validate URL scheme and ensure all resolved IPs are globally routable."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise SSRFBlockedError(f"Disallowed URL scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise SSRFBlockedError("URL must include a hostname.")

    hostname = parsed.hostname.lower()
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(".local"):
        raise SSRFBlockedError(f"Loopback/local hostname blocked: {hostname}")

    # Direct IP literal check first
    try:
        if _is_disallowed_ip(hostname):
            raise SSRFBlockedError(f"Private/loopback IP blocked: {hostname}")
        return url.strip()
    except ValueError:
        pass

    try:
        resolved_ips = resolver(hostname)
    except OSError as exc:
        raise SSRFBlockedError(f"DNS resolution failed for {hostname}: {exc}") from exc

    if not resolved_ips:
        raise SSRFBlockedError(f"DNS returned no addresses for {hostname}")

    for ip_str in resolved_ips:
        if _is_disallowed_ip(ip_str):
            raise SSRFBlockedError(f"Resolved IP {ip_str} for {hostname} is private/loopback.")

    return url.strip()


def _strip_html(raw: str) -> str:
    no_scripts = _SCRIPT_STYLE_RE.sub(" ", raw)
    text = _TAG_RE.sub(" ", no_scripts)
    return _WS_RE.sub(" ", text).strip()


class PublicHttpFetchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(..., min_length=8, description="Public http:// or https:// URL to fetch.")


async def fetch_public_url(
    url: str,
    *,
    max_bytes: int = 128 * 1024,
    timeout_seconds: float = 15.0,
    max_redirects: int = 5,
    resolver: HostResolver = default_dns_resolver,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Fetch a public URL while re-validating every redirect hop against SSRF."""
    current_url = await asyncio.to_thread(validate_public_url, url, resolver=resolver)

    async with httpx.AsyncClient(
        follow_redirects=False,
        timeout=timeout_seconds,
        transport=transport,
        headers={"User-Agent": "AgentO/0.1 (local-first personal assistant)"},
    ) as client:
        for _ in range(max_redirects + 1):
            resp = await client.get(current_url)
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise SSRFBlockedError("Redirect response missing Location header.")
                next_url = urljoin(current_url, location)
                current_url = await asyncio.to_thread(
                    validate_public_url, next_url, resolver=resolver
                )
                continue

            resp.raise_for_status()
            raw_bytes = resp.content[:max_bytes]
            text = raw_bytes.decode("utf-8", errors="replace")
            content_type = resp.headers.get("content-type", "").lower()
            if "html" in content_type:
                text = _strip_html(text)
            return f"URL: {current_url}\nStatus: {resp.status_code}\n\n{text}"

    raise SSRFBlockedError(f"Exceeded max redirects ({max_redirects}) for {url}")


def register_web_tools(
    registry: ToolRegistry,
    *,
    max_bytes: int = 128 * 1024,
    timeout_seconds: float = 15.0,
    resolver: HostResolver = default_dns_resolver,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Register the SSRF-guarded public_http_fetch tool."""

    async def handle_fetch(args: BaseModel) -> str:
        assert isinstance(args, PublicHttpFetchArgs)
        return await fetch_public_url(
            args.url,
            max_bytes=max_bytes,
            timeout_seconds=timeout_seconds,
            resolver=resolver,
            transport=transport,
        )

    registry.register(
        ToolDefinition(
            name="public_http_fetch",
            description="Fetch public web page text over HTTP/HTTPS (read-only, SSRF-protected).",
            args_model=PublicHttpFetchArgs,
            risk_tier=RiskTier.L0_READ,
            sensitivity=Sensitivity.CLOUD_OK,
            trust_level=TrustLevel.UNTRUSTED_EXTERNAL,
            handler=handle_fetch,
            tags=("web", "http", "fetch", "url", "research", "public"),
        )
    )
