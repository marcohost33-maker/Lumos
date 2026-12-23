"""Shared fixtures for the Lumos test suite."""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from dateutil.tz import tzstr

from lumos import Lumos
from lumos.config import Config


@pytest.fixture
def tmp_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "lumos-home"
    monkeypatch.setenv("LUMOS_HOME", str(home))
    return home


@pytest.fixture
def config(tmp_home: Path) -> Config:
    return Config.for_home(tmp_home)


@pytest.fixture
def app(config: Config) -> Lumos:
    a = Lumos(config=config)
    try:
        yield a
    finally:
        a.close()


@pytest.fixture(autouse=True)
def _set_tz(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin tz so date parsing is deterministic across CI hosts."""
    monkeypatch.setenv("TZ", "UTC")
    # TZ + tzset only works on POSIX; pin the module's zone so Windows matches.
    monkeypatch.setattr("lumos.reminders.LOCAL_TZ", timezone.utc)
    if hasattr(os, "tzset"):
        time.tzset()


@pytest.fixture
def zurich(_set_tz, monkeypatch: pytest.MonkeyPatch) -> None:
    """A zone with daylight saving, which the UTC default cannot exercise.

    In 2026 clocks go forward on 29 March and back on 25 October.
    """
    rule = "CET-1CEST,M3.5.0,M10.5.0/3"
    if hasattr(time, "tzset"):
        # The real code path: LOCAL_TZ stays None and the system zone is used.
        monkeypatch.setattr("lumos.reminders.LOCAL_TZ", None)
        monkeypatch.setenv("TZ", rule)
        time.tzset()
        yield
        monkeypatch.setenv("TZ", "UTC")
        time.tzset()
    else:
        # Windows takes the zone from the system settings only. CI sets it.
        offsets = [datetime(2026, month, 1).astimezone().utcoffset() for month in (1, 7)]
        real = offsets == [timedelta(hours=1), timedelta(hours=2)]
        zone = None if real else tzstr(rule, posix_offset=False)
        monkeypatch.setattr("lumos.reminders.LOCAL_TZ", zone)
        yield


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch):
    """Set Lumos' current time: ``clock("2026-03-28T12:00+01:00")``.

    freezegun is no option for DST tests, it replaces ``astimezone()`` by one
    with a fixed offset.
    """

    def set_now(iso: str) -> datetime:
        now = datetime.fromisoformat(iso).astimezone(timezone.utc)
        monkeypatch.setattr("lumos.reminders._now_utc", lambda: now)
        monkeypatch.setattr("lumos.tasks._now_utc", lambda: now)
        monkeypatch.setattr("lumos.export._now_utc", lambda: now)
        monkeypatch.setattr("lumos.cli._now_utc", lambda: now)
        return now

    return set_now
