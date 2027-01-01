"""What the log must answer: which service, which job, and why (issue #15)."""

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel

from app.config.logging_config import setup_logging
from app.config.settings import Settings
from app.errors import AppError, ErrorKind, from_status
from app.main import log_start
from app.schemas.job import Job, JobDetails, PendingCause
from app.schemas.resume import parse_resume
from app.services.assessor import JobAssessor
from app.services.dispatcher import Dispatcher
from app.services.llm import FallbackChat
from app.services.messages import job_message
from app.services.report_pdf import failure_rows
from app.sources.linkedin_guest import LinkedInGuestSource
from app.sources.remotar import RemotarSource
from app.state.daily_stats import DailyStats, FailureCounter
from app.state.seen_store import SeenStore
from tests.helpers import (
    DETAILS,
    RESUME_YAML,
    Clock,
    FakeAssessor,
    FakeNotifier,
    FakeSource,
    assessment,
    build_chat,
    card,
    job,
    make_settings,
    make_watcher,
)


def lines(caplog: pytest.LogCaptureFixture, text: str) -> list[str]:
    return [message for message in caplog.messages if text in message]


# --- the service ---


@pytest.fixture
def root_logger() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


@pytest.mark.usefixtures("root_logger")
@pytest.mark.parametrize("name", ["app.services.watcher", "a.library"])
def test_every_line_says_the_service(name: str, capsys: pytest.CaptureFixture[str]) -> None:
    setup_logging("INFO", json_logs=True, service="vagas-ana")
    logging.getLogger(name).warning("hello")
    assert json.loads(capsys.readouterr().out)["service"] == "vagas-ana"

    setup_logging("INFO", json_logs=False, service="100%-ana")
    logging.getLogger(name).warning("hello")
    assert capsys.readouterr().out.endswith(f"[WARNING] 100%-ana {name}: hello\n")


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        pytest.param({}, "linkedin-api", id="default"),
        pytest.param({"RAILWAY_SERVICE_NAME": "vagas-ana"}, "vagas-ana", id="railway"),
        pytest.param({"SERVICE_NAME": "vagas-bia"}, "vagas-bia", id="any-host"),
        pytest.param({"SERVICE_NAME": "vagas-bia", "RAILWAY_SERVICE_NAME": "x"}, "vagas-bia", id="ours-wins"),
        pytest.param({"SERVICE_NAME": " "}, "linkedin-api", id="blank"),
    ],
)
def test_the_service_name_does_not_depend_on_the_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: dict[str, str], expected: str
) -> None:
    monkeypatch.chdir(tmp_path)  # an empty folder: only the variables below are read
    for name in ("SERVICE_NAME", "RAILWAY_SERVICE_NAME"):
        monkeypatch.delenv(name, raising=False)
    required = {
        "JOB_KEYWORDS": "python",
        "JOB_LOCATION": "Brazil",
        "WORKPLACE_ONSITE_IN": "",
        "RESEND_API_KEY": "re_test_key",
        "EMAIL_TO": "me@example.com",
    }
    ai = {"LLM_API_KEY": "gsk_test_key", "RESUME_FILE": "curriculo.yaml"}
    for name, value in (required | ai | env).items():
        monkeypatch.setenv(name, value)

    assert Settings().service_name == expected


# --- the workplaces ---


@pytest.mark.parametrize(
    ("onsite_in", "wanted", "warned"),
    [
        pytest.param("", "Presencial", True, id="contradiction"),
        pytest.param("", " presencial (SP)", True, id="free-text"),
        pytest.param("SP", "Presencial", False, id="accepted"),
        pytest.param("", "Remoto", False, id="not-wanted"),
        pytest.param("", "Semipresencial", False, id="hybrid"),
    ],
)
def test_the_boot_says_the_workplaces_and_warns_when_the_resume_wants_on_site_jobs(
    caplog: pytest.LogCaptureFixture, onsite_in: str, wanted: str, warned: bool
) -> None:
    caplog.set_level(logging.INFO, logger="app")
    resume = parse_resume(RESUME_YAML.replace("modelos_trabalho: [Remoto]", f'modelos_trabalho: ["{wanted}"]'))

    log_start(make_settings(workplace_onsite_in=onsite_in), [], resume)

    [start] = lines(caplog, "Watching")
    assert f"workplaces: remote: yes, hybrid: BR, on-site: {onsite_in or 'never'};" in start
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == warned
    assert all("WORKPLACE_ONSITE_IN" in warning for warning in warnings)


