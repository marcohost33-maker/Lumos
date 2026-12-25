"""Lumos command-line interface (``lumos`` entrypoint)."""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime
from typing import Optional

import click

from . import Lumos, __version__
from .config import Config
from .export import FORMATS, export, write_file
from .notify import NotifyError, send, summary
from .reminders import Reminder, _as_local, _ensure_aware, _local_midnight, _now_utc
from .storage import StorageError
from .tasks import OPEN_STATUSES, PRIORITIES, STATUSES, Task


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _app(ctx: click.Context) -> Lumos:
    return ctx.obj["app"]


def _message(e: Exception) -> str:
    return str(e.args[0]) if e.args else str(e)  # str(KeyError) adds quotes


def _print_reminder(r: Reminder) -> None:
    click.echo(str(r))
    if r.notes:
        click.echo(f"      notes: {r.notes}")


def _local(dt: datetime) -> str:
    return f"{_as_local(dt):%Y-%m-%d %H:%M}"


def _warn_if_past(due_at: Optional[datetime]) -> None:
    if due_at and due_at <= _now_utc():
        click.echo("Note: this date is in the past.", err=True)


def _format_task(t: Task) -> str:
    details = [t.status]
    if t.priority != 2:
        details.append(PRIORITIES[t.priority])
    if t.due_at:
        details.append(f"due {_local(t.due_at)}")
    if t.blocked_by:
        details.append(f"after #{t.blocked_by}")
    return f"#{t.id} {t.project}: {t.title} ({', '.join(details)})"


class _Main(click.Group):
    """Report database problems as a message instead of a traceback."""

    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except (StorageError, sqlite3.DatabaseError) as e:
            raise click.ClickException(str(e)) from e
        except OverflowError as e:  # an id beyond SQLite's 64 bits
            raise click.ClickException("number too large") from e


def _format_drive_file(f: dict) -> str:
    name = f.get("name", "?")
    fid = f.get("id", "?")
    mt = f.get("mimeType", "")
    modified = f.get("modifiedTime", "")
    size = f.get("size")
    size_str = f" {int(size):>9}b" if size and str(size).isdigit() else ""
    return f"{fid}  {name}  [{mt}]  {modified}{size_str}"


# --------------------------------------------------------------------------- #
# Root command
# --------------------------------------------------------------------------- #

@click.group(cls=_Main, context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--home",
    type=click.Path(file_okay=False, path_type=str),
    default=None,
    help="Override Lumos data directory (default: ~/.lumos or $LUMOS_HOME).",
)
@click.version_option(__version__, prog_name="lumos")
@click.pass_context
def main(ctx: click.Context, home: Optional[str]) -> None:
    """Lumos — reminders, tasks & Google Drive sync."""
    # Redirected output on Windows often cannot encode "✓" or other scripts.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    config = Config.for_home(home) if home else Config.default()
    app = Lumos(config=config)
    ctx.obj = {"app": app}
    ctx.call_on_close(app.close)


# --------------------------------------------------------------------------- #
# Reminders
# --------------------------------------------------------------------------- #

@main.group("remind", help="Manage reminders.")
def remind_group() -> None:
    pass


@remind_group.command("add")
@click.argument("text")
@click.option("--when", "-w", required=True, help="Due date, e.g. 'tomorrow 9am'.")
@click.option(
    "--recurring",
    "-r",
    type=click.Choice(["daily", "weekly", "monthly"]),
    default=None,
)
@click.option("--notes", "-n", default=None)
@click.pass_context
def remind_add(
    ctx: click.Context,
    text: str,
    when: str,
    recurring: Optional[str],
    notes: Optional[str],
) -> None:
    """Add a new reminder."""
    try:
        r = _app(ctx).reminders.add(
            text, when=when, recurring=recurring, notes=notes
        )
    except ValueError as e:
        raise click.ClickException(str(e))
    click.echo(f"Added reminder #{r.id}.")
    _print_reminder(r)
    _warn_if_past(r.due_at)


