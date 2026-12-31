"""Tests for strict parsing of requested times and slot shortlisting."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from agento.coordinator.requested_time import (
    MAX_OFFERED_SLOTS,
    parse_requested_windows,
    shortlist_slots,
)
from agento.domain.models import SlotCandidate

TUESDAY = datetime(2027, 1, 5, 12, 0, tzinfo=UTC)


def _slots(days: int = 14, minutes: int = 30) -> list[SlotCandidate]:
    """Every half hour from 09:00 to 17:00 UTC, starting Tuesday 2027-01-05."""
    slots: list[SlotCandidate] = []
    for day in range(days):
        start = datetime(2027, 1, 5, 9, 0, tzinfo=UTC) + timedelta(days=day)
        close = start + timedelta(hours=8)
        while start + timedelta(minutes=minutes) <= close:
            end = start + timedelta(minutes=minutes)
            slots.append(
                SlotCandidate(
                    start_utc=start.isoformat(), end_utc=end.isoformat(), timezone="UTC", note=""
                )
            )
            start += timedelta(minutes=30)
    return slots


def _starts(windows: list[str], *, limit: int = 1000, minutes: int = 30) -> list[str]:
    result = shortlist_slots(
        slots=_slots(minutes=minutes),
        requested_windows=windows,
        requested_at=TUESDAY,
        timezone="UTC",
        limit=limit,
    )
    assert result.match == "matched", windows
    return [s.start_utc[5:16] for s in result.candidates]


@pytest.mark.parametrize(
    ("windows", "days"),
    [
        (["tomorrow"], ["01-06"]),
        (["day after tomorrow"], ["01-07"]),
        (["Thursday"], ["01-07"]),
        (["next Thursday"], ["01-07", "01-14"]),
        (["Tuesday"], ["01-05", "01-12"]),
        (["Thursday or Friday"], ["01-07", "01-08"]),
        (["Thursday next week"], ["01-14"]),
        (["Monday or Tuesday next week"], ["01-11", "01-12"]),
        (["Thursday, January 7th"], ["01-07"]),
        (["8 Jan 2027"], ["01-08"]),
        (["2027-01-08"], ["01-08"]),
        (["next week"], [f"01-{d}" for d in range(11, 18)]),
        (["tomorrow", "Friday"], ["01-06", "01-08"]),
    ],
)
def test_requested_days(windows: list[str], days: list[str]) -> None:
    assert sorted({s[:5] for s in _starts(windows)}) == days


@pytest.mark.parametrize(
    ("windows", "first", "last"),
    [
        (["Thursday morning"], "09:00", "11:30"),
        (["Thursday", "afternoon"], "12:00", "16:30"),
        (["Thursday 2-4pm"], "14:00", "15:30"),
        (["Thursday between 11 and 1pm"], "11:00", "12:30"),
        (["Thursday after 3 p.m."], "15:00", "16:30"),
        (["Thursday before 10am"], "09:00", "09:30"),
        (["Thursday at 3pm"], "15:00", "15:00"),
        (["Thursday 14:00"], "14:00", "14:00"),
        (["Thursday at noon"], "12:00", "12:00"),
    ],
)
def test_requested_times(windows: list[str], first: str, last: str) -> None:
    starts = _starts(windows)
    assert (starts[0], starts[-1]) == (f"01-07T{first}", f"01-07T{last}")


def test_each_day_keeps_its_own_time() -> None:
    starts = _starts(["Wednesday morning or Thursday afternoon"])
    assert all((s[:5] == "01-06") == (s[6:] < "12:00") for s in starts)


def test_range_must_contain_whole_meeting() -> None:
    assert _starts(["Thursday 2-4pm"], minutes=60)[-1] == "01-07T15:00"


@pytest.mark.parametrize(
    "window",
    [
        "whenever works",
        "not Thursday",
        "any day except Friday",
        "after Thursday",
        "by Friday",
        "Monday to Wednesday",
        "Thursday 3pm EST",
        "Thursday at 3",
        "30 minutes on Thursday",
        "February 30",
        "week of January 11",
    ],
)
def test_unclear_requests_are_never_guessed(window: str) -> None:
    assert parse_requested_windows([window], date(2027, 1, 5)) is None
    # One unclear window also stops the others from narrowing the choice
    assert parse_requested_windows(["tomorrow", window], date(2027, 1, 5)) is None


def test_date_without_year_rolls_into_next_year() -> None:
    parsed = parse_requested_windows(["January 8"], date(2026, 12, 30))
    assert parsed is not None and parsed[0].days == {date(2027, 1, 8)}


@pytest.mark.parametrize(
    ("windows", "match"),
    [
        ([], "not_requested"),
        (["whenever works"], "not_understood"),
        (["March 3"], "no_open_match"),
    ],
)
def test_unmatched_requests_spread_over_the_whole_window(windows: list[str], match: str) -> None:
    slots = _slots()
    result = shortlist_slots(
        slots=slots, requested_windows=windows, requested_at=TUESDAY, timezone="UTC"
    )
    assert result.match == match
    assert len(result.candidates) == MAX_OFFERED_SLOTS
    assert result.candidates[0] == slots[0]
    assert len({s.start_utc[:10] for s in result.candidates}) > 3


def test_request_uses_the_users_timezone() -> None:
    # 03:00 UTC on Wednesday is still Tuesday evening in Los Angeles
    result = shortlist_slots(
        slots=_slots(),
        requested_windows=["tomorrow"],
        requested_at=datetime(2027, 1, 6, 3, 0, tzinfo=UTC),
        timezone="America/Los_Angeles",
    )
    assert {s.start_utc[:10] for s in result.candidates} == {"2027-01-06"}


def test_intersected_bounds_and_contradictory_bounds() -> None:
    starts = _starts(["Thursday after 2pm and before 4pm"])
    assert starts == ["01-07T14:00", "01-07T14:30", "01-07T15:00", "01-07T15:30"]
    # Contradictory bounds must be treated as not_understood, never matching all slots
    assert parse_requested_windows(["after 4pm and before 2pm"], date(2027, 1, 5)) is None


def test_multi_week_or_does_not_cross_product_days() -> None:
    starts = _starts(["Tuesday this week or Thursday next week"])
    assert sorted({s[:5] for s in starts}) == ["01-05", "01-14"]
