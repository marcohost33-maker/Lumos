"""Reminder model and service.

All due dates are stored as timezone-aware UTC ISO-8601 strings.
``parse_when`` accepts a few common forms:

    * absolute:        ``2026-06-01 09:00``  (naive → assumed local)
    * absolute UTC:    ``2026-06-01T09:00:00+00:00``
    * relative:        ``in 2 hours``, ``in 30 minutes``, ``in 3 days``
    * tomorrow / today + optional time:  ``tomorrow 9am``, ``today 18:00``
    * dotted dates are day-first:  ``01.06.2026`` is 1 June

A date without a time means 09:00 local. Everything a person states as a
date or a clock time is resolved as *local wall time on that date*, so
"09:00" stays 09:00 across daylight-saving changes.
"""
from __future__ import annotations

import re
import warnings
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Iterable, Iterator, Literal, Optional

from dateutil import parser as dateutil_parser

from .events import EventLog
from .storage import Storage

Recurring = Literal["daily", "weekly", "monthly"]
_RECURRING_VALUES = ("daily", "weekly", "monthly")


# --------------------------------------------------------------------------- #
# Date parsing
# --------------------------------------------------------------------------- #

_UNITS = {
    unit: canonical
    for canonical, units in {
        "minute": "minute minutes min mins minuten",
        "hour": "hour hours h stunde stunden std",
        "day": "day days d tag tage tagen",
        "week": "week weeks w woche wochen",
    }.items()
    for unit in units.split()
}
_REL_RE = re.compile(
    rf"^in\s+(\d+|an?|eine[rm]?)\s+({'|'.join(_UNITS)})$", re.IGNORECASE
)
_DAY_WORDS = {
    "today": 0, "heute": 0,
    "tomorrow": 1, "morgen": 1,
    "übermorgen": 2, "uebermorgen": 2,
}
_DAY_WORD_RE = re.compile(rf"^({'|'.join(_DAY_WORDS)})(?:\s+(.*))?$", re.IGNORECASE)

# German names, for dateutil.
_WEEKDAYS = {
    "montag": "monday", "dienstag": "tuesday", "mittwoch": "wednesday",
    "donnerstag": "thursday", "freitag": "friday", "samstag": "saturday",
    "sonnabend": "saturday", "sonntag": "sunday",
}
_MONTHS = {
    "januar": "january", "jänner": "january", "februar": "february",
    "märz": "march", "maerz": "march", "mai": "may", "juni": "june",
    "juli": "july", "oktober": "october", "dezember": "december",
}
_NAMES_RE = re.compile(rf"\b({'|'.join([*_WEEKDAYS, *_MONTHS])})\b", re.IGNORECASE)
# "am Freitag", "am 01.06.2026" - but not the "am" of "9 am".
_AM_RE = re.compile(rf"^am\s+|\bam\s+(?={'|'.join(_WEEKDAYS)})", re.IGNORECASE)
# "9 Uhr", "18.30 Uhr", "18 Uhr 30"
_UHR_RE = re.compile(
    r"(?<![\d.:])(\d{1,2})(?:[.:](\d{2}))?\s*uhr\b(?:\s+(\d{2})$)?", re.IGNORECASE
)
# dd.mm.yyyy, anywhere in the text. dateutil would read it month-first.
_DOTTED_RE = re.compile(
    r"(?<![\d.])(\d{1,2})\.\s*(\d{1,2})\.(?:\s*(\d{4})(?!\d)|(\d{2})(?![\d:]))?"
)

