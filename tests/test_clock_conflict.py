from datetime import datetime, timezone

import pytest

from lumos.reminders import parse_when


@pytest.mark.parametrize(
    "text",
    [
        "morgen 18:30 Uhr 45",
        "heute 9 Uhr 99",
        "morgen 9.15 Uhr 30",
        "heute 09:20 Uhr 00",
    ],
)
def test_invalid_clock(text):
    with pytest.raises(ValueError, match="could not parse"):
        parse_when(text, now=datetime(2026, 12, 23, 10, tzinfo=timezone.utc))


THURSDAY = datetime(2026, 1, 15, 10, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "text",
    [
        # dateutil keeps the last time.
        "morgen 9:00 18:00",
        "morgen 9:00 9:00",
        "morgen um 9 Uhr um 10 Uhr",
        "morgen 9 Uhr 10:30",
        "9 Uhr am Freitag 10 Uhr",
        "2026-06-01 09:00 18 Uhr",
        "2026-06-01T09:00 um 18",
        "20260601T0900 um 18",
        "friday at 9 at 10",
        "tomorrow 9am 10pm",
        "tomorrow 9:00 am pm",
        "tomorrow 10:30 9pm",
        "tomorrow 9h 10h",
        "tomorrow 9h 9h30",
        "tomorrow 9h 10pm",
        "tomorrow 9:30 45m",
        "tomorrow 9:30:10 20s",
        "tomorrow 9:00 UTC 10:00",
        "tomorrow 9:00+01:00 10:00",
    ],
)
def test_two_times_are_never_cut_down_to_one(text):
    with pytest.raises(ValueError, match="more than one time"):
        parse_when(text, now=THURSDAY)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("morgen 01.06.2026 9:00", "more than one date"),
        ("heute Freitag 9:00", "more than one date"),
        ("01.06.2026 02.06.2026", "more than one date"),  # was 00:26 on the 2nd
        ("10. M\u00e4rz 2026 2026-06-01", "more than one date"),
        ("Dienstag, 01.06.2026", "weekday does not match"),
        ("Freitag Montag 9:00", "weekday does not match"),
    ],
)
def test_contradicting_dates_are_rejected(text, reason):
    with pytest.raises(ValueError, match=reason):
        parse_when(text, now=THURSDAY)


@pytest.mark.parametrize("date", [
    "Montag, 1. Juni 2026", "Montag, 01.06.2026", "am 01.06.2026", "2026-06-01",
])
@pytest.mark.parametrize(("time", "expected"), [
    ("um 18 Uhr", "18:00:00"), ("um 18.30 Uhr", "18:30:00"), ("18 Uhr 30", "18:30:00"),
    ("um 9", "09:00:00"), ("9:15 pm", "21:15:00"), ("9h30", "09:30:00"),
    ("9h 30m", "09:30:00"), ("18:30:10", "18:30:10"), ("9:30 5s", "09:30:05"),
    ("18:30 +00:00", "18:30:00"), ("18:30 UTC", "18:30:00"), ("1830", "18:30:00"),
])
def test_one_date_and_one_time_stay_valid(date, time, expected):
    want = datetime.fromisoformat(f"2026-06-01T{expected}+00:00")
    assert parse_when(f"{date} {time}", now=THURSDAY) == want


@pytest.mark.parametrize("text", [
    "morgen Freitag 9 Uhr", "Freitag 16.01.2026 9 Uhr", "9 Uhr am Freitag", "morgen um 9 Uhr",
])
def test_a_weekday_may_confirm_the_date(text):
    assert parse_when(text, now=THURSDAY) == datetime(2026, 1, 16, 9, tzinfo=timezone.utc)
