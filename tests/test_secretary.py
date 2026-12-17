from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from intellitech.bots.secretary_bot import find_slots

NY = ZoneInfo("America/New_York")


def test_slots_skip_busy_time_and_weekends():
    monday = date(2026, 12, 21)
    busy_start = datetime(2026, 12, 21, 10, tzinfo=NY).astimezone(UTC).replace(tzinfo=None)
    busy = [(busy_start, busy_start + timedelta(hours=1))]
    slots = find_slots(busy, monday - timedelta(days=2), 9, NY, 9, 17, timedelta(hours=1))
    assert len(slots) == 3
    assert all(s.weekday() < 5 for s in slots)
    assert slots[0].date() == monday and slots[0].hour == 14  # 10:00 was busy
    assert len({s.date() for s in slots}) == 3  # spread across days


def test_slots_respect_business_hours():
    slots = find_slots([], date(2026, 12, 21), 5, NY, 13, 15, timedelta(hours=1))
    assert all(13 <= s.hour < 15 for s in slots)