# "at 9", "um 10.30"; not "at 06/01/2026"
_AT_RE = re.compile(r"\b(?:at|um)\s+(\d{1,2})(?:[.:](\d{2}))?(?![\d.:/-])", re.IGNORECASE)
# dateutil reads the sign of "UTC+2" the other way round, as POSIX does.
_UTC_OFFSET_RE = re.compile(r"\b(?:UTC|GMT)\s*(?=[+-]\d)", re.IGNORECASE)
_ORDINAL_RE = re.compile(r"\d(?:st|nd|rd|th)\b", re.IGNORECASE)
# One clock time as dateutil reads it: "9:00", "9:00:30.5 pm", "9am", "9h30",
# followed by its offset, whose "02:00" is not a second time.
_CLOCK_RE = re.compile(
    r"(?<![\d.:+-])"
    r"(?P<clock>\d{1,2}(?:(?::\d{2}){1,2}(?:[.,]\d+)?|(?=\s*[ap]m\b)"
    r"|\s*h(?![a-z])(?:\d{2}(?![\d:.])|\s+\d{1,2}(?![\d:.]|\s*h(?![a-z])|\s*[ap]m\b))?))"
    r"(?P<half>\s*[ap]m\b)?"
    r"(?:\s*(?:[a-z]{3,5}\s*)?[+-]\d{1,2}(?::?\d{2})?(?!\d))?",
    re.IGNORECASE,
)
_HALF_RE = re.compile(r"\b[ap]m\b", re.IGNORECASE)
_FULL_DATE_RE = re.compile(r"(?<!\d)\d{1,4}([-/])\d{1,2}\1\d{1,4}(?!\d)")
_WORD_RE = re.compile(r"[a-z]+", re.IGNORECASE)

_DEFAULT_HOUR = 9


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


# Local zone for parsing and display. None = the system zone, DST-aware per date
# (datetime.astimezone(None) is astimezone()). Tests pin it because
# TZ + time.tzset() has no effect on Windows.
LOCAL_TZ: tzinfo | None = None


def _as_local(dt: datetime) -> datetime:
    """Aware datetime -> local zone; a naive one is read as local wall time."""
    if dt.tzinfo is not None:
        return dt.astimezone(LOCAL_TZ)
    local = _in_local_zone(dt)
    if local.astimezone(timezone.utc).astimezone(LOCAL_TZ).replace(tzinfo=None) != dt:
        # Skipped by a change to summer time. Python versions disagree on
        # these; use the offset before the change, as RFC 5545 does.
        before = _in_local_zone(dt - timedelta(days=1)).utcoffset()
        local = dt.replace(tzinfo=timezone(before)).astimezone(LOCAL_TZ)
    return local


def _in_local_zone(naive: datetime) -> datetime:
    return naive.replace(tzinfo=LOCAL_TZ) if LOCAL_TZ else naive.astimezone()


def _ensure_aware(dt: datetime) -> datetime:
    """Treat naive datetimes as local-time, then convert to UTC."""
    if dt.tzinfo is None:
        local = _as_local(dt)
        return local.astimezone(timezone.utc)
    return dt.astimezone(timezone.utc)


def _local_midnight(now: datetime, *, days: int = 0) -> datetime:
    """Naive local midnight of ``now``'s date, shifted by ``days``."""
    wall = _as_local(now).replace(tzinfo=None)
    return wall.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=days)


def _shift(dt: datetime, *, days: int = 0, exact: timedelta = timedelta(0)) -> datetime:
    """Move ``dt`` by calendar days (same wall time) plus an exact duration."""
    if days:
        dt = _ensure_aware(_as_local(dt).replace(tzinfo=None) + timedelta(days=days))
    return _ensure_aware(dt) + exact


def _dotted_to_iso(match: re.Match) -> str:
    day, month, year, short_year = match.groups()
    if not (year or short_year):
        raise ValueError("dd.mm. needs a year")
    return date(int(year or f"20{short_year}"), int(month), int(day)).isoformat()


