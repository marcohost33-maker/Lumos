"""Backups must be complete, and a restore must never lose data."""
from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest
from click.testing import CliRunner

import lumos.storage as storage_module
from lumos import Lumos, StorageError
from lumos.cli import main
from lumos.storage import SCHEMA_VERSION, Storage

V1_SCHEMA = """
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL,
        due_at TEXT NOT NULL, created_at TEXT NOT NULL, completed_at TEXT,
        recurring TEXT, notes TEXT);
    INSERT INTO meta VALUES ('schema_version', '1');
    INSERT INTO reminders (text, due_at, created_at, recurring) VALUES
        ('old', '2026-01-31T08:00:00+00:00', '2026-01-01T00:00:00+00:00', 'monthly');
"""


def _sqlite(path, script):
    conn = sqlite3.connect(path)
    conn.executescript(script)
    conn.close()
    return path


def _texts(app):
    return {r.text for r in app.reminders.list()}


def _intact(app):
    try:
        return app.storage.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    except sqlite3.DatabaseError:
        return False


@pytest.fixture
def backup(app, tmp_path):
    app.reminders.add("from backup", when="in 1 hour")
    path = app.storage.write_backup(tmp_path / "b.db")
    app.reminders.add("newer", when="in 1 hour")
    return path


def test_backup_contains_changes_another_reader_keeps_in_the_wal(
    config, tmp_path, monkeypatch
):
    monkeypatch.setattr(storage_module, "wal_is_safe", lambda: True)
    with Lumos(config=config) as app:
        app.reminders.add("old", when="in 1 hour")
        reader = sqlite3.connect(config.db_path)
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM reminders").fetchall()
        app.reminders.add("new", when="in 1 hour")
        path = app.storage.write_backup(tmp_path / "b.db")
        reader.close()

    copy = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    assert {t for (t,) in copy.execute("SELECT text FROM reminders")} == {"old", "new"}
    copy.close()
    assert [p.name for p in tmp_path.glob("b.db*")] == ["b.db"]  # self-contained


def test_backup_does_not_overwrite(app, backup):
    before = backup.read_bytes()
    with pytest.raises(StorageError, match="already exists"):
        app.storage.write_backup(backup)
    assert backup.read_bytes() == before


def test_restore_replaces_data_and_keeps_a_copy(app, backup):
    mode = app.storage.conn.execute("PRAGMA journal_mode").fetchone()
    safety_copy = app.restore_from_file(backup)
    assert _texts(app) == {"from backup"}
    assert app.storage.conn.execute("PRAGMA journal_mode").fetchone() == mode
    assert app.events.tail(1)[0].action == "restored" and app.events.verify().ok
    app.restore_from_file(safety_copy)  # and back again
    assert _texts(app) == {"from backup", "newer"}


def test_restore_reaches_other_open_connections(app, config, backup):
    with Lumos(config=config) as other:
        assert len(_texts(other)) == 2
        app.restore_from_file(backup)
        assert _texts(other) == {"from backup"}
    with Lumos(config=config) as later:
        assert _texts(later) == {"from backup"}


