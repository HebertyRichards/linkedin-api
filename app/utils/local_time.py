from datetime import date, datetime, timedelta, timezone

# Brasilia time. A fixed offset: Brazil has no daylight saving, and zoneinfo needs a time zone database that
# Windows does not have.
LOCAL = timezone(timedelta(hours=-3))


def end_of_next_day(day: date) -> datetime:
    """When a job whose date has only the day stops counting as new: none of the last hour is lost, and the ones already
    seen are not sent again (BR-003)."""
    return datetime.combine(day, datetime.min.time(), LOCAL) + timedelta(days=2)
