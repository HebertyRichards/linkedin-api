"""ADR 0015: the texts come from job boards and logs, so the templates must escape them in every layout."""

from datetime import UTC, date, datetime

import pytest
from jinja2 import UndefinedError

from app.services.messages import job_message
from app.services.report_pdf import render_report
from app.state.daily_stats import DayCounts, Failure
from app.utils.templates import render
from tests.helpers import job


def test_each_layout_escapes_its_own_way() -> None:
    message = job_message([job(1).model_copy(update={"title": "D'água & <script>"})])

    assert "D&#39;água &amp; &lt;script&gt;</a>" in message.html
    assert "<b>D'água &amp; &lt;script&gt;</b>" in message.telegram_blocks[1]  # Telegram refuses &#39;
    assert "*D'água & <script>*" in message.text


def test_markup_in_a_log_line_does_not_break_the_pdf() -> None:
    now = datetime(2026, 10, 25, 12, tzinfo=UTC)
    failure = Failure(level=40, logger="app", count=1, last_at=now, example="</td></tr></table><td>")
    counts = DayCounts(since=now, boots=1, failures={"1": failure})

    assert render_report(date(2026, 10, 25), counts, "a&b <svc>", {}, []).startswith(b"%PDF")


def test_a_missing_variable_is_an_error() -> None:
    with pytest.raises(UndefinedError):
        render("job_alert.html", layout="telegram_heading")
