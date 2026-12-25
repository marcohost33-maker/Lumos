"""Export reminders and tasks as JSON, Markdown or iCalendar."""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Optional

from .reminders import Reminder, _as_local, _now_utc, next_occurrence
from .tasks import PRIORITIES, Task

if TYPE_CHECKING:
    from . import Lumos

FORMATS = ("json", "md", "ics")


def write_file(path: str | Path, data: bytes, *, overwrite: bool) -> None:
    """Write ``data`` completely or not at all.

    A new file is readable only by its owner; an overwritten one keeps its
    permissions, and a symbolic link keeps pointing to it.
    """
    path = Path(path)
    if path.exists() and not overwrite:
        raise FileExistsError(path)
    if path.exists() and not path.is_file():  # a device or pipe cannot be swapped
        path.write_bytes(data)
        return
    if overwrite:
        path = path.resolve()
    mode = path.stat().st_mode if path.exists() else None
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    claimed = False
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is None:
            # Claim the name first: os.replace() would overwrite silently.
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            claimed = True
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        if claimed:
            os.unlink(path)
        raise
    if mode is not None:
        os.chmod(path, stat.S_IMODE(mode))


def export(app: "Lumos", fmt: str) -> bytes:
    """Everything Lumos holds, as UTF-8 bytes.

    JSON includes completed reminders and closed tasks; Markdown and
    iCalendar cover open ones.
    """
    if fmt == "json":
        return _json(app)
    if fmt == "md":
        return _markdown(app).encode("utf-8")
    if fmt == "ics":
        return _ics(app)
    raise ValueError(f"format must be one of {FORMATS}")


# --------------------------------------------------------------------------- #
# JSON
# --------------------------------------------------------------------------- #

def _plain(item: Reminder | Task) -> dict:
    return {
        key: value.isoformat() if isinstance(value, datetime) else value
        for key, value in vars(item).items()
    }


def _json(app: "Lumos") -> bytes:
    data = {
        "format": "lumos-export",
        "format_version": 1,
        "exported_at": _now_utc().isoformat(),
        "reminders": [_plain(r) for r in app.reminders],
        "tasks": [_plain(t) for t in app.tasks.list(include_closed=True)],
    }
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


# --------------------------------------------------------------------------- #
# Markdown
# --------------------------------------------------------------------------- #

def _md(text: str) -> str:
    """One line of literal text: user input must not become markup."""
    return re.sub(r"([\\`*_\[\]<>#|~])", r"\\\1", " ".join(text.split()))


def _markdown(app: "Lumos") -> str:
    lines = ["# Lumos", "", f"As of {_as_local(_now_utc()):%Y-%m-%d %H:%M}", ""]
    lines += ["## Reminders", ""]
    for r in app.reminders.list():
        repeat = f" ({r.recurring})" if r.recurring else ""
        lines.append(f"- [ ] {_as_local(r.due_at):%Y-%m-%d %H:%M} {_md(r.text)}{repeat}")
    for project in app.tasks.projects():
        tasks = app.tasks.list(project=project)
        if not tasks:
            continue
        lines += ["", f"## {_md(project)}", ""]
        for t in tasks:
            details = [t.status]
            if t.priority != 2:
                details.append(f"{PRIORITIES[t.priority]} priority")
            if t.due_at:
                details.append(f"due {_as_local(t.due_at):%Y-%m-%d %H:%M}")
            if t.blocked_by:
                details.append(f"blocked by {t.blocked_by}")
            lines.append(f"- [ ] {t.id}: {_md(t.title)} ({', '.join(details)})")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# iCalendar (RFC 5545)
# --------------------------------------------------------------------------- #

def _ics_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)  # not allowed in TEXT
    for raw, escaped in (("\\", "\\\\"), (";", "\\;"), (",", "\\,"), ("\n", "\\n")):
        text = text.replace(raw, escaped)
    return text