@remind_group.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include completed.")
@click.option("--due", "only_due", is_flag=True, help="Only currently due reminders.")
@click.option("--limit", type=int, default=None)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of text.")
@click.pass_context
def remind_list(
    ctx: click.Context,
    show_all: bool,
    only_due: bool,
    limit: Optional[int],
    as_json: bool,
) -> None:
    """List reminders."""
    items = _app(ctx).reminders.list(
        include_completed=show_all, only_due=only_due, limit=limit
    )
    if as_json:
        click.echo(
            json.dumps(
                [
                    {
                        "id": r.id,
                        "text": r.text,
                        "due_at": r.due_at.isoformat(),
                        "completed_at": r.completed_at.isoformat()
                        if r.completed_at
                        else None,
                        "recurring": r.recurring,
                        "notes": r.notes,
                    }
                    for r in items
                ],
                indent=2,
            )
        )
        return
    if not items:
        click.echo("No reminders.")
        return
    for r in items:
        _print_reminder(r)


@remind_group.command("complete")
@click.argument("reminder_id", type=int)
@click.pass_context
def remind_complete(ctx: click.Context, reminder_id: int) -> None:
    """Mark a reminder as completed (or roll forward if recurring)."""
    try:
        r = _app(ctx).reminders.complete(reminder_id)
    except KeyError as e:
        raise click.ClickException(str(e))
    if r.recurring and not r.is_completed:
        click.echo(f"Reminder #{r.id} rolled forward.")
    else:
        click.echo(f"Reminder #{r.id} completed.")
    _print_reminder(r)


@remind_group.command("snooze")
@click.argument("reminder_id", type=int)
@click.option("--minutes", type=int, default=0)
@click.option("--hours", type=int, default=0)
@click.option("--days", type=int, default=0)
@click.pass_context
def remind_snooze(
    ctx: click.Context,
    reminder_id: int,
    minutes: int,
    hours: int,
    days: int,
) -> None:
    """Snooze a reminder by a duration."""
    try:
        r = _app(ctx).reminders.snooze(
            reminder_id, minutes=minutes, hours=hours, days=days
        )
    except (KeyError, ValueError) as e:
        raise click.ClickException(str(e))
    click.echo(f"Snoozed #{r.id}.")
    _print_reminder(r)


@remind_group.command("delete")
@click.argument("reminder_id", type=int)
@click.pass_context
def remind_delete(ctx: click.Context, reminder_id: int) -> None:
    """Delete a reminder."""
    if _app(ctx).reminders.delete(reminder_id):
        click.echo(f"Deleted #{reminder_id}.")
    else:
        raise click.ClickException(f"no reminder with id={reminder_id}")


@remind_group.command("clear-completed")
@click.pass_context
def remind_clear_completed(ctx: click.Context) -> None:
    """Remove all completed reminders."""
    n = _app(ctx).reminders.clear_completed()
    click.echo(f"Removed {n} completed reminder(s).")


@remind_group.command("next")
@click.pass_context
def remind_next(ctx: click.Context) -> None:
    """Show the soonest-upcoming reminder."""
    r = _app(ctx).reminders.next_due()
    if r is None:
        click.echo("No upcoming reminders.")
        return
    _print_reminder(r)


@remind_group.command("today")
@click.option("--all", "show_all", is_flag=True, help="Include completed.")
@click.pass_context
def remind_today(ctx: click.Context, show_all: bool) -> None:
    """List reminders due before tomorrow (local time)."""
    items = _app(ctx).reminders.in_window(
        before=_local_midnight(_now_utc(), days=1), include_completed=show_all
    )
    if not items:
        click.echo("Nothing due today.")
        return
    for r in items:
        _print_reminder(r)


@main.command("notify")
@click.pass_context
def notify_cmd(ctx: click.Context) -> None:
    """Show a desktop notification for reminders that became due.

    Meant to be run every few minutes by the system's scheduler. Each due
    date is announced once; snoozed and repeating reminders come back.
    """
    reminders = _app(ctx).reminders
    due = reminders.to_notify()
    if not due:
        click.echo("Nothing new is due.")
        return
    try:
        send(*summary(due))
    except NotifyError as e:
        raise click.ClickException(str(e))
    # Only now: after a failure the next run tries again.
    reminders.mark_notified(due)
    click.echo(f"Notified about {len(due)} reminder(s).")