def _parse_on(text: str, midnight: datetime) -> datetime:
    """Parse ``text``; missing date fields come from ``midnight`` (naive local).

    The default must stay naive: a zone-aware one would stamp *today's* UTC
    offset onto a date that may lie on the other side of a DST change.
    """
    text = _DOTTED_RE.sub(_dotted_to_iso, text)
    text = _AT_RE.sub(lambda m: f"{m.group(1)}:{m.group(2) or '00'}", text)
    text = _UTC_OFFSET_RE.sub("", text)
    with warnings.catch_warnings():
        # "09:00 EST" would otherwise be read as 09:00 local time.
        warnings.simplefilter("error", dateutil_parser.UnknownTimezoneWarning)
        try:
            parsed = dateutil_parser.parse(text, default=midnight)
            given = _fields_in(text, midnight.year)
            if _has_second_time(text, midnight.year):
                raise ValueError("more than one time given")
            if _has_second_date(text, midnight.year):
                raise ValueError("more than one date given")
        except dateutil_parser.UnknownTimezoneWarning:
            raise ValueError("unknown time zone, use an offset like +02:00") from None
    # dateutil takes a number it cannot place for a day, a year or minutes:
    # "friday 10.30" would be the 10th, "24 Dec 18" a day in 2018.
    unclear = (
        ("day" in given) != ("month" in given) and not _ORDINAL_RE.search(text)
        or "year" in given and "day" not in given
        or "year" in given and str(parsed.year) not in text and "/" not in text
        or "minute" in given and "hour" not in given
    )
    if unclear:
        raise ValueError("write a time as 9:00 and a date as 2026-06-01")
    # dateutil ignores a weekday next to a date, and all weekdays but the last.
    weekdays = map(dateutil_parser.parserinfo().weekday, _WORD_RE.findall(text))
    if any(day not in (None, parsed.weekday()) for day in weekdays):
        raise ValueError("the weekday does not match the date")
    if "hour" not in given:
        parsed = parsed.replace(hour=_DEFAULT_HOUR)
    return parsed


def _has_second_time(text: str, year: int) -> bool:
    """Whether ``text`` still sets the time once its first clock time is gone.

    dateutil keeps the last one: "9:00 18:00" would silently be 18:00.
    """
    first = _CLOCK_RE.search(text)
    if not first:
        return False
    rest = _without(first)
    if _CLOCK_RE.search(rest) or first["half"] and _HALF_RE.search(rest):
        return True
    # "9:30 5s" gives each field once, "9:30 30m" the minutes twice.
    fields = ("hour", "minute", "second")[: len(re.findall(r"\d+", first["clock"]))]
    return not _fields_left(rest, year).isdisjoint(fields)


def _has_second_date(text: str, year: int) -> bool:
    """The same for a date: the year of a second one would become a time."""
    first = _FULL_DATE_RE.search(text)
    if not first:
        return False
    rest = _without(first)
    return bool(_FULL_DATE_RE.search(rest) or _fields_left(rest, year) & {"month", "day"})


def _without(match: re.Match) -> str:
    return f"{match.string[:match.start()]} {match.string[match.end():]}"


def _fields_left(rest: str, year: int) -> set[str]:
    try:
        return _fields_in(rest, year)
    except ValueError:  # nothing left, or only a time zone
        return set()


def _fields_in(text: str, year: int) -> set[str]:
    """The date fields ``text`` sets itself: those that ignore the default.

    The defaults are 14 days apart within their months so that a weekday never
    falls on the same day, and 400 years apart so that both have 29 February
    or neither has.
    """
    a = dateutil_parser.parse(text, default=datetime(year, 1, 1, 0, 0))
    b = dateutil_parser.parse(text, default=datetime(year + 400, 3, 15, 23, 59, 59))
    fields = ("year", "month", "day", "hour", "minute", "second")
    return {f for f in fields if getattr(a, f) == getattr(b, f)}


def parse_when(text: str, *, now: Optional[datetime] = None) -> datetime:
    """Parse a human-friendly date expression into UTC.

    Raises :class:`ValueError` for unparseable input.
    """
    return _ensure_aware(_parse_stated(text, now))


def _parse_stated(text: str, now: Optional[datetime] = None) -> datetime:
    """The date as it was stated: naive local wall time, or an exact instant.

    The two differ for a time that a change to summer time skips: converted
    to UTC, "02:30" is gone and only the 03:30 that replaces it remains.
    """
    if not text or not text.strip():
        raise ValueError("empty date expression")

    now = now or _now_utc()
    try:
        s = _from_german(text.strip())
        # 'in N <unit>'
        m = _REL_RE.match(s)
        if m:
            n = int(m.group(1)) if m.group(1).isdigit() else 1
            days, exact = _unit_to_shift(_UNITS[m.group(2).lower()], n)
            if not days:
                return _shift(now, exact=exact)
            stated = _as_local(now).replace(tzinfo=None) + timedelta(days=days)
            _ensure_aware(stated)  # raises if out of range
            return stated

        # 'tomorrow [time]' / 'today [time]'
        m = _DAY_WORD_RE.match(s)
        if m:
            midnight = _local_midnight(now, days=_DAY_WORDS[m.group(1).lower()])
            if not m.group(2):
                return midnight.replace(hour=_DEFAULT_HOUR)
            parsed = _parse_on(m.group(2), midnight)
            if parsed.date() != midnight.date():  # "tomorrow 2026-06-01"
                raise ValueError("more than one date given")
            return parsed

        # Fallback: dateutil
        stated = _parse_on(s, _local_midnight(now))
        if _ensure_aware(stated).year >= 9999:  # leaves no room for repetitions
            raise ValueError("too far in the future")
        return stated
    except (ValueError, OverflowError, OSError) as e:  # OSError: Windows, before 1970
        hint = f" ({e})" if type(e) is ValueError else ""
        raise ValueError(f"could not parse date: {text!r}{hint}") from e


