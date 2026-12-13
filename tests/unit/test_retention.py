from datetime import date

from bqscraper.retention import _subtract_months


def test_calendar_month_retention_clamps_end_of_month() -> None:
    assert _subtract_months(date(2027, 1, 31), 13) == date(2025, 12, 31)
    assert _subtract_months(date(2026, 3, 31), 1) == date(2026, 2, 28)