@remind_group.command("update")
@click.argument("reminder_id", type=int)
@click.option("--text", "-t", default=None, help="New text.")
@click.option("--when", "-w", default=None, help="New due date.")
@click.option(
    "--recurring",
    "-r",
    type=click.Choice(["daily", "weekly", "monthly", "none"]),
    default=None,
    help="Set or clear ('none') recurrence.",
)
@click.option("--notes", "-n", default=None, help="Replace notes.")
@click.option("--clear-notes", is_flag=True, help="Drop existing notes.")
@click.pass_context
def remind_update(
    ctx: click.Context,
    reminder_id: int,
    text: Optional[str],
    when: Optional[str],
    recurring: Optional[str],
    notes: Optional[str],
    clear_notes: bool,
) -> None:
    """Update one or more fields of a reminder."""
    svc = _app(ctx).reminders
    kwargs: dict = {}
    if text is not None:
        kwargs["text"] = text
    if when is not None:
        kwargs["when"] = when
    if recurring is not None:
        kwargs["recurring"] = None if recurring == "none" else recurring
    if clear_notes:
        kwargs["notes"] = None
    elif notes is not None:
        kwargs["notes"] = notes

    if not kwargs:
        raise click.ClickException("nothing to update — pass at least one option")

    try:
        r = svc.update(reminder_id, **kwargs)
    except (KeyError, ValueError) as e:
        raise click.ClickException(str(e))
    click.echo(f"Updated #{r.id}.")
    _print_reminder(r)


# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #

_PRIORITY = click.Choice(list(PRIORITIES.values()))
_PRIORITY_VALUES = {name: value for value, name in PRIORITIES.items()}


@main.group("task", help="Manage tasks, grouped by project.")
def task_group() -> None:
    pass


@task_group.command("add")
@click.argument("project")
@click.argument("title")
@click.option("--status", "-s", type=click.Choice(OPEN_STATUSES), default="inbox")
@click.option("--priority", "-p", type=_PRIORITY, default="normal")
@click.option("--when", "-w", default=None, help="Due date, e.g. 'tomorrow 9am'.")
@click.option("--after", type=int, default=None, help="Id of the task to finish first.")
@click.option("--notes", "-n", default=None)
@click.pass_context
def task_add(ctx, project, title, status, priority, when, after, notes) -> None:
    """Add a task to a project."""
    try:
        t = _app(ctx).tasks.add(
            project, title, status=status, priority=_PRIORITY_VALUES[priority],
            when=when, blocked_by=after, notes=notes,
        )
    except (KeyError, ValueError) as e:
        raise click.ClickException(_message(e))
    click.echo(f"Added {_format_task(t)}")
    _warn_if_past(t.due_at)


@task_group.command("list")
@click.option("--project", default=None)
@click.option("--all", "show_all", is_flag=True, help="Include closed tasks.")
@click.pass_context
def task_list(ctx, project, show_all) -> None:
    """List tasks."""
    tasks = _app(ctx).tasks.list(project=project, include_closed=show_all)
    if not tasks:
        click.echo("No tasks.")
    for t in tasks:
        click.echo(_format_task(t))
        if t.notes:
            click.echo(f"      notes: {t.notes}")


@task_group.command("move")
@click.argument("task_id", type=int)
@click.argument("status", type=click.Choice(STATUSES))
@click.pass_context
def task_move(ctx, task_id, status) -> None:
    """Set a task's status."""
    try:
        t = _app(ctx).tasks.move(task_id, status)
    except (KeyError, ValueError) as e:
        raise click.ClickException(_message(e))
    click.echo(_format_task(t))


@task_group.command("reopen")
@click.argument("task_id", type=int)
@click.pass_context
def task_reopen(ctx, task_id) -> None:
    """Put a closed task back to 'planned'."""
    try:
        t = _app(ctx).tasks.reopen(task_id)
    except (KeyError, ValueError) as e:
        raise click.ClickException(_message(e))
    click.echo(_format_task(t))


