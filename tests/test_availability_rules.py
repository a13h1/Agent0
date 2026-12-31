"""Pure deterministic fixture tests covering every C4 availability and DST rule (T024)."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from agento.coordinator.availability import (
    classify_event_busy_interval,
    compute_available_slots,
    default_unconfigured_availability_profile,
    is_nonexistent_or_repeated_local_time,
    normalize_calendar_event,
    validate_availability_profile,
)
from agento.domain.errors import InvalidAvailabilityError
from agento.domain.models import (
    AvailabilityProfile,
    CoordinatorSourceRecord,
    NormalizedCalendarEventInput,
    SourceKind,
    SourceStatus,
    SyncMode,
    WeekdayHours,
)


def _fresh_calendar_source(
    *,
    now_iso: str,
    window_start: str,
    window_end: str,
    status: SourceStatus = SourceStatus.FRESH,
    dirty: bool = False,
) -> CoordinatorSourceRecord:
    return CoordinatorSourceRecord(
        id="src_cal",
        kind=SourceKind.CALENDAR,
        display_name="Primary Calendar",
        publisher="Test",
        server_version="1.0.0",
        launch_command=["/bin/true"],
        read_only_scopes=["calendar.readonly"],
        readable_data_summary="Events",
        token_storage_info="Keychain",
        allowed_tools={"calendar_list_events": "abc"},
        sync_mode=SyncMode.SNAPSHOT,
        reconcile_interval_seconds=300,
        max_staleness_seconds=900,
        max_page_bytes=65_536,
        max_snapshot_bytes=1_000_000,
        status=status,
        dirty=dirty,
        window_start_utc=window_start,
        window_end_utc=window_end,
        last_success_at=now_iso,
        disclosure_accepted_at=now_iso,
        created_at=now_iso,
        updated_at=now_iso,
    )


def _configured_profile(
    *,
    tz: str = "America/Los_Angeles",
    start: str = "09:00",
    end: str = "12:00",
    treat_tentative_as_busy: bool = True,
) -> AvailabilityProfile:
    base = default_unconfigured_availability_profile(timezone=tz)
    hours = {k: WeekdayHours(enabled=True, start=start, end=end) for k in base.working_hours}
    return base.model_copy(
        update={
            "configured": True,
            "working_hours": hours,
            "default_duration_minutes": 60,
            "allowed_durations_minutes": [30, 60],
            "treat_tentative_as_busy": treat_tentative_as_busy,
            "search_horizon_days": 2,
            "updated_at": "2027-01-05T00:00:00+00:00",
        }
    )


def test_c4_half_open_back_to_back_cancelled_declined_free_tentative_missing_busy() -> None:
    synced = "2027-01-05T16:00:00+00:00"
    # 09:00-10:00 PST == 17:00-18:00 UTC (busy)
    busy_ev = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="primary",
            event_id="e_busy",
            start_utc="2027-01-05T17:00:00Z",
            end_utc="2027-01-05T18:00:00Z",
            event_timezone="America/Los_Angeles",
            busy_status=None,  # Missing busy/free -> treated as busy (C4)
        ),
        synced_at=synced,
    )
    assert busy_ev.busy_status == "missing"
    classified_busy = classify_event_busy_interval(busy_ev)
    assert classified_busy is not None and classified_busy[2] is False

    # 10:00-11:00 PST cancelled -> NOT busy
    cancelled_ev = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="primary",
            event_id="e_cancel",
            start_utc="2027-01-05T18:00:00Z",
            end_utc="2027-01-05T19:00:00Z",
            event_timezone="America/Los_Angeles",
            event_status="cancelled",
        ),
        synced_at=synced,
    )
    assert classify_event_busy_interval(cancelled_ev) is None

    # 10:00-11:00 PST declined -> NOT busy
    declined_ev = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="primary",
            event_id="e_decline",
            start_utc="2027-01-05T18:00:00Z",
            end_utc="2027-01-05T19:00:00Z",
            event_timezone="America/Los_Angeles",
            response_status="declined",
        ),
        synced_at=synced,
    )
    assert classify_event_busy_interval(declined_ev) is None

    # 10:00-11:00 PST explicitly free -> NOT busy
    free_ev = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="primary",
            event_id="e_free",
            start_utc="2027-01-05T18:00:00Z",
            end_utc="2027-01-05T19:00:00Z",
            event_timezone="America/Los_Angeles",
            busy_status="free",
        ),
        synced_at=synced,
    )
    assert classify_event_busy_interval(free_ev) is None

    # 11:00-12:00 PST tentative -> BUSY as soft conflict (C4)
    tentative_ev = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="primary",
            event_id="e_tent",
            start_utc="2027-01-05T19:00:00Z",
            end_utc="2027-01-05T20:00:00Z",
            event_timezone="America/Los_Angeles",
            event_status="tentative",
        ),
        synced_at=synced,
    )
    classified_tent = classify_event_busy_interval(tentative_ev)
    assert classified_tent is not None and classified_tent[2] is True

    # Back-to-back 10:00-11:00 PST (18:00-19:00 UTC) must be proposed between 09-10 & 11-12
    now = datetime(2027, 1, 5, 16, 0, tzinfo=UTC)
    src = _fresh_calendar_source(
        now_iso=synced,
        window_start="2027-01-05T16:00:00+00:00",
        window_end="2027-01-06T00:00:00+00:00",
    )
    res = compute_available_slots(
        profile=_configured_profile(),
        sources=[src],
        events=[busy_ev, cancelled_ev, declined_ev, free_ev, tentative_ev],
        now_utc=now,
        window_start_utc=now,
        window_end_utc=datetime(2027, 1, 6, 0, 0, tzinfo=UTC),
    )
    assert res.reliable is True
    assert len(res.candidates) == 1
    assert res.candidates[0].start_utc == "2027-01-05T18:00:00+00:00"
    assert res.candidates[0].end_utc == "2027-01-05T19:00:00+00:00"


def test_c4_all_day_busy_vs_free_and_title_excluded_from_hash() -> None:
    synced = "2027-01-05T16:00:00+00:00"
    all_day_busy = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="primary",
            event_id="e_ad1",
            start_utc="2027-01-05",
            end_utc="2027-01-06",
            is_all_day=True,
            event_timezone="America/Los_Angeles",
            busy_status="busy",
            title="OOO",
        ),
        synced_at=synced,
    )
    all_day_same_diff_title = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="primary",
            event_id="e_ad1",
            start_utc="2027-01-05",
            end_utc="2027-01-06",
            is_all_day=True,
            event_timezone="America/Los_Angeles",
            busy_status="busy",
            title="Renamed OOO",
        ),
        synced_at=synced,
    )
    # Title is explanation-only and must not alter canonical availability hash
    assert all_day_busy.canonical_hash == all_day_same_diff_title.canonical_hash

    all_day_free = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="primary",
            event_id="e_ad_free",
            start_utc="2027-01-05",
            end_utc="2027-01-06",
            is_all_day=True,
            event_timezone="America/Los_Angeles",
            busy_status="free",
        ),
        synced_at=synced,
    )
    assert classify_event_busy_interval(all_day_free) is None

    now = datetime(2027, 1, 5, 16, 0, tzinfo=UTC)
    src = _fresh_calendar_source(
        now_iso=synced,
        window_start="2027-01-05T16:00:00+00:00",
        window_end="2027-01-06T00:00:00+00:00",
    )
    # Busy all-day blocks the entire local day
    res_busy = compute_available_slots(
        profile=_configured_profile(),
        sources=[src],
        events=[all_day_busy],
        now_utc=now,
        window_start_utc=now,
        window_end_utc=datetime(2027, 1, 6, 0, 0, tzinfo=UTC),
    )
    assert res_busy.reliable is True
    assert res_busy.candidates == []

    # Free all-day leaves day open
    res_free = compute_available_slots(
        profile=_configured_profile(),
        sources=[src],
        events=[all_day_free],
        now_utc=now,
        window_start_utc=now,
        window_end_utc=datetime(2027, 1, 6, 0, 0, tzinfo=UTC),
    )
    assert res_free.reliable is True
    assert len(res_free.candidates) > 0


def test_c4_dst_spring_forward_and_fall_back_exclusion() -> None:
    la = ZoneInfo("America/Los_Angeles")
    # 2027-03-14 02:30 does not exist in America/Los_Angeles (spring forward)
    assert is_nonexistent_or_repeated_local_time(datetime(2027, 3, 14, 2, 30), la) is True
    # 2027-11-07 01:30 occurs twice in America/Los_Angeles (fall back)
    assert is_nonexistent_or_repeated_local_time(datetime(2027, 11, 7, 1, 30), la) is True
    # Normal wall time
    assert is_nonexistent_or_repeated_local_time(datetime(2027, 3, 14, 4, 0), la) is False

    # Working hours spanning 01:00-04:00 across spring-forward (2027-03-14) skip 02:00-02:59
    now = datetime(2027, 3, 14, 8, 0, tzinfo=UTC)
    src = _fresh_calendar_source(
        now_iso=now.isoformat(),
        window_start="2027-03-14T08:00:00+00:00",
        window_end="2027-03-14T13:00:00+00:00",
    )
    prof = _configured_profile(tz="America/Los_Angeles", start="01:00", end="04:00")
    res = compute_available_slots(
        profile=prof,
        sources=[src],
        events=[],
        now_utc=now,
        duration_minutes=30,
        window_start_utc=now,
        window_end_utc=datetime(2027, 3, 14, 13, 0, tzinfo=UTC),
    )
    assert res.reliable is True
    # Verify NO candidate starts or ends in the nonexistent 02:00..02:59 local hour
    for c in res.candidates:
        s_local = datetime.fromisoformat(c.start_utc).astimezone(la)
        e_local = datetime.fromisoformat(c.end_utc).astimezone(la)
        assert s_local.hour != 2
        assert e_local.hour != 2


def test_c4_incomplete_events_partial_coverage_and_unconfigured_rules_block_proposals() -> None:
    now = datetime(2027, 1, 5, 16, 0, tzinfo=UTC)
    synced = now.isoformat()
    src = _fresh_calendar_source(
        now_iso=synced,
        window_start="2027-01-05T16:00:00+00:00",
        window_end="2027-01-07T00:00:00+00:00",
    )

    # 1. Unconfigured rules block proposals
    res_unconf = compute_available_slots(
        profile=default_unconfigured_availability_profile(),
        sources=[src],
        events=[],
        now_utc=now,
    )
    assert res_unconf.reliable is False
    assert "availability_unconfigured" in res_unconf.blocked_reasons

    # 2. Dirty or stale calendar blocks proposals naming affected calendar
    dirty_src = _fresh_calendar_source(
        now_iso=synced,
        window_start="2027-01-05T16:00:00+00:00",
        window_end="2027-01-07T00:00:00+00:00",
        dirty=True,
    )
    res_dirty = compute_available_slots(
        profile=_configured_profile(),
        sources=[dirty_src],
        events=[],
        now_utc=now,
        window_start_utc=now,
        window_end_utc=datetime(2027, 1, 6, 0, 0, tzinfo=UTC),
    )
    assert res_dirty.reliable is False
    assert "Primary Calendar" in res_dirty.affected_calendars

    # 3. Unexpanded recurrence / missing timezone / unknown status mark event incomplete
    unexpanded = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="work_cal",
            event_id="rec_1",
            start_utc="2027-01-05T17:00:00Z",
            end_utc="2027-01-05T18:00:00Z",
            event_timezone="America/Los_Angeles",
            recurrence_expanded=False,
        ),
        synced_at=synced,
    )
    assert unexpanded.is_incomplete is True
    assert "unexpanded_recurrence" in (unexpanded.incomplete_reason or "")

    missing_tz = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="work_cal",
            event_id="bad_tz",
            start_utc="2027-01-05T17:00:00Z",
            end_utc="2027-01-05T18:00:00Z",
            event_timezone=None,
        ),
        synced_at=synced,
    )
    assert missing_tz.is_incomplete is True
    assert "missing_timezone" in (missing_tz.incomplete_reason or "")

    bad_interval = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="work_cal",
            event_id="bad_int",
            start_utc="2027-01-05T19:00:00Z",
            end_utc="2027-01-05T18:00:00Z",
            event_timezone="America/Los_Angeles",
        ),
        synced_at=synced,
    )
    assert bad_interval.is_incomplete is True
    res_inc = compute_available_slots(
        profile=_configured_profile(),
        sources=[src],
        events=[bad_interval],
        now_utc=now,
        window_start_utc=now,
        window_end_utc=datetime(2027, 1, 6, 0, 0, tzinfo=UTC),
    )
    assert res_inc.reliable is False
    assert "work_cal" in res_inc.affected_calendars

    # 4. Invalid timezone in availability settings raises InvalidAvailabilityError
    bad_prof = _configured_profile(tz="Mars/Olympus_Mons")
    with pytest.raises(InvalidAvailabilityError, match="Invalid IANA timezone"):
        validate_availability_profile(bad_prof)


def test_compute_available_slots_populates_soft_conflicts_for_tentative_events() -> None:
    """T072: Tentative/unanswered events populate AvailabilityGateResult.soft_conflicts."""
    now = datetime(2027, 1, 5, 16, 0, tzinfo=UTC)
    src = _fresh_calendar_source(
        now_iso=now.isoformat(),
        window_start="2027-01-05T15:00:00+00:00",
        window_end="2027-01-07T00:00:00+00:00",
    )
    tentative_ev = normalize_calendar_event(
        source_id="src_cal",
        raw=NormalizedCalendarEventInput(
            calendar_id="work_cal",
            event_id="ev_tent_1",
            start_utc="2027-01-05T18:00:00Z",
            end_utc="2027-01-05T19:00:00Z",
            event_timezone="America/Los_Angeles",
            event_status="tentative",
        ),
        synced_at=now.isoformat(),
    )
    res_busy = compute_available_slots(
        profile=_configured_profile(treat_tentative_as_busy=True),
        sources=[src],
        events=[tentative_ev],
        now_utc=now,
        window_start_utc=now,
        window_end_utc=datetime(2027, 1, 6, 0, 0, tzinfo=UTC),
    )
    assert res_busy.reliable is True
    assert len(res_busy.soft_conflicts) == 1
    assert "Soft conflict (work_cal)" in res_busy.soft_conflicts[0].label

    res_free = compute_available_slots(
        profile=_configured_profile(treat_tentative_as_busy=False),
        sources=[src],
        events=[tentative_ev],
        now_utc=now,
        window_start_utc=now,
        window_end_utc=datetime(2027, 1, 6, 0, 0, tzinfo=UTC),
    )
    assert res_free.reliable is True
    assert res_free.soft_conflicts == []
