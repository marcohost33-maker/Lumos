"""Desktop notifications through the tools each system already has."""
from __future__ import annotations

import html
import os
import subprocess
import sys
from pathlib import Path
from typing import Sequence

from .reminders import Reminder, _as_local

_MAX_LINES = 5
_MAX_LINE_LENGTH = 120

# Texts reach the scripts as arguments or environment variables, never as
# part of the code, so a reminder cannot inject commands.
_OSASCRIPT = """
on run argv
    display notification (item 2 of argv) with title (item 1 of argv)
end run
"""

# Windows shows toasts only for registered apps; Windows PowerShell is one.
_POWERSHELL = r"""
$ErrorActionPreference = 'Stop'
$manager = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$xml = [xml]$manager::GetTemplateContent('ToastText02').GetXml()
$lines = $xml.GetElementsByTagName('text')
[void]$lines.Item(0).AppendChild($xml.CreateTextNode($env:LUMOS_TITLE))
[void]$lines.Item(1).AppendChild($xml.CreateTextNode($env:LUMOS_BODY))
$toast = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]::new()
$toast.LoadXml($xml.OuterXml)
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
$manager::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($toast))
"""


class NotifyError(RuntimeError):
    """The system did not accept the notification."""


def summary(reminders: Sequence[Reminder]) -> tuple[str, str]:
    """Title and text of one notification for all ``reminders``."""
    lines = [
        f"{_as_local(r.due_at):%Y-%m-%d %H:%M} {_one_line(r.text)}"
        for r in reminders[:_MAX_LINES]
    ]
    if len(reminders) > _MAX_LINES:
        lines.append(f"and {len(reminders) - _MAX_LINES} more")
    title = "Lumos" if len(reminders) == 1 else f"Lumos: {len(reminders)} reminders"
    return title, "\n".join(lines)


def _one_line(text: str) -> str:
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    if len(text) > _MAX_LINE_LENGTH:
        text = text[: _MAX_LINE_LENGTH - 1] + "…"
    return text


def send(title: str, body: str) -> None:
    """Hand a notification to the system; :class:`NotifyError` if that fails."""
    command, env = _command(sys.platform, title, body)
    try:
        subprocess.run(
            command,
            env={**os.environ, **env},
            check=True,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
            # Windows only: no console window when started in the background.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.CalledProcessError as e:
        reason = e.stderr.decode(errors="replace").strip() or f"exit code {e.returncode}"
        raise NotifyError(f"{command[0]} failed: {reason}") from e
    except subprocess.TimeoutExpired as e:
        raise NotifyError(f"{command[0]} did not answer") from e
    except OSError as e:
        raise NotifyError(f"cannot run {command[0]}: {e.strerror}") from e


def _command(platform: str, title: str, body: str) -> tuple[list[str], dict[str, str]]:
    """Program with arguments, and additional environment variables."""
    if platform == "win32":
        return (
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL],
            {"LUMOS_TITLE": title, "LUMOS_BODY": body},
        )
    if platform == "darwin":
        return ["osascript", "-e", _OSASCRIPT, title, body], {}
    env = {}
    bus = Path(f"/run/user/{os.getuid()}/bus")
    if "DBUS_SESSION_BUS_ADDRESS" not in os.environ and bus.exists():
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"  # cron does not set it
    # The text may contain markup, so "<" and "&" have to be escaped.
    text = html.escape(body, quote=False)
    return ["notify-send", "--app-name=Lumos", "--", title, text], env