@task_group.command("update")
@click.argument("task_id", type=int)
@click.option("--project", default=None)
@click.option("--title", "-t", default=None)
@click.option("--priority", "-p", type=_PRIORITY, default=None)
@click.option("--when", "-w", default=None, help="New due date, or 'none'.")
@click.option("--after", default=None, help="Id of the task to finish first, or 'none'.")
@click.option("--notes", "-n", default=None, help="Replace notes ('' removes them).")
@click.pass_context
def task_update(ctx, task_id, project, title, priority, when, after, notes) -> None:
    """Change fields of a task."""
    changes: dict = {"project": project, "title": title}
    if priority is not None:
        changes["priority"] = _PRIORITY_VALUES[priority]
    if when is not None:
        changes["when"] = None if when == "none" else when
    if notes is not None:
        changes["notes"] = notes or None
    try:
        if after is not None:
            changes["blocked_by"] = None if after == "none" else int(after)
        t = _app(ctx).tasks.update(task_id, **changes)
    except (KeyError, ValueError) as e:
        raise click.ClickException(_message(e))
    click.echo(_format_task(t))


@task_group.command("delete")
@click.argument("task_id", type=int)
@click.pass_context
def task_delete(ctx, task_id) -> None:
    """Delete a task."""
    try:
        _app(ctx).tasks.delete(task_id)
    except (KeyError, ValueError) as e:
        raise click.ClickException(_message(e))
    click.echo(f"Deleted #{task_id}.")


@main.command("agenda")
@click.option("--days", type=click.IntRange(1, 366), default=1, help="Days to cover.")
@click.pass_context
def agenda_cmd(ctx, days) -> None:
    """Show what is due today (or in the next N days), and next steps."""
    app = _app(ctx)
    end = _ensure_aware(_local_midnight(_now_utc(), days=days))
    reminders = app.reminders.in_window(before=end)
    tasks = app.tasks.due_before(end)
    steps = [project.next_step for project in app.tasks.recover_all()]
    steps = [t for t in steps if t is not None and t not in tasks]
    for heading, lines in (
        ("Reminders", [str(r) for r in reminders]),
        ("Tasks due", [_format_task(t) for t in tasks]),
        ("Next steps", [_format_task(t) for t in steps]),
    ):
        if lines:
            click.echo(f"{heading}:")
            for line in lines:
                click.echo(f"  {line}")
    if not (reminders or tasks or steps):
        click.echo("Nothing on the agenda.")


@main.command("recover")
@click.argument("project")
@click.pass_context
def recover_cmd(ctx, project) -> None:
    """Show where a project stands and what to do next."""
    try:
        s = _app(ctx).tasks.recover(project)
    except KeyError as e:
        raise click.ClickException(_message(e))
    why = f" — {', '.join(s.reasons)}" if s.reasons else ""
    click.echo(f"Project:      {s.project}")
    click.echo(f"Status:       {s.light}{why}")
    click.echo(f"Last change:  {_local(s.last_change)}")
    click.echo(f"Last done:    {_format_task(s.last_done) if s.last_done else '—'}")
    click.echo(f"Next step:    {_format_task(s.next_step) if s.next_step else '—'}")
    for heading, tasks in (("Overdue", s.overdue), ("Blocked", s.blocked), ("Open", s.open)):
        if tasks:
            click.echo(f"{heading}:")
            for t in tasks:
                click.echo(f"  {_format_task(t)}")


# --------------------------------------------------------------------------- #
# Change log
# --------------------------------------------------------------------------- #

@main.group("log", help="Inspect the log of changes (without their content).")
def log_group() -> None:
    pass


@log_group.command("show")
@click.option("--limit", type=click.IntRange(min=1), default=20)
@click.pass_context
def log_show(ctx, limit) -> None:
    """Show the newest entries."""
    for e in _app(ctx).events.tail(limit):
        target = f"{e.kind} #{e.object_id}" if e.object_id else e.kind
        data = f" {json.dumps(e.data)}" if e.data else ""
        click.echo(f"{e.seq}  {_local(e.at)}  {e.action} {target}{data}")


