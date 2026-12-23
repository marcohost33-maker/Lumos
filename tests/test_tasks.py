from __future__ import annotations

import time

import pytest
from click.testing import CliRunner

from lumos.cli import main

NOW = "2026-05-08T12:00:00+00:00"


@pytest.fixture(autouse=True)
def _now(clock):
    clock(NOW)


def test_life_of_a_task(app):
    t = app.tasks.add(" Site ", " Write text ", when="tomorrow", priority=1)
    assert (t.project, t.title, t.status) == ("Site", "Write text", "inbox")
    assert app.tasks.move(t.id, "active").closed_at is None
    assert app.tasks.move(t.id, "done").closed_at is not None
    assert app.tasks.list() == []
    with pytest.raises(ValueError, match="reopen"):
        app.tasks.move(t.id, "active")
    reopened = app.tasks.reopen(t.id)
    assert (reopened.status, reopened.closed_at) == ("planned", None)
    with pytest.raises(ValueError, match="not closed"):
        app.tasks.reopen(t.id)


@pytest.mark.parametrize(
    "kwargs",
    [{"project": " "}, {"title": ""}, {"priority": 4}, {"status": "done"},
     {"status": "x"}, {"when": "gibberish"}],
)
def test_add_rejects_bad_values(app, kwargs):
    with pytest.raises(ValueError):
        app.tasks.add(**{"project": "p", "title": "t", **kwargs})
    assert app.tasks.list() == [] and app.events.tail() == []


def test_blocked_task_cannot_be_done_until_its_blocker_is_closed(app):
    a = app.tasks.add("p", "a")
    b = app.tasks.add("p", "b", blocked_by=a.id)
    with pytest.raises(ValueError, match="blocked by #1"):
        app.tasks.move(b.id, "done")
    app.tasks.move(a.id, "rejected")
    assert app.tasks.move(b.id, "done").status == "done"


def test_blocking_cycles_and_dangling_blockers_are_refused(app):
    a = app.tasks.add("p", "a")
    b = app.tasks.add("p", "b", blocked_by=a.id)
    c = app.tasks.add("p", "c", blocked_by=b.id)
    for blocker in (a.id, b.id, c.id):
        with pytest.raises(ValueError, match="block each other"):
            app.tasks.update(a.id, blocked_by=blocker)
    with pytest.raises(KeyError):
        app.tasks.add("p", "d", blocked_by=99)
    with pytest.raises(ValueError, match="depends on"):
        app.tasks.delete(a.id)
    app.tasks.update(b.id, blocked_by=None)
    app.tasks.delete(a.id)
    assert app.tasks.get(a.id) is None


def test_update_changes_only_what_is_given(app):
    t = app.tasks.add("p", "t", when="tomorrow", notes="n")
    assert app.tasks.update(t.id) == t
    u = app.tasks.update(t.id, title="new", when=None)
    assert (u.title, u.due_at, u.notes, u.project) == ("new", None, "n", "p")


def test_project_names_ignore_case(app):
    app.tasks.add("Lumos", "a")
    app.tasks.add("lumos", "b")
    assert len(app.tasks.projects()) == 1
    assert len(app.tasks.list(project="LUMOS")) == 2
    assert len(app.tasks.recover("LUMOS").open) == 2
    app.tasks.add("Übung", "c")
    assert app.tasks.add("übung", "d").project == "Übung"
    assert app.tasks.update(1, project="ÜBUNG").project == "Übung"
    assert len(app.tasks.list(project="übung")) == 3


