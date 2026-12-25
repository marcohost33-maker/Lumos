import sqlite3

import pytest

import lumos.storage as storage_module
from lumos.storage import SCHEMA_VERSION, Storage, wal_is_safe


def test_migrate_creates_tables(tmp_path):
    s = Storage(tmp_path / "x.db")
    try:
        rows = {
            r["name"]
            for r in s.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {"meta", "reminders"}.issubset(rows)
        cur = s.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        )
        assert cur.fetchone()["value"] == str(SCHEMA_VERSION)
    finally:
        s.close()


def test_transaction_rolls_back_on_error(tmp_path):
    s = Storage(tmp_path / "tx.db")
    try:
        try:
            with s.transaction() as cur:
                cur.execute(
                    "INSERT INTO reminders (text, due_at, created_at) "
                    "VALUES (?, ?, ?)",
                    ("x", "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00"),
                )
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        cur = s.conn.execute("SELECT COUNT(*) AS n FROM reminders")
        assert cur.fetchone()["n"] == 0
    finally:
        s.close()


def test_close_is_idempotent(tmp_path):
    s = Storage(tmp_path / "c.db")
    s.close()
    s.close()  # no exception


def _modes(s):
    # synchronous: 0=OFF, 1=NORMAL, 2=FULL, 3=EXTRA
    return tuple(
        s.conn.execute(f"PRAGMA {name}").fetchone()[0]
        for name in ("journal_mode", "synchronous")
    )


@pytest.mark.parametrize(
    ("version", "safe"),
    [
        ((3, 44, 5), False), ((3, 44, 6), True), ((3, 45, 1), False),
        ((3, 50, 4), False), ((3, 50, 7), True), ((3, 51, 0), False),
        ((3, 51, 2), False), ((3, 51, 3), True), ((3, 53, 1), True),
    ],
)
def test_wal_is_only_used_where_sqlite_handles_it(version, safe):
    assert wal_is_safe(version) is safe


@pytest.mark.parametrize(
    ("safe", "expected"), [(True, ("wal", 1)), (False, ("delete", 2))]
)
def test_journal_mode_follows_the_sqlite_version(tmp_path, monkeypatch, safe, expected):
    for before in (not safe, safe):  # a new file, then one in the other mode
        monkeypatch.setattr(storage_module, "wal_is_safe", lambda: before)
        s = Storage(tmp_path / "m.db")
        modes = _modes(s)
        s.close()
    assert modes == expected


def test_unsafe_wal_is_refused_while_another_process_uses_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_module, "wal_is_safe", lambda: True)
    first = Storage(tmp_path / "m.db")
    monkeypatch.setattr(storage_module, "wal_is_safe", lambda: False)
    try:
        with pytest.raises(storage_module.StorageError, match="unsafe WAL"):
            Storage(tmp_path / "m.db")
        assert _modes(first) == ("wal", 1)
    finally:
        first.close()
    second = Storage(tmp_path / "m.db")
    try:
        assert _modes(second) == ("delete", 2)
        assert second.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        second.close()


def test_foreign_keys_are_enforced(tmp_path):
    s = Storage(tmp_path / "p.db")
    try:
        fk = s.conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert fk == 1
    finally:
        s.close()


def test_transaction_holds_the_write_lock_from_the_start(tmp_path):
    """What a transaction read must still be true when it writes."""
    s = Storage(tmp_path / "l.db")
    other = sqlite3.connect(tmp_path / "l.db", isolation_level=None, timeout=0)
    try:
        with s.transaction():
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("DELETE FROM reminders")
    finally:
        other.close()
        s.close()


@pytest.mark.parametrize("wal", [True, False])
def test_a_failed_commit_leaves_the_storage_usable(tmp_path, monkeypatch, wal):
    monkeypatch.setattr(storage_module, "wal_is_safe", lambda: wal)
    s = Storage(tmp_path / "p.db")
    s.conn.execute("PRAGMA busy_timeout = 50")
    reader = sqlite3.connect(tmp_path / "p.db")
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM meta").fetchall()
    insert = "INSERT INTO meta (key, value) VALUES (?, '')"
    try:
        with s.transaction() as cur:
            cur.execute(insert, ("during",))
        saved = 1
    except sqlite3.OperationalError as e:
        assert "locked" in str(e)
        saved = 0
    reader.close()
    assert saved == wal  # only WAL lets a write finish while others read
    with s.transaction() as cur:
        cur.execute(insert, ("after",))
    assert s.conn.execute("SELECT count(*) FROM meta").fetchone()[0] == 2 + saved
    s.close()


def test_a_full_disk_is_reported_as_such(tmp_path):
    s = Storage(tmp_path / "p.db")
    s.conn.execute("PRAGMA max_page_count = 1")
    with pytest.raises(sqlite3.OperationalError, match="full"):
        with s.transaction() as cur:
            cur.execute("INSERT INTO meta (key, value) VALUES ('x', ?)", ("x" * 10**6,))
    s.close()
