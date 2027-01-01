from collections.abc import Mapping
from enum import StrEnum
from typing import Literal

from app.utils.mask import redact

Service = Literal["email", "whatsapp", "telegram"]


class ErrorKind(StrEnum):
    unauthorized = "unauthorized"  # 401
    forbidden = "forbidden"  # 403
    rate_limited = "rate_limited"  # 429
    rejected = "rejected"  # any other 4xx
    server_error = "server_error"  # 5xx
    network = "network"  # the connection failed: a repeat is safe
    no_answer = "no_answer"  # the request may have arrived: a repeat may send the message twice
    circuit_open = "circuit_open"  # our own breaker: nothing was asked of the service
    layout_changed = "layout_changed"  # an answer in another shape
    not_connected = "not_connected"  # the phone session is down: the QR code needs a new scan
    hourly_cap = "hourly_cap"  # our own limit
    other_instance = "other_instance"  # another worker reads the same bot (a deploy overlap)


class Remedy(StrEnum):
    """What an error asks of who gets it."""

    retry = "retry"  # transient: the same call may work in a moment
    wait = "wait"  # transient, but not to be repeated now
    fix = "fix"  # refused: key, sender or recipient, and no repeat helps


_STATUS = frozenset(
    {
        ErrorKind.unauthorized,
        ErrorKind.forbidden,
        ErrorKind.rate_limited,
        ErrorKind.rejected,
        ErrorKind.server_error,
    }
)
# Every error each service may raise (ADR 0018). The id, `service.kind`, is what the log and the daily report show.
CATALOG: Mapping[Service, frozenset[ErrorKind]] = {
    "email": _STATUS | {ErrorKind.network, ErrorKind.circuit_open},
    "whatsapp": _STATUS
    | {
        ErrorKind.network,
        ErrorKind.no_answer,
        ErrorKind.circuit_open,
        ErrorKind.not_connected,
        ErrorKind.hourly_cap,
    },
    "telegram": _STATUS
    | {
        ErrorKind.network,
        ErrorKind.no_answer,
        ErrorKind.circuit_open,
        ErrorKind.layout_changed,
        ErrorKind.other_instance,
    },
}


class AppError(Exception):
    """One error of the catalogue. `detail` is masked here, so the text is safe to log; a URL or `str()` of an httpx
    error still never goes in."""

    def __init__(
        self,
        service: Service,
        kind: ErrorKind,
        detail: str = "",
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.id = f"{service}.{kind}"
        if kind not in CATALOG[service]:
            raise KeyError(f"{self.id} is not in the error catalogue")
        self.service = service
        self.kind = kind
        self.status = status
        self.retry_after = retry_after
        answer = "" if status is None else f"status {status}"
        wait = "" if retry_after is None else f"retry after {retry_after:.0f}s"
        super().__init__(": ".join(part for part in (self.id, answer, wait, redact(detail)) if part))

    @property
    def remedy(self) -> Remedy:
        match self.kind:  # no default: mypy refuses a new kind without its remedy
            case ErrorKind.network | ErrorKind.rate_limited | ErrorKind.server_error:
                return Remedy.retry
            case (
                ErrorKind.no_answer
                | ErrorKind.circuit_open
                | ErrorKind.layout_changed
                | ErrorKind.not_connected
                | ErrorKind.hourly_cap
                | ErrorKind.other_instance
            ):
                return Remedy.wait
            case ErrorKind.unauthorized | ErrorKind.forbidden | ErrorKind.rejected:
                return Remedy.fix


def from_status(service: Service, status: int, detail: str = "", *, retry_after: float | None = None) -> AppError:
    """The error of a 4xx or 5xx answer: the only place where a status becomes a kind."""
    if status == 401:
        kind = ErrorKind.unauthorized
    elif status == 403:
        kind = ErrorKind.forbidden
    elif status == 429:
        kind = ErrorKind.rate_limited
    elif status >= 500:
        kind = ErrorKind.server_error
    else:
        kind = ErrorKind.rejected
    return AppError(service, kind, detail, status=status, retry_after=retry_after)


def error_name(error: BaseException) -> str:
    """The id of a catalogue error, the class of any other: never its text, which may carry private data."""
    return error.id if isinstance(error, AppError) else type(error).__name__


class SourceUnavailableError(Exception):
    """The job source failed or refused the request.

    `blocked` marks a rate-limit, a block or an open breaker: any other call right now fails too.
    """

    def __init__(self, reason: str, *, blocked: bool = False, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.blocked = blocked
        self.retry_after = retry_after


class SourceBlockedError(SourceUnavailableError):
    """The site answered with a block or a rate limit."""

    def __init__(self, status: int, retry_after: float | None) -> None:
        wait = "" if retry_after is None else f", retry after {retry_after:.0f}s"
        super().__init__(f"blocked ({status}){wait}", blocked=True, retry_after=retry_after)


class CircuitOpenError(SourceUnavailableError):
    """The source's own breaker is open: nothing was asked of the site."""

    def __init__(self) -> None:
        super().__init__("circuit open", blocked=True)


class UnknownCityError(Exception):
    """A configured city does not exist in its state: the boot stops."""


class RetryableError(Exception):
    """A failed attempt worth repeating: network error, 429 or 5xx."""

    def __init__(self, reason: str, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


class UnusableReplyError(Exception):
    """An LLM answered, but not with the JSON that was asked. It is not down: another model may do better."""
