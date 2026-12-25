"""Tasks grouped by project, and the "where was I?" recovery view."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from .events import EventLog
from .reminders import _ensure_aware, _now_utc, parse_when
from .storage import Storage

OPEN_STATUSES = ("inbox", "planned", "active", "waiting", "review")
CLOSED_STATUSES = ("done", "rejected", "superseded")
STATUSES = OPEN_STATUSES + CLOSED_STATUSES
PRIORITIES = {1: "high", 2: "normal", 3: "low"}

DUE_SOON = timedelta(hours=48)
IDLE_AFTER = timedelta(days=14)

# Order in which open work is suggested; "waiting" is never a next step.
_STEP_ORDER = {"active": 0, "review": 1, "planned": 2, "inbox": 3}


@dataclass
class Task:
    id: int
    project: str
    title: str
    status: str
    priority: int
    due_at: Optional[datetime]
    blocked_by: Optional[int]
    notes: Optional[str]
    created_at: datetime
    updated_at: datetime
    closed_at: Optional[datetime]

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_STATUSES

    @classmethod
    def from_row(cls, row) -> "Task":
        values = dict(row)
        for key in ("due_at", "created_at", "updated_at", "closed_at"):
            if values[key]:
                values[key] = datetime.fromisoformat(values[key])
        return cls(**values)


@dataclass
class Recovery:
    """What someone needs to pick a project up again."""

    project: str
    light: str  # 'red' | 'blue' | 'yellow' | 'green' | 'done'
    reasons: list[str]
    last_change: datetime
    last_done: Optional[Task]
    next_step: Optional[Task]
    open: list[Task] = field(default_factory=list)
    blocked: list[Task] = field(default_factory=list)
    overdue: list[Task] = field(default_factory=list)


class TaskService:
    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        self.events = EventLog(storage)

    # ---- write ------------------------------------------------------------ #

    def add(
        self,
        project: str,
        title: str,
        *,
        status: str = "inbox",
        priority: int = 2,
        when: str | datetime | None = None,
        blocked_by: Optional[int] = None,
        notes: Optional[str] = None,
    ) -> Task:
        project = self._project(_text(project, "project"))
        title = _text(title, "title")
        if status not in OPEN_STATUSES:
            raise ValueError(f"a new task must be one of {OPEN_STATUSES}")
        _check_priority(priority)
        due_at = _due(when)
        now = _now_utc().isoformat()
        with self.storage.transaction() as cur:
            if blocked_by is not None:
                self._require(blocked_by)
            cur.execute(
                "INSERT INTO tasks (project, title, status, priority, due_at,"
                " blocked_by, notes, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (project, title, status, priority, due_at, blocked_by, notes, now, now),
            )
            task_id = cur.lastrowid
            self.events.append(cur, "created", "task", task_id, status=status)
            return self._require(task_id)

    def move(self, task_id: int, status: str) -> Task:
        """Set the status. A closed task has to be reopened first."""
        if status not in STATUSES:
            raise ValueError(f"status must be one of {STATUSES}, got {status!r}")
        with self.storage.transaction() as cur:
            task = self._require(task_id)
            if task.status == status:
                return task
            if not task.is_open:
                raise ValueError(f"task #{task_id} is {task.status}; reopen it first")
            if status == "done" and self._is_blocked(task):
                raise ValueError(
                    f"task #{task_id} is still blocked by #{task.blocked_by}"
                )
            return self._set_status(cur, task, status)

    def reopen(self, task_id: int) -> Task:
        with self.storage.transaction() as cur:
            task = self._require(task_id)
            if task.is_open:
                raise ValueError(f"task #{task_id} is not closed")
            return self._set_status(cur, task, "planned")

    def _set_status(self, cur, task: Task, status: str) -> Task:
        now = _now_utc().isoformat()
        cur.execute(
            "UPDATE tasks SET status = ?, updated_at = ?, closed_at = ? WHERE id = ?",
            (status, now, now if status in CLOSED_STATUSES else None, task.id),
        )
        self.events.append(
            cur, "moved", "task", task.id, **{"from": task.status, "to": status}
        )
        return self._require(task.id)

    _KEEP = object()

    def update(
        self,
        task_id: int,
        *,
        project: Optional[str] = None,
        title: Optional[str] = None,
        priority: Optional[int] = None,
        when: object = _KEEP,
        blocked_by: object = _KEEP,
        notes: object = _KEEP,
    ) -> Task:
        """Change fields; ``None`` clears ``when``, ``blocked_by`` or ``notes``."""
        changes: dict = {}
        if project is not None:
            changes["project"] = self._project(_text(project, "project"))
        if title is not None:
            changes["title"] = _text(title, "title")
        if priority is not None:
            changes["priority"] = _check_priority(priority)
        if when is not self._KEEP:
            changes["due_at"] = _due(when)  # type: ignore[arg-type]
        if blocked_by is not self._KEEP:
            changes["blocked_by"] = blocked_by
        if notes is not self._KEEP:
            changes["notes"] = notes

        with self.storage.transaction() as cur:
            task = self._require(task_id)
            if not changes:
                return task
            if changes.get("blocked_by") is not None:
                self._check_blocker(task_id, changes["blocked_by"])
            sets = ", ".join(f"{column} = ?" for column in changes)
            cur.execute(
                f"UPDATE tasks SET {sets}, updated_at = ? WHERE id = ?",
                (*changes.values(), _now_utc().isoformat(), task_id),
            )
            self.events.append(cur, "updated", "task", task_id, fields=sorted(changes))
            return self._require(task_id)

    def delete(self, task_id: int) -> None:
        with self.storage.transaction() as cur:
            self._require(task_id)
            waiting = cur.execute(
                "SELECT id FROM tasks WHERE blocked_by = ?", (task_id,)
            ).fetchone()
            if waiting:
                raise ValueError(f"task #{waiting['id']} depends on #{task_id}")
            cur.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            self.events.append(cur, "deleted", "task", task_id)

    # ---- read ------------------------------------------------------------- #

    def get(self, task_id: int) -> Optional[Task]:
        row = self.storage.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        return Task.from_row(row) if row else None

    def list(
        self, *, project: Optional[str] = None, include_closed: bool = False
    ) -> list[Task]:
        sql, params = "SELECT * FROM tasks", ()
        if project is not None:
            sql, params = sql + " WHERE project = ?", (self._project(project),)
        rows = self.storage.conn.execute(sql + " ORDER BY id", params)
        tasks = [Task.from_row(r) for r in rows]
        return [t for t in tasks if include_closed or t.is_open]

    def projects(self) -> list[str]:
        rows = self.storage.conn.execute(
            "SELECT DISTINCT project FROM tasks ORDER BY project"
        )
        return [r["project"] for r in rows]

    def _project(self, name: str) -> str:
        """The spelling already in use, so that "Übung" and "übung" are one."""
        name = name.strip()
        same = (p for p in self.projects() if p.casefold() == name.casefold())
        return next(same, name)

    def due_before(self, before: datetime) -> list[Task]:
        due = [t for t in self.list() if t.due_at and t.due_at < before]
        return sorted(due, key=lambda t: (t.due_at, t.priority, t.id))

    def recover(self, project: str) -> Recovery:
        """Summarise a project: how it stands and what to do next."""
        tasks = self.list(project=project, include_closed=True)
        if not tasks:
            raise KeyError(f"no project named {project!r}")
        rows = self.storage.conn.execute(
            f"SELECT id FROM tasks WHERE status IN {OPEN_STATUSES}"
        )
        return self._summary(tasks, {r["id"] for r in rows})

    def recover_all(self) -> list[Recovery]:
        """:meth:`recover` for every project, reading the tasks only once."""
        projects: dict[str, list[Task]] = {}
        for t in self.list(include_closed=True):
            projects.setdefault(t.project, []).append(t)
        open_ids = {t.id for tasks in projects.values() for t in tasks if t.is_open}
        return [self._summary(projects[p], open_ids) for p in sorted(projects)]

    @staticmethod
    def _summary(tasks: list[Task], open_ids: set[int]) -> Recovery:
        now = _now_utc()
        open_ = [t for t in tasks if t.is_open]
        blocked = [t for t in open_ if t.blocked_by in open_ids]
        waiting = [t for t in open_ if t.status == "waiting" and t not in blocked]
        overdue = [t for t in open_ if t.due_at and t.due_at <= now]
        soon = [
            t for t in open_
            if t.due_at and now < t.due_at < now + DUE_SOON and t.status != "review"
        ]
        steps = sorted(
            (t for t in open_ if t not in blocked and t.status != "waiting"),
            key=lambda t: (
                t not in overdue,
                _STEP_ORDER[t.status],
                t.priority,
                t.due_at is None,
                t.due_at or now,
                t.id,
            ),
        )
        done = [t for t in tasks if t.status == "done"]
        last_change = max(t.updated_at for t in tasks)
        idle = now - last_change

        checks = [
            ("red", overdue, f"{len(overdue)} overdue"),
            ("blue", open_ and not steps, "nothing can be done right now"),
            ("blue", open_ and idle >= IDLE_AFTER, f"no change for {idle.days} days"),
            ("yellow", soon, f"{len(soon)} due within 48 hours"),
            ("yellow", blocked, f"{len(blocked)} blocked"),
            ("yellow", waiting, f"{len(waiting)} waiting"),
        ]
        hits = [(light, reason) for light, hit, reason in checks if hit]
        return Recovery(
            project=tasks[0].project,
            light=hits[0][0] if hits else ("green" if open_ else "done"),
            reasons=[reason for _, reason in hits],
            last_change=last_change,
            last_done=max(done, key=lambda t: t.closed_at) if done else None,
            next_step=steps[0] if steps else None,
            open=open_,
            blocked=blocked,
            overdue=overdue,
        )

    # ---- helpers ---------------------------------------------------------- #

    def _require(self, task_id: int) -> Task:
        task = self.get(task_id)
        if task is None:
            raise KeyError(f"no task with id={task_id}")
        return task

    def _is_blocked(self, task: Task) -> bool:
        blocker = self.get(task.blocked_by) if task.blocked_by else None
        return blocker is not None and blocker.is_open

    def _check_blocker(self, task_id: int, blocker_id: int) -> None:
        current: Optional[int] = blocker_id
        while current is not None:
            if current == task_id:
                raise ValueError(f"#{task_id} and #{blocker_id} would block each other")
            current = self._require(current).blocked_by


def _text(value: str, name: str) -> str:
    if not value or not value.strip():
        raise ValueError(f"{name} must not be empty")
    return value.strip()


def _check_priority(value: int) -> int:
    if value not in PRIORITIES:
        raise ValueError(f"priority must be one of {tuple(PRIORITIES)}")
    return value


def _due(when: str | datetime | None) -> Optional[str]:
    if when is None:
        return None
    due = _ensure_aware(when) if isinstance(when, datetime) else parse_when(when)
    return due.isoformat()
