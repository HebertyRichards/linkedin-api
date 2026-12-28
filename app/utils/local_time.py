from datetime import timedelta, timezone

# Brasilia time. A fixed offset: Brazil has no daylight saving, and zoneinfo needs a time zone database that
# Windows does not have.
LOCAL = timezone(timedelta(hours=-3))
