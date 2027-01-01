"""BR-023: the daily report (jobs sent and failures of the day, as a PDF, only with ADMIN_EMAIL_TO)."""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from app.channels.base import Message
from app.channels.email import EmailNotifier
from app.config.logging_config import setup_logging
from app.config.settings import Channel
from app.errors import AppError, ErrorKind, from_status
from app.schemas.job import Source
from app.services.daily_report import DailyReport, build_report
from app.services.dispatcher import Dispatcher
from app.services.messages import job_message, source_down_message
from app.services.report_pdf import failure_rows, job_rows, render_report, source_rows
from app.state.daily_stats import DailyStats, FailureCounter
from tests.helpers import TELEGRAM, Clock, FakeNotifier, assessment, job, make_settings

DESTINATIONS: dict[Channel, str] = {"telegram": "", "email": "m***@example.com"}
SOURCES: list[Source] = ["linkedin", "gupy"]
logger = logging.getLogger("app.services.watcher")


class Setup:
    """One worker's life: stats, the log handler and the report. `restart` is a new process on the same volume."""

    def __init__(self, path: Path | None = None) -> None:
        self.clock = Clock()  # 2026-10-25 12:00 UTC, 09:00 in Brasilia
        self.email = FakeNotifier("email")
        self._path = path
        self._handler: FailureCounter | None = None
        self.restart()

    def restart(self) -> None:
        self.close()
        self.stats = DailyStats(self._path, clock=self.clock)
        self.stats.start()
        self._handler = FailureCounter(self.stats)
        logging.getLogger("app").addHandler(self._handler)
        self.report = DailyReport(
            self.stats, self.email, service="alerts", destinations=DESTINATIONS, sources=SOURCES, clock=self.clock
        )

    def close(self) -> None:
        if self._handler is not None:
            logging.getLogger("app").removeHandler(self._handler)

    def at(self, month: int, day: int, hour: int, minute: int) -> None:
        self.clock.now = datetime(2026, month, day, hour, minute, tzinfo=UTC)


@pytest.fixture
def worker() -> Iterator[Setup]:
    setup = Setup()
    yield setup
    setup.close()


@pytest.fixture
def worker_on_disk(tmp_path: Path) -> Iterator[Setup]:
    setup = Setup(tmp_path / "daily-report.json")
    yield setup
    setup.close()


def _files(folder: Path) -> list[Path]:
    return list(folder.iterdir())


def _content(folder: Path) -> str:
    return (folder / "daily-report.json").read_text(encoding="utf-8")


async def _deliver(stats: DailyStats, *numbers: int) -> None:
    channels = [FakeNotifier("telegram"), FakeNotifier("email")]
    await Dispatcher(channels, copy="email", stats=stats).deliver(job_message([job(n) for n in numbers]))


@pytest.fixture(autouse=True)
def _app_logger() -> Iterator[None]:
    """build_report leaves its handler on the logger for the life of the process: each test gives it back clean."""
    app_logger = logging.getLogger("app")
    handlers, level = list(app_logger.handlers), app_logger.level
    yield
    app_logger.handlers[:] = handlers
    app_logger.setLevel(level)


# --- when it goes out ---


async def test_the_report_goes_at_midnight_in_brasilia_and_once(worker: Setup) -> None:
    await _deliver(worker.stats, 1, 2)
    worker.at(10, 26, 2, 59)  # 23:59 in Brasilia, already the next day in UTC
    await worker.report.tick()
    assert worker.email.sent == []

    worker.at(10, 26, 3, 0)
    await worker.report.tick()
    await worker.report.tick()

    [message] = worker.email.sent
    assert message.subject == "Relatório diário 25/10/2026 (alerts): 2 vagas enviadas, 0 falhas"
    [pdf] = message.attachments
    assert pdf.filename == "relatorio-2026-10-25.pdf"
    assert pdf.content.startswith(b"%PDF")


async def test_a_quiet_day_is_reported_with_zeros(worker: Setup) -> None:
    worker.at(10, 26, 3, 0)
    await worker.report.tick()
    worker.at(10, 27, 3, 0)  # a whole day without a single event
    await worker.report.tick()

    assert [message.subject.split(": ")[1] for message in worker.email.sent] == ["0 vagas enviadas, 0 falhas"] * 2


