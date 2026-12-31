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


class ChannelError(Exception):
    """A channel did not accept the message."""


class ChannelUnavailableError(ChannelError):
    """Transient: the provider is down, rate-limited, disconnected or over our own cap."""


class ChannelRejectedError(ChannelError):
    """The provider answered and refused (4xx). Usually configuration: key, sender or recipient."""
