"""Tests proving public_http_fetch blocks SSRF including private IPs and redirects."""

from __future__ import annotations

import httpx
import pytest

from agento.domain.errors import SSRFBlockedError
from agento.tools.web import fetch_public_url, validate_public_url


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:7777/health",
        "http://localhost:11434/v1/models",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "http://192.168.1.1/",
        "http://[::1]:7777/",
        "file:///etc/passwd",
        "ftp://example.com/data",
    ],
)
def test_validate_public_url_blocks_ssrf_targets(bad_url: str) -> None:
    with pytest.raises(SSRFBlockedError):
        validate_public_url(bad_url)


def test_validate_public_url_blocks_dns_rebinding_to_private_ip() -> None:
    def fake_dns(_host: str) -> list[str]:
        return ["127.0.0.1"]

    with pytest.raises(SSRFBlockedError):
        validate_public_url("https://rebind.example.com/data", resolver=fake_dns)


async def test_fetch_blocks_redirect_to_localhost() -> None:
    def fake_dns(host: str) -> list[str]:
        return ["93.184.216.34"] if host == "public.example.com" else ["127.0.0.1"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example.com":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:7777/health"})
        return httpx.Response(200, text="should never be reached")

    transport = httpx.MockTransport(handler)
    with pytest.raises(SSRFBlockedError):
        await fetch_public_url(
            "https://public.example.com/start",
            resolver=fake_dns,
            transport=transport,
        )


async def test_fetch_allows_valid_public_url_and_strips_html() -> None:
    def fake_dns(_host: str) -> list[str]:
        return ["93.184.216.34"]

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            text=(
                "<html><script>bad()</script>"
                "<body><h1>Hello World</h1><p>Fact 42</p></body></html>"
            ),
        )

    transport = httpx.MockTransport(handler)
    out = await fetch_public_url(
        "https://public.example.com/page",
        resolver=fake_dns,
        transport=transport,
    )
    assert "Hello World" in out
    assert "Fact 42" in out
    assert "bad()" not in out
