"""API contract tests for Availability Settings (GET/PUT /api/coordinator/availability, T025)."""

from __future__ import annotations

import httpx

from agento.api.app import create_app
from agento.config import Settings
from tests.conftest import FakeClock, InMemorySecretStore


def _valid_hours() -> dict[str, dict[str, object]]:
    return {
        "mon": {"enabled": True, "start": "09:00", "end": "17:00"},
        "tue": {"enabled": True, "start": "09:00", "end": "17:00"},
        "wed": {"enabled": True, "start": "09:00", "end": "17:00"},
        "thu": {"enabled": True, "start": "09:00", "end": "17:00"},
        "fri": {"enabled": True, "start": "09:00", "end": "17:00"},
        "sat": {"enabled": False, "start": "09:00", "end": "17:00"},
        "sun": {"enabled": False, "start": "09:00", "end": "17:00"},
    }


async def test_availability_api_seeds_timezone_validates_and_rechecks_proposals(
    tmp_settings: Settings,
    fake_clock: FakeClock,
    secret_store: InMemorySecretStore,
) -> None:
    token = "avail-token-0123456789abcdef0123456789abcdef"
    app = create_app(
        settings=tmp_settings,
        auth_token=token,
        allow_testserver=True,
        secret_store=secret_store,
        clock=fake_clock.now,
    )
    headers = {"Authorization": f"Bearer {token}", "Host": "testserver"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Unauthenticated request returns 401
            unauth = await client.get(
                "/api/coordinator/availability", headers={"Host": "testserver"}
            )
            assert unauth.status_code == 401

            # 2. Initial GET returns unconfigured profile seeded with host IANA timezone
            resp = await client.get("/api/coordinator/availability", headers=headers)
            assert resp.status_code == 200
            initial = resp.json()
            assert initial["configured"] is False
            assert isinstance(initial["timezone"], str) and len(initial["timezone"]) > 0

            # 3. Invalid timezone rejected with 422
            bad_tz = await client.put(
                "/api/coordinator/availability",
                json={
                    "timezone": "Not/A_Zone",
                    "working_hours": _valid_hours(),
                    "default_duration_minutes": 30,
                    "allowed_durations_minutes": [15, 30, 60],
                },
                headers=headers,
            )
            assert bad_tz.status_code == 422

            # 4. Start >= end rejected with 422
            bad_hours = _valid_hours()
            bad_hours["mon"] = {"enabled": True, "start": "18:00", "end": "09:00"}
            bad_range = await client.put(
                "/api/coordinator/availability",
                json={
                    "timezone": "America/Los_Angeles",
                    "working_hours": bad_hours,
                    "default_duration_minutes": 30,
                    "allowed_durations_minutes": [15, 30, 60],
                },
                headers=headers,
            )
            assert bad_range.status_code == 422

            # 5. Valid PUT persists configured=True and rechecks open proposals
            ok = await client.put(
                "/api/coordinator/availability",
                json={
                    "timezone": "America/Los_Angeles",
                    "working_hours": _valid_hours(),
                    "default_duration_minutes": 30,
                    "allowed_durations_minutes": [15, 30, 45, 60],
                    "buffer_minutes": 10,
                    "treat_tentative_as_busy": True,
                    "search_horizon_days": 14,
                },
                headers=headers,
            )
            assert ok.status_code == 200
            saved = ok.json()
            assert saved["configured"] is True
            assert saved["timezone"] == "America/Los_Angeles"
            assert saved["buffer_minutes"] == 10
            assert saved["rechecked_proposals"] == 0