def _from_german(text: str) -> str:
    """Rewrite German names and clock times the way dateutil reads them."""
    names = {**_WEEKDAYS, **_MONTHS}
    text = _AM_RE.sub("", text)
    text = _NAMES_RE.sub(lambda m: names[m.group(1).lower()], text)
    def clock(match: re.Match) -> str:
        hour, inline, trailing = match.groups()
        if inline is not None and trailing is not None:
            raise ValueError("minutes given twice")
        return f"{hour}:{inline or trailing or '00'}"

    return _UHR_RE.sub(clock, text)


def _unit_to_shift(unit: str, n: int) -> tuple[int, timedelta]:
    """(calendar days, exact duration) for ``n`` units."""
    if unit == "minute":
        return 0, timedelta(minutes=n)
    if unit == "hour":
        return 0, timedelta(hours=n)
    if unit == "day":
        return n, timedelta(0)
    return 7 * n, timedelta(0)


def _occurrence(anchor: datetime, recurring: Recurring, n: int) -> datetime:
    """The ``n``-th repetition of a series that starts at ``anchor``.

    Always counted from the anchor, in local wall time. Stepping from the
    previous occurrence instead would lose the day after a short month
    (31 Jan -> 28 Feb -> 28 Mar).
    """
    # An explicit LOCAL_TZ marks the second 02:30 in autumn, the system zone
    # does not. fold=0 makes both name the first one.
    wall = _as_local(anchor).replace(tzinfo=None, fold=0)
    return _ensure_aware(_repeat(wall, recurring, n))


def _repeat(wall: datetime, recurring: Recurring, n: int) -> datetime:
    """``wall`` moved by ``n`` repetitions, in naive local time."""
    if recurring == "daily":
        wall += timedelta(days=n)
    elif recurring == "weekly":
        wall += timedelta(weeks=n)
    elif recurring == "monthly":
        months = wall.year * 12 + wall.month - 1 + n
        year, month = months // 12, months % 12 + 1
        day = min(wall.day, _last_day_of_month(year, month))
        wall = wall.replace(year=year, month=month, day=day)
    else:
        raise ValueError(f"unknown recurrence: {recurring}")
    return wall


def _series_anchor(stated: datetime, recurring: Recurring) -> datetime:
    """Start of the series whose first due date was ``stated``.

    A clock time skipped on that date by a change to summer time cannot be
    stored as an instant. An earlier repetition that has it stands in, so that
    02:30 is 03:30 on that one day only.
    """
    if stated.tzinfo is not None:
        return _ensure_aware(stated)
    n = 0
    while True:
        wall = _repeat(stated, recurring, n)
        exists = _as_local(wall).replace(tzinfo=None) == wall
        # A month without the 31st would lose the day.
        if exists and (recurring != "monthly" or wall.day == stated.day):
            return _ensure_aware(wall)
        n -= 1