def _fold(line: str) -> bytes:
    """Fold to 75 octets per line without splitting a UTF-8 character."""
    out, width = bytearray(), 0
    for char in line:
        encoded = char.encode("utf-8", "replace")
        if width + len(encoded) > 75:
            out += b"\r\n "
            width = 1
        out += encoded
        width += len(encoded)
    return bytes(out + b"\r\n")


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _rrule(r: Reminder) -> str:
    if r.recurring != "monthly":
        return f"FREQ={r.recurring.upper()}"
    day = _as_local(r.anchor_at or r.due_at).day
    if day <= 28:
        return f"FREQ=MONTHLY;BYMONTHDAY={day}"
    # A plain BYMONTHDAY=31 skips short months. Lumos uses their last day
    # instead: of the days 28..N that exist, take the latest.
    days = ",".join(str(d) for d in range(28, day + 1))
    return f"FREQ=MONTHLY;BYMONTHDAY={days};BYSETPOS=-1"


def _event(
    uid: str, start: str, summary: str, notes: Optional[str], rrule: Optional[str] = None
) -> Iterator[str]:
    # VEVENT, not VTODO: several calendars, Google's among them, drop VTODO.
    yield "BEGIN:VEVENT"
    yield f"UID:{uid}"
    yield f"DTSTAMP:{_utc(_now_utc())}"
    yield f"DTSTART:{start}"
    yield "DURATION:PT15M"
    if rrule:
        yield f"RRULE:{rrule}"
    yield f"SUMMARY:{_ics_text(summary)}"
    if notes:
        yield f"DESCRIPTION:{_ics_text(notes)}"
    yield "TRANSP:TRANSPARENT"
    yield "BEGIN:VALARM"
    yield "ACTION:DISPLAY"
    yield f"DESCRIPTION:{_ics_text(summary)}"
    yield "TRIGGER:PT0M"
    yield "END:VALARM"
    yield "END:VEVENT"


def _reminder_events(r: Reminder, instance: str) -> Iterator[str]:
    uid = f"reminder-{r.id}-{instance}@lumos"
    if not r.recurring:
        yield from _event(uid, _utc(r.due_at), r.text, r.notes)
        return
    anchor = r.anchor_at or r.due_at
    just_before = r.due_at - timedelta(microseconds=1)
    start = next_occurrence(anchor, r.recurring, just_before)
    if start != r.due_at:
        # Snoozed: the postponed occurrence stands alone, the series follows.
        yield from _event(f"snoozed-{uid}", _utc(r.due_at), r.text, r.notes)
    # A spring-forward gap shifts only this occurrence. Starting the
    # RRULE at the adjusted clock time would shift every later reminder.
    if _as_local(start).time() != _as_local(anchor).time():
        yield from _event(f"gap-{_utc(start)}-{uid}", _utc(start), r.text, r.notes)
        start = next_occurrence(anchor, r.recurring, start)
    # Local time without a zone, so 09:00 stays 09:00 all year.
    local = _as_local(start).strftime("%Y%m%dT%H%M%S")
    yield from _event(uid, local, r.text, r.notes, _rrule(r))


def _instance_id(app: "Lumos") -> str:
    """Random id that keeps event UIDs stable across exports of one database."""
    with app.storage.transaction() as cur:
        cur.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('instance_id', ?)",
            (uuid.uuid4().hex,),
        )
        row = cur.execute("SELECT value FROM meta WHERE key = 'instance_id'").fetchone()
    return row["value"]


def _ics(app: "Lumos") -> bytes:
    instance = _instance_id(app)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Lumos//Lumos CLI//EN"]
    for r in app.reminders.list():
        lines += _reminder_events(r, instance)
    for t in app.tasks.list():
        if t.due_at:
            uid = f"task-{t.id}-{instance}@lumos"
            lines += _event(uid, _utc(t.due_at), f"{t.project}: {t.title}", t.notes)
    lines.append("END:VCALENDAR")
    return b"".join(_fold(line) for line in lines)