@log_group.command("verify")
@click.option("--expect", default=None, help="Head hash noted at an earlier check.")
@click.pass_context
def log_verify(ctx, expect) -> None:
    """Check that no entry was changed or removed.

    Entries cut off the end are only noticed with --expect, so keep the
    printed head somewhere outside Lumos.
    """
    result = _app(ctx).events.verify(expect=expect)
    if not result.ok:
        raise click.ClickException(f"log is not intact: {result.problem}")
    click.echo(f"OK, {result.entries} entries. Head: {result.head}")
    if expect is None:
        click.echo("Entries cut off the end are only noticed with --expect.")


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #

@main.command("export")
@click.option("--format", "-f", "fmt", type=click.Choice(FORMATS), required=True)
@click.option("--out", "-o", type=click.Path(dir_okay=False), default=None,
              help="Target file (default: standard output).")
@click.option("--force", is_flag=True, help="Overwrite an existing file.")
@click.pass_context
def export_cmd(ctx, fmt, out, force) -> None:
    """Export reminders and tasks as JSON, Markdown or a calendar file."""
    data = export(_app(ctx), fmt)
    if out is None:
        click.get_binary_stream("stdout").write(data)
        return
    try:
        write_file(out, data, overwrite=force)
    except FileExistsError:
        raise click.ClickException(f"{out} already exists (use --force)")
    except OSError as e:
        raise click.ClickException(str(e))
    click.echo(f"Exported to {out}.")


# --------------------------------------------------------------------------- #
# Drive
# --------------------------------------------------------------------------- #

@main.group("drive", help="Google Drive integration.")
def drive_group() -> None:
    pass


@drive_group.command("auth")
@click.option("--headless", is_flag=True, help="Print the sign-in URL instead of opening a browser.")
@click.pass_context
def drive_auth(ctx: click.Context, headless: bool) -> None:
    """Run the Google OAuth flow and cache credentials."""
    from .drive import DriveError

    try:
        _app(ctx).drive.authenticate(headless=headless)
    except (DriveError, OSError) as e:
        raise click.ClickException(str(e))
    click.echo("Authenticated. Token cached.")


@drive_group.command("list")
@click.option("--query", "-q", default=None, help="Drive query string.")
@click.option("--limit", type=int, default=25)
@click.option(
    "--include-trashed",
    is_flag=True,
    help="Also include files in the trash (default: excluded).",
)
@click.pass_context
def drive_list(
    ctx: click.Context,
    query: Optional[str],
    limit: int,
    include_trashed: bool,
) -> None:
    """List Drive files."""
    from .drive import DriveError

    try:
        files = _app(ctx).drive.list_files(
            query=query, max_results=limit, include_trashed=include_trashed
        )
    except DriveError as e:
        raise click.ClickException(str(e))
    if not files:
        click.echo("No files.")
        return
    for f in files:
        click.echo(_format_drive_file(f))


@drive_group.command("search")
@click.argument("name_contains")
@click.option("--limit", type=int, default=25)
@click.pass_context
def drive_search(ctx: click.Context, name_contains: str, limit: int) -> None:
    """Search Drive by file name substring."""
    from .drive import DriveError

    try:
        files = _app(ctx).drive.search(name_contains, max_results=limit)
    except DriveError as e:
        raise click.ClickException(str(e))
    if not files:
        click.echo("No files.")
        return
    for f in files:
        click.echo(_format_drive_file(f))


@drive_group.command("upload")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@click.option("--folder-id", default=None)
@click.option("--name", default=None)
@click.option("--mime-type", default=None)
@click.pass_context
def drive_upload(
    ctx: click.Context,
    path: str,
    folder_id: Optional[str],
    name: Optional[str],
    mime_type: Optional[str],
) -> None:
    """Upload a local file to Drive."""
    from .drive import DriveError

    try:
        meta = _app(ctx).drive.upload(
            path, folder_id=folder_id, name=name, mime_type=mime_type
        )
    except DriveError as e:
        raise click.ClickException(str(e))
    click.echo(f"Uploaded as {meta.get('id')} ({meta.get('name')}).")


@drive_group.command("download")
@click.argument("file_id")
@click.option("--out", "-o", required=True, type=click.Path(dir_okay=False))
@click.pass_context
def drive_download(ctx: click.Context, file_id: str, out: str) -> None:
    """Download a Drive file by id."""
    from .drive import DriveError

    try:
        path = _app(ctx).drive.download(file_id, out)
    except DriveError as e:
        raise click.ClickException(str(e))
    click.echo(f"Saved to {path}.")


