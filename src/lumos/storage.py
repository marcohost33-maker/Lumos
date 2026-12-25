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
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePath
from typing import Iterator
from urllib.parse import quote

SCHEMA_VERSION = 3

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
            project     TEXT    NOT NULL,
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
    # The due date the user was last notified about.
    ("ALTER TABLE reminders ADD COLUMN notified_for TEXT",),
)
assert len(_MIGRATIONS) == SCHEMA_VERSION


class StorageError(RuntimeError):
    """The database cannot be opened, read or replaced safely."""


def wal_is_safe(version: tuple[int, ...] = sqlite3.sqlite_version_info) -> bool:
    """False for SQLite releases that can silently lose data in WAL mode.

    Up to 3.51.2, a checkpoint racing with a write from another process could
    skip pages. Fixed in 3.51.3, backported to 3.50.7 and 3.44.6.
    """
    return (
        version >= (3, 51, 3)
        or (3, 50, 7) <= version < (3, 51)
        or (3, 44, 6) <= version < (3, 45)
    )


def _schema_version(conn: sqlite3.Connection) -> int:
    """Stored version; 0 for a database without Lumos tables."""
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    if not has_meta:
        return 0
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return int(row[0]) if row else 0


def _structure(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Columns per table, plus any view or trigger; SQLite's own tables aside."""
    names = conn.execute(
        "SELECT name FROM sqlite_master"
        " WHERE type != 'index' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {
        name: [row[0] for row in conn.execute(
            "SELECT name FROM pragma_table_info(?)", (name,)
        )]
        for (name,) in names
    }


def _structure_of_version(version: int) -> dict[str, list[str]]:
    conn = sqlite3.connect(":memory:")
    try:
        for step in _MIGRATIONS[:version]:
            for statement in step:
                conn.execute(statement)
        return _structure(conn)
    finally:
        conn.close()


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


def _file_uri(path: PurePath) -> str:
    """SQLite URI. ``Path.as_uri()`` puts a network server where SQLite allows none."""
    name = quote(path.as_posix(), safe="/:")
    return f"file://{name}" if name.startswith("/") else f"file:///{name}"


def _connect_read_only(path: Path) -> sqlite3.Connection:
    uri = f"{_file_uri(path)}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("SELECT 1 FROM sqlite_master")
        return conn
    except sqlite3.OperationalError:
        conn.close()
        if Path(f"{path}-wal").exists():
            raise
    # Lumos 0.1.0 left its backups in WAL mode. On read-only media, SQLite
    # opens those only with the promise that nobody writes.
    return sqlite3.connect(f"{uri}&immutable=1", uri=True)


@contextmanager
def open_backup(path: str | Path) -> Iterator[sqlite3.Connection]:
    """Open ``path`` read-only after checking it is an intact Lumos database."""
    path = Path(os.path.abspath(path)).resolve()  # see Storage.__init__
    if not path.is_file():
        raise StorageError(f"no such backup file: {path}")
    conn = None
    try:
        conn = _connect_read_only(path)
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise StorageError(f"backup is damaged: {result}")
        version = _schema_version(conn)
        if version < 1:
            raise StorageError("not a Lumos backup")
        _require_known_version(version)
        if _structure(conn) != _structure_of_version(version):
            raise StorageError("not a Lumos backup: unexpected tables or columns")
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise StorageError("backup is damaged: a task refers to a missing one")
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
        # abspath first: before Python 3.10, resolve() on Windows leaves the
        # relative path of a missing file relative.
        self.db_path = Path(os.path.abspath(db_path)).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Create the file ourselves so it is private from the first byte;
        # SQLite gives the -wal and -shm files the same permissions.
        # Never open an existing one: closing it again would drop the locks of
        # other connections in this process.
        try:
            os.close(os.open(self.db_path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
        self._opened_file = self.db_path.stat()
        self.conn = sqlite3.connect(
            str(self.db_path),
            detect_types=sqlite3.PARSE_DECLTYPES,
            isolation_level=None,  # autocommit; we manage txns explicitly
        )
        self.conn.row_factory = sqlite3.Row
        try:
            self.conn.execute("PRAGMA foreign_keys = ON;")
            self._set_journal_mode()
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

    def _set_journal_mode(self) -> None:
        """WAL where this SQLite handles it correctly, a rollback journal elsewhere.

        The mode is stored in the file, so another Python may have set it.
        """
        wanted = "wal" if wal_is_safe() else "delete"
        active = self.conn.execute("PRAGMA journal_mode").fetchone()[0]
        if active != wanted:
            try:
                # Do not wait: the mode cannot change while others use the file.
                self.conn.execute("PRAGMA busy_timeout = 0;")
                active = self.conn.execute(f"PRAGMA journal_mode = {wanted}").fetchone()[0]
            except sqlite3.OperationalError:
                active = self.conn.execute("PRAGMA journal_mode").fetchone()[0]
            finally:
                self.conn.execute("PRAGMA busy_timeout = 5000;")
        if wanted == "delete" and active == "wal":
            raise StorageError("unsafe WAL is still active; close other connections and retry")
        # With WAL, synchronous=NORMAL is the sweet spot per SQLite's own
        # guidance: a transaction committed immediately before a power loss
        # may roll back, but the database stays intact. A rollback journal
        # needs FULL for the same. https://www.sqlite.org/wal.html
        level = "NORMAL" if active == "wal" else "FULL"
        self.conn.execute(f"PRAGMA synchronous = {level};")

    def _migrate(self) -> None:
        if _schema_version(self.conn) == SCHEMA_VERSION:
            return
        with self.transaction() as cur:
            # Read again: another process may have upgraded while we waited.
            version = _schema_version(self.conn)
            _require_known_version(version)
            if 0 < version < SCHEMA_VERSION:
                self.safety_copy(f"before-upgrade-from-schema-{version}")
            for step in _MIGRATIONS[version:]:
                for statement in step:
                    cur.execute(statement)
            cur.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )

    @contextmanager
    def writer_guard(self) -> Iterator[None]:
        """Serialize cooperating writers across the two backup operations.

        The backup API needs a destination outside a transaction. Use a
        separate, empty SQLite file for the lock only. Never unlink it, as
        other connections may already refer to the same file.
        """
        path = self.db_path.resolve()
        lock_path = path.with_name(path.name + ".writer-lock")
        try:
            os.close(os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        except FileExistsError:
            pass
        except OSError as exc:
            raise StorageError(f"cannot create writer lock: {exc}") from exc
        try:
            guard = sqlite3.connect(str(lock_path), isolation_level=None, timeout=1.0)
        except sqlite3.Error as exc:
            raise StorageError(f"cannot open writer lock: {exc}") from exc
        try:
            try:
                guard.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise StorageError(f"cannot acquire writer lock: {exc}") from exc
            yield
        finally:
            guard.close()  # rolls back the empty transaction, releasing the lock

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Cursor]:
        with self.writer_guard(), self._transaction() as cur:
            yield cur

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Cursor]:
        cur = self.conn.cursor()
        # IMMEDIATE takes the write lock up front, so what a transaction reads
        # cannot be changed by another process before it writes.
        cur.execute("BEGIN IMMEDIATE")
        try:
            yield cur
            cur.execute("COMMIT")
        except BaseException:
            # COMMIT can fail while another process reads, and on a full disk
            # SQLite has already rolled back by itself.
            if self.conn.in_transaction:
                cur.execute("ROLLBACK")
            raise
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
        except OSError as e:
            raise StorageError(f"cannot write backup: {e}") from e
        try:
            os.close(os.open(dest, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            raise StorageError(f"backup file already exists: {dest}") from None
        except OSError as e:
            raise StorageError(f"cannot write backup: {e}") from e
        def check_source() -> None:
            try:
                same = os.path.samestat(self._opened_file, self.db_path.stat())
            except OSError as exc:
                raise StorageError("backup source unavailable") from exc
            if not same:
                raise StorageError("backup source changed")

        try:
            check_source()
            # Read through a separate connection during migration. Do not create
            # a replacement database if the original path has disappeared.
            uri = f"{_file_uri(self.db_path)}?mode=ro"
            with closing(sqlite3.connect(str(dest), isolation_level=None)) as copy, closing(
                sqlite3.connect(uri, uri=True, isolation_level=None)
            ) as source:
                check_source()
                _copy_database(source, copy)
                check_source()
                # One plain file, readable even from read-only media.
                copy.execute("PRAGMA journal_mode = DELETE;")
                if not exact:
                    # Leave out remains of deleted entries.
                    copy.execute("VACUUM;")
            if not exact:
                with open_backup(dest):
                    pass
        except BaseException as e:
            dest.unlink()
            if isinstance(e, sqlite3.DatabaseError):
                raise StorageError(f"backup failed: {e}") from e
            raise
        return dest

    def safety_copy(self, reason: str) -> Path:
        """Keep the current data under ``backups/`` before a risky change."""
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        return self.write_backup(
            self.db_path.parent / "backups" / f"{reason}-{ts}.db", exact=True
        )

    @contextmanager
    def prepare_restore(self, backup: str | Path) -> Iterator["Storage"]:
        """A checked, upgraded temporary copy of ``backup``.

        Everything that can fail happens on this copy, so that
        :meth:`replace_with` is the only step that touches local data.
        """
        with open_backup(backup) as src, tempfile.TemporaryDirectory(
            prefix="lumos-"
        ) as tmp:
            path = Path(tmp) / "restore.db"
            copy = sqlite3.connect(str(path), isolation_level=None)
            try:
                _copy_database(src, copy)
                copy.execute("PRAGMA journal_mode = DELETE;")
                # A WAL database cannot change its page size, so match it here.
                size = self.conn.execute("PRAGMA page_size").fetchone()[0]
                copy.execute(f"PRAGMA page_size = {size};")
                copy.execute("VACUUM;")
            except sqlite3.DatabaseError as e:
                raise StorageError(f"cannot prepare backup: {e}") from e
            finally:
                copy.close()
            prepared = Storage(path)
            try:
                yield prepared
            finally:
                prepared.close()

    def replace_with(self, prepared: "Storage") -> None:
        """Replace all content in one transaction.

        The content is swapped inside the open database rather than by
        exchanging files: a leftover ``-wal`` file would be replayed over the
        restored one, and other processes would keep using the old file.
        """
        try:
            _copy_database(prepared.conn, self.conn)
        except sqlite3.DatabaseError as e:
            raise StorageError(f"restore failed, nothing was changed: {e}") from e
        self._set_journal_mode()  # it is part of what was copied

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.ProgrammingError:
            # Already closed — nothing to do.
            pass
