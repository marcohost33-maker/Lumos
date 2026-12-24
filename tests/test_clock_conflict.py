from datetime import datetime, timezone

import pytest

from lumos.reminders import parse_when


@pytest.mark.parametrize(
    "text",
    [
        "morgen 18:30 Uhr 45",
        "heute 9 Uhr 99",
        "morgen 9.15 Uhr 30",
        "heute 09:20 Uhr 00",
    ],
)
def test_invalid_clock(text):
    with pytest.raises(ValueError, match="could not parse"):
        parse_when(text, now=datetime(2026, 12, 23, 10, tzinfo=timezone.utc))