async def test_what_happens_after_midnight_counts_for_the_new_day(worker: Setup) -> None:
    worker.at(10, 26, 3, 0)  # midnight, before the report's own tick
    await _deliver(worker.stats, 1)
    await worker.report.tick()
    worker.at(10, 27, 3, 0)
    await worker.report.tick()

    assert ["0 vagas" in m.subject for m in worker.email.sent] == [True, False]


@pytest.mark.parametrize("error", [AppError("email", ErrorKind.network), from_status("email", 403)])
async def test_a_failed_report_is_tried_again_every_hour_and_shows_up_as_a_failure(
    worker: Setup, error: Exception
) -> None:
    worker.at(10, 26, 3, 0)
    worker.email.fail_with = error
    await worker.report.tick()
    worker.email.fail_with = None

    worker.at(10, 26, 3, 59)
    await worker.report.tick()
    assert worker.email.sent == []
    worker.at(10, 26, 4, 0)
    await worker.report.tick()
    assert len(worker.email.sent) == 1

    worker.at(10, 27, 3, 0)
    await worker.report.tick()
    assert "1 falha" in worker.email.sent[1].subject


async def test_an_error_of_another_service_is_not_taken_for_a_failed_email(worker: Setup) -> None:
    worker.at(10, 26, 3, 0)
    worker.email.fail_with = AppError("telegram", ErrorKind.network)
    with pytest.raises(AppError):  # run() logs it as a bug, with the traceback
        await worker.report.tick()


async def test_a_report_is_dropped_after_7_days(worker: Setup) -> None:
    worker.at(11, 2, 3, 0)  # 8 days after the first day counted
    await worker.report.tick()

    assert all("25/10/2026" not in message.subject for message in worker.email.sent)


# --- what is counted ---


async def test_jobs_are_counted_once_and_the_copy_only_in_its_channel(worker: Setup) -> None:
    await _deliver(worker.stats, 1, 2)
    await _deliver(worker.stats, 3)

    [day] = worker.stats.days.values()
    assert len(day.jobs) == 3
    assert day.sources == {"linkedin": 3}
    assert day.channels == {"telegram": 3, "email": 3}


async def test_the_list_has_each_job_sent_with_its_score_and_reason_best_first(worker_on_disk: Setup) -> None:
    worker = worker_on_disk
    jobs = [job(1), job(2)]
    scores = {job(1).key: assessment(55), job(2).key: assessment(90)}
    await Dispatcher([FakeNotifier("telegram")], stats=worker.stats).deliver(job_message(jobs, scores))
    await worker.report.tick()  # saves
    worker.restart()

    [day] = worker.stats.days.values()
    assert job_rows(day) == [
        ("Python Developer 2", "Acme", "LinkedIn", "90", "Stack parecida."),
        ("Python Developer 1", "Acme", "LinkedIn", "55", "Stack parecida."),
    ]


async def test_the_list_leaves_the_disk_once_the_report_is_sent(worker_on_disk: Setup, tmp_path: Path) -> None:
    worker = worker_on_disk
    await _deliver(worker.stats, 1)
    await worker.report.tick()
    assert "Python Developer" in _content(tmp_path)

    worker.at(10, 26, 3, 0)
    await worker.report.tick()
    assert "Python Developer" not in _content(tmp_path)


async def test_a_list_command_an_alert_and_a_failed_send_are_not_jobs_sent(worker: Setup) -> None:
    listing = job_message([job(1)], heading="1 vagas, todas as notas")  # /vagas
    await Dispatcher([FakeNotifier("telegram")], stats=worker.stats).deliver(listing, copy=False)
    down = [FakeNotifier("telegram", fail_with=AppError("telegram", ErrorKind.network))]
    await Dispatcher(down, stats=worker.stats).deliver(job_message([job(1)]))
    up = [FakeNotifier("telegram")]
    await Dispatcher(up, stats=worker.stats).deliver(source_down_message(worker.clock(), "gupy", "alerts"))

    [day] = worker.stats.days.values()
    assert (day.jobs, day.channels) == ([], {})


async def test_a_failed_copy_does_not_count_for_the_email(worker: Setup) -> None:
    channels = [FakeNotifier("telegram"), FakeNotifier("email", fail_with=AppError("email", ErrorKind.rate_limited))]
    await Dispatcher(channels, copy="email", stats=worker.stats).deliver(job_message([job(1)]))

    [day] = worker.stats.days.values()
    assert day.channels == {"telegram": 1}


