"""Local wall time across daylight-saving changes, and date notations."""
from __future__ import annotations

import itertools
import random
from datetime import datetime, timedelta

import pytest

from lumos.reminders import _as_local, next_occurrence, parse_when

pytestmark = pytest.mark.usefixtures("zurich")

WINTER = "2026-01-15T14:34:56+01:00"
SUMMER = "2026-07-15T14:34:56+02:00"


def _at(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


@pytest.mark.parametrize(
    ("now", "text", "expected"),
    [
        # The offset is that of the target date, not today's.
        (WINTER, "2026-06-01 09:00", "2026-06-01T09:00+02:00"),
        (SUMMER, "2026-12-24 18:00", "2026-12-24T18:00+01:00"),
        ("2026-03-28T12:00:00+01:00", "tomorrow 9am", "2026-03-29T09:00+02:00"),
        ("2026-10-24T12:00:00+02:00", "tomorrow", "2026-10-25T09:00+01:00"),
        # Days are calendar days, hours are elapsed time.
        ("2026-03-28T12:00:00+01:00", "in 1 day", "2026-03-29T12:00+02:00"),
        ("2026-03-28T12:00:00+01:00", "in 24 hours", "2026-03-29T13:00+02:00"),
        # No time given means 09:00; nothing leaks in from the current time.
        (WINTER, "2026-06-01", "2026-06-01T09:00+02:00"),
        (WINTER, "friday", "2026-01-16T09:00+01:00"),
        (WINTER, "18:00", "2026-01-15T18:00+01:00"),
        (WINTER, "tomorrow 9am", "2026-01-16T09:00+01:00"),
        (WINTER, "2026-06-01 00:00", "2026-06-01T00:00+02:00"),
        (WINTER, "2026-06-01 23:00", "2026-06-01T23:00+02:00"),
        # dd.mm. is day-first, slashes keep dateutil's month-first reading.
        (WINTER, "01.06.2026 09:00", "2026-06-01T09:00+02:00"),
        (WINTER, "1.6.2026", "2026-06-01T09:00+02:00"),
        (WINTER, "01.06.26", "2026-06-01T09:00+02:00"),
        (WINTER, "01. 06. 2026 18:00", "2026-06-01T18:00+02:00"),
        (WINTER, "18:00 01.06.2026", "2026-06-01T18:00+02:00"),
        (WINTER, "Mon 01.06.2026", "2026-06-01T09:00+02:00"),
        (WINTER, "2026.06.01", "2026-06-01T09:00+02:00"),
        (WINTER, "06/01/2026 09:00", "2026-06-01T09:00+02:00"),
        # Numbers whose meaning is clear.
        (WINTER, "tomorrow at 9", "2026-01-16T09:00+01:00"),
        (WINTER, "friday at 10.30", "2026-01-16T10:30+01:00"),
        (WINTER, "friday at 9 pm", "2026-01-16T21:00+01:00"),
        (WINTER, "24 Dec at 18", "2026-12-24T18:00+01:00"),
        (WINTER, "at 06/01/2026", "2026-06-01T09:00+02:00"),
        (WINTER, "06/01/26", "2026-06-01T09:00+02:00"),
        (WINTER, "20260601", "2026-06-01T09:00+02:00"),
        (WINTER, "24th", "2026-01-24T09:00+01:00"),
        (WINTER, "1 June", "2026-06-01T09:00+02:00"),
        ("2028-01-15T12:00:00+01:00", "29 Feb", "2028-02-29T09:00+01:00"),
        # German.
        (WINTER, "morgen", "2026-01-16T09:00+01:00"),
        (WINTER, "Heute 18 Uhr", "2026-01-15T18:00+01:00"),
        (WINTER, "morgen um 9 Uhr 30", "2026-01-16T09:30+01:00"),
        (WINTER, "übermorgen um 18.30 Uhr", "2026-01-17T18:30+01:00"),
        (WINTER, "ÜBERMORGEN", "2026-01-17T09:00+01:00"),
        (WINTER, "in 2 Tagen", "2026-01-17T14:34:56+01:00"),
        (WINTER, "in einer Woche", "2026-01-22T14:34:56+01:00"),
        (WINTER, "in 1 Stunde", "2026-01-15T15:34:56+01:00"),
        (WINTER, "in 30 Minuten", "2026-01-15T15:04:56+01:00"),
        (WINTER, "am Freitag um 9:15", "2026-01-16T09:15+01:00"),
        (WINTER, "Mittwoch 7 Uhr", "2026-01-21T07:00+01:00"),
        (WINTER, "morgen um 9", "2026-01-16T09:00+01:00"),
        (WINTER, "am 01.06.2026 um 9 Uhr", "2026-06-01T09:00+02:00"),
        (WINTER, "1. Juni 2026", "2026-06-01T09:00+02:00"),
        (WINTER, "9 Uhr 10. März 2026", "2026-03-10T09:00+01:00"),
        (WINTER, "9 Uhr 10 März 2026", "2026-03-10T09:00+01:00"),
        (WINTER, "in an hour", "2026-01-15T15:34:56+01:00"),
        (WINTER, "9 am friday", "2026-01-16T09:00+01:00"),
        (WINTER, "9 am 2026-06-01", "2026-06-01T09:00+02:00"),
        (WINTER, "31 may 2026", "2026-05-31T09:00+02:00"),
        # An explicit offset wins.
        (WINTER, "2026-06-01 09:00 UTC+02:00", "2026-06-01T09:00+02:00"),
        (WINTER, "2026-06-01 09:00 GMT-3", "2026-06-01T09:00-03:00"),
        (WINTER, "2026-06-01T09:00:00+00:00", "2026-06-01T09:00+00:00"),
        (WINTER, "2026-06-01 09:00 UTC", "2026-06-01T09:00+00:00"),
        # A wall time that is skipped or repeated uses the offset before the
        # change.
        (WINTER, "2026-03-29 02:30", "2026-03-29T02:30+01:00"),
        (WINTER, "2026-10-25 02:30", "2026-10-25T02:30+02:00"),
    ],
)
def test_parse_when(now, text, expected):
    assert parse_when(text, now=_at(now)) == _at(expected)


@pytest.mark.parametrize(
    "text", ["2026-13-45", "in 99999999999 days", "31.02.2026", "01.06.", "01.06. 18:00",
             "01.06.18:00", "Mon 01.06. 18:00", "01.13.2026",
             "2026-06-01 09:00 EST", "9", "10.30", "18,30", "2026", "1030", "tomorrow 9",
             "tomorrow 10.30", "friday 10.30", "friday 10", "24 Dec 18", "30 minutes",
             "June 2026", "june", "friday 2026", "tomorrow at 25", "9999-06-01",
             "morgen 9", "nächsten Montag", "heute Abend", "25 Uhr", "1.6.18 Uhr",
             "in zwei Tagen", "9 Uhr 30 Uhr"],
)
def test_unclear_or_impossible_dates_are_value_errors(text):
    with pytest.raises(ValueError, match="could not parse"):
        parse_when(text)


def test_any_text_gives_a_date_or_a_value_error():
    pieces = ["in", "tomorrow", "today", "01.06.2026", "9:00", "9am", "31", "-1", "0",
              ".", ":", "/", "T", "Z", "+02:00", "99999999999", "friday", "feb", "é",
              "\u0660", "\x00", "days", "w", "Uhr", "um", "am", "Mai", "Montag", "eine",
              "Tage", "9999-12-31", "0001-01-01", "1969-12-31"]
    rng = random.Random(0)
    for _ in range(3000):
        text = rng.choice(["", " "]).join(rng.choices(pieces, k=rng.randint(1, 4)))
        try:
            assert parse_when(text, now=_at(WINTER)).utcoffset() == timedelta(0), text
        except ValueError:
            pass


def test_every_weekday_works_on_every_day():
    for year, day in itertools.product(range(2026, 2038), (1, 15, 31)):
        now = _at(f"{year}-01-{day:02}T12:00:00+01:00")
        for number, name in enumerate(["mon", "tue", "wed", "thu", "fri", "sat", "sun"]):
            local = _as_local(parse_when(f"{name} 10:15", now=now))
            assert local.weekday() == number and (local.hour, local.minute) == (10, 15)
            assert 0 <= (local.date() - now.date()).days < 7


@pytest.mark.parametrize("recurring", ["daily", "weekly", "monthly"])
@pytest.mark.parametrize("hour", [0, 9, 23])
def test_series_keeps_its_local_time_all_year(recurring, hour):
    start = parse_when(f"2026-01-15 {hour:02}:30", now=_at(WINTER))
    current, count = start, 0
    while current < start + timedelta(days=364):
        following = next_occurrence(start, recurring, current)
        assert following > current
        local = _as_local(following)
        assert (local.hour, local.minute) == (hour, 30)
        current, count = following, count + 1
    assert count == {"daily": 364, "weekly": 52, "monthly": 12}[recurring]


def test_monthly_series_returns_to_its_day_after_short_months(app, clock):
    clock("2026-01-20T12:00:00+01:00")
    r = app.reminders.add("rent", when="2026-01-31 09:00", recurring="monthly")
    days = []
    for _ in range(5):
        r = app.reminders.complete(r.id)
        days.append(f"{_as_local(r.due_at):%m-%d %H:%M}")
    assert days == ["02-28 09:00", "03-31 09:00", "04-30 09:00", "05-31 09:00", "06-30 09:00"]


def test_completing_a_long_overdue_series_skips_to_the_future(app, clock):
    clock("2020-01-01T12:00:00+01:00")
    for recurring in ("daily", "weekly", "monthly"):
        app.reminders.add(recurring, when="2020-01-02 09:00", recurring=recurring)
    now = clock("2026-07-15T14:00:00+02:00")
    for r in app.reminders.list():
        rolled = app.reminders.complete(r.id)
        assert rolled.due_at == next_occurrence(r.due_at, r.recurring, now)
        assert now < rolled.due_at <= now + timedelta(days=31)


def test_snooze_postpones_one_occurrence_not_the_series(app, clock):
    clock("2026-01-15T09:05:00+01:00")
    r = app.reminders.add("pill", when="today 09:00", recurring="daily")
    r = app.reminders.snooze(r.id, hours=2)
    assert r.due_at == _at("2026-01-15T11:05+01:00")
    clock("2026-01-15T11:10:00+01:00")
    assert app.reminders.complete(r.id).due_at == _at("2026-01-16T09:00+01:00")


def test_new_date_or_rhythm_starts_a_new_series(app, clock):
    clock("2026-01-15T08:00:00+01:00")
    r = app.reminders.add("x", when="today 09:00", recurring="daily")
    app.reminders.update(r.id, when="today 10:00")
    assert app.reminders.complete(r.id).due_at == _at("2026-01-16T10:00+01:00")
    assert app.reminders.update(r.id, recurring=None).anchor_at is None
    app.reminders.update(r.id, recurring="weekly")
    assert app.reminders.complete(r.id).due_at == _at("2026-01-23T10:00+01:00")


def test_setting_the_same_rhythm_again_keeps_the_series(app, clock):
    clock("2026-01-20T12:00:00+01:00")
    r = app.reminders.add("rent", when="2026-01-31 09:00", recurring="monthly")
    app.reminders.complete(r.id)
    app.reminders.update(r.id, recurring="monthly", text="Rent")
    assert app.reminders.complete(r.id).due_at == _at("2026-03-31T09:00+02:00")


@pytest.mark.parametrize("duration", [{}, {"minutes": -30}, {"days": 10**12}])
def test_snooze_rejects_useless_durations(app, duration):
    r = app.reminders.add("x", when="tomorrow")
    with pytest.raises(ValueError, match="snooze"):
        app.reminders.snooze(r.id, **duration)
    assert app.reminders.get(r.id) == r


def test_today_ends_at_local_midnight_on_the_day_of_the_change(app, clock):
    from click.testing import CliRunner

    from lumos.cli import main

    clock("2026-10-25T01:00:00+02:00")  # this day has 25 hours
    app.reminders.add("late today", when="2026-10-25 23:30")
    app.reminders.add("next day", when="2026-10-26 00:00")
    out = CliRunner().invoke(main, ["remind", "today"]).output
    assert "late today" in out and "next day" not in out