@pytest.mark.parametrize(("levels", "shown"), [("[Júnior, Pleno]", "Júnior, Pleno"), ("[]", "any")])
def test_the_boot_says_the_sought_levels(caplog: pytest.LogCaptureFixture, levels: str, shown: str) -> None:
    caplog.set_level(logging.INFO, logger="app")

    log_start(make_settings(), [], parse_resume(RESUME_YAML.replace("[Estágio]", levels)))

    [start] = lines(caplog, "Watching")
    assert f"sought levels: {shown};" in start


def test_the_boot_names_the_empty_sections_without_counting_a_failure(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="app")

    log_start(make_settings(), [], parse_resume(RESUME_YAML))
    assert not lines(caplog, "The resume has no")

    # A section under another name is dropped like any unknown key: this line is the only sign of it.
    log_start(make_settings(), [], parse_resume(RESUME_YAML.replace("formacao:", "educacao:")))
    [line] = lines(caplog, "The resume has no")
    assert "no formacao:" in line and "Estatística" not in line
    assert all(record.levelno == logging.INFO for record in caplog.records)  # a warning goes to the daily report


# --- the state file ---


def test_a_missing_state_file_is_one_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    SeenStore(tmp_path / "seen.json").load()
    [record] = caplog.records
    assert record.levelno == logging.WARNING and "STATE_FILE" in record.getMessage()


async def test_no_warning_without_a_state_file_or_with_it_there(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    SeenStore(None).load()
    store = SeenStore(tmp_path / "seen.json")
    await store.save()
    store.load()
    assert caplog.records == []


# --- a block ---


async def test_a_blocked_search_says_the_request_and_the_wait(caplog: pytest.LogCaptureFixture) -> None:
    """The first search takes 1 request, and the second is blocked at its 2nd page: the 3rd of the read."""
    full_page = "".join(card(str(4400000000 + n)) for n in range(10))
    answers = iter(
        [
            httpx.Response(200, text=card("4400000001")),
            httpx.Response(200, text=full_page),
            httpx.Response(429, headers={"Retry-After": "120"}),
        ]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(answers))) as client:
        source = LinkedInGuestSource(client, page_delay=0)
        watcher = make_watcher(None, [FakeNotifier("email")], sources=[source], searches=["python", "node"])
        await watcher.cycle()
        await watcher.cycle()

    assert lines(caplog, "search 'node' failed") == [
        "linkedin search 'node' failed: linkedin.rate_limited: status 429: retry after 120s (request 3 of this read)",
        "linkedin search 'node' failed: linkedin.circuit_open",  # nothing was asked: no request to name
    ]


