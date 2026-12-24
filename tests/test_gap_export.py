from dataclasses import replace
import pytest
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