def test_restore_gives_up_on_a_locked_database(app, config, backup, monkeypatch):
    copy = storage_module._copy_database
    monkeypatch.setattr(
        storage_module, "_copy_database", lambda s, d: copy(s, d, timeout=0.2)
    )
    app.storage.conn.execute("PRAGMA busy_timeout = 50")
    writer = sqlite3.connect(config.db_path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(StorageError, match="in use"):
            app.restore_from_file(backup)
    finally:
        writer.close()
    assert _texts(app) == {"from backup", "newer"}


def _junk(path):
    path.write_bytes(b"not a database, just some text " * 200)


def _truncated(path):
    data = path.read_bytes()
    path.write_bytes(data[: len(data) // 2])


def _foreign(path):
    path.unlink()
    _sqlite(path, "CREATE TABLE other (x); INSERT INTO other VALUES (1);")


def _newer(path):
    _sqlite(path, "UPDATE meta SET value = '99' WHERE key = 'schema_version'")


def _run_sql(script):
    return lambda path: _sqlite(path, script)


@pytest.mark.parametrize(
    "spoil",
    [
        _junk, _truncated, _foreign, _newer,
        lambda p: p.write_bytes(b""),
        lambda p: p.unlink(),
        _run_sql("ALTER TABLE tasks DROP COLUMN priority")
        if sqlite3.sqlite_version_info >= (3, 35)
        else _foreign,
        _run_sql("DROP TABLE events"),
        _run_sql(  # opens fine, but the index no longer matches its table
            "PRAGMA writable_schema = ON; UPDATE sqlite_master SET sql ="
            " 'CREATE INDEX idx_reminders_due ON reminders(text)'"
            " WHERE name = 'idx_reminders_due'"
        ),
        _run_sql(
            "CREATE TRIGGER t AFTER INSERT ON reminders BEGIN DELETE FROM tasks; END"
        ),
        _run_sql(
            "INSERT INTO tasks (project, title, status, priority, blocked_by,"
            " created_at, updated_at) VALUES ('p', 't', 'inbox', 2, 99, '', '')"
        ),
    ],
)
def test_unusable_backup_changes_nothing(app, config, backup, spoil):
    spoil(backup)
    with pytest.raises(StorageError):
        app.restore_from_file(backup)
    assert _texts(app) == {"from backup", "newer"}
    assert not (config.home / "backups").exists()


def test_restore_repairs_a_partly_damaged_database(app, config, backup):
    for i in range(200):
        app.reminders.add(f"filler {i}" * 20, when="in 1 hour")
    app.close()
    with open(config.db_path, "r+b") as f:
        f.seek(config.db_path.stat().st_size // 2 // 4096 * 4096)
        f.write(b"\xff" * 4096)
    with Lumos(config=config) as damaged:
        assert not _intact(damaged)
        before = damaged.storage.conn.execute("PRAGMA page_count").fetchone()[0]
        safety_copy = damaged.restore_from_file(backup)
        assert _texts(damaged) == {"from backup"}
        assert _intact(damaged)
    assert safety_copy.stat().st_size == before * 4096


@pytest.mark.parametrize("wal", [True, False])
def test_restore_accepts_another_page_size(config, backup, monkeypatch, wal, app):
    app.close()  # let the simulated SQLite version select its own journal mode
    _sqlite(backup, "PRAGMA journal_mode=DELETE; PRAGMA page_size=8192; VACUUM;")
    monkeypatch.setattr(storage_module, "wal_is_safe", lambda: wal)
    with Lumos(config=config) as app:
        mode = app.storage.conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode == ("wal" if wal else "delete")
        try:
            app.restore_from_file(backup)
        except StorageError as e:
            pytest.fail(str(e))
        assert _texts(app) == {"from backup"}


def test_backup_holds_no_remains_of_deleted_entries(app, tmp_path):
    keep = app.reminders.add("KEPT", when="in 1 hour")
    r = app.reminders.add("SECRET" * 2000, when="in 1 hour", notes="SECRET")
    app.reminders.delete(r.id)
    data = app.storage.write_backup(tmp_path / "b.db").read_bytes()
    assert b"KEPT" in data and b"SECRET" not in data
    app.restore_from_file(tmp_path / "b.db")
    assert app.reminders.get(keep.id).text == "KEPT"


def test_restore_accepts_backups_of_the_previous_schema(app, tmp_path):
    app.restore_from_file(_sqlite(tmp_path / "v1.db", V1_SCHEMA))
    assert _texts(app) == {"old"}
    app.tasks.add("p", "works")
    assert app.events.verify().ok


def test_upgrade_keeps_reminders_and_a_copy_of_the_old_file(app, tmp_path):
    s = Storage(_sqlite(tmp_path / "v1.db", V1_SCHEMA))
    row = s.conn.execute("SELECT * FROM reminders").fetchone()
    assert row["text"] == "old" and row["anchor_at"] == row["due_at"]
    s.close()
    (copy,) = (tmp_path / "backups").iterdir()
    assert copy.name.startswith("before-upgrade-from-schema-1-")
    conn = sqlite3.connect(copy)
    assert conn.execute("SELECT value FROM meta").fetchone() == ("1",)
    conn.close()
    app.restore_from_file(copy)
    assert _texts(app) == {"old"}


@pytest.mark.parametrize(
    ("path", "uri"),
    [
        (PureWindowsPath(r"C:\Users\a b\l#1%.db"), "file:///C:/Users/a%20b/l%231%25.db"),
        (PureWindowsPath(r"\\nas\share\l.db"), "file:////nas/share/l.db"),
        (PurePosixPath("/home/a?b/l.db"), "file:///home/a%3Fb/l.db"),
    ],
)
def test_uri_of_a_backup(path, uri):
    assert storage_module._file_uri(path) == uri


@pytest.mark.skipif(os.name != "nt", reason="Windows network paths")
def test_backup_on_a_network_share(app, tmp_path):
    drive, rest = os.path.splitdrive(tmp_path)
    share = Path(rf"\\localhost\{drive[0]}${rest}")
    if not share.exists():
        pytest.skip("no administrative share")
    app.reminders.add("x", when="in 1 hour")
    app.restore_from_file(app.storage.write_backup(share / "b.db"))
    assert _texts(app) == {"x"}


def test_restore_of_an_old_backup_from_a_read_only_folder(app, tmp_path, monkeypatch):
    folder = tmp_path / "usb"
    folder.mkdir()
    path = _sqlite(folder / "v1.db", "PRAGMA journal_mode=WAL;" + V1_SCHEMA)
    assert [p.name for p in folder.iterdir()] == ["v1.db"]
    connect = sqlite3.connect

    class Refusing(sqlite3.Connection):
        """What SQLite does with a WAL file it cannot create a -shm file for."""

        def execute(self, *args):
            raise sqlite3.OperationalError("unable to open database file")

    def read_only_disk(name, *args, **kwargs):
        if "usb" in str(name) and "immutable" not in str(name):
            kwargs["factory"] = Refusing
        return connect(name, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", read_only_disk)
    app.restore_from_file(path)
    assert _texts(app) == {"old"}


def test_an_unusable_backup_file_is_removed(app, tmp_path, monkeypatch):
    def broken(path):
        raise StorageError("damaged")

    monkeypatch.setattr(storage_module, "open_backup", broken)
    with pytest.raises(StorageError, match="damaged"):
        app.storage.write_backup(tmp_path / "b.db")
    assert not (tmp_path / "b.db").exists()


def test_no_copy_without_an_upgrade(config):
    for _ in range(2):
        Lumos(config=config).close()
    assert not (config.home / "backups").exists()


def test_upgrade_needs_its_safety_copy(tmp_path):
    path = _sqlite(tmp_path / "v1.db", V1_SCHEMA)
    (tmp_path / "backups").write_text("a file where the directory belongs")
    with pytest.raises(StorageError, match="cannot write backup"):
        Storage(path)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT value FROM meta").fetchone() == ("1",)
    conn.close()


def test_restore_without_enough_space_changes_nothing(app, tmp_path):
    for i in range(100):
        app.reminders.add(f"{i}" * 2000, when="in 1 hour")
    path = app.storage.write_backup(tmp_path / "b.db")
    app.reminders.add("newer", when="in 1 hour")
    before = _texts(app)
    with app.storage.transaction() as cur:
        cur.execute("DELETE FROM reminders WHERE text != 'newer'")
    app.storage.conn.execute("VACUUM")
    app.storage.conn.execute("PRAGMA max_page_count = 20")
    with pytest.raises(StorageError, match="nothing was changed"):
        app.restore_from_file(path)
    assert _texts(app) == {"newer"} < before and _intact(app)


def test_failed_upgrade_leaves_the_old_version(tmp_path, monkeypatch):
    path = _sqlite(tmp_path / "v1.db", V1_SCHEMA)
    broken = (storage_module._MIGRATIONS[0],
              (*storage_module._MIGRATIONS[1], "THIS IS NOT SQL"))
    with monkeypatch.context() as m:
        m.setattr(storage_module, "_MIGRATIONS", broken)
        with pytest.raises(StorageError):
            Storage(path)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT value FROM meta").fetchone() == ("1",)
    assert "anchor_at" not in [r[1] for r in conn.execute("PRAGMA table_info(reminders)")]
    conn.close()
    Storage(path).close()  # and a later upgrade succeeds


def test_newer_database_is_refused_and_untouched(config):
    Lumos(config=config).close()
    _sqlite(config.db_path, "UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    result = CliRunner().invoke(main, ["--home", str(config.home), "status"])
    assert result.exit_code == 1
    assert f"up to {SCHEMA_VERSION}" in result.output and "Traceback" not in result.output


def test_damaged_database_is_reported_and_restorable(config, tmp_path):
    with Lumos(config=config) as app:
        app.reminders.add("kept", when="in 1 hour")
        backup = app.storage.write_backup(tmp_path / "b.db")
    _junk(config.db_path)
    run = lambda *a: CliRunner().invoke(main, ["--home", str(config.home), *a])  # noqa: E731
    result = run("status")
    assert result.exit_code == 1 and "lumos restore" in result.output
    config.db_path.rename(tmp_path / "damaged.db")
    assert run("restore", "--file", str(backup), "--yes").exit_code == 0
    assert "kept" in run("remind", "list").output


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_new_data_is_private_and_existing_permissions_are_kept(config, tmp_path):
    mode = lambda p: stat.S_IMODE(p.stat().st_mode)  # noqa: E731
    with Lumos(config=config) as app:
        app.reminders.add("x", when="in 1 hour")
        assert mode(config.home) == 0o700
        for path in config.home.glob("lumos.db*"):  # with -wal and -shm, if any
            assert mode(path) == 0o600
        assert mode(app.storage.write_backup(tmp_path / "b.db")) == 0o600
    config.home.chmod(0o750)
    Lumos(config=config).close()
    assert mode(config.home) == 0o750


def test_cli_backup_and_restore_with_a_local_file(app, tmp_path):
    app.reminders.add("one", when="in 1 hour")
    path = str(tmp_path / "x.db")
    run = lambda *a: CliRunner().invoke(main, list(a))  # noqa: E731
    assert run("backup", "--file", path).exit_code == 0
    assert run("backup", "--file", path).exit_code == 1
    app.reminders.add("two", when="in 1 hour")
    result = run("restore", "--file", path, "--yes")
    assert result.exit_code == 0 and "before-restore-" in result.output
    assert _texts(app) == {"one"}
    assert run("restore", "--yes").exit_code == 2
    assert run("backup", "--file", path, "--keep", "3").exit_code == 2


def test_reject_inconsistent_history_before_restore(app, tmp_path):
    app.reminders.add("old", when="in 2 hours")
    path = app.storage.write_backup(tmp_path / "broken.db")
    with sqlite3.connect(path) as db:
        db.execute("UPDATE events SET action = 'changed' WHERE seq = 1")
    db.close()
    app.reminders.add("new", when="in 3 hours")
    before = app.events.verify()
    with pytest.raises(StorageError, match="event log"):
        app.restore_from_file(path)
    assert app.events.verify() == before
    assert {r.text for r in app.reminders.list()} == {"old", "new"}


def test_relative_database_stays_bound_after_chdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "other").mkdir()
    store = Storage("local.db")
    try:
        monkeypatch.chdir(tmp_path / "other")
        path = store.safety_copy("check")
        with storage_module.open_backup(path):
            assert path.parent == tmp_path / "backups"
        assert not Path("local.db").exists()
    finally:
        store.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX rename of open database")
@pytest.mark.parametrize("replace", [False, True])
def test_safety_copy_fails_if_path_no_longer_names_open_db(app, tmp_path, replace):
    app.reminders.add("original data", when="in 1 hour")
    path = app.storage.db_path
    path.rename(path.with_suffix(".saved"))
    if replace:
        path.write_bytes(b"")
    target = tmp_path / "private-copy.db"
    with pytest.raises(StorageError):
        app.storage.write_backup(target, exact=True)
    assert not target.exists()
    assert path.exists() == replace


def test_backup_closes_destination_if_second_connect_fails(app, tmp_path, monkeypatch):
    original = sqlite3.connect
    active = []
    target = tmp_path / "test-incomplete.db"

    def connect(*args, **kwargs):
        if active:
            raise sqlite3.OperationalError("second connection failed")
        active.append(original(*args, **kwargs))
        return active[0]

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(StorageError):
        app.storage.write_backup(target, exact=True)
    assert not target.exists()
    with pytest.raises(sqlite3.ProgrammingError):
        active[0].execute("SELECT 1")
