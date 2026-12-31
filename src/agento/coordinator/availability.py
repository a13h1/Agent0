"""Pure deterministic C4 event normalization, busy-time math, DST rules, and proposal gate."""

from __future__ import annotations

import hashlib
import os
import re
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agento.domain.errors import InvalidAvailabilityError
from agento.domain.models import (
    AvailabilityGateResult,
    AvailabilityProfile,
    CoordinatorSourceRecord,
    NormalizedCalendarEvent,
    NormalizedCalendarEventInput,
    SlotCandidate,
    SoftConflict,
    SourceKind,
    SourceStatus,
    WeekdayHours,
    WeekdayKey,
)
from agento.domain.security import canonical_json

WEEKDAY_KEYS: tuple[WeekdayKey, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_VALID_EVENT_STATUS = frozenset({"confirmed", "tentative", "cancelled", "unknown"})
_VALID_RESPONSE_STATUS = frozenset({"accepted", "declined", "tentative", "needs_action", "unknown"})


def detect_host_iana_timezone() -> str:
    """Seed Availability Settings with the host macOS IANA timezone (D23)."""
    localtime = Path("/etc/localtime")
    if localtime.is_symlink():
        try:
            target = os.readlink(localtime)
            marker = "zoneinfo/"
            if marker in target:
                candidate = target.split(marker, 1)[1].strip()
                ZoneInfo(candidate)
                return candidate
        except (OSError, ZoneInfoNotFoundError):
            pass
    tz_env = os.environ.get("TZ", "").strip()
    if tz_env:
        try:
            ZoneInfo(tz_env)
            return tz_env
        except ZoneInfoNotFoundError:
            pass
    return "UTC"


def default_unconfigured_availability_profile(
    *, timezone: str | None = None
) -> AvailabilityProfile:
    """Build an unconfigured profile pre-seeded with the host device's IANA timezone."""
    tz = timezone or detect_host_iana_timezone()
    hours: dict[WeekdayKey, WeekdayHours] = {
        "mon": WeekdayHours(enabled=True, start="09:00", end="17:00"),
        "tue": WeekdayHours(enabled=True, start="09:00", end="17:00"),
        "wed": WeekdayHours(enabled=True, start="09:00", end="17:00"),
        "thu": WeekdayHours(enabled=True, start="09:00", end="17:00"),
        "fri": WeekdayHours(enabled=True, start="09:00", end="17:00"),
        "sat": WeekdayHours(enabled=False, start="09:00", end="17:00"),
        "sun": WeekdayHours(enabled=False, start="09:00", end="17:00"),
    }
    return AvailabilityProfile(
        configured=False,
        timezone=tz,
        working_hours=hours,
        default_duration_minutes=30,
        allowed_durations_minutes=[15, 30, 45, 60],
        buffer_minutes=0,
        treat_tentative_as_busy=True,
        search_horizon_days=14,
        updated_at="",
    )


def _parse_hhmm(value: str) -> time:
    match = _HHMM_RE.match(value.strip())
    if not match:
        raise InvalidAvailabilityError(f"Invalid HH:MM time format: {value!r}")
    return time(hour=int(match.group(1)), minute=int(match.group(2)))


def validate_availability_profile(profile: AvailabilityProfile) -> AvailabilityProfile:
    """Strictly validate user availability rules (T11 / U4 / C4)."""
    try:
        ZoneInfo(profile.timezone)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise InvalidAvailabilityError(f"Invalid IANA timezone: {profile.timezone!r}") from exc

    missing_days = [d for d in WEEKDAY_KEYS if d not in profile.working_hours]
    if missing_days:
        raise InvalidAvailabilityError(f"Missing working_hours entries for: {missing_days}")

    any_enabled = False
    for day in WEEKDAY_KEYS:
        wh = profile.working_hours[day]
        start_t = _parse_hhmm(wh.start)
        end_t = _parse_hhmm(wh.end)
        if wh.enabled:
            any_enabled = True
            if start_t >= end_t:
                raise InvalidAvailabilityError(
                    f"Working hours start ({wh.start}) must be before end ({wh.end}) for {day}."
                )
    if not any_enabled:
        raise InvalidAvailabilityError("At least one weekday must be enabled in working_hours.")

    if not profile.allowed_durations_minutes:
        raise InvalidAvailabilityError("allowed_durations_minutes must not be empty.")
    cleaned_durations = sorted(set(profile.allowed_durations_minutes))
    if any(d < 15 or d > 480 for d in cleaned_durations):
        raise InvalidAvailabilityError("All allowed_durations_minutes must be between 15 and 480.")
    if profile.default_duration_minutes not in cleaned_durations:
        raise InvalidAvailabilityError(
            "default_duration_minutes must be included in allowed_durations_minutes."
        )
    if profile.buffer_minutes < 0 or profile.buffer_minutes > 120:
        raise InvalidAvailabilityError("buffer_minutes must be between 0 and 120.")
    if profile.search_horizon_days < 1 or profile.search_horizon_days > 60:
        raise InvalidAvailabilityError("search_horizon_days must be between 1 and 60.")

    return profile.model_copy(update={"allowed_durations_minutes": cleaned_durations})


def coverage_lag_tolerance(horizon_days: int) -> timedelta:
    """How far synced coverage may trail the moving horizon before a full resync is required.

    Coverage is captured at sync time while the horizon keeps moving, so exact equality can
    never hold. Slot search is always clipped to real coverage, so this never hides busy time.
    """
    return min(timedelta(days=1), timedelta(days=horizon_days) / 10)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def _deterministic_event_pk(source_id: str, calendar_id: str, event_id: str) -> str:
    material = f"{source_id}|{calendar_id}|{event_id}"
    return "ev_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]


def normalize_calendar_event(
    *,
    source_id: str,
    raw: NormalizedCalendarEventInput,
    synced_at: str,
) -> NormalizedCalendarEvent:
    """Normalize a provider calendar event into a canonical C4 record (pure function)."""
    incomplete_reasons: list[str] = []

    raw_status = raw.event_status.strip().lower()
    if raw_status not in _VALID_EVENT_STATUS:
        raw_status = "unknown"
    if raw_status == "unknown":
        incomplete_reasons.append("unknown_status")

    raw_resp = raw.response_status.strip().lower()
    if raw_resp not in _VALID_RESPONSE_STATUS:
        raw_resp = "unknown"

    raw_busy = (raw.busy_status or "").strip().lower()
    busy_status: str = raw_busy if raw_busy in ("busy", "free") else "missing"

    if not raw.recurrence_expanded:
        incomplete_reasons.append("unexpanded_recurrence")

    tz_name = raw.event_timezone.strip() if raw.event_timezone else None
    tz_obj: ZoneInfo | None = None
    if tz_name:
        try:
            tz_obj = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            incomplete_reasons.append("invalid_timezone")
    elif not raw.is_all_day:
        incomplete_reasons.append("missing_timezone")

    start_dt: datetime | None = None
    end_dt: datetime | None = None

    if raw.is_all_day:
        # All-day event spans local midnight to local midnight in the calendar's timezone (C4)
        if tz_obj is None:
            incomplete_reasons.append("missing_timezone")
        elif raw.start_utc and raw.end_utc:
            try:
                start_d = date.fromisoformat(raw.start_utc[:10])
                end_d = date.fromisoformat(raw.end_utc[:10])
                if end_d <= start_d:
                    incomplete_reasons.append("invalid_interval")
                else:
                    start_dt = datetime.combine(start_d, time(0, 0), tzinfo=tz_obj).astimezone(UTC)
                    end_dt = datetime.combine(end_d, time(0, 0), tzinfo=tz_obj).astimezone(UTC)
            except ValueError:
                incomplete_reasons.append("invalid_interval")
        else:
            incomplete_reasons.append("invalid_interval")
    else:
        start_dt = _parse_iso_utc(raw.start_utc)
        end_dt = _parse_iso_utc(raw.end_utc)
        if start_dt is None or end_dt is None or end_dt <= start_dt:
            incomplete_reasons.append("invalid_interval")

    start_iso = start_dt.isoformat() if start_dt is not None else (raw.start_utc or "")
    end_iso = end_dt.isoformat() if end_dt is not None else (raw.end_utc or "")
    is_incomplete = len(incomplete_reasons) > 0
    incomplete_reason = ",".join(dict.fromkeys(incomplete_reasons)) if is_incomplete else None

    # Canonical availability hash deliberately EXCLUDES title and organizer (C4)
    canonical_material = canonical_json(
        {
            "source_id": source_id,
            "calendar_id": raw.calendar_id,
            "event_id": raw.event_id,
            "recurring_series_id": raw.recurring_series_id,
            "original_start_utc": raw.original_start_utc,
            "start_utc": start_iso,
            "end_utc": end_iso,
            "is_all_day": raw.is_all_day,
            "event_timezone": tz_name,
            "event_status": raw_status,
            "response_status": raw_resp,
            "busy_status": busy_status,
            "is_incomplete": is_incomplete,
            "incomplete_reason": incomplete_reason,
        }
    )
    canonical_hash = hashlib.sha256(canonical_material.encode("utf-8")).hexdigest()
    version_etag = raw.version_etag.strip() or canonical_hash[:16]

    return NormalizedCalendarEvent(
        id=_deterministic_event_pk(source_id, raw.calendar_id, raw.event_id),
        source_id=source_id,
        calendar_id=raw.calendar_id,
        event_id=raw.event_id,
        recurring_series_id=raw.recurring_series_id,
        original_start_utc=raw.original_start_utc,
        version_etag=version_etag,
        canonical_hash=canonical_hash,
        start_utc=start_iso,
        end_utc=end_iso,
        is_all_day=raw.is_all_day,
        event_timezone=tz_name,
        event_status=raw_status,  # type: ignore[arg-type]
        response_status=raw_resp,  # type: ignore[arg-type]
        busy_status=busy_status,  # type: ignore[arg-type]
        is_incomplete=is_incomplete,
        incomplete_reason=incomplete_reason,
        title=raw.title,
        organizer=raw.organizer,
        last_modified_at=raw.last_modified_at,
        synced_at=synced_at,
    )


def classify_event_busy_interval(
    event: NormalizedCalendarEvent,
    *,
    treat_tentative_as_busy: bool = True,
) -> tuple[datetime, datetime, bool] | None:
    """Return (start_utc, end_utc, is_soft_conflict) if event blocks availability, else None."""
    if event.is_incomplete:
        return None
    if event.event_status == "cancelled" or event.response_status == "declined":
        return None
    if event.busy_status == "free":
        return None

    start_dt = _parse_iso_utc(event.start_utc)
    end_dt = _parse_iso_utc(event.end_utc)
    if start_dt is None or end_dt is None or end_dt <= start_dt:
        return None

    is_soft = event.event_status == "tentative" or event.response_status in (
        "tentative",
        "needs_action",
    )
    if is_soft and not treat_tentative_as_busy:
        return None
    return start_dt, end_dt, is_soft


def is_nonexistent_or_repeated_local_time(local_naive: datetime, tz: ZoneInfo) -> bool:
    """Return True if local_naive falls inside a DST spring-forward gap or fall-back repeat."""
    dt0 = local_naive.replace(tzinfo=tz, fold=0)
    dt1 = local_naive.replace(tzinfo=tz, fold=1)
    # 1. Repeated time (fall-back): fold=0 and fold=1 have different UTC offsets
    if dt0.utcoffset() != dt1.utcoffset():
        return True
    # 2. Nonexistent time (spring-forward gap): round-tripping through UTC changes local wall time
    roundtrip = dt0.astimezone(UTC).astimezone(tz).replace(tzinfo=None)
    return roundtrip != local_naive


def compute_calendar_snapshot_hash(events: list[NormalizedCalendarEvent]) -> str:
    """Compute deterministic hash of the canonical calendar event set."""
    items = sorted((e.id, e.canonical_hash) for e in events)
    return hashlib.sha256(canonical_json(items).encode("utf-8")).hexdigest()


def _collect_blocking_intervals(
    events: list[NormalizedCalendarEvent], profile: AvailabilityProfile
) -> list[tuple[datetime, datetime]]:
    """Return UTC intervals no slot may overlap: buffered busy events and incomplete events."""
    buf = timedelta(minutes=profile.buffer_minutes)
    intervals: list[tuple[datetime, datetime]] = []
    for ev in events:
        if ev.is_incomplete:
            start, end = _parse_iso_utc(ev.start_utc), _parse_iso_utc(ev.end_utc)
            if start is not None and end is not None and end > start:
                intervals.append((start, end))
            continue
        busy = classify_event_busy_interval(
            ev, treat_tentative_as_busy=profile.treat_tentative_as_busy
        )
        if busy is not None:
            intervals.append((busy[0] - buf, busy[1] + buf))
    return intervals


def _overlaps_any(
    start: datetime, end: datetime, intervals: list[tuple[datetime, datetime]]
) -> bool:
    """Half-open overlap: [a, b) overlaps [c, d) iff a < d and c < b."""
    return any(start < b_end and b_start < end for b_start, b_end in intervals)


def soft_conflicts_on_slot_day(
    conflicts: list[SoftConflict], slot: SlotCandidate
) -> list[SoftConflict]:
    """Return soft conflicts on the slot's local day, the only ones relevant to explaining it."""
    tz = ZoneInfo(slot.timezone)
    day = datetime.fromisoformat(slot.start_utc).astimezone(tz).date()
    day_start = datetime.combine(day, time.min, tzinfo=tz)
    day_end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    return [
        c
        for c in conflicts
        if datetime.fromisoformat(c.start_utc) < day_end
        and day_start < datetime.fromisoformat(c.end_utc)
    ]


def is_slot_still_open(
    *,
    profile: AvailabilityProfile,
    events: list[NormalizedCalendarEvent],
    start_utc: str | None,
    end_utc: str | None,
) -> bool:
    """Recheck one suggested slot against current rules and events without any model call."""
    start, end = _parse_iso_utc(start_utc), _parse_iso_utc(end_utc)
    if not profile.configured or start is None or end is None or end <= start:
        return False
    if (end - start) not in {timedelta(minutes=m) for m in profile.allowed_durations_minutes}:
        return False

    tz = ZoneInfo(profile.timezone)
    local_start = start.astimezone(tz).replace(tzinfo=None)
    local_end = end.astimezone(tz).replace(tzinfo=None)
    hours = profile.working_hours[WEEKDAY_KEYS[local_start.weekday()]]
    if (
        not hours.enabled
        or local_start < datetime.combine(local_start.date(), _parse_hhmm(hours.start))
        or local_end > datetime.combine(local_start.date(), _parse_hhmm(hours.end))
        or is_nonexistent_or_repeated_local_time(local_start, tz)
        or is_nonexistent_or_repeated_local_time(local_end, tz)
    ):
        return False

    for ev in events:
        if ev.is_incomplete:
            ev_start, ev_end = _parse_iso_utc(ev.start_utc), _parse_iso_utc(ev.end_utc)
            if ev_start is None or ev_end is None or ev_end <= ev_start:
                return False  # Unbounded incomplete event: nothing can be proven open
    return not _overlaps_any(start, end, _collect_blocking_intervals(events, profile))


def compute_available_slots(
    *,
    profile: AvailabilityProfile | None,
    sources: list[CoordinatorSourceRecord],
    events: list[NormalizedCalendarEvent],
    now_utc: datetime,
    duration_minutes: int | None = None,
    window_start_utc: datetime | None = None,
    window_end_utc: datetime | None = None,
    step_minutes: int = 30,
    max_candidates: int | None = 6,
) -> AvailabilityGateResult:
    """Evaluate C4 proposal gate and return deterministically verified available slots.

    `max_candidates=None` returns every open slot in the window.
    """
    snapshot_hash = compute_calendar_snapshot_hash(events)
    blocked_reasons: list[str] = []
    affected_calendars: list[str] = []

    if profile is None or not profile.configured:
        return AvailabilityGateResult(
            reliable=False,
            blocked_reasons=["availability_unconfigured"],
            affected_calendars=[],
            candidates=[],
            calendar_snapshot_hash=snapshot_hash,
        )

    validated = validate_availability_profile(profile)
    dur = duration_minutes if duration_minutes is not None else validated.default_duration_minutes
    if dur not in validated.allowed_durations_minutes:
        dur = validated.default_duration_minutes

    now = now_utc.astimezone(UTC)
    win_start = (window_start_utc or now).astimezone(UTC)
    win_end = (
        window_end_utc or (win_start + timedelta(days=validated.search_horizon_days))
    ).astimezone(UTC)

    calendar_sources = [s for s in sources if s.kind == SourceKind.CALENDAR]
    if not calendar_sources:
        return AvailabilityGateResult(
            reliable=False,
            blocked_reasons=["no_calendar_connected"],
            affected_calendars=[],
            candidates=[],
            calendar_snapshot_hash=snapshot_hash,
        )

    lag_tolerance = (
        coverage_lag_tolerance(validated.search_horizon_days)
        if window_end_utc is None
        else timedelta(0)
    )
    covered_end = win_end

    # Proposal gate: every selected calendar must be FRESH, non-dirty, within staleness & window
    for src in calendar_sources:
        src_issues: list[str] = []
        if src.status != SourceStatus.FRESH:
            src_issues.append(f"source_status:{src.status.value}")
        if src.dirty:
            src_issues.append("source_dirty")
        if src.last_success_at is None:
            src_issues.append("never_synced")
        else:
            last_ok = _parse_iso_utc(src.last_success_at)
            if last_ok is None or (now - last_ok) > timedelta(seconds=src.max_staleness_seconds):
                src_issues.append("source_stale")
        cov_start = _parse_iso_utc(src.window_start_utc)
        cov_end = _parse_iso_utc(src.window_end_utc)
        allowed_lag = (
            lag_tolerance + timedelta(seconds=src.max_staleness_seconds)
            if window_end_utc is None
            else timedelta(0)
        )
        if (
            cov_start is None
            or cov_end is None
            or cov_start > win_start
            or cov_end < win_end - allowed_lag
        ):
            src_issues.append("partial_window_coverage")
        else:
            covered_end = min(covered_end, cov_end)
        if src_issues:
            affected_calendars.append(src.display_name)
            blocked_reasons.extend(f"{src.display_name}:{issue}" for issue in src_issues)

    if blocked_reasons:
        return AvailabilityGateResult(
            reliable=False,
            blocked_reasons=blocked_reasons,
            affected_calendars=list(dict.fromkeys(affected_calendars)),
            candidates=[],
            calendar_snapshot_hash=snapshot_hash,
        )

    # Never offer slots beyond what every calendar has actually synced
    win_end = covered_end

    # Incomplete events: unparseable bounds block the calendar; bounded ones block overlap
    for ev in events:
        if not ev.is_incomplete:
            continue
        ev_start = _parse_iso_utc(ev.start_utc)
        ev_end = _parse_iso_utc(ev.end_utc)
        if ev_start is None or ev_end is None or ev_end <= ev_start:
            affected_calendars.append(ev.calendar_id)
            blocked_reasons.append(f"{ev.calendar_id}:incomplete_event:{ev.incomplete_reason}")

    if blocked_reasons:
        return AvailabilityGateResult(
            reliable=False,
            blocked_reasons=blocked_reasons,
            affected_calendars=list(dict.fromkeys(affected_calendars)),
            candidates=[],
            calendar_snapshot_hash=snapshot_hash,
        )

    blocking = _collect_blocking_intervals(events, validated)

    tz = ZoneInfo(validated.timezone)
    soft_conflicts: list[SoftConflict] = []
    for ev in events:
        busy = classify_event_busy_interval(
            ev, treat_tentative_as_busy=validated.treat_tentative_as_busy
        )
        if busy is not None and busy[2] and busy[0] < win_end and win_start < busy[1]:
            local_s = busy[0].astimezone(tz)
            local_e = busy[1].astimezone(tz)
            soft_conflicts.append(
                SoftConflict(
                    start_utc=busy[0].isoformat(),
                    end_utc=busy[1].isoformat(),
                    label=(
                        f"Soft conflict ({ev.calendar_id}): tentative/unanswered "
                        f"{local_s.strftime('%Y-%m-%d %H:%M')}–{local_e.strftime('%H:%M')} "
                        f"{validated.timezone}"
                    ),
                )
            )

    local_start_date = win_start.astimezone(tz).date()
    local_end_date = win_end.astimezone(tz).date()
    slot_delta = timedelta(minutes=dur)
    step_delta = timedelta(minutes=step_minutes)

    limit = max_candidates if max_candidates is not None else sys.maxsize
    candidates: list[SlotCandidate] = []
    cur_date = local_start_date
    while cur_date <= local_end_date and len(candidates) < limit:
        day_key = WEEKDAY_KEYS[cur_date.weekday()]
        wh = validated.working_hours[day_key]
        if wh.enabled:
            start_t = _parse_hhmm(wh.start)
            end_t = _parse_hhmm(wh.end)
            cursor_local = datetime.combine(cur_date, start_t)
            day_end_local = datetime.combine(cur_date, end_t)

            while cursor_local + slot_delta <= day_end_local and len(candidates) < limit:
                # C4 DST rule: compute end from UTC duration and reject DST-ambiguous endpoints
                if is_nonexistent_or_repeated_local_time(cursor_local, tz):
                    cursor_local += step_delta
                    continue

                cand_start_utc = cursor_local.replace(tzinfo=tz).astimezone(UTC)
                cand_end_utc = cand_start_utc + slot_delta
                cand_end_local = cand_end_utc.astimezone(tz).replace(tzinfo=None)
                if (
                    cand_end_local > day_end_local
                    or is_nonexistent_or_repeated_local_time(cand_end_local, tz)
                ):
                    cursor_local += step_delta
                    continue

                if cand_start_utc < win_start or cand_end_utc > win_end:
                    cursor_local += step_delta
                    continue

                if not _overlaps_any(cand_start_utc, cand_end_utc, blocking):
                    candidates.append(
                        SlotCandidate(
                            start_utc=cand_start_utc.isoformat(),
                            end_utc=cand_end_utc.isoformat(),
                            timezone=validated.timezone,
                            note=(
                                f"Open {dur}m slot within {day_key.upper()} working hours "
                                f"({cursor_local.strftime('%H:%M')}–"
                                f"{cand_end_local.strftime('%H:%M')} {validated.timezone})"
                            ),
                        )
                    )
                cursor_local += step_delta
        cur_date += timedelta(days=1)

    return AvailabilityGateResult(
        reliable=True,
        blocked_reasons=[],
        affected_calendars=[],
        candidates=candidates,
        soft_conflicts=soft_conflicts,
        calendar_snapshot_hash=snapshot_hash,
    )