@drive_group.command("delete")
@click.argument("file_id")
@click.confirmation_option(prompt="Really delete this file?")
@click.pass_context
def drive_delete(ctx: click.Context, file_id: str) -> None:
    """Delete a Drive file by id."""
    from .drive import DriveError

    try:
        _app(ctx).drive.delete(file_id)
    except DriveError as e:
        raise click.ClickException(str(e))
    click.echo(f"Deleted {file_id}.")


@drive_group.command("mkdir")
@click.argument("name")
@click.option("--parent-id", default=None)
@click.pass_context
def drive_mkdir(ctx: click.Context, name: str, parent_id: Optional[str]) -> None:
    """Create a folder in Drive."""
    from .drive import DriveError

    try:
        meta = _app(ctx).drive.create_folder(name, parent_id=parent_id)
    except DriveError as e:
        raise click.ClickException(str(e))
    click.echo(f"Created folder {meta.get('id')} ({meta.get('name')}).")


# --------------------------------------------------------------------------- #
# Backup / restore
# --------------------------------------------------------------------------- #

@main.command("backup")
@click.option(
    "--folder-id",
    default=None,
    help="Drive folder id (default: a 'Lumos Backups' folder at root).",
)
@click.option(
    "--keep",
    type=int,
    default=None,
    help="Keep only the most recent N backups (delete older ones after upload).",
)
@click.option(
    "--file",
    "path",
    type=click.Path(dir_okay=False),
    default=None,
    help="Write the backup to this new local file instead of Drive.",
)
@click.pass_context
def backup_cmd(
    ctx: click.Context,
    folder_id: Optional[str],
    keep: Optional[int],
    path: Optional[str],
) -> None:
    """Back up the database to Google Drive, or to a local file."""
    if path is not None:
        if folder_id is not None or keep is not None:
            raise click.UsageError("--file cannot be combined with Drive options")
        click.echo(f"Backed up to {_app(ctx).storage.write_backup(path)}.")
        return

    from .drive import DriveError

    try:
        meta = _app(ctx).backup_to_drive(folder_id=folder_id, keep=keep)
    except (DriveError, ValueError) as e:
        raise click.ClickException(str(e))
    click.echo(f"Backed up as {meta.get('name')} (id={meta.get('id')}).")


@main.command("restore")
@click.argument("file_id", required=False)
@click.option(
    "--file",
    "path",
    type=click.Path(dir_okay=False),
    default=None,
    help="Restore from this local file instead of Drive.",
)
@click.confirmation_option(
    prompt="This will replace your local Lumos database. Continue?"
)
@click.pass_context
def restore_cmd(
    ctx: click.Context, file_id: Optional[str], path: Optional[str]
) -> None:
    """Replace the local database with a backup.

    FILE_ID names a backup on Google Drive. The backup is checked before
    anything changes, and the previous data is kept as a local copy.
    """
    if (file_id is None) == (path is None):
        raise click.UsageError("pass either FILE_ID or --file")

    from .drive import DriveError

    app = _app(ctx)
    try:
        if path is not None:
            safety_copy = app.restore_from_file(path)
        else:
            safety_copy = app.restore_from_drive(file_id)
    except (DriveError, ValueError) as e:
        raise click.ClickException(str(e))
    click.echo(f"Restored. Previous data: {safety_copy}")


@main.command("status")
@click.pass_context
def status_cmd(ctx: click.Context) -> None:
    """Show a brief status summary."""
    app = _app(ctx)
    total = len(app.reminders.list(include_completed=True))
    open_ = len(app.reminders.list(include_completed=False))
    due = len(app.reminders.due())
    nxt = app.reminders.next_due()
    click.echo(f"Home:           {app.config.home}")
    click.echo(f"Reminders:      {open_} open ({total} total)")
    click.echo(f"Due now:        {due}")
    click.echo(f"Tasks:          {len(app.tasks.list())} open")
    if nxt is not None:
        click.echo(f"Next:           {nxt}")
    else:
        click.echo("Next:           —")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