# --------------------------------------------------------------------------- #
# Recovery view
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("tasks", "light", "next_title"),
    [
        ([dict(title="a", status="planned")], "green", "a"),
        ([dict(title="a", when="2026-05-08 11:00")], "red", "a"),
        ([dict(title="a", when="2026-05-10 11:59")], "yellow", "a"),
        ([dict(title="a", when="2026-05-10 12:00")], "green", "a"),
        ([dict(title="a", when="tomorrow", status="review")], "green", "a"),
        ([dict(title="a", status="waiting")], "blue", None),
        ([dict(title="a"), dict(title="b", blocked_by=1)], "yellow", "a"),
        ([dict(title="a", status="planned", priority=1), dict(title="b", status="active")],
         "green", "b"),
        ([dict(title="a", priority=3), dict(title="b", priority=1)], "green", "b"),
        # Overdue work comes first, whatever its status.
        ([dict(title="a", status="active"), dict(title="b", when="2026-05-07")],
         "red", "b"),
    ],
)
def test_recovery(app, tasks, light, next_title):
    for t in tasks:
        app.tasks.add("p", **t)
    s = app.tasks.recover("p")
    assert s.light == light
    assert (s.next_step.title if s.next_step else None) == next_title


def test_recovery_of_idle_and_finished_projects(app, clock):
    a = app.tasks.add("p", "a")
    clock("2026-05-22T11:59:00+00:00")
    assert app.tasks.recover("p").light == "green"
    clock("2026-05-22T12:00:00+00:00")
    s = app.tasks.recover("p")
    assert (s.light, s.reasons) == ("blue", ["no change for 14 days"])
    app.tasks.move(a.id, "done")
    s = app.tasks.recover("p")
    assert (s.light, s.last_done.title, s.next_step) == ("done", "a", None)
    with pytest.raises(KeyError):
        app.tasks.recover("unknown")


def test_blocker_in_another_project_counts(app):
    a = app.tasks.add("one", "a")
    app.tasks.add("two", "b", blocked_by=a.id)
    assert app.tasks.recover("two").light == "blue"
    app.tasks.move(a.id, "done")
    assert app.tasks.recover("two").light == "green"


def test_recovery_is_fast(app):
    with app.storage.transaction() as cur:
        cur.executemany(
            "INSERT INTO tasks (project, title, status, priority, created_at, updated_at)"
            " VALUES (?, 't', 'planned', 2, ?, ?)",
            [(f"p{i % 20}", NOW, NOW) for i in range(10_000)],
        )
    start = time.perf_counter()
    assert len(app.tasks.recover("p3").open) == 500
    assert len(app.tasks.recover_all()) == 20
    assert time.perf_counter() - start < 2  # target from the roadmap


def test_recover_all_equals_one_by_one(app):
    a = app.tasks.add("b", "x", when="2026-05-07")
    app.tasks.add("a", "y", blocked_by=a.id)
    app.tasks.move(app.tasks.add("c", "z").id, "done")
    assert app.tasks.recover_all() == [app.tasks.recover(p) for p in ("a", "b", "c")]


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _run(*args, code=0):
    result = CliRunner().invoke(main, args)
    assert result.exit_code == code, result.output
    return result.output


def test_cli_round_trip(tmp_home):
    assert "Nothing on the agenda" in _run("agenda")
    assert "No tasks." in _run("task", "list")
    _run("task", "add", "Site", "Write text", "-w", "today 18:00", "-p", "high")
    _run("task", "add", "Site", "Publish", "--after", "1", "-n", "check links")
    _run("task", "add", "Garden", "Buy seeds")
    _run("remind", "add", "Call", "-w", "today 15:00")
    agenda = _run("agenda")
    assert "Call" in agenda and "Write text" in agenda and "Buy seeds" in agenda
    assert agenda.count("Write text") == 1
    assert "Publish" not in agenda
    assert "check links" in _run("task", "list", "--project", "site")
    assert "still blocked by #1" in _run("task", "move", "2", "done", code=1)
    _run("task", "move", "1", "done")
    snapshot = _run("recover", "Site")
    assert "Status:       green" in snapshot
    assert "Next step:    #2" in snapshot and "Last done:    #1" in snapshot
    assert "(inbox, low" in _run("task", "update", "2", "-p", "low", "--after", "none")
    assert "planned" in _run("task", "reopen", "1")
    _run("task", "delete", "2")
    assert "Error: no task with id=2" in _run("task", "delete", "2", code=1)
    assert "no project named" in _run("recover", "nope", code=1)
    assert "2 open" in _run("status")
