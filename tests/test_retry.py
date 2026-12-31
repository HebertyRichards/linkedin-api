"""Retry-After, in the two forms HTTP allows: seconds or a date."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest

from app.utils.local_time import LOCAL
from app.utils.retry import parse_retry_after

HTTP_DATE = "%a, %d %b %Y %H:%M:%S"


def _in_two_minutes() -> datetime:
    return datetime.now(UTC) + timedelta(seconds=120)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(lambda: "120", id="seconds"),
        pytest.param(lambda: " 120 ", id="seconds-with-spaces"),
        pytest.param(lambda: format_datetime(_in_two_minutes(), usegmt=True), id="date"),
        pytest.param(lambda: _in_two_minutes().strftime(HTTP_DATE), id="date-without-zone"),
        pytest.param(lambda: _in_two_minutes().strftime("%A, %d-%b-%y %H:%M:%S GMT"), id="rfc850-date"),
        pytest.param(lambda: _in_two_minutes().strftime("%a %b %d %H:%M:%S %Y"), id="asctime-date"),
        pytest.param(
            lambda: _in_two_minutes().astimezone(LOCAL).strftime(f"{HTTP_DATE} -0300"), id="date-in-another-zone"
        ),
    ],
)
def test_both_forms_give_whole_seconds(value: Callable[[], str]) -> None:
    seconds = parse_retry_after(value())

    assert seconds is not None and seconds.is_integer()
    assert 115 <= seconds <= 120  # a date has no fraction of a second, and the test takes a moment


def test_a_date_that_passed_asks_for_no_wait() -> None:
    assert parse_retry_after("Thu, 01 Jan 2015 00:00:00 GMT") == 0


def test_a_date_far_away_is_a_long_wait() -> None:
    seconds = parse_retry_after("Fri, 31 Dec 9999 23:59:59 GMT")
    assert seconds is not None and seconds > 3600  # each caller has its own cap


@pytest.mark.parametrize(
    "value",
    [None, "", "soon", "-5", "1.5", "\u00b2", "Thu, 99 Dec 2026 12:00:00 GMT", "Thu, 31 Dec 2026 12:00:00 +9999"],
)
def test_anything_else_is_ignored(value: str | None) -> None:
    assert parse_retry_after(value) is None
