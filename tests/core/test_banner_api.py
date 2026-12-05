from datetime import datetime

import pytest

from app.core.app_day import AppDay, validate_app_timezone
from app.core.errors import AppError


@pytest.mark.parametrize(
    "now,zone,expected,hours",
    [
        ("2026-03-08T05:00:00+00:00", "America/New_York", "2026-03-08", 23),
        ("2026-11-01T04:00:00+00:00", "America/New_York", "2026-11-01", 25),
        ("2026-09-05T15:00:00+00:00", "Asia/Seoul", "2026-09-06", 24),
    ],
)
def test_local_day_uses_calendar_midnight(now, zone, expected, hours):
    day = AppDay.at(datetime.fromisoformat(now), zone)
    assert day.local_date.isoformat() == expected
    assert (day.ends_at - day.served_at).total_seconds() == hours * 3600
    assert day.headers()["X-App-Local-Date"] == expected


@pytest.mark.parametrize("name", ["", "../Asia/Seoul", "Mars/Olympus", "x" * 65])
def test_timezone_invalid(name):
    with pytest.raises(AppError) as exc:
        validate_app_timezone(name)
    assert exc.value.code == "APP_TIMEZONE_INVALID"