def next_occurrence(anchor: datetime, recurring: Recurring, after: datetime) -> datetime:
    """First occurrence of the series strictly later than ``after``."""
    # Start just below the answer so years-old series need no long walk.
    days = max(0, (after - anchor).days)
    n = max(0, days // {"daily": 1, "weekly": 7, "monthly": 31}[recurring] - 1)
    while True:
        candidate = _occurrence(anchor, recurring, n)
        if candidate > after:
            return candidate
        n += 1


def _last_day_of_month(year: int, month: int) -> int:
    if month == 12:
        next_first = datetime(year + 1, 1, 1)
    else:
        next_first = datetime(year, month + 1, 1)
    return (next_first - timedelta(days=1)).day


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #


@dataclass
class Reminder:
    id: Optional[int]
    text: str
    due_at: datetime
    created_at: datetime = field(default_factory=_now_utc)
    completed_at: Optional[datetime] = None
    recurring: Optional[Recurring] = None
    notes: Optional[str] = None
    # Start of the repetition. Differs from due_at once a reminder was snoozed
    # or a monthly one was clamped to a short month, and lies before the first
    # due date if a change to summer time skipped that one's clock time.
    anchor_at: Optional[datetime] = None

    @property
    def is_due(self) -> bool:
        return self.completed_at is None and self.due_at <= _now_utc()

    @property
    def is_completed(self) -> bool:
        return self.completed_at is not None

    def to_row(self) -> tuple:
        return (
            self.text,
            self.due_at.astimezone(timezone.utc).isoformat(),
            self.created_at.astimezone(timezone.utc).isoformat(),
            self.completed_at.astimezone(timezone.utc).isoformat()
            if self.completed_at
            else None,
            self.recurring,
            self.notes,
        )

    @classmethod
    def from_row(cls, row) -> "Reminder":
        return cls(
            id=row["id"],
            text=row["text"],
            due_at=datetime.fromisoformat(row["due_at"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            completed_at=datetime.fromisoformat(row["completed_at"])
            if row["completed_at"]
            else None,
            recurring=row["recurring"],
            notes=row["notes"],
            anchor_at=datetime.fromisoformat(row["anchor_at"])
            if row["anchor_at"]
            else None,
        )

    def __str__(self) -> str:
        marker = "✓" if self.is_completed else ("!" if self.is_due else " ")
        rec = f" ({self.recurring})" if self.recurring else ""
        local = _as_local(self.due_at)
        return (
            f"[{marker}] #{self.id or '?'} {self.text}"
            f" — due {local:%Y-%m-%d %H:%M}{rec}"
        )


def _stated_due(r: Reminder) -> datetime:
    """``r.due_at``, as local wall time where its series gives the clock time.

    On the day of a change to summer time the two differ: 02:30 is due at 03:30.
    """
    if r.anchor_at:
        wall = datetime.combine(_as_local(r.due_at).date(), _as_local(r.anchor_at).time())
        if _ensure_aware(wall) == r.due_at:
            return wall
    return r.due_at


# --------------------------------------------------------------------------- #
# Service
# --------------------------------------------------------------------------- #


class ReminderService:
    """CRUD + scheduling helpers for reminders."""

    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.events = EventLog(storage)

    # ---- create ----------------------------------------------------------- #

    def add(
        self,
        text: str,
        *,
        when: str | datetime,
        recurring: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Reminder:
        if not text or not text.strip():
            raise ValueError("reminder text must not be empty")

        stated = when if isinstance(when, datetime) else _parse_stated(when)
        due_at = _ensure_aware(stated)

        rec = self._validate_recurring(recurring)

        reminder = Reminder(
            id=None,
            text=text.strip(),
            due_at=due_at,
            recurring=rec,
            notes=notes,
            anchor_at=_series_anchor(stated, rec) if rec else None,
        )
        with self.storage.transaction() as cur:
            cur.execute(
                """
                INSERT INTO reminders
                    (text, due_at, created_at, completed_at, recurring, notes,
                     anchor_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    *reminder.to_row(),
                    reminder.anchor_at.isoformat() if reminder.anchor_at else None,
                ),
            )
            reminder.id = cur.lastrowid
            self.events.append(cur, "created", "reminder", reminder.id)
        return reminder

    @staticmethod
    def _validate_recurring(value: Optional[str]) -> Optional[Recurring]:
        if value is None:
            return None
        v = value.lower().strip()
        if v not in _RECURRING_VALUES:
            raise ValueError(
                f"recurring must be one of {_RECURRING_VALUES}, got {value!r}"
            )
        return v  # type: ignore[return-value]

    # ---- read ------------------------------------------------------------- #

    def get(self, reminder_id: int) -> Optional[Reminder]:
        cur = self.storage.conn.execute(
            "SELECT * FROM reminders WHERE id = ?", (reminder_id,)
        )
        row = cur.fetchone()
        return Reminder.from_row(row) if row else None

    def list(
        self,
        *,
        include_completed: bool = False,
        only_due: bool = False,
        limit: Optional[int] = None,
    ) -> list[Reminder]:
        sql = "SELECT * FROM reminders"
        clauses: list[str] = []
        params: list = []
        if not include_completed:
            clauses.append("completed_at IS NULL")
        if only_due:
            clauses.append("due_at <= ?")
            params.append(_now_utc().isoformat())
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY due_at ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        cur = self.storage.conn.execute(sql, params)
        return [Reminder.from_row(r) for r in cur.fetchall()]

    def due(self) -> list[Reminder]:
        return self.list(only_due=True)

    def to_notify(self) -> list[Reminder]:
        """Due reminders whose current due date was not announced yet."""
        rows = self.storage.conn.execute(
            "SELECT * FROM reminders WHERE completed_at IS NULL AND due_at <= ?"
            " AND notified_for IS NOT due_at ORDER BY due_at",
            (_now_utc().isoformat(),),
        )
        return [Reminder.from_row(r) for r in rows]

    def mark_notified(self, reminders: Iterable[Reminder]) -> None:
        """Do not announce these again until they get a new due date."""
        with self.storage.transaction() as cur:
            for r in reminders:
                # Late or repeated acknowledgements must not replace a newer one.
                cur.execute(
                    "UPDATE reminders SET notified_for = due_at "
                    "WHERE id = ? AND due_at = ? AND completed_at IS NULL "
                    "AND created_at = ? AND text = ? AND notified_for IS NOT due_at",
                    (r.id, r.due_at.isoformat(), r.created_at.isoformat(), r.text),
                )
                if cur.rowcount:
                    self.events.append(cur, "notified", "reminder", r.id)

    def __iter__(self) -> Iterator[Reminder]:
        return iter(self.list(include_completed=True))

    # ---- update ----------------------------------------------------------- #

    def complete(self, reminder_id: int) -> Reminder:
        """Mark as completed. Recurring reminders roll forward instead.

        Returns the resulting reminder (the rescheduled one for recurring
        items, or the just-completed one otherwise).
        """
        # Read inside the write transaction: two processes completing the same
        # recurring reminder must not both roll the same occurrence.
        with self.storage.transaction() as cur:
            existing = self._require(reminder_id)
            if existing.completed_at is not None:
                return existing

            now = _now_utc()
            if existing.recurring:
                existing.due_at = next_occurrence(
                    existing.anchor_at or existing.due_at,
                    existing.recurring,
                    max(now, existing.due_at),
                )
                cur.execute(
                    "UPDATE reminders SET due_at = ? WHERE id = ?",
                    (existing.due_at.isoformat(), reminder_id),
                )
                self.events.append(cur, "rolled", "reminder", reminder_id)
                return existing

            cur.execute(
                "UPDATE reminders SET completed_at = ? WHERE id = ?",
                (now.isoformat(), reminder_id),
            )
            self.events.append(cur, "completed", "reminder", reminder_id)
        existing.completed_at = now
        return existing

    def snooze(self, reminder_id: int, *, minutes: int = 0, hours: int = 0,
               days: int = 0) -> Reminder:
        """Postpone the current occurrence; a repetition keeps its rhythm."""
        try:
            exact = timedelta(minutes=minutes, hours=hours)
            total = timedelta(days=days) + exact
            _now_utc() + total
        except OverflowError as e:
            raise ValueError("snooze duration is too long") from e
        if total <= timedelta(0):
            raise ValueError("snooze requires a positive, non-zero duration")
        with self.storage.transaction() as cur:
            existing = self._require(reminder_id)
            if existing.completed_at is not None:
                raise ValueError(f"reminder #{reminder_id} is already completed")
            existing.due_at = _shift(
                max(existing.due_at, _now_utc()), days=days, exact=exact
            )
            cur.execute(
                "UPDATE reminders SET due_at = ? WHERE id = ?",
                (existing.due_at.isoformat(), reminder_id),
            )
            self.events.append(cur, "snoozed", "reminder", reminder_id)
        return existing

    def update_text(self, reminder_id: int, text: str) -> Reminder:
        return self.update(reminder_id, text=text)

    _SENTINEL = object()

    def update(
        self,
        reminder_id: int,
        *,
        text: Optional[str] = None,
        when: str | datetime | None = None,
        recurring: object = _SENTINEL,
        notes: object = _SENTINEL,
    ) -> Reminder:
        """Update one or more fields of a reminder.

        Use ``recurring=None`` / ``notes=None`` to clear those fields
        explicitly. Omit a parameter to leave it unchanged.
        """
        with self.storage.transaction() as cur:
            existing = self._require(reminder_id)
            old_rhythm = existing.recurring
            stated = _stated_due(existing)
            sets: list[str] = []
            params: list = []

            if text is not None:
                if not text.strip():
                    raise ValueError("reminder text must not be empty")
                sets.append("text = ?")
                params.append(text.strip())
                existing.text = text.strip()

            if when is not None:
                stated = when if isinstance(when, datetime) else _parse_stated(when)
                new_due = _ensure_aware(stated)
                sets.append("due_at = ?")
                params.append(new_due.isoformat())
                existing.due_at = new_due

            if recurring is not self._SENTINEL:
                rec = (
                    self._validate_recurring(recurring)  # type: ignore[arg-type]
                    if recurring is not None
                    else None
                )
                sets.append("recurring = ?")
                params.append(rec)
                existing.recurring = rec  # type: ignore[assignment]

            if notes is not self._SENTINEL:
                sets.append("notes = ?")
                params.append(notes)
                existing.notes = notes  # type: ignore[assignment]

            if not sets:
                return existing  # nothing to do

            fields = [clause.split(" ", 1)[0] for clause in sets]
            if when is not None or existing.recurring != old_rhythm:
                # A new date or rhythm starts a new series.
                existing.anchor_at = (
                    _series_anchor(stated, existing.recurring) if existing.recurring else None
                )
                sets.append("anchor_at = ?")
                params.append(
                    existing.anchor_at.isoformat() if existing.anchor_at else None
                )

            params.append(reminder_id)
            cur.execute(
                f"UPDATE reminders SET {', '.join(sets)} WHERE id = ?", params
            )
            self.events.append(cur, "updated", "reminder", reminder_id, fields=fields)
            return existing

    def next_due(self, *, include_completed: bool = False) -> Optional[Reminder]:
        """Return the soonest-upcoming reminder, or None."""
        items = self.list(include_completed=include_completed, limit=1)
        return items[0] if items else None

    def in_window(
        self,
        *,
        before: datetime,
        after: Optional[datetime] = None,
        include_completed: bool = False,
    ) -> list[Reminder]:
        """Reminders due strictly before ``before`` (and at-or-after ``after``)."""
        sql = "SELECT * FROM reminders WHERE due_at < ?"
        params: list = [_ensure_aware(before).isoformat()]
        if after is not None:
            sql += " AND due_at >= ?"
            params.append(_ensure_aware(after).isoformat())
        if not include_completed:
            sql += " AND completed_at IS NULL"
        sql += " ORDER BY due_at ASC"
        cur = self.storage.conn.execute(sql, params)
        return [Reminder.from_row(r) for r in cur.fetchall()]

    # ---- delete ----------------------------------------------------------- #

    def delete(self, reminder_id: int) -> bool:
        with self.storage.transaction() as cur:
            cur.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
            deleted = cur.rowcount > 0
            if deleted:
                self.events.append(cur, "deleted", "reminder", reminder_id)
            return deleted

    def clear_completed(self) -> int:
        with self.storage.transaction() as cur:
            cur.execute("DELETE FROM reminders WHERE completed_at IS NOT NULL")
            count = cur.rowcount
            if count:
                self.events.append(cur, "cleared", "reminder", None, count=count)
            return count

    # ---- helpers ---------------------------------------------------------- #

    def _require(self, reminder_id: int) -> Reminder:
        r = self.get(reminder_id)
        if r is None:
            raise KeyError(f"no reminder with id={reminder_id}")
        return r

    def bulk_add(self, items: Iterable[tuple[str, str]]) -> list[Reminder]:
        return [self.add(text, when=when) for text, when in items]
