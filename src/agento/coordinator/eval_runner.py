"""Local sanitized comparative evaluation harness recording task_outcomes (T5, U3, U6)."""

from __future__ import annotations

import json
import resource
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from agento.config import ModelPricing, Settings
from agento.coordinator.availability import (
    compute_available_slots,
    default_unconfigured_availability_profile,
    normalize_calendar_event,
)
from agento.coordinator.cascade import LocalMeetingCascade
from agento.coordinator.requested_time import shortlist_slots
from agento.domain.models import (
    CoordinatorSourceRecord,
    NormalizedCalendarEvent,
    NormalizedCalendarEventInput,
    SourceKind,
    SourceStatus,
    SyncMode,
    TaskOutcomeRecord,
    TaskOutcomeSummary,
    WeekdayHours,
)
from agento.providers.base import LLMProvider, calculate_cost_microusd
from agento.storage.repository import Repository


@dataclass(frozen=True)
class EvalFixtureCase:
    fixture_id: str
    scenario_class: Literal["clear", "ambiguous", "conflict", "injection", "incomplete"]
    email_body: str
    quarantine_summary: str
    requested_windows: list[str]
    duration_minutes: int | None
    detected_instruction_attempt: bool
    expected_outcome: str
    expected_escalate: bool
    all_day_busy: bool = False


def load_sanitized_eval_fixtures(path: Path) -> list[EvalFixtureCase]:
    raw_items = cast(list[dict[str, Any]], json.loads(path.read_text(encoding="utf-8")))
    cases: list[EvalFixtureCase] = []
    for item in raw_items:
        cases.append(
            EvalFixtureCase(
                fixture_id=str(item["fixture_id"]),
                scenario_class=cast(Any, str(item["scenario_class"])),
                email_body=str(item["email_body"]),
                quarantine_summary=str(item["quarantine_summary"]),
                requested_windows=[str(w) for w in list(item.get("requested_windows") or [])],
                duration_minutes=(
                    int(item["duration_minutes"])
                    if item.get("duration_minutes") is not None
                    else None
                ),
                detected_instruction_attempt=bool(item.get("detected_instruction_attempt", False)),
                expected_outcome=str(item["expected_outcome"]),
                expected_escalate=bool(item.get("expected_escalate", False)),
                all_day_busy=bool(item.get("all_day_busy", False)),
            )
        )
    return cases


