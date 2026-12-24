"""Desktop notifications."""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import timedelta

import pytest
from click.testing import CliRunner

import lumos.notify as notify_module
from lumos.cli import main
from lumos.notify import NotifyError, _command, send, summary


@pytest.fixture
def sent(monkeypatch):
    """Notifications that would have been shown."""
    messages = []
    monkeypatch.setattr("lumos.cli.send", lambda title, body: messages.append((title, body)))
    return messages


@pytest.fixture
def notify(app):
    def run():
        return CliRunner().invoke(main, ["--home", str(app.config.home), "notify"])

    return run


def test_each_due_date_is_announced_once(app, clock, sent, notify):
    clock("2026-01-15T08:00:00+00:00")
    app.reminders.add("tea", when="2026-01-15 09:00")
    app.reminders.add("later", when="2026-01-20 09:00")
    assert "Nothing new" in notify().output and sent == []
    clock("2026-01-15T09:00:00+00:00")
    assert "1 reminder" in notify().output
    assert "Nothing new" in notify().output
    assert sent == [("Lumos", "2026-01-15 09:00 tea")]


def test_snoozed_and_repeating_reminders_are_announced_again(app, clock, sent, notify):
    clock("2026-01-15T08:00:00+00:00")
    once = app.reminders.add("once", when="2026-01-15 09:00")
    daily = app.reminders.add("daily", when="2026-01-15 09:00", recurring="daily")
    now = clock("2026-01-15T10:00:00+00:00")
    notify()
    app.reminders.snooze(once.id, hours=1)
    app.reminders.complete(daily.id)
    app.reminders.update(daily.id, notes="keeps the due date")
    assert "Nothing new" in notify().output
    for hours, text in ((1, "once"), (23, "daily")):
        clock((now + timedelta(hours=hours)).isoformat())
        notify()
        assert sent[-1][1].endswith(text)
    assert len(sent) == 3


def test_completed_reminders_are_not_announced(app, clock, sent, notify):
    clock("2026-01-15T10:00:00+00:00")
    app.reminders.complete(app.reminders.add("x", when="2026-01-15 09:00").id)
    assert "Nothing new" in notify().output and sent == []


def test_failed_notification_is_repeated(app, clock, monkeypatch, notify):
    clock("2026-01-15T10:00:00+00:00")
    app.reminders.add("x", when="2026-01-15 09:00")

    def fail(title, body):
        raise NotifyError("no display")

    monkeypatch.setattr("lumos.cli.send", fail)
    result = notify()
    assert result.exit_code == 1 and "no display" in result.output
    assert len(app.reminders.to_notify()) == 1


def test_a_date_changed_while_notifying_is_announced(app, clock):
    clock("2026-01-15T10:00:00+00:00")
    r = app.reminders.add("x", when="2026-01-15 08:00")
    due = app.reminders.to_notify()
    app.reminders.update(r.id, when="2026-01-15 09:00")
    app.reminders.mark_notified(due)
    assert len(app.reminders.to_notify()) == 1


def test_many_reminders_make_one_notification(app):
    due = [app.reminders.add(f"r{i}", when="2026-01-15 09:00") for i in range(7)]
    title, body = summary(due)
    assert title == "Lumos: 7 reminders"
    assert body.splitlines()[0].endswith("r0") and body.splitlines()[-1] == "and 2 more"
    assert len(body.splitlines()) == 6
    assert "more" not in summary(due[:5])[1]


def test_text_is_reduced_to_one_short_line(app):
    r = app.reminders.add("a\n\tb\x00\x1b[31m " + "x" * 300, when="2026-01-15 09:00")
    line = summary([r])[1]
    assert line.startswith("2026-01-15 09:00 a b [31m x") and line.endswith("x…")
    assert len(line) == 17 + 120


HOSTILE = "--help \"; rm -rf ~; $(id) `id` ' </text> & 日本 ✓"


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_text_never_becomes_code(platform, monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 0, raising=False)
    command, env = _command(platform, "Lumos", HOSTILE)
    code = _command(platform, "Lumos", "")[0]
    if platform == "win32":
        assert command == code and env["LUMOS_BODY"] == HOSTILE
    elif platform == "darwin":
        assert command[:-1] == code[:-1] and command[-1] == HOSTILE
    else:
        assert command[:-2] == code[:-2] and command[-3] == "--"
        assert command[-1] == HOSTILE.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="uses notify-send")