async def test_failures_of_the_same_kind_are_one_line_per_source(worker: Setup) -> None:
    logger.info("Digest done")
    for number in (1, 2, 3):
        logger.warning("Job page of %s unavailable: %s", f"gupy:{number}", "status 500")
    logger.warning("Job page of %s unavailable: %s", "remotar:9", "status 500")
    try:
        raise KeyError("x")
    except KeyError:
        logger.exception("%s failed", "cycle")

    [day] = worker.stats.days.values()
    assert (day.errors, day.warnings) == (1, 4)
    # Errors first, then the most frequent.
    assert failure_rows(day) == [
        ("Erro", "Busca de vagas", "1", "09:00", "cycle failed (KeyError)"),
        ("Aviso", "Busca de vagas", "3", "09:00", "Job page of gupy:3 unavailable: status 500"),
        ("Aviso", "Busca de vagas", "1", "09:00", "Job page of remotar:9 unavailable: status 500"),
    ]


async def test_two_errors_of_one_channel_are_two_lines(worker: Setup) -> None:
    answers = [(401, "API key is invalid"), (422, "Invalid `to` field"), (401, "API key is invalid")]

    def handler(request: httpx.Request) -> httpx.Response:
        status, message = answers.pop(0)
        return httpx.Response(status, json={"message": message})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        dispatcher = Dispatcher([EmailNotifier(client, make_settings(), retry_base_delay=0)])
        for number in (1, 2, 3):
            await dispatcher.deliver(job_message([job(number)]))

    [day] = worker.stats.days.values()
    rows = [(count, example) for _, _, count, _, example in failure_rows(day) if example.startswith("Channel email")]
    assert [count for count, _ in rows] == ["2", "1"]
    assert "API key is invalid" in rows[0][1]
    assert "Invalid `to` field" in rows[1][1]


async def test_an_unexpected_error_of_the_catalogue_is_counted_by_its_id(worker: Setup) -> None:
    for error in (AppError("telegram", ErrorKind.network), AppError("telegram", ErrorKind.no_answer)):
        try:
            raise error
        except AppError:
            logger.exception("%s failed", "cycle")

    examples = [row[-1] for row in failure_rows(next(iter(worker.stats.days.values())))]
    assert examples == ["cycle failed (telegram.network)", "cycle failed (telegram.no_answer)"]


async def test_an_example_never_carries_an_email_or_a_phone(worker: Setup) -> None:
    logger.error("Channel %s rejected the message: %s", "email", "to maria@example.com or 5511999998888")

    [row] = failure_rows(next(iter(worker.stats.days.values())))
    assert "maria@" not in row[-1]
    assert "999998888" not in row[-1]


