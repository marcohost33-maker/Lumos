from __future__ import annotations

import sqlite3

import pytest
from click.testing import CliRunner

from lumos.cli import main
from lumos.events import GENESIS


@pytest.fixture
def filled(app):
    a = app.reminders.add("SECRET text", when="in 1 hour", notes="SECRET note")
    b = app.reminders.add("SECRET daily", when="in 1 hour", recurring="daily")
    app.reminders.snooze(a.id, minutes=5)
    app.reminders.update(a.id, text="SECRET new", notes=None)
    app.reminders.complete(a.id)
    app.reminders.complete(b.id)
    app.reminders.clear_completed()
    app.reminders.delete(b.id)
    t = app.tasks.add("SECRET project", "SECRET title", notes="SECRET")
    app.tasks.update(t.id, title="SECRET other")
    app.tasks.move(t.id, "done")
    app.tasks.reopen(t.id)
    app.tasks.delete(t.id)
    return app


def test_every_change_is_logged_without_its_content(filled):
    events = filled.events.tail(100)
    assert [(e.kind[0], e.action) for e in events] == [
        ("r", "created"), ("r", "created"), ("r", "snoozed"), ("r", "updated"),
        ("r", "completed"), ("r", "rolled"), ("r", "cleared"), ("r", "deleted"),
        ("t", "created"), ("t", "updated"), ("t", "moved"), ("t", "moved"),
        ("t", "deleted"),
    ]
    assert events[3].data == {"fields": ["text", "notes"]}
    assert events[10].data == {"from": "inbox", "to": "done"}
    rows = filled.storage.conn.execute("SELECT * FROM events").fetchall()
    assert "SECRET" not in str([tuple(r) for r in rows])
    assert filled.events.verify().ok


def test_no_change_means_no_entry(app):
    r = app.reminders.add("x", when="in 1 hour")
    app.reminders.update(r.id)
    app.reminders.delete(99)
    app.reminders.clear_completed()
    assert len(app.events.tail()) == 1


@pytest.mark.parametrize(
    "tampering",
    [
        "UPDATE events SET action = 'x' WHERE seq = 5",
        "UPDATE events SET at = '2020-01-01T00:00:00+00:00' WHERE seq = 5",
        "UPDATE events SET object_id = 7 WHERE seq = 5",
        "UPDATE events SET data = '{\"a\":1}' WHERE seq = 5",
        "UPDATE events SET hash = prev_hash WHERE seq = 5",
        "UPDATE events SET prev_hash = hash WHERE seq = 5",
        "UPDATE events SET seq = 99 WHERE seq = 13",
        "DELETE FROM events WHERE seq = 5",
        "DELETE FROM events WHERE seq = 1",
    ],
)
def test_tampering_is_detected(filled, tampering):
    filled.storage.conn.execute(tampering)
    assert not filled.events.verify().ok


def test_a_cut_off_end_needs_the_expected_head(filled):
    assert filled.events.verify(expect=GENESIS).ok is False
    head = filled.events.verify().head
    filled.reminders.add("later", when="in 1 hour")
    assert filled.events.verify(expect=head).ok  # the log may grow
    filled.storage.conn.execute("DELETE FROM events WHERE seq > 10")
    assert filled.events.verify().ok  # documented limit
    result = filled.events.verify(expect=head)
    assert not result.ok and "expected head" in result.problem


def test_entry_and_change_are_saved_together(app, monkeypatch):
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(app.reminders.events, "append", fail)
    with pytest.raises(sqlite3.OperationalError):
        app.reminders.add("x", when="in 1 hour")
    assert app.reminders.list() == []


def test_cli(filled):
    run = lambda *a: CliRunner().invoke(main, ["log", *a])  # noqa: E731
    assert "deleted task #1" in run("show", "--limit", "1").output
    head = filled.events.verify().head
    assert head in run("verify", "--expect", head).output
    assert "--expect" in run("verify").output
    assert run("verify", "--expect", "abc").exit_code == 1
