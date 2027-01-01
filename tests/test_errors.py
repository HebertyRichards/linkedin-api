"""The error catalogue (ADR 0018) and who reads it: the retries and the dispatcher."""

import httpx
import pytest

from app.channels.base import unanswered
from app.errors import CATALOG, AppError, ErrorKind, Remedy, Service, from_status
from app.schemas.job import SOURCE_LABELS, Source
from app.services.dispatcher import Dispatcher
from app.services.messages import job_message
from app.utils.retry import retrying
from tests.helpers import FakeNotifier, job


@pytest.mark.parametrize("service", CATALOG)
@pytest.mark.parametrize(
    ("status", "kind", "remedy"),
    [
        (400, "rejected", Remedy.fix),
        (401, "unauthorized", Remedy.fix),
        (403, "forbidden", Remedy.fix),
        (422, "rejected", Remedy.fix),
        (429, "rate_limited", Remedy.retry),
        (500, "server_error", Remedy.retry),
        (503, "server_error", Remedy.retry),
        (999, "rate_limited", Remedy.retry),
    ],
)
def test_a_status_has_the_same_kind_in_every_service(service: Service, status: int, kind: str, remedy: Remedy) -> None:
    error = from_status(service, status, "why", retry_after=5)

    assert (error.id, error.status, error.retry_after) == (f"{service}.{kind}", status, 5)
    assert error.remedy is remedy
    assert str(error) == f"{service}.{kind}: status {status}: retry after 5s: why"


@pytest.mark.parametrize("source", SOURCE_LABELS)
@pytest.mark.parametrize("status", [204, 302])
def test_a_status_that_is_no_error_is_another_layout(source: Source, status: int) -> None:
    error = from_status(source, status)

    assert str(error) == f"{source}.layout_changed: status {status}"
    assert not error.blocked


@pytest.mark.parametrize("source", SOURCE_LABELS)
def test_what_stops_the_read_of_a_source(source: Source) -> None:
    blocks = {kind for kind in CATALOG[source] if AppError(source, kind).blocked}

    assert blocks == {ErrorKind.rate_limited, ErrorKind.forbidden, ErrorKind.circuit_open}


def test_an_error_out_of_the_catalogue_is_a_bug() -> None:
    with pytest.raises(KeyError, match=r"email\.hourly_cap"):
        AppError("email", ErrorKind.hourly_cap)


def test_the_text_is_masked() -> None:
    text = str(from_status("email", 422, "maria@example.com, 5511999998888, 123456789:" + "A" * 35))

    assert text == "email.rejected: status 422: m***@example.com, 5511***, <bot-token>"


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (httpx.ConnectError, ErrorKind.network),
        (httpx.ConnectTimeout, ErrorKind.network),
        (httpx.PoolTimeout, ErrorKind.network),
        (httpx.ReadTimeout, ErrorKind.no_answer),
        (httpx.RemoteProtocolError, ErrorKind.no_answer),
    ],
)
def test_only_a_request_that_never_left_may_be_repeated(error: type[httpx.TransportError], kind: ErrorKind) -> None:
    failure = unanswered("telegram", "sendMessage", error("https://api.telegram.org/botTOKEN/sendMessage"))

    assert failure.kind is kind
    assert str(failure) == f"telegram.{kind}: sendMessage: {error.__name__}"


@pytest.mark.parametrize(
    ("error", "attempts"),
    [
        pytest.param(AppError("email", ErrorKind.network), 3, id="network"),
        pytest.param(from_status("email", 429, retry_after=0), 3, id="short-wait"),
        pytest.param(from_status("email", 429, retry_after=31), 1, id="wait-over-the-limit"),
        pytest.param(from_status("email", 401), 1, id="refused"),
        pytest.param(AppError("whatsapp", ErrorKind.no_answer), 1, id="no-answer"),
    ],
)
async def test_what_is_repeated(error: AppError, attempts: int) -> None:
    calls = 0

    async def call() -> None:
        nonlocal calls
        calls += 1
        raise error

    with pytest.raises(AppError) as raised:
        await retrying(call, attempts=3, base_delay=0, max_wait=30)

    assert raised.value is error
    assert calls == attempts


@pytest.mark.parametrize("error", [KeyError("bug"), AppError("email", ErrorKind.network)], ids=["bug", "other-service"])
async def test_an_error_the_channel_does_not_own_is_logged_as_a_bug_and_the_fallback_sends(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    fallback = FakeNotifier("email")
    delivered = await Dispatcher([FakeNotifier("telegram", fail_with=error), fallback]).deliver(job_message([job(1)]))

    assert delivered == "email"
    assert len(fallback.sent) == 1
    assert caplog.records[0].getMessage() == "Channel telegram failed unexpectedly"
    assert caplog.records[0].exc_info is not None