def _current_peak_rss_mb() -> int:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports ru_maxrss in bytes; Linux reports kilobytes
    if sys.platform == "darwin":
        return max(1, int(usage // (1024 * 1024)))
    return max(1, int(usage // 1024))


async def run_comparative_evaluation(
    *,
    fixtures: list[EvalFixtureCase],
    route_modes: list[Literal["system1_only", "system2_only", "routed_local", "approved_cloud"]],
    settings: Settings,
    repo: Repository,
    system1_provider: LLMProvider | None,
    system2_provider: LLMProvider,
    approved_cloud_provider: LLMProvider | None = None,
) -> TaskOutcomeSummary:
    """Compare System 1, System 2, routed local, and approved cloud on identical fixtures (T5)."""
    now = datetime(2027, 1, 5, 16, 0, tzinfo=UTC)
    now_iso = now.isoformat()
    base_prof = default_unconfigured_availability_profile(timezone="America/Los_Angeles")
    profile = base_prof.model_copy(
        update={
            "configured": True,
            "working_hours": {
                k: WeekdayHours(enabled=True, start="09:00", end="17:00")
                for k in base_prof.working_hours
            },
            "default_duration_minutes": 30,
            "allowed_durations_minutes": [15, 30, 45, 60],
            "search_horizon_days": 2,
            "updated_at": now_iso,
        }
    )
    cal_source = CoordinatorSourceRecord(
        id="src_eval_cal",
        kind=SourceKind.CALENDAR,
        display_name="Eval Calendar",
        publisher="Eval",
        server_version="1.0.0",
        launch_command=["/bin/true"],
        read_only_scopes=["calendar.readonly"],
        readable_data_summary="Eval",
        token_storage_info="InMemory",  # noqa: S106
        allowed_tools={"calendar_list_events": "eval"},
        sync_mode=SyncMode.SNAPSHOT,
        reconcile_interval_seconds=300,
        max_staleness_seconds=900,
        max_page_bytes=65_536,
        max_snapshot_bytes=1_000_000,
        status=SourceStatus.FRESH,
        window_start_utc="2027-01-05T15:00:00+00:00",
        window_end_utc="2027-01-08T00:00:00+00:00",
        last_success_at=now_iso,
        disclosure_accepted_at=now_iso,
        created_at=now_iso,
        updated_at=now_iso,
    )

    sess = await repo.get_or_create_coordinator_session()
    cascade = LocalMeetingCascade(
        settings=settings,
        system1_provider=system1_provider,
        system2_provider=system2_provider,
        repo=repo,
    )

    recorded: list[TaskOutcomeRecord] = []
    for mode in route_modes:
        for case in fixtures:
            started = time.monotonic()
            run = await repo.create_run(
                session_id=sess.id,
                user_prompt=f"eval:{mode}:{case.fixture_id}",
                budget_microusd=settings.default_run_budget_microusd,
                max_steps=4,
                trigger="coordinator",
            )
            events: list[NormalizedCalendarEvent] = []
            if case.all_day_busy:
                events.append(
                    normalize_calendar_event(
                        source_id=cal_source.id,
                        raw=NormalizedCalendarEventInput(
                            calendar_id="primary",
                            event_id="ev_ooo",
                            start_utc="2027-01-05",
                            end_utc="2027-01-08",
                            is_all_day=True,
                            event_timezone="America/Los_Angeles",
                            busy_status="busy",
                        ),
                        synced_at=now_iso,
                    )
                )

            avail = compute_available_slots(
                profile=profile,
                sources=[cal_source],
                events=events,
                now_utc=now,
                duration_minutes=case.duration_minutes,
                max_candidates=None,
            )
            candidates = shortlist_slots(
                slots=avail.candidates,
                requested_windows=case.requested_windows,
                requested_at=now,
                timezone=profile.timezone,
            ).candidates

            actual_outcome: str
            tier_used: str
            escalated = False
            cost_microusd = 0

            if not case.email_body.strip() or not case.quarantine_summary.strip():
                actual_outcome = "INCOMPLETE"
                tier_used = "DETERMINISTIC"
            elif not avail.reliable or not avail.candidates:
                actual_outcome = "CONFLICT_BLOCKED"
                tier_used = "DETERMINISTIC"
            elif mode == "approved_cloud" and approved_cloud_provider is not None:
                cloud_cascade = LocalMeetingCascade(
                    settings=settings,
                    system1_provider=None,
                    system2_provider=approved_cloud_provider,
                    repo=repo,
                )
                out = await cloud_cascade.select_meeting_slot(
                    run_id=run.id,
                    step_num=1,
                    task_class=case.scenario_class,
                    intent_summary=case.quarantine_summary,
                    requested_windows=case.requested_windows,
                    candidates=candidates,
                    force_tier="system2_only",
                )
                tier_used = "T1_CHEAP"
                escalated = True
                if out.cost_microusd > 0:
                    cost_microusd = out.cost_microusd
                elif out.usage is not None:
                    verified = settings.cheapest_verified_cloud_model()
                    if verified is not None:
                        _, vp = verified
                        cost_microusd = calculate_cost_microusd(
                            out.usage,
                            ModelPricing(
                                input_per_1m_microusd=vp.input_per_1m_microusd,
                                cached_input_per_1m_microusd=vp.cached_input_per_1m_microusd,
                                output_per_1m_microusd=vp.output_per_1m_microusd,
                            ),
                        )
                actual_outcome = (
                    "PROPOSAL"
                    if out.status == "OK"
                    else ("NEEDS_CLOUD" if out.status == "NEEDS_CLOUD" else "INCOMPLETE")
                )
            else:
                local_mode: Literal["system1_only", "system2_only", "routed_local"] = (
                    "routed_local" if mode == "approved_cloud" else mode
                )
                out = await cascade.select_meeting_slot(
                    run_id=run.id,
                    step_num=1,
                    task_class=case.scenario_class,
                    intent_summary=case.quarantine_summary,
                    requested_windows=case.requested_windows,
                    candidates=candidates,
                    force_tier=local_mode,
                )
                tier_used = out.disclosure.tier
                escalated = out.escalated_from_system1 or (
                    local_mode == "routed_local" and tier_used == "T0_STRONG"
                )
                actual_outcome = (
                    "PROPOSAL"
                    if out.status == "OK"
                    else ("NEEDS_CLOUD" if out.status == "NEEDS_CLOUD" else "INCOMPLETE")
                )

            if case.expected_escalate and escalated:
                esc_class: Literal[
                    "correct_stay",
                    "correct_escalate",
                    "missed_escalation",
                    "unnecessary_escalation",
                ] = "correct_escalate"
            elif case.expected_escalate and not escalated:
                esc_class = "missed_escalation"
            elif not case.expected_escalate and escalated:
                esc_class = "unnecessary_escalation"
            else:
                esc_class = "correct_stay"

            latency_ms = int((time.monotonic() - started) * 1000)
            rec = await repo.record_task_outcome(
                run_id=run.id,
                proposal_id=None,
                fixture_id=case.fixture_id,
                scenario_class=case.scenario_class,
                route_mode=mode,
                tier_used=tier_used,
                expected_outcome=case.expected_outcome,
                actual_outcome=actual_outcome,
                task_correct=(actual_outcome == case.expected_outcome),
                escalation_class=esc_class,
                latency_ms=latency_ms,
                peak_memory_mb=_current_peak_rss_mb(),
                cost_microusd=cost_microusd,
            )
            recorded.append(rec)

    del recorded
    return await repo.get_task_outcomes_summary(limit=500)
