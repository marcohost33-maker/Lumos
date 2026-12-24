import sqlite3

import pytest

from lumos import StorageError, storage


def test_unsafe_wal_still_active_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "other.db"
    monkeypatch.setattr(storage, "wal_is_safe", lambda: True)
    s = storage.Storage(path)
    try:
        s.conn.execute("BEGIN")
        s.conn.execute("SELECT * FROM meta").fetchall()
        monkeypatch.setattr(storage, "wal_is_safe", lambda: False)
        with pytest.raises(StorageError, match="WAL"):
            other = storage.Storage(path)
            other.close()
    finally:
        s.close()
    reopened = storage.Storage(path)
    try:
        assert reopened.conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        reopened.close()
