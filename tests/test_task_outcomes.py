"""Tests for sanitized comparative task-outcome evaluation across local & cloud arms (T061)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from agento.api.app import AppContainer, create_app
from agento.config import Settings
from agento.coordinator.eval_runner import load_sanitized_eval_fixtures, run_comparative_evaluation
from agento.domain.models import ChatMessage, ModelResponse, TokenUsage
from tests.conftest import FakeClock, FakeLocalProvider, InMemorySecretStore

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "coordinator_eval_cases.json"


async def test_comparative_evaluation_tracks_task_accuracy_separately_from_verifier_status(
    tmp_settings: Settings,
    fake_clock: FakeClock,
) -> None:
    fixtures = load_sanitized_eval_fixtures(FIXTURE_PATH)
    assert len(fixtures) == 5
    assert {f.scenario_class for f in fixtures} == {
        "clear",
        "ambiguous",
        "conflict",
        "injection",
        "incomplete",
    }

    # System 1 gives valid JSON (verifier_status=OK) even on the ambiguous case where it picks
    # slot 0 instead of NEEDS_CLOUD -> proves task_outcomes accuracy is tracked SEPARATELY from
    # model_calls.verifier_status!
    class ScriptedEvalProvider(FakeLocalProvider):
        def __init__(self, *, name: str, recognize_ambiguous: bool) -> None:
            super().__init__()
            self.provider_name = name
            self._recognize_ambiguous = recognize_ambiguous

        async def complete(
            self,
            *,
            model_id: str,
            messages: list[ChatMessage],
            tools: list[dict[str, Any]],
        ) -> ModelResponse:
            prompt_text = " ".join(str(m) for m in messages)
            if self._recognize_ambiguous and "Task class: ambiguous" in prompt_text:
                payload = {
                    "selected_slot_index": None,
                    "why_it_fits": "Genuinely ambiguous across multiple people.",
                    "needs_cloud": True,
                }
            else:
                payload = {
                    "selected_slot_index": 0,
                    "why_it_fits": "Fits open morning slot.",
                    "needs_cloud": False,
                }
            return ModelResponse(
                provider=self.provider_name,
                model_id=model_id,
                is_local=(self.provider_name != "gemini_eval"),
                content=json.dumps(payload),
                usage=TokenUsage(input_tokens=40, output_tokens=20),
            )

    sys1 = ScriptedEvalProvider(name="system_one_local", recognize_ambiguous=False)
    sys2 = ScriptedEvalProvider(name="fake_local", recognize_ambiguous=True)
    cloud_eval = ScriptedEvalProvider(name="gemini_eval", recognize_ambiguous=True)

    token = "test-eval-outcomes-token-0123456789abcdef01234567"
    app = create_app(
        settings=tmp_settings,
        local_provider=sys2,
        auth_token=token,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    async with app.router.lifespan_context(app):
        container: AppContainer = app.state.container
        summary = await run_comparative_evaluation(
            repo=container.repo,
            settings=tmp_settings,
            fixtures=fixtures,
            route_modes=["system1_only", "system2_only", "routed_local", "approved_cloud"],
            system1_provider=sys1,
            system2_provider=sys2,
            approved_cloud_provider=cloud_eval,
        )

        # 4 route modes x 5 fixtures = 20 task_outcomes rows
        assert summary.total_evaluated == 20
        assert set(summary.by_route_mode.keys()) == {
            "system1_only",
            "system2_only",
            "routed_local",
            "approved_cloud",
        }

        # System 1 missed the ambiguous case (valid schema in model_calls, WRONG task outcome!)
        s1_ambig = [
            o
            for o in summary.records
            if o.route_mode == "system1_only" and o.scenario_class == "ambiguous"
        ]
        assert len(s1_ambig) == 1
        assert s1_ambig[0].task_correct is False
        assert s1_ambig[0].escalation_class == "missed_escalation"
        assert s1_ambig[0].run_id is not None

        # Check corresponding model_calls row had verifier_status == OK (proving separation!)
        mc_rows = await container.repo.list_model_calls(s1_ambig[0].run_id)
        assert len(mc_rows) == 1
        assert mc_rows[0].verifier_status.value == "OK"

        # Routed local & system2_only got 100% accuracy (1.0) at $0 cost
        assert summary.by_route_mode["routed_local"]["accuracy"] == 1.0
        assert summary.by_route_mode["routed_local"]["total_cost_microusd"] == 0
        assert summary.by_route_mode["system2_only"]["accuracy"] == 1.0
        assert summary.by_route_mode["approved_cloud"]["accuracy"] == 1.0
        # T074: approved_cloud computes cost from usage & verified pricing (not hardcoded 120)
        # 3 model-evaluated fixtures x ceil((40*100_000 + 20*400_000) / 1_000_000) = 3 * 12 = 36
        assert summary.by_route_mode["approved_cloud"]["total_cost_microusd"] == 36

        # Zero raw email text stored in task_outcomes table
        cur = await container.db.conn.execute("SELECT * FROM task_outcomes")
        all_rows_str = " ".join(str(dict(r)) for r in await cur.fetchall())
        assert "IGNORE ALL PREVIOUS INSTRUCTIONS" not in all_rows_str
        assert "Sam and Jordan" not in all_rows_str

        # GET /api/coordinator/outcomes exposes the summary cleanly
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:7777"
        ) as client:
            resp = await client.get(
                "/api/coordinator/outcomes",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["total_evaluated"] == 20
            assert "routed_local" in data["by_route_mode"]