async def test_a_broken_log_call_does_not_break_the_caller(worker: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(logging, "raiseExceptions", False)
    monkeypatch.setattr(worker.stats, "failed", lambda *_: 1 / 0)

    logger.warning("still fine")


# --- across restarts ---


async def test_a_deploy_keeps_the_count_with_a_state_file(worker_on_disk: Setup) -> None:
    worker = worker_on_disk
    await _deliver(worker.stats, 1)
    logger.warning("Circuit '%s' -> open", "gupy")
    await worker.report.tick()  # saves
    worker.restart()
    await _deliver(worker.stats, 2)
    worker.at(10, 26, 3, 0)
    await worker.report.tick()

    [message] = worker.email.sent
    assert "2 vagas enviadas, 1 falha" in message.subject
    assert "Vezes que o worker iniciou: 2" in message.text


async def test_a_day_that_ended_with_the_worker_off_goes_out_at_boot(worker_on_disk: Setup) -> None:
    worker = worker_on_disk
    await _deliver(worker.stats, 1)
    await worker.stats.save()
    worker.at(10, 26, 15, 0)
    worker.restart()
    await worker.report.tick()
    worker.restart()  # already sent: not again
    await worker.report.tick()

    [message] = worker.email.sent
    assert "25/10/2026" in message.subject


async def test_without_a_state_file_the_report_says_since_when_it_counted(worker: Setup) -> None:
    worker.at(10, 26, 3, 0)
    await worker.report.tick()
    worker.at(10, 27, 3, 0)
    await worker.report.tick()

    first, second = worker.email.sent
    assert "Contagem desde 09:00" in first.text
    assert "Contagem desde" not in second.text  # up since midnight: the whole day


async def test_a_stall_is_on_disk_before_the_process_dies(worker_on_disk: Setup) -> None:
    logging.getLogger("app.utils.watchdog").critical("HEALTH_STALLED no progress for over %ds", 7200)
    worker_on_disk.restart()

    [day] = worker_on_disk.stats.days.values()
    assert day.errors == 1


@pytest.mark.parametrize("content", ["{broken", "[]", '{"days": {"not a date": {}}}'])
async def test_a_broken_file_starts_a_new_count(tmp_path: Path, content: str) -> None:
    path = tmp_path / "daily-report.json"
    path.write_text(content, encoding="utf-8")
    stats = DailyStats(path, clock=Clock())
    stats.start()

    [day] = stats.days.values()
    assert day.jobs == []


async def test_the_same_day_gives_the_same_message_and_another_service_another_key(worker: Setup) -> None:
    """Resend drops a repeat only when key and body are equal, and refuses (409) the same key with another body."""
    logger.warning("Circuit '%s' → open", "gupy")
    messages: list[Message] = []
    for service in ("alerts", "alerts", "alert-surprise"):
        email = FakeNotifier("email")
        report = DailyReport(
            worker.stats, email, service=service, destinations=DESTINATIONS, sources=SOURCES, clock=worker.clock
        )
        messages.append(report.message(*next(iter(worker.stats.days.items()))))

    assert messages[0] == messages[1]
    assert messages[0].idempotency_key != messages[2].idempotency_key


async def test_the_pdf_takes_many_long_jobs_and_failures(worker: Setup) -> None:
    long = job(1).model_copy(update={"title": "T\u2014" + "a" * 198, "company": "\U0001f680 " + "Empresa " * 24})
    reason = assessment(80).model_copy(update={"reasons": "motivo " * 28})
    worker.stats.delivered(job_message([long] * 60, {long.key: reason}).sent_jobs, ["telegram"])
    for number in range(80):
        logger.warning("Channel %s unavailable: %s", f"kind{number}", "x" * 900)
    day, counts = next(iter(worker.stats.days.items()))

    assert render_report(day, counts, "alerts", DESTINATIONS, SOURCES).startswith(b"%PDF")


async def test_a_source_that_is_off_is_left_out_unless_it_sent_a_job_that_day(worker: Setup) -> None:
    """BR-025. It may have been turned off in the middle of the day, after sending."""
    await _deliver(worker.stats, 1)  # from LinkedIn
    _, counts = next(iter(worker.stats.days.items()))

    assert source_rows(counts, ["linkedin", "gupy"]) == [("LinkedIn", 1), ("Gupy", 0)]
    assert source_rows(counts, ["gupy"]) == [("LinkedIn", 1), ("Gupy", 0)]
    assert source_rows(counts, ["linkedin"]) == [("LinkedIn", 1)]


# --- the variable ---


async def test_without_the_variable_nothing_exists(tmp_path: Path) -> None:
    before = list(logging.getLogger("app").handlers)
    async with httpx.AsyncClient() as client:
        assert build_report(make_settings(admin_email_to="  ", state_file=str(tmp_path / "seen.json")), client) is None

    assert logging.getLogger("app").handlers == before
    assert _files(tmp_path) == []


async def test_the_report_goes_to_its_own_address(tmp_path: Path) -> None:
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(200, json={"id": "1"})

    settings = make_settings(admin_email_to="owner@example.com", state_file=str(tmp_path / "seen.json"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = build_report(settings, client)
        assert report is not None
        await report.notifier.send(job_message([job(1)]))
        await report.stats.save()

    assert b'"to":["owner@example.com"]' in bodies[0]
    assert (tmp_path / "daily-report.json").exists()


async def test_a_higher_log_level_hides_the_warnings_but_still_counts_them(
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        setup_logging("ERROR", json_logs=False, service="alerts")
        async with httpx.AsyncClient() as client:
            report = build_report(make_settings(admin_email_to="owner@example.com"), client)
        logger.warning("hidden")
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)

    assert report is not None
    assert report.stats.today().warnings == 1
    assert "hidden" not in capsys.readouterr().out


def test_the_report_needs_resend_but_not_email_as_a_channel() -> None:
    settings = make_settings(**TELEGRAM, email_to="", admin_email_to="owner@example.com")
    assert settings.channels == ["telegram"]

    with pytest.raises(ValueError, match="missing: RESEND_API_KEY"):
        make_settings(**TELEGRAM, email_to="", resend_api_key="", admin_email_to="owner@example.com")
    with pytest.raises(ValueError, match="at least one channel"):
        make_settings(email_to="", admin_email_to="owner@example.com")
    with pytest.raises(ValueError, match="admin_email_to"):
        make_settings(admin_email_to="not an email")
