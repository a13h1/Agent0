"""Tests for localhost authentication, Host DNS-rebinding defense, and Origin CSRF defense."""

from __future__ import annotations

import httpx

from agento.api.app import create_app
from agento.config import Settings
from tests.conftest import FakeLocalProvider


async def test_localhost_auth_host_and_origin_guards(tmp_settings: Settings) -> None:
    token = "test-secret-token-with-at-least-32-chars-12345"
    app = create_app(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        cloud_provider=None,
        auth_token=token,
        allow_testserver=False,
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:7777"
        ) as client:
            # 1. Missing bearer token on /api/* -> 401
            r = await client.get("/api/sessions")
            assert r.status_code == 401

            # 2. Wrong bearer token -> 401
            r = await client.get("/api/sessions", headers={"Authorization": "Bearer wrong"})
            assert r.status_code == 401

            # 3. Valid bearer token -> 200
            r = await client.get("/api/sessions", headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 200
            assert r.json() == []

            # 4. Evil Host header (DNS rebinding) -> 403
            r = await client.get(
                "/health",
                headers={"Host": "attacker.example.com:7777"},
            )
            assert r.status_code == 403

            # 5. Cross-origin POST (CSRF from malicious web tab) -> 403
            r = await client.post(
                "/api/sessions",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Origin": "https://evil.example.com",
                },
                json={"title": "pwned"},
            )
            assert r.status_code == 403

            # 6. Browser bootstrap /?token=... sets HttpOnly cookie and unlocks /api/*
            r = await client.get(f"/?token={token}", follow_redirects=False)
            assert r.status_code == 302
            assert "agento_auth=" in r.headers.get("set-cookie", "")

            r2 = await client.get("/api/sessions")
            assert r2.status_code == 200


async def test_auth_login_endpoint(tmp_settings: Settings) -> None:
    token = "test-secret-token-with-at-least-32-chars-67890"
    app = create_app(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        cloud_provider=None,
        auth_token=token,
        allow_testserver=False,
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:7777"
        ) as client:
            # Wrong token rejected
            r = await client.post("/auth/login", json={"token": "wrong-token"})
            assert r.status_code == 401

            # Cross-origin login rejected by Origin guard
            r = await client.post(
                "/auth/login",
                headers={"Origin": "https://evil.example.com"},
                json={"token": token},
            )
            assert r.status_code == 403

            # Valid token sets HttpOnly cookie and unlocks POST /api/sessions
            r = await client.post("/auth/login", json={"token": f" {token} "})
            assert r.status_code == 200
            assert "agento_auth=" in r.headers.get("set-cookie", "")

            r2 = await client.post("/api/sessions", json={"title": "Unlocked Session"})
            assert r2.status_code == 200
            assert r2.json()["title"] == "Unlocked Session"
