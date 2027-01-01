from collections.abc import Mapping
from enum import StrEnum
from typing import Literal

from app.schemas.job import Source
from app.utils.mask import redact

Service = Literal["email", "whatsapp", "telegram"] | Source


class ErrorKind(StrEnum):
    unauthorized = "unauthorized"  # 401
    forbidden = "forbidden"  # 403
    rate_limited = "rate_limited"  # 429, and the 999 of LinkedIn
    rejected = "rejected"  # any other 4xx
    server_error = "server_error"  # 5xx
    network = "network"  # the connection failed: a repeat is safe
    no_answer = "no_answer"  # the request may have arrived: a repeat may send the message twice
    circuit_open = "circuit_open"  # our own breaker: nothing was asked of the service
    layout_changed = "layout_changed"  # an answer in another shape, or a status that is no error (a redirect)
    not_connected = "not_connected"  # the phone session is down: the QR code needs a new scan
    hourly_cap = "hourly_cap"  # our own limit
    other_instance = "other_instance"  # another worker reads the same bot (a deploy overlap)
    job_not_found = "job_not_found"  # the service does not know the job (anymore)
    details_missing = "details_missing"  # the search did not leave the details of this job


class Remedy(StrEnum):
    """What an error asks of who gets it."""

    retry = "retry"  # transient: the same call may work in a moment
    wait = "wait"  # transient, but not to be repeated now
    fix = "fix"  # refused: key, sender, recipient or what was asked for, and no repeat helps


_STATUS = frozenset(
    {
        ErrorKind.unauthorized,
        ErrorKind.forbidden,
        ErrorKind.rate_limited,
        ErrorKind.rejected,
        ErrorKind.server_error,
    }
)
_SOURCE = _STATUS | {ErrorKind.network, ErrorKind.circuit_open, ErrorKind.layout_changed}
_BLOCKED = frozenset({ErrorKind.rate_limited, ErrorKind.forbidden, ErrorKind.circuit_open})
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
    "linkedin": _SOURCE,
    "gupy": _SOURCE | {ErrorKind.details_missing},
    "remotar": _SOURCE | {ErrorKind.details_missing},
    "himalayas": _SOURCE | {ErrorKind.details_missing},
    "workable": _SOURCE | {ErrorKind.details_missing},
    "solides": _SOURCE | {ErrorKind.job_not_found},
    "infojobs": _SOURCE,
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
    def blocked(self) -> bool:
        """A job source that gives this error refuses any other call right now too."""
        return self.kind in _BLOCKED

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
                | ErrorKind.details_missing
            ):
                return Remedy.wait
            case ErrorKind.unauthorized | ErrorKind.forbidden | ErrorKind.rejected | ErrorKind.job_not_found:
                return Remedy.fix


def from_status(service: Service, status: int, detail: str = "", *, retry_after: float | None = None) -> AppError:
    """The error of an answer with an unwanted status: the only place where a status becomes a kind."""
    if status < 400:
        kind = ErrorKind.layout_changed
    elif status == 401:
        kind = ErrorKind.unauthorized
    elif status == 403:
        kind = ErrorKind.forbidden
    elif status in (429, 999):
        kind = ErrorKind.rate_limited
    elif status >= 500:
        kind = ErrorKind.server_error
    else:
        kind = ErrorKind.rejected
    return AppError(service, kind, detail, status=status, retry_after=retry_after)


def error_name(error: BaseException) -> str:
    """The id of a catalogue error, the class of any other: never its text, which may carry private data."""
    return error.id if isinstance(error, AppError) else type(error).__name__


class UnknownCityError(Exception):
    """A configured city does not exist in its state: the boot stops."""


class RetryableError(Exception):
    """A failed attempt worth repeating: network error, 429 or 5xx."""

    def __init__(self, reason: str, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.retry_after = retry_after


class UnusableReplyError(Exception):
    """An LLM answered, but not with the JSON that was asked. It is not down: another model may do better."""
