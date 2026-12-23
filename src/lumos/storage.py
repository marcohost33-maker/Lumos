"""SQLite-backed persistence for Lumos.

The schema is intentionally tiny: one table per concept, a
``schema_version`` row, and migrations applied on connect. SQLite is
chosen because Lumos is a single-user tool — no server required.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 2

# sqlite3.SQLITE_BUSY / SQLITE_LOCKED only exist from Python 3.11.
_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6

# _MIGRATIONS[n] upgrades version n to n + 1. All pending steps run in one
# transaction, so an interrupted upgrade leaves the old version intact.
_MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """
        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS reminders (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            text        TEXT    NOT NULL,
            due_at      TEXT    NOT NULL,         -- ISO-8601 UTC
            created_at  TEXT    NOT NULL,
            completed_at TEXT,
            recurring   TEXT,                     -- 'daily' | 'weekly' | 'monthly' | NULL
            notes       TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(due_at)",
        """
        CREATE INDEX IF NOT EXISTS idx_reminders_open
            ON reminders(completed_at) WHERE completed_at IS NULL
        """,
    ),
    (
        "ALTER TABLE reminders ADD COLUMN anchor_at TEXT",  # start of a repetition
        "UPDATE reminders SET anchor_at = due_at WHERE recurring IS NOT NULL",
        """
        CREATE TABLE tasks (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            project     TEXT    NOT NULL COLLATE NOCASE,
            title       TEXT    NOT NULL,
            status      TEXT    NOT NULL,
            priority    INTEGER NOT NULL,         -- 1 = high, 2 = normal, 3 = low
            due_at      TEXT,                     -- ISO-8601 UTC
            blocked_by  INTEGER REFERENCES tasks(id),
            notes       TEXT,
            created_at  TEXT    NOT NULL,
            updated_at  TEXT    NOT NULL,
            closed_at   TEXT
        )
        """,
        "CREATE INDEX idx_tasks_project ON tasks(project)",
        """
        CREATE TABLE events (
            seq         INTEGER PRIMARY KEY,
            at          TEXT    NOT NULL,
            action      TEXT    NOT NULL,
            kind        TEXT    NOT NULL,
            object_id   INTEGER,
            data        TEXT    NOT NULL,         -- JSON, never user content
            prev_hash   TEXT    NOT NULL,
            hash        TEXT    NOT NULL
        )
        """,
    ),
)
assert len(_MIGRATIONS) == SCHEMA_VERSION


class StorageError(RuntimeError):
    """The database cannot be opened, read or replaced safely."""


def _schema_version(conn: sqlite3.Connection) -> int:
    """Stored version; 0 for a database without Lumos tables."""
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if not has_meta:
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return int(row[0]) if row else 0


def _require_known_version(version: int) -> None:
    if version > SCHEMA_VERSION:
        raise StorageError(
            f"the database uses schema {version}, this Lumos only knows up to "
            f"{SCHEMA_VERSION}; please update Lumos"
        )


def _copy_database(
    src: sqlite3.Connection, dst: sqlite3.Connection, *, timeout: float = 10.0
) -> None:
    """Copy ``src`` over ``dst`` with SQLite's online backup.

    Unlike copying files, this includes changes that still sit in the WAL,
    respects other processes' locks, and is one transaction on ``dst``.
    """
    deadline = time.monotonic() + timeout

    def give_up_when_locked(status: int, _remaining: int, _total: int) -> None:
        # Connection.backup() retries a locked database forever.
        busy = status in (_SQLITE_BUSY, _SQLITE_LOCKED)
        if busy and time.monotonic() > deadline:
            raise StorageError("the database is in use by another process")

    src.backup(dst, progress=give_up_when_locked, sleep=0.05)


def _page_size(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA page_size").fetchone()[0]


@contextmanager
def _with_page_size(
    src: sqlite3.Connection, size: int
) -> Iterator[sqlite3.Connection]:
    """``src``, or a temporary copy: a WAL database cannot change its page size."""
    if _page_size(src) == size:
        yield src
        return
    with tempfile.TemporaryDirectory(prefix="lumos-") as tmp:
        copy = sqlite3.connect(str(Path(tmp) / "copy.db"), isolation_level=None)
        try:
            _copy_database(src, copy)
            copy.execute("PRAGMA journal_mode = DELETE;")
            copy.execute(f"PRAGMA page_size = {size};")
            copy.execute("VACUUM;")
            yield copy
        finally:
            copy.close()


@contextmanager
def open_backup(path: str | Path) -> Iterator[sqlite3.Connection]:
    """Open ``path`` read-only after checking it is an intact Lumos database."""
    path = Path(path).resolve()
    if not path.is_file():
        raise StorageError(f"no such backup file: {path}")
    conn = None
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise StorageError(f"backup is damaged: {result}")
        version = _schema_version(conn)
        has_reminders = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'reminders'"
        ).fetchone()
        if version < 1 or not has_reminders:
            raise StorageError("not a Lumos backup")
        _require_known_version(version)
    except (sqlite3.DatabaseError, ValueError) as e:
        if conn is not None:
            conn.close()
        raise StorageError(f"not a usable Lumos backup: {e}") from e
    except StorageError:
        conn.close()
        raise
    try:
        yield conn
    finally:
        conn.close()


