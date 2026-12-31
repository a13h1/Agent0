"""Deterministic matching of requested meeting times, such as "Thursday afternoon", to open slots.

Parsing is deliberately strict: an expression with any word outside this small grammar is treated
as not understood, so it can never silently narrow the choices to the wrong time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from agento.domain.models import SlotCandidate

MAX_OFFERED_SLOTS = 6
_DAY_MINUTES = 24 * 60

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_WEEKDAY = r"(mon|tue(?:s)?|wed(?:nes)?|thu(?:rs?)?|fri|sat(?:ur)?|sun)(?:day)?"
_MONTH = (
    r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_CLOCK = r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"

_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_DAY_RE = re.compile(rf"\b{_MONTH}\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(\d{{4}})\b)?")
_DAY_MONTH_RE = re.compile(
    rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b(?:,?\s+(\d{{4}})\b)?"
)
_RELATIVE_DAY_RE = re.compile(r"\b(day after tomorrow|tomorrow|today)\b")
_WEEK_RE = re.compile(r"\b(this week|next week|(?:the )?week after(?: next)?)\b")
_WEEKDAY_RE = re.compile(rf"\b(?:(next|this|coming)\s+)?{_WEEKDAY}\b")
_RANGE_RE = re.compile(
    rf"\b(?:between\s+|from\s+)?{_CLOCK}\s*(?:-|to|and|until)\s*{_CLOCK}(?![\w:])"
)
_BOUND_RE = re.compile(rf"\b(after|before)\s+(?:{_CLOCK}|(noon))(?![\w:])")
_EXACT_RE = re.compile(rf"\b(?:{_CLOCK}|(noon))(?![\w:])")
_DAY_PART_RE = re.compile(r"\b(morning|afternoon|evening)\b")
_DAY_PARTS = {"morning": (0, 720), "afternoon": (720, 1080), "evening": (1020, _DAY_MINUTES)}

# Words that do not change which times match ("late next week" may match all of next week)
_FILLER_RE = re.compile(
    r"\b(on|at|the|in|of|or|and|around|about|any|anytime|time|sometime|some|for|ideally|"
    r"preferably|please|during|day|early|earlier|mid|late|later|end|works?)\b|[\s,.;]+"
)


@dataclass(frozen=True)
class TimeRange:
    """Local minutes after midnight. An exact time constrains only when the slot starts."""

    start: int
    end: int
    start_only: bool = False


@dataclass(frozen=True)
class RequestedTime:
    """Slots match when both the day and the time match; None means any."""

    days: frozenset[date] | None
    times: tuple[TimeRange, ...] | None


@dataclass(frozen=True)
class SlotShortlist:
    """Slots offered to the model, and whether they satisfy the requested time."""

    candidates: list[SlotCandidate]
    match: Literal["matched", "no_open_match", "not_understood", "not_requested"]


def _clock_minutes(hour: str, minute: str | None, meridiem: str | None) -> int | None:
    h, m = int(hour), int(minute or 0)
    if m > 59:
        return None
    if meridiem is not None:
        return (h % 12 + (12 if meridiem == "pm" else 0)) * 60 + m if 1 <= h <= 12 else None
    # Without am/pm only an unambiguous clock time such as 14:00 or 09:30 is accepted
    return h * 60 + m if minute is not None and 8 <= h <= 23 else None


def _explicit_date(month: int, day: int, year: str | None, anchor: date) -> date | None:
    try:
        if year is not None:
            return date(int(year), month, day)
        result = date(anchor.year, month, day)
        # "January 8" written in December means next year
        if result < anchor - timedelta(days=31):
            return date(anchor.year + 1, month, day)
        return result
    except ValueError:
        return None


def _parse_days(text: str, anchor: date) -> tuple[str, frozenset[date] | None] | None:
    """Consume day words. Returns the remaining text, or None when a date is invalid."""
    explicit: list[date | None] = []
    for m in _ISO_DATE_RE.finditer(text):
        explicit.append(_explicit_date(int(m[2]), int(m[3]), m[1], anchor))
    text = _ISO_DATE_RE.sub(" ", text)
    for m in _MONTH_DAY_RE.finditer(text):
        explicit.append(_explicit_date(_MONTHS.index(m[1][:3]) + 1, int(m[2]), m[3], anchor))
    text = _MONTH_DAY_RE.sub(" ", text)
    for m in _DAY_MONTH_RE.finditer(text):
        explicit.append(_explicit_date(_MONTHS.index(m[2][:3]) + 1, int(m[1]), m[3], anchor))
    text = _DAY_MONTH_RE.sub(" ", text)

    offsets = {"today": 0, "tomorrow": 1, "day after tomorrow": 2}
    relative = [anchor + timedelta(days=offsets[m[1]]) for m in _RELATIVE_DAY_RE.finditer(text)]
    text = _RELATIVE_DAY_RE.sub(" ", text)

    monday = anchor - timedelta(days=anchor.weekday())
    week_days: set[date] = set()
    for m in _WEEK_RE.finditer(text):
        weeks = {"this week": 0, "next week": 1}.get(m[1], 2)
        week_days |= {monday + timedelta(days=weeks * 7 + i) for i in range(7)}
    text = _WEEK_RE.sub(" ", text)

    weekdays: set[date] = set()
    for m in _WEEKDAY_RE.finditer(text):
        index = next(i for i, name in enumerate(_WEEKDAYS) if name.startswith(m[2][:3]))
        if week_days:
            weekdays |= {d for d in week_days if d.weekday() == index}
            continue
        first = anchor + timedelta(days=(index - anchor.weekday()) % 7)
        weekdays.add(first)
        # "next Thursday", or "Tuesday" written on a Tuesday, can mean either week
        if m[1] == "next" or first == anchor:
            weekdays.add(first + timedelta(days=7))
    text = _WEEKDAY_RE.sub(" ", text)

    if any(d is None for d in explicit):
        return None
    dates = {d for d in explicit if d is not None}
    # "Thursday, January 7": the date is more specific than the weekday
    chosen = (dates | set(relative)) or weekdays or week_days
    return text, frozenset(chosen) if chosen else None


def _parse_times(text: str) -> tuple[str, tuple[TimeRange, ...] | None] | None:
    """Consume time words. Returns the remaining text, or None when a time is ambiguous."""
    ranges: list[TimeRange] = []
    for m in _RANGE_RE.finditer(text):
        end = _clock_minutes(m[4], m[5], m[6])
        start = _clock_minutes(m[1], m[2], m[3] or m[6])
        if m[3] is None and m[6] == "pm" and start is not None and end is not None and start >= end:
            start = _clock_minutes(m[1], m[2], "am")  # "11-1pm" starts in the morning
        if start is None or end is None or start >= end:
            return None
        ranges.append(TimeRange(start, end))
    text = _RANGE_RE.sub(" ", text)
    after_bounds: list[int] = []
    before_bounds: list[int] = []
    for m in _BOUND_RE.finditer(text):
        bound = 720 if m[5] else _clock_minutes(m[2], m[3], m[4])
        if bound is None:
            return None
        if m[1] == "after":
            after_bounds.append(bound)
        else:
            before_bounds.append(bound)
    if after_bounds or before_bounds:
        lo = max(after_bounds) if after_bounds else 0
        hi = min(before_bounds) if before_bounds else _DAY_MINUTES
        if lo >= hi:
            return None
        ranges.append(TimeRange(lo, hi))
    text = _BOUND_RE.sub(" ", text)
    for m in _EXACT_RE.finditer(text):
        exact = 720 if m[4] else _clock_minutes(m[1], m[2], m[3])
        if exact is None:
            return None
        # Slots sit on a 30-minute grid, so accept the start times closest to the request
        ranges.append(TimeRange(exact - 15, exact + 30, start_only=True))
    text = _EXACT_RE.sub(" ", text)
    has_clock_time = bool(ranges)
    for m in _DAY_PART_RE.finditer(text):
        if not has_clock_time:  # "Thursday morning at 10am": the clock time is more specific
            ranges.append(TimeRange(*_DAY_PARTS[m[1]]))
    text = _DAY_PART_RE.sub(" ", text)
    return text, tuple(ranges) if ranges else None


def _parse_phrase(text: str, anchor: date) -> RequestedTime | None:
    days = _parse_days(text, anchor)
    times = _parse_times(days[0]) if days is not None else None
    if days is None or times is None:
        return None
    if _FILLER_RE.sub("", times[0]) or (days[1] is None and times[1] is None):
        return None
    return RequestedTime(days=days[1], times=times[1])


def _parse_expression(expression: str, anchor: date) -> list[RequestedTime] | None:
    text = expression.lower().replace("–", "-").replace("—", "-")
    text = re.sub(r"\b([ap])\.\s?m\b\.?", r"\1m", text)
    whole = _parse_phrase(text, anchor)
    raw_parts = text.split(" or ")
    parts = [_parse_phrase(part, anchor) for part in raw_parts]
    if len(parts) == 1 or any(p is None for p in parts):
        return [whole] if whole is not None else None
    pieces = [p for p in parts if p is not None]
    # "Tuesday morning or Wednesday afternoon": keep each day with its own time.
    # "Tuesday this week or Thursday next week": keep each weekday with its own week.
    # "Tuesday or Wednesday afternoon" / "Monday or Tuesday next week" share a qualifier.
    if all(p.days is not None and p.times is not None for p in pieces):
        return pieces
    if any(_WEEK_RE.fullmatch(part.strip()) for part in raw_parts):
        return pieces
    if sum(1 for part in raw_parts if _WEEK_RE.search(part)) >= 2:
        return pieces
    return [whole] if whole is not None else None


def parse_requested_windows(windows: list[str], anchor: date) -> list[RequestedTime] | None:
    """Parse all requested windows relative to the day the email arrived.

    Returns alternatives, any of which is acceptable, or None if any window is not understood.
    """
    parsed: list[RequestedTime] = []
    for window in windows:
        if not window.strip():
            continue
        alternatives = _parse_expression(window, anchor)
        if alternatives is None:
            return None
        parsed.extend(alternatives)

    # ["Thursday", "afternoon"] is one request split in two, not "any afternoon"
    times_only = [p.times for p in parsed if p.days is None and p.times is not None]
    dated = [p for p in parsed if p.days is not None]
    if dated and times_only:
        shared = tuple(r for times in times_only for r in times)
        return [RequestedTime(days=p.days, times=p.times or shared) for p in dated]
    return parsed or None


def _matches(slot: SlotCandidate, requested: RequestedTime, tz: ZoneInfo) -> bool:
    start = datetime.fromisoformat(slot.start_utc).astimezone(tz)
    end = datetime.fromisoformat(slot.end_utc).astimezone(tz)
    if requested.days is not None and start.date() not in requested.days:
        return False
    if requested.times is None:
        return True
    start_min = start.hour * 60 + start.minute
    end_min = end.hour * 60 + end.minute + (_DAY_MINUTES if end.date() > start.date() else 0)
    return any(
        r.start <= start_min < r.end and (r.start_only or end_min <= r.end)
        for r in requested.times
    )


def _spread(slots: list[SlotCandidate], limit: int) -> list[SlotCandidate]:
    """Pick up to `limit` slots evenly across the list, always keeping the earliest."""
    if len(slots) <= limit:
        return slots
    return [slots[i * len(slots) // limit] for i in range(limit)]


def shortlist_slots(
    *,
    slots: list[SlotCandidate],
    requested_windows: list[str],
    requested_at: datetime,
    timezone: str,
    limit: int = MAX_OFFERED_SLOTS,
) -> SlotShortlist:
    """Choose which open slots to offer, honoring the requested time before applying the cap."""
    if not any(w.strip() for w in requested_windows):
        return SlotShortlist(_spread(slots, limit), "not_requested")
    tz = ZoneInfo(timezone)
    requested = parse_requested_windows(requested_windows, requested_at.astimezone(tz).date())
    if requested is None:
        return SlotShortlist(_spread(slots, limit), "not_understood")
    matching = [s for s in slots if any(_matches(s, r, tz) for r in requested)]
    if matching:
        return SlotShortlist(_spread(matching, limit), "matched")
    return SlotShortlist(_spread(slots, limit), "no_open_match")