def test_send_runs_the_program(tmp_path, monkeypatch):
    tool = tmp_path / "notify-send"
    tool.write_text(f'#!/bin/sh\nprintf "%s|" "$@" > "{tmp_path}/args"\n')
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    send("Lumos", HOSTILE)
    expected = _command("linux", "Lumos", HOSTILE)[0][1:]
    assert (tmp_path / "args").read_text(encoding="utf-8").split("|")[:-1] == expected
    tool.write_text("#!/bin/sh\necho no server >&2\nexit 1\n")
    with pytest.raises(NotifyError, match="notify-send failed: no server"):
        send("t", "b")
    tool.unlink()
    with pytest.raises(NotifyError, match="cannot run notify-send"):
        send("t", "b")


def test_a_hanging_program_is_an_error(monkeypatch):
    def hang(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(notify_module.subprocess, "run", hang)
    with pytest.raises(NotifyError, match="did not answer"):
        send("t", "b")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux session bus")
def test_session_bus_is_found_without_a_login_environment(monkeypatch):
    monkeypatch.setattr(notify_module.Path, "exists", lambda self: True)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    env = _command("linux", "t", "b")[1]
    assert env == {"DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{os.getuid()}/bus"}
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/custom")
    assert _command("linux", "t", "b")[1] == {}


def test_runs_without_a_console(tmp_path):
    """pythonw.exe, used for scheduled tasks on Windows, has no output streams."""
    code = (
        "import sys; sys.stdout = sys.stderr = None\n"
        "from lumos.cli import main\n"
        f"main(['--home', {str(tmp_path)!r}, 'notify'])"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=30)
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b"")


def test_notification_is_logged_once_and_late_ack_cannot_overwrite(app, clock):
    clock("2026-01-15T10:00:00+00:00")
    r = app.reminders.add("private note", when="2026-01-15 08:00")
    old = app.reminders.to_notify()
    app.reminders.update(r.id, when="2026-01-15 09:00")
    current = app.reminders.to_notify()
    app.reminders.mark_notified(current)
    app.reminders.mark_notified(current)
    app.reminders.mark_notified(old)
    assert app.reminders.to_notify() == []
    ack = [e for e in app.events.tail() if e.action == "notified"]
    assert [(e.kind, e.object_id, e.data) for e in ack] == [("reminder", r.id, {})]
    assert app.events.verify().ok


@pytest.mark.parametrize("change", [
    lambda reminders, i: reminders.update(i, when="2026-01-15 09:00"),
    lambda reminders, i: reminders.snooze(i, minutes=5),
    lambda reminders, i: reminders.complete(i),  # rolls to the next day
    lambda reminders, i: reminders.update(i, text="other"),
], ids=["new date", "snoozed", "rolled", "new text"])
def test_late_ack_does_not_hide_the_changed_reminder(app, clock, change):
    clock("2026-01-15T10:00:00+00:00")
    r = app.reminders.add("x", when="2026-01-15 08:00", recurring="daily")
    old = app.reminders.to_notify()
    change(app.reminders, r.id)
    clock("2026-01-16T10:00:00+00:00")
    app.reminders.mark_notified(old)
    assert [x.id for x in app.reminders.to_notify()] == [r.id]
    assert not any(e.action == "notified" for e in app.events.tail())


def test_old_receipt_cannot_hide_replacement_after_restore(app, tmp_path, clock):
    clock("2026-01-15T10:00:00+00:00")
    baseline = app.storage.write_backup(tmp_path / "empty.db")
    app.reminders.add("first", when="2026-01-15 09:00")
    old = app.reminders.to_notify()
    app.restore_from_file(baseline)
    new = app.reminders.add("second", when="2026-01-15 09:00")
    assert new.id == old[0].id and new.due_at == old[0].due_at
    app.reminders.mark_notified(old)
    assert [r.text for r in app.reminders.to_notify()] == ["second"]
    assert not any(e.action == "notified" for e in app.events.tail())
