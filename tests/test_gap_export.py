from dataclasses import replace
from datetime import datetime

import pytest
from dateutil.tz import tzstr

from lumos import reminders as r
from lumos.export import _reminder_events


@pytest.mark.parametrize("kind", ["daily", "weekly", "monthly"])
def test_gap_does_not_shift_entire_export(app, zurich, kind):
    anchor = r.parse_when("2026-01-29 02:30")
    start = r.parse_when("2026-03-29 02:30")
    if kind == "weekly":
        anchor = r.parse_when("2026-03-22 02:30")
    rem = app.reminders.add("DST", when=anchor, recurring=kind)
    rem = replace(rem, due_at=start)
    lines = list(_reminder_events(rem, "fixture"))
    starts = [l for l in lines if l.startswith("DTSTART:")]
    expected = r._as_local(r.next_occurrence(anchor, kind, start)).strftime(
        "%Y%m%dT%H%M%S"
    )
    assert starts == ["DTSTART:20260329T013000Z", "DTSTART:" + expected]
    assert sum(line.startswith("RRULE:") for line in lines) == 1


FOLLOWING = {
    "daily": ["03-29 03:30", "03-30 02:30", "03-31 02:30"],
    "weekly": ["03-29 03:30", "04-05 02:30", "04-12 02:30"],
    "monthly": ["03-29 03:30", "04-29 02:30", "05-29 02:30"],
}


def _wall(when):
    return f"{r._as_local(when):%m-%d %H:%M}"


def _due_dates(app, rem, count=3):
    dates = [_wall(rem.due_at)]
    while len(dates) < count:
        rem = app.reminders.complete(rem.id)
        dates.append(_wall(rem.due_at))
    return dates


def _starts(app, rem):
    lines = _reminder_events(app.reminders.get(rem.id), "fixture")
    return [l[len("DTSTART:"):] for l in lines if l.startswith("DTSTART:")]


@pytest.mark.parametrize("kind", FOLLOWING)
@pytest.mark.parametrize("when", [
    "2026-03-29 02:30", "am Sonntag, 29.03.2026 um 2 Uhr 30", "in 9 days",
    datetime(2026, 3, 29, 2, 30),
])
def test_series_created_in_the_gap_returns_to_its_clock_time(app, zurich, clock, kind, when):
    clock("2026-03-20T02:30:00+01:00")
    created = app.reminders.add("x", when=when, recurring=kind)
    moved = app.reminders.add("x", when="2026-02-10 09:00", recurring=kind)
    moved = app.reminders.update(moved.id, when=when)
    for rem in (created, moved):
        assert app.reminders.get(rem.id) == rem
        following = FOLLOWING[kind][1][:5].replace("-", "")
        assert _starts(app, rem) == ["20260329T013000Z", f"2026{following}T023000"]
        assert _due_dates(app, rem) == FOLLOWING[kind]


@pytest.mark.parametrize("kind", ["weekly", "monthly"])
def test_new_rhythm_on_the_day_of_the_gap_keeps_the_clock_time(app, zurich, clock, kind):
    clock("2026-03-28T12:00:00+01:00")
    rem = app.reminders.add("x", when="2026-03-28 02:30", recurring="daily")
    rem = app.reminders.complete(rem.id)
    rem = app.reminders.update(rem.id, recurring=kind)
    assert _due_dates(app, rem) == FOLLOWING[kind]


def test_monthly_on_the_31st_created_in_the_gap_keeps_its_day(app, zurich, clock):
    clock("2024-03-20T12:00:00+01:00")  # in 2024 clocks go forward on 31 March
    rem = app.reminders.add("x", when="2024-03-31 02:30", recurring="monthly")
    assert _due_dates(app, rem) == ["03-31 03:30", "04-30 02:30", "05-31 02:30"]


@pytest.mark.parametrize("kind", FOLLOWING)
def test_a_time_that_exists_or_is_exact_is_its_own_anchor(app, zurich, clock, kind):
    clock("2026-03-20T12:00:00+01:00")
    for when in ("2026-03-29 03:30", "2026-03-29 02:30+01:00", "2026-03-28 02:30"):
        rem = app.reminders.add("x", when=when, recurring=kind)
        assert rem.anchor_at == rem.due_at
    # Snoozed to 11:00, then a new rhythm: that starts a series at 11:00.
    rem = app.reminders.add("x", when="2026-03-28 09:00", recurring="daily")
    app.reminders.snooze(rem.id, hours=2)
    rem = app.reminders.update(rem.id, recurring=None)
    assert rem.anchor_at is None
    assert app.reminders.update(rem.id, recurring=kind).anchor_at == rem.due_at


@pytest.mark.parametrize("kind", ["daily", "weekly", "monthly"])
@pytest.mark.parametrize(("offset", "starts"), [
    ("+02:00", ["20261025T023000"]),
    # Local time would name the first 02:30, so the second one is exported in UTC.
    ("+01:00", ["20261025T013000Z", None]),
])
@pytest.mark.parametrize("explicit_zone", [False, True])
def test_repeated_hour_in_autumn(
    app, zurich, clock, monkeypatch, kind, offset, starts, explicit_zone
):
    if explicit_zone:
        zone = tzstr("CET-1CEST,M3.5.0,M10.5.0/3", posix_offset=False)
        monkeypatch.setattr("lumos.reminders.LOCAL_TZ", zone)
    clock("2026-10-20T12:00:00+02:00")
    rem = app.reminders.add("x", when=f"2026-10-25 02:30{offset}", recurring=kind)
    following = {"daily": "10-26", "weekly": "11-01", "monthly": "11-25"}[kind]
    series = f"2026{following.replace('-', '')}T023000"
    assert _starts(app, rem) == [s or series for s in starts]
    clock("2026-10-25T00:31:00+00:00")  # after the first 02:30, before the second
    assert _due_dates(app, rem, 2) == ["10-25 02:30", f"{following} 02:30"]
