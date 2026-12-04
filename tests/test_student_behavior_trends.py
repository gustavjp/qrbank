from datetime import date

import pytest

from app.services.student_behavior_trends import TrendRangeError, behavior_range, bucket_dates


def test_behavior_ranges_and_clipped_monday_weeks():
    today = date(2026, 3, 8)  # Sunday
    assert behavior_range("week", "", "", today) == (date(2026, 3, 2), today)
    assert behavior_range("month", "", "", today) == (date(2026, 2, 7), today)
    assert behavior_range("custom", "2026-02-28", "2026-03-10", today) == (
        date(2026, 2, 28), date(2026, 3, 10),
    )
    assert bucket_dates(date(2026, 2, 28), date(2026, 3, 10), weekly=True) == [
        (date(2026, 2, 28), date(2026, 3, 1)),
        (date(2026, 3, 2), date(2026, 3, 8)),
        (date(2026, 3, 9), date(2026, 3, 10)),
    ]


@pytest.mark.parametrize("start,end", [
    ("", ""), ("20260301", "2026-03-02"), ("2026-02-30", "2026-03-02"),
    ("2026-04-01", "2026-03-02"), ("2020-01-01", "2026-03-02"),
    ("0001-01-01", "0001-01-01"), ("9999-12-31", "9999-12-31"),
])
def test_behavior_ranges_reject_invalid_or_unbounded_dates(start, end):
    with pytest.raises(TrendRangeError):
        behavior_range("custom", start, end, date(2026, 3, 8))