async def test_a_wait_given_as_a_date_is_logged_in_seconds(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        until = format_datetime(datetime.now(UTC) + timedelta(minutes=30), usegmt=True)
        return httpx.Response(429, headers={"Retry-After": until})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = RemotarSource(client, term_delay=0)
        await make_watcher(None, [FakeNotifier("email")], sources=[source]).cycle()

    [line] = lines(caplog, "remotar search")
    assert "remotar.rate_limited: status 429: retry after 1" in line and line.endswith("s (request 1 of this read)")
    assert "GMT" not in line


async def test_a_block_without_a_wait_says_only_the_request(caplog: pytest.LogCaptureFixture) -> None:
    source = FakeSource([[], [], [], from_status("linkedin", 429)])
    watcher = make_watcher(source, [FakeNotifier("email")], searches=["python", "node"])
    await watcher.cycle()
    await watcher.cycle()  # the count starts again at each read
    assert lines(caplog, "failed") == [
        "linkedin search 'node' failed: linkedin.rate_limited: status 429 (request 2 of this read)"
    ]


async def test_a_blocked_job_page_says_which_page(caplog: pytest.LogCaptureFixture) -> None:
    source = _Pages([[job(1), job(2), job(3)]], {job(2).key: from_status("linkedin", 429, retry_after=60)})
    await make_watcher(source, [FakeNotifier("email")]).digest_now()
    assert lines(caplog, "Job page of") == [
        f"Job page of {job(2).key} unavailable: linkedin.rate_limited: status 429: retry after 60s (page 2 of this run)"
    ]


# --- the jobs: delivered and pending ---


class _Pages(FakeSource):
    """The job pages in `failures` fail; the others open."""

    def __init__(self, results: list[list[Job] | AppError], failures: dict[str, AppError]):
        super().__init__(results)
        self._failures = failures

    async def fetch_details(self, job: Job) -> JobDetails:
        self.details = self._failures.get(job.key, DETAILS)
        return await super().fetch_details(job)


@pytest.mark.parametrize("read", ["cycle", "digest_now", "list_now"])
async def test_a_delivery_names_its_channels_and_jobs(read: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    store = SeenStore(None)
    store.add_baseline("linkedin|python|brazil")
    watcher = make_watcher(FakeSource([[job(1), job(2)]]), [FakeNotifier("telegram")], store=store)

    await getattr(watcher, read)()

    delivered = lines(caplog, "Delivered")
    assert all(line.startswith("Delivered via telegram jobs=") for line in delivered)
    # A cycle sends one message per job; the digest and /vagas, one with all.
    assert ",".join(line.partition("jobs=")[2] for line in delivered) == f"{job(1).key},{job(2).key}"


async def test_the_copy_is_named_only_when_it_went(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    telegram, email = FakeNotifier("telegram"), FakeNotifier("email")
    dispatcher = Dispatcher([telegram, email], copy="email")
    await dispatcher.deliver(job_message([job(1)]))
    email.fail_with = AppError("email", ErrorKind.rate_limited)
    await dispatcher.deliver(job_message([job(1)]))

    assert lines(caplog, "Delivered via") == [
        f"Delivered via telegram, email jobs={job(1).key}",
        f"Delivered via telegram jobs={job(1).key}",
    ]


async def test_the_pending_jobs_are_listed_by_cause(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    source = _Pages(
        [[job(n) for n in range(1, 7)]],
        {job(1).key: from_status("linkedin", 500), job(4).key: from_status("linkedin", 429)},
    )
    assessor = FakeAssessor({job(3).key: assessment(20)})
    assessor.unusable = {job(2).key}
    watcher = make_watcher(source, [FakeNotifier("email")], assessor=assessor)

    await watcher.digest_now()

    assert lines(caplog, "wait for the next run") == [
        f"Page unavailable: 1 job(s) wait for the next run: {job(1).key}",
        f"AI reply unusable: 1 job(s) wait for the next run: {job(2).key}",
        f"Page blocked: 3 job(s) wait for the next run: {job(4).key},{job(5).key},{job(6).key}",
    ]
    assert lines(caplog, "Digest done") == [
        "Digest done: 0 job(s) sent, 6 looked at, 1 scored and 5 pending of 6 not seen yet"
    ]


async def test_the_jobs_a_digest_did_not_try_are_listed_too(caplog: pytest.LogCaptureFixture) -> None:
    jobs = [job(n) for n in range(15)]  # the first round takes 10
    source = _Pages([[*jobs]], {jobs[0].key: AppError("linkedin", ErrorKind.circuit_open)})

    await make_watcher(source, [FakeNotifier("email")]).digest_now()

    listed = [key for line in lines(caplog, "Page blocked") for key in line.rpartition(" ")[2].split(",")]
    assert listed == [j.key for j in jobs]


@pytest.mark.parametrize("failure", [cause for cause in PendingCause if cause.name.startswith("ai_")])
@pytest.mark.parametrize("down", [False, True], ids=["asked", "known-to-be-down"])
async def test_a_job_the_ai_did_not_score_says_why(
    failure: PendingCause, down: bool, caplog: pytest.LogCaptureFixture
) -> None:
    assessor = FakeAssessor({})
    assessor.cause, assessor.down = failure, down

    await make_watcher(FakeSource([[job(1)]]), [FakeNotifier("email")], assessor=assessor).digest_now()

    assert [line.partition(":")[0] for line in lines(caplog, "wait for the next run")] == [failure]


class _Ok(BaseModel):
    ok: bool


def _other(failure: PendingCause) -> PendingCause:
    return PendingCause.ai_error if failure == PendingCause.ai_quota else PendingCause.ai_quota


def _quota(wait: str = "3600") -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": wait})


def _in_an_hour() -> str:
    return format_datetime(datetime.now(UTC) + timedelta(hours=1), usegmt=True)


UNUSABLE = httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})
# What each provider answers to a wrong key: Gemini with a 400, inside a list.
GROQ_KEY = httpx.Response(401, json={"error": {"message": "Invalid API Key", "code": "invalid_api_key"}})
GEMINI_KEY = httpx.Response(
    400, json=[{"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}}]
)
WRONG_MODEL = httpx.Response(404, json={"error": {"message": "No model x", "code": "model_not_found"}})
OTHER_400 = httpx.Response(
    400, json=[{"error": {"code": 400, "message": "Trabalhou na Padaria Modelo", "status": "INVALID_ARGUMENT"}}]
)


@pytest.mark.parametrize(
    ("answer", "failure", "calls"),
    [
        pytest.param(_quota(), PendingCause.ai_quota, 1, id="long-quota"),
        pytest.param(_quota(_in_an_hour()), PendingCause.ai_quota, 1, id="long-quota-as-a-date"),
        pytest.param(_quota("0"), PendingCause.ai_quota, 4, id="minute-quota-through-the-retries"),
        pytest.param(httpx.Response(500), PendingCause.ai_down, 4, id="server-error"),
        pytest.param(httpx.Response(503, headers={"Retry-After": "3600"}), PendingCause.ai_down, 1, id="long-outage"),
        pytest.param(httpx.Response(200, json={"error": "x"}), PendingCause.ai_down, 1, id="error-inside-a-200"),
        pytest.param(GROQ_KEY, PendingCause.ai_key_refused, 1, id="groq-key"),
        pytest.param(GEMINI_KEY, PendingCause.ai_key_refused, 1, id="gemini-key"),
        pytest.param(WRONG_MODEL, PendingCause.ai_error, 1, id="wrong-model"),
        pytest.param(OTHER_400, PendingCause.ai_error, 1, id="another-400"),
    ],
)
async def test_the_model_tells_why_it_gave_no_answer(answer: httpx.Response, failure: PendingCause, calls: int) -> None:
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="m")
        chat.failure = _other(failure)  # left by an earlier job
        assert await chat.complete("system", "user", {}, _Ok) is None

    assert (chat.failure, len(asked)) == (failure, calls)


async def test_a_network_error_is_not_a_quota() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="m")
        assert await chat.complete("system", "user", {}, _Ok) is None
    assert chat.failure == PendingCause.ai_down


@pytest.mark.parametrize(
    ("primary", "fallback", "failure"),
    [
        pytest.param(_quota(), httpx.Response(401), PendingCause.ai_quota, id="why-the-primary-is-out"),
        pytest.param(UNUSABLE, _quota(), PendingCause.ai_quota, id="the-primary-answered: why-the-fallback-is-out"),
        pytest.param(httpx.Response(401), UNUSABLE, PendingCause.ai_key_refused, id="only-the-fallback-answered"),
    ],
)
async def test_with_a_fallback_the_cause_is_of_the_model_that_was_down(
    primary: httpx.Response, fallback: httpx.Response, failure: PendingCause
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        answer = primary if request.url.host == "api.groq.com" else fallback
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = FallbackChat(
            build_chat(client, model="m"), build_chat(client, model="m", url="https://openrouter.ai/api/v1")
        )
        chat.failure = _other(failure)
        assert await chat.complete("system", "user", {}, _Ok) is None
    assert chat.failure == failure


@pytest.mark.parametrize(
    ("answer", "level", "error"),
    [
        (GROQ_KEY, logging.ERROR, "llm.unauthorized: status 401: invalid_api_key"),
        (GEMINI_KEY, logging.ERROR, "llm.unauthorized: status 400: INVALID_ARGUMENT"),
        (WRONG_MODEL, logging.ERROR, "llm.rejected: status 404: model_not_found"),
        (OTHER_400, logging.ERROR, "llm.rejected: status 400: INVALID_ARGUMENT"),
        (httpx.Response(422, text="Padaria Modelo"), logging.ERROR, "llm.rejected: status 422"),
        (
            httpx.Response(400, json={"error": {"code": "Padaria Modelo"}}),
            logging.ERROR,
            "llm.rejected: status 400",
        ),
        (_quota(), logging.WARNING, "llm.rate_limited: status 429: retry after 3600s"),
        (httpx.Response(502), logging.WARNING, "llm.server_error: status 502"),
        (
            httpx.Response(200, json={"error": {"message": "Padaria Modelo"}}),
            logging.WARNING,
            "llm.server_error: status 200: provider error in the answer",
        ),
    ],
)
async def test_the_ai_error_has_its_id_and_never_the_text_of_the_provider(
    answer: httpx.Response, level: int, error: str, caplog: pytest.LogCaptureFixture
) -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)
    )
    async with httpx.AsyncClient(transport=transport) as client:
        assert await build_chat(client, model="m").complete("system", "user", {}, _Ok) is None

    assert [record.levelno for record in caplog.records if "LLM" in record.message] == [level]
    assert lines(caplog, "LLM") == [f"LLM m unavailable: {error}"]
    assert "Padaria" not in caplog.text


async def test_an_unusable_reply_about_the_resume_is_told_apart_from_the_ai_down(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The question about the version numbers comes before the first score, and its bad reply is not the job's fault."""
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=UNUSABLE.content))
    async with httpx.AsyncClient(transport=transport) as client:
        assessor = JobAssessor(build_chat(client, model="m"), parse_resume(RESUME_YAML))
        await make_watcher(FakeSource([[job(1)]]), [FakeNotifier("email")], assessor=assessor).digest_now()

    assert lines(caplog, "wait for the next run") == [
        f"AI reply unusable: 1 job(s) wait for the next run: {job(1).key}"
    ]


