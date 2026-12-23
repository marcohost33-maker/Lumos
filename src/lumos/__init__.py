"""Lumos — a small personal assistant.

Public surface:
    Lumos          — application facade
    Reminder       — reminder data class
    ReminderService — reminders backend
    Task           — task data class
    TaskService    — tasks grouped by project
    DriveClient    — Google Drive helper
    Config         — paths and user configuration
"""
from __future__ import annotations

import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .config import Config
from .events import EventLog
from .reminders import Reminder, ReminderService
from .storage import Storage, StorageError
from .tasks import Task, TaskService

__all__ = [
    "Lumos",
    "Config",
    "Reminder",
    "ReminderService",
    "Storage",
    "StorageError",
    "Task",
    "TaskService",
    "DriveClient",
    "__version__",
]

__version__ = "0.2.0"

_BACKUP_FOLDER_NAME = "Lumos Backups"
_BACKUP_NAME_RE = re.compile(r"lumos-\d{8}T\d{6}Z\.db")


class Lumos:
    """Top-level facade tying together storage, reminders and Drive."""

    def __init__(self, config: Config | None = None) -> None:
        self.config = config or Config.default()
        self.config.ensure_dirs()
        self.storage = Storage(self.config.db_path)
        self.reminders = ReminderService(self.storage)
        self.tasks = TaskService(self.storage)
        self.events = EventLog(self.storage)

    @property
    def drive(self):
        """Lazily construct a DriveClient. Imported lazily so that the
        google-api libraries are only required if the user actually
        touches Drive."""
        from .drive import DriveClient

        if not hasattr(self, "_drive"):
            self._drive = DriveClient(self.config)
        return self._drive

    def close(self) -> None:
        self.storage.close()

    def __enter__(self) -> "Lumos":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Backup / restore
    # ------------------------------------------------------------------ #

    def restore_from_file(self, path: str | Path) -> Path:
        """Replace all local data with the backup at ``path``.

        The backup is checked first; an unusable one changes nothing.
        Returns the copy of the previous data, kept under ``backups/``.
        """
        with self.storage.prepare_restore(path) as prepared:
            with prepared.transaction() as cur:
                history = EventLog(prepared)
                if not history.verify().ok:
                    raise StorageError("inconsistent event log in backup")
                history.append(cur, "restored", "database", None)
            with self.storage.writer_guard():
                safety_copy = self.storage.safety_copy("before-restore")
                self.storage.replace_with(prepared)
        return safety_copy

    def backup_to_drive(
        self,
        *,
        folder_id: Optional[str] = None,
        keep: Optional[int] = None,
    ) -> dict:
        """Upload the current SQLite DB as a timestamped file to Drive.

        If ``folder_id`` is None, a folder named ``Lumos Backups`` is
        created (or reused) at the Drive root and used as the target.
        If ``keep`` is provided, older Lumos backups in that folder
        beyond the most recent ``keep`` are deleted after the new upload
        succeeds.

        Returns the uploaded file's metadata.
        """
        if keep is not None and keep < 1:
            raise ValueError("keep must be >= 1")

        with tempfile.TemporaryDirectory(prefix="lumos-") as tmp:
            # Upload a snapshot, not the live file: recent changes may still
            # be in its WAL.
            ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            snapshot = self.storage.write_backup(Path(tmp) / f"lumos-{ts}.db")
            if folder_id is None:
                folder_id = self._ensure_backup_folder()
            meta = self.drive.upload(
                snapshot,
                folder_id=folder_id,
                name=snapshot.name,
                mime_type="application/x-sqlite3",
            )

        if keep is not None:
            self._prune_backups(folder_id, keep=keep)

        return meta

    def _prune_backups(self, folder_id: str, *, keep: int) -> list[str]:
        """Delete older ``lumos-*.db`` backups in ``folder_id`` past ``keep``.

        Returns the ids that were deleted. Failures to delete individual
        items are logged and swallowed — losing a stale backup is much
        better than crashing in the middle of cleanup.
        """
        # Escape the folder id for the Drive query.
        safe_id = folder_id.replace("\\", "\\\\").replace("'", "\\'")
        files = self.drive.list_files(
            query=(
                f"'{safe_id}' in parents and "
                "name contains 'lumos-' and "
                "mimeType != 'application/vnd.google-apps.folder'"
            ),
            fields="id, name, createdTime, modifiedTime",
        )
        # The query matches substrings; only touch names we generate ourselves.
        files = [f for f in files if _BACKUP_NAME_RE.fullmatch(f.get("name", ""))]
        # Drive returns no guaranteed order; sort newest-first.
        files.sort(
            key=lambda f: (f.get("modifiedTime") or f.get("createdTime") or ""),
            reverse=True,
        )
        deleted: list[str] = []
        for stale in files[keep:]:
            try:
                self.drive.delete(stale["id"])
                deleted.append(stale["id"])
            except Exception as e:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).warning(
                    "could not prune backup %s (%s): %s", stale.get("id"), stale.get("name"), e
                )
        return deleted

    def restore_from_drive(self, file_id: str) -> Path:
        """Replace all local data with a backup from Drive.

        See :meth:`restore_from_file`, also for the return value.
        """
        if not file_id:
            raise ValueError("file_id must not be empty")

        with tempfile.TemporaryDirectory(prefix="lumos-") as tmp:
            download = Path(tmp) / "download.db"
            self.drive.download(file_id, download)
            return self.restore_from_file(download)

    def _ensure_backup_folder(self) -> str:
        existing = self.drive.list_files(
            query=(
                f"name = '{_BACKUP_FOLDER_NAME}' and "
                "mimeType = 'application/vnd.google-apps.folder'"
            ),
            max_results=1,
        )
        if existing:
            return existing[0]["id"]
        return self.drive.create_folder(_BACKUP_FOLDER_NAME)["id"]


def __getattr__(name: str):
    # Lazy import for DriveClient so importing `lumos` doesn't require
    # the optional google-api dependencies.
    if name == "DriveClient":
        from .drive import DriveClient

        return DriveClient
    raise AttributeError(name)
