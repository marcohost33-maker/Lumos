from concurrent.futures import ThreadPoolExecutor
import pytest
from lumos import Lumos, StorageError
from lumos import storage


@pytest.mark.parametrize("wal", [False, True])
def test_no_commit_between_copy_and_restore(config, app, tmp_path, monkeypatch, wal):
    monkeypatch.setattr(storage, "wal_is_safe", lambda: wal)
    app.storage._set_journal_mode()
    app.reminders.add("old", when="in 1 hour")
    backup = app.storage.write_backup(tmp_path / "old.db")
    app.reminders.add("new", when="in 2 hours")
    original = app.storage.safety_copy

    def publish():
        with Lumos(config) as peer:
            peer.reminders.add("concurrent", when="in 3 hours")

    def interleave(reason):
        snapshot = original(reason)
        with ThreadPoolExecutor(1) as pool:
            with pytest.raises(StorageError, match="writer"):
                pool.submit(publish).result(timeout=10)
        return snapshot

    monkeypatch.setattr(app.storage, "safety_copy", interleave)
    safety = app.restore_from_file(backup)
    assert {r.text for r in app.reminders.list()} == {"old"}
    with storage.open_backup(safety) as conn:
        assert {r[0] for r in conn.execute("SELECT text FROM reminders")} == {
            "old",
            "new",
        }
    publish()
    assert {r.text for r in app.reminders.list()} == {"old", "concurrent"}


def test_guard_released_after_failed_restore(app, tmp_path, monkeypatch):
    backup = app.storage.write_backup(tmp_path / "old.db")

    def full(reason):
        raise StorageError("disk full")

    monkeypatch.setattr(app.storage, "safety_copy", full)
    with pytest.raises(StorageError, match="disk full"):
        app.restore_from_file(backup)
    app.reminders.add("still usable", when="in 1 hour")
