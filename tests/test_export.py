from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta

import pytest
from click.testing import CliRunner
from dateutil.rrule import rrulestr

from lumos.cli import main
from lumos.export import export, write_file
from lumos.reminders import _as_local, next_occurrence

pytestmark = pytest.mark.usefixtures("zurich")


@pytest.fixture(autouse=True)
def _now(clock):
    clock("2026-01-15T12:00:00+01:00")


def _events(app):
    data = export(app, "ics")
    assert data.startswith(b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\n")
    assert data.endswith(b"END:VCALENDAR\r\n")
    assert b"\n" not in data.replace(b"\r\n", b"")
    assert all(len(line) <= 75 for line in data.split(b"\r\n"))
    text = data.decode("utf-8").replace("\r\n ", "")
    blocks = re.findall(r"BEGIN:VEVENT\r\n(.*?)BEGIN:VALARM", text, re.S)
    return [dict(l.split(":", 1) for l in b.splitlines()) for b in blocks]


def test_ics_single_reminder_and_task(app):
    app.reminders.add("Call", when="2026-06-01 09:00", notes="a\nb")
    app.reminders.complete(app.reminders.add("done", when="tomorrow").id)
    app.tasks.add("Site", "Publish", when="2026-02-01 10:00")
    app.tasks.add("Site", "No date")
    reminder, task = _events(app)
    assert reminder["DTSTART"] == "20260601T070000Z"
    assert (reminder["SUMMARY"], reminder["DESCRIPTION"]) == ("Call", "a\\nb")
    assert (task["DTSTART"], task["SUMMARY"]) == ("20260201T090000Z", "Site: Publish")


@pytest.mark.parametrize("recurring", ["daily", "weekly", "monthly"])
@pytest.mark.parametrize("day", [28, 29, 30, 31])
def test_ics_rule_yields_the_same_dates_as_lumos(app, recurring, day):
    r = app.reminders.add("x", when=f"2026-01-{day} 09:00", recurring=recurring)
    for _ in range(2):  # from the start, and from a clamped February
        (event,) = _events(app)
        start = datetime.strptime(event["DTSTART"], "%Y%m%dT%H%M%S")
        calendar = list(rrulestr(event["RRULE"], dtstart=start)[:40])
        assert calendar[0] == start == _as_local(r.due_at).replace(tzinfo=None)
        current, own = r.due_at, []
        for _ in range(40):
            own.append(_as_local(current).replace(tzinfo=None))
            current = next_occurrence(r.anchor_at, recurring, current)
        assert calendar == own
        r = app.reminders.complete(r.id)


def test_ics_snoozed_series_is_one_extra_event(app):
    r = app.reminders.add("x", when="2026-01-15 09:00", recurring="daily")
    app.reminders.snooze(r.id, hours=3)
    events = _events(app)
    assert len(events) == 2
    once, series = events
    assert once["DTSTART"] == "20260115T140000Z" and "RRULE" not in once
    assert series["DTSTART"] == "20260116T090000"
    assert once["UID"] != series["UID"]


def test_ics_uids_are_stable_and_unique(app):
    app.reminders.add("a", when="tomorrow")
    app.tasks.add("p", "b", when="tomorrow")
    uids = [e["UID"] for e in _events(app)]
    assert len(set(uids)) == 2
    app.reminders.update(1, text="changed")
    assert [e["UID"] for e in _events(app)] == uids


def test_ics_text_cannot_inject_lines(app):
    text = "a;b,c\\d\r\nEND:VEVENT\r\x07" + "ü€😀" * 40
    app.reminders.add(text, when="tomorrow")
    (event,) = _events(app)
    assert event["SUMMARY"] == "a\\;b\\,c\\\\d\\nEND:VEVENT\\n" + "ü€😀" * 40


def test_json_contains_everything(app):
    app.reminders.complete(app.reminders.add("ü", when="tomorrow").id)
    app.tasks.move(app.tasks.add("p", "t", notes="n").id, "done")
    data = json.loads(export(app, "json"))
    assert data["format_version"] == 1
    assert data["reminders"][0]["text"] == "ü"
    assert datetime.fromisoformat(data["reminders"][0]["due_at"]).utcoffset() == timedelta(0)
    assert data["tasks"][0]["status"] == "done" and data["tasks"][0]["notes"] == "n"


def test_markdown_shows_open_items_and_escapes_text(app):
    app.reminders.add("a\n# [x](y) <b>", when="2026-06-01 09:00", recurring="weekly")
    app.tasks.add("P", "open", priority=1, when="2026-02-01 10:00")
    app.tasks.move(app.tasks.add("Q", "closed").id, "done")
    text = export(app, "md").decode()
    assert "- [ ] 2026-06-01 09:00 a \\# \\[x\\](y) \\<b\\> (weekly)" in text
    assert "- [ ] 1: open (inbox, high priority, due 2026-02-01 10:00)" in text
    assert "closed" not in text and "## Q" not in text


def test_cli_writes_exact_bytes_and_does_not_overwrite(app, tmp_path):
    app.reminders.add("x", when="tomorrow")
    out = tmp_path / "x.ics"
    run = lambda *a: CliRunner().invoke(main, ["export", "-f", "ics", *a])  # noqa: E731
    assert run().stdout_bytes == export(app, "ics")
    assert run("-o", str(out)).exit_code == 0
    assert out.read_bytes() == export(app, "ics")
    assert run("-o", str(out)).exit_code == 1
    assert run("-o", str(out), "--force").exit_code == 0


def test_unknown_format(app):
    with pytest.raises(ValueError):
        export(app, "xml")


@pytest.mark.parametrize("step", ["os.fsync", "os.replace"])
def test_failed_overwrite_keeps_the_old_file(tmp_path, monkeypatch, step):
    path = tmp_path / "x.ics"
    write_file(path, b"old", overwrite=False)

    def full(*args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(step, full)
    with pytest.raises(OSError):
        write_file(path, b"new", overwrite=True)
    with pytest.raises(OSError):
        write_file(tmp_path / "y.ics", b"new", overwrite=False)
    assert path.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["x.ics"]


def test_existing_files_are_only_overwritten_on_request(tmp_path):
    write_file(tmp_path / "x", b"old", overwrite=False)
    with pytest.raises(FileExistsError):
        write_file(tmp_path / "x", b"new", overwrite=False)
    assert (tmp_path / "x").read_bytes() == b"old"


@pytest.mark.skipif(os.name == "nt", reason="POSIX links, permissions and pipes")
def test_overwrite_keeps_links_and_permissions(tmp_path):
    shared, link = tmp_path / "shared.ics", tmp_path / "link.ics"
    write_file(shared, b"old", overwrite=False)
    assert shared.stat().st_mode & 0o777 == 0o600
    shared.chmod(0o644)
    link.symlink_to(shared)
    write_file(link, b"new", overwrite=True)
    assert link.is_symlink() and shared.read_bytes() == b"new"
    assert shared.stat().st_mode & 0o777 == 0o644
    shared.unlink()
    write_file(link, b"again", overwrite=True)
    assert link.is_symlink() and shared.read_bytes() == b"again"
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
    write_file(pipe, b"new", overwrite=True)
    assert pipe.is_fifo() and os.read(reader, 10) == b"new"
    os.close(reader)


@pytest.mark.skipif(os.name == "nt", reason="needs hard links")
def test_overwrite_swaps_the_file_instead_of_rewriting_it(tmp_path):
    write_file(tmp_path / "x", b"old", overwrite=False)
    os.link(tmp_path / "x", tmp_path / "same file")
    write_file(tmp_path / "x", b"new", overwrite=True)
    assert (tmp_path / "x").read_bytes() == b"new"
    assert (tmp_path / "same file").read_bytes() == b"old"


def test_a_directory_is_never_replaced(tmp_path):
    with pytest.raises(OSError):
        write_file(tmp_path, b"", overwrite=True)
    assert tmp_path.is_dir()