class Storage:
    """Thin wrapper around a sqlite3 connection.

    The connection uses ``Row`` factory so callers get dict-like rows.
    """

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Create the file ourselves so it is private from the first byte;
        # SQLite gives the -wal and -shm files the same permissions.
        # Never open an existing one: closing it again would drop the locks of
        # other connections in this process.
        try:
            os.close(os.open(self.db_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
        self.conn = sqlite3.connect(
            str(self.db_path),
            detect_types=sqlite3.PARSE_DECLTYPES,
            isolation_level=None,  # autocommit; we manage txns explicitly
        )
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA foreign_keys = ON;")
            # WAL gives readers and writers concurrency; synchronous=NORMAL is
            # the sweet spot per SQLite's own guidance: ACID is preserved
            # except that a transaction *committed* immediately before a
            # power loss may roll back. For a personal reminders app this is
            # the right tradeoff vs the perf cost of synchronous=FULL.
            # https://www.sqlite.org/wal.html
            self.conn.execute("PRAGMA journal_mode = WAL;")
            self.conn.execute("PRAGMA synchronous = NORMAL;")
            # Overwrite deleted reminders instead of only freeing their space.
            self.conn.execute("PRAGMA secure_delete = ON;")
            # Modest in-memory cache + temp store for snappier queries.
            self.conn.execute("PRAGMA temp_store = MEMORY;")
            self._migrate()
        except sqlite3.DatabaseError as e:
            self.conn.close()
            message = f"cannot open {self.db_path}: {e}"
            if not isinstance(e, sqlite3.OperationalError):  # not merely locked
                message += (
                    "; the file seems damaged. Move it away (keep it) and run "
                    "'lumos restore' with a backup"
                )
            raise StorageError(message) from e
        except StorageError:
            self.conn.close()
            raise

    def _migrate(self) -> None:
        if _schema_version(self.conn) == SCHEMA_VERSION:
            return
        with self.transaction() as cur:
            # Read again: another process may have upgraded while we waited.
            version = _schema_version(self.conn)
            _require_known_version(version)
            for step in _MIGRATIONS[version:]:
                for statement in step:
                    cur.execute(statement)
            cur.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Cursor]:
        cur = self.conn.cursor()
        # IMMEDIATE takes the write lock up front, so what a transaction reads
        # cannot be changed by another process before it writes.
        cur.execute("BEGIN IMMEDIATE")
        try:
            yield cur
        except BaseException:
            cur.execute("ROLLBACK")
            raise
        else:
            cur.execute("COMMIT")
        finally:
            cur.close()

    def write_backup(self, dest: str | Path, *, exact: bool = False) -> Path:
        """Write a checked, self-contained copy of the database to ``dest``.

        Refuses to overwrite an existing file. ``exact`` copies page by page
        without checking, which also works for a damaged database.
        """
        dest = Path(dest)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(dest, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            raise StorageError(f"backup file already exists: {dest}") from None
        except OSError as e:
            raise StorageError(f"cannot write backup: {e}") from e
        try:
            copy = sqlite3.connect(str(dest), isolation_level=None)
            try:
                _copy_database(self.conn, copy)
                # One plain file, readable even from read-only media.
                copy.execute("PRAGMA journal_mode = DELETE;")
                if not exact:
                    # Leave out remains of deleted entries.
                    copy.execute("VACUUM;")
            finally:
                copy.close()
            if not exact:
                with open_backup(dest):
                    pass
        except BaseException as e:
            dest.unlink()
            if isinstance(e, sqlite3.DatabaseError):
                raise StorageError(f"backup failed: {e}") from e
            raise
        return dest

    def replace_with(self, backup: str | Path) -> None:
        """Replace all content with ``backup`` after checking it.

        The content is swapped inside the open database rather than by
        exchanging files: a leftover ``-wal`` file would be replayed over the
        restored one, and other processes would keep using the old file.
        """
        with open_backup(backup) as src:
            try:
                with _with_page_size(src, _page_size(self.conn)) as fitting:
                    _copy_database(fitting, self.conn)
            except sqlite3.DatabaseError as e:
                raise StorageError(f"restore failed, nothing was changed: {e}") from e
        self._migrate()

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.ProgrammingError:
            # Already closed — nothing to do.
            pass