# --- a source down ---


@pytest.mark.parametrize("fail_with", [None, AppError("email", ErrorKind.rate_limited)], ids=["sent", "channel-down"])
async def test_the_source_down_alert_has_a_line_with_the_source(
    fail_with: Exception | None, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()
    gupy = FakeSource([from_status("gupy", 500)], name="gupy")
    watcher = make_watcher(None, [FakeNotifier("email", fail_with)], clock=clock, sources=[gupy, FakeSource([[]])])

    await watcher.cycle()
    assert lines(caplog, "sending the alert") == []
    clock.advance(minutes=60)
    await watcher.cycle()

    assert lines(caplog, "sending the alert") == [
        "Job source gupy down since 2026-10-25T12:00+00:00: sending the alert"
    ]


# --- what never goes in, and the daily report ---


async def test_no_title_company_email_or_key_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    source = _Pages([[job(1), job(2), job(3)]], {job(2).key: from_status("linkedin", 429, retry_after=60)})

    await make_watcher(source, [FakeNotifier("telegram")]).digest_now()

    assert all(j.key in caplog.text for j in (job(1), job(2), job(3)))
    for private in (job(1).title, job(1).company, "https://", "@"):
        assert private not in caplog.text


async def test_the_daily_report_groups_the_pending_jobs_by_cause() -> None:
    stats = DailyStats(None, clock=Clock())
    stats.start()
    counter = FailureCounter(stats)
    logging.getLogger("app").addHandler(counter)
    try:
        for n in (1, 2):  # another job, page and wait each time
            blocked = _Pages([[job(n)]], {job(n).key: from_status("linkedin", 429, retry_after=60 * n)})
            await make_watcher(blocked, [FakeNotifier("email")]).digest_now()
            assessor = FakeAssessor({})
            assessor.cause = PendingCause.ai_quota
            unscored = FakeSource([[job(n + 10)]])
            await make_watcher(unscored, [FakeNotifier("email")], assessor=assessor).digest_now()
    finally:
        logging.getLogger("app").removeHandler(counter)

    [day] = stats.days.values()
    rows = [(row[2], row[-1].partition(":")[0]) for row in failure_rows(day)]
    assert sorted(rows) == [("2", "AI quota"), ("2", "Job page of linkedin"), ("2", "Page blocked")]


async def test_the_daily_report_counts_each_error_of_a_source_apart() -> None:
    """BR-023, from the answer of the site to the count."""
    answers = iter([httpx.Response(500), httpx.Response(500), httpx.Response(403)])
    stats = DailyStats(None, clock=Clock())
    stats.start()
    counter = FailureCounter(stats)
    logging.getLogger("app").addHandler(counter)
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(answers))) as client:
            source = RemotarSource(client, term_delay=0)
            await make_watcher(None, [FakeNotifier("email")], sources=[source], searches=["a", "b", "c"]).cycle()
    finally:
        logging.getLogger("app").removeHandler(counter)

    failures = stats.today().failures
    counts = {key.rpartition("|")[2]: failure.count for key, failure in failures.items() if "search" in key}
    assert counts == {"remotar.server_error": 2, "remotar.forbidden": 1}
