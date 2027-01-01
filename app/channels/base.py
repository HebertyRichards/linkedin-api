from dataclasses import dataclass
from typing import Protocol

import httpx

from app.config.settings import Channel
from app.errors import AppError, ErrorKind
from app.schemas.job import SentJob


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes
    label: str = ""  # what the file is for (the job title), shown next to it where the channel allows
    media_type: str = "application/pdf"


@dataclass(frozen=True)
class Message:
    subject: str
    text: str  # WhatsApp body and the email's plain-text part
    html: str
    # Telegram's HTML subset, one block per job: the channel joins them up to its length limit.
    telegram_blocks: tuple[str, ...]
    # Same jobs -> same key and same body, so a provider that dedupes (Resend) never sends twice.
    idempotency_key: str
    keys: tuple[str, ...]  # job keys this message covers, for the seen-set and the logs
    attachments: tuple[Attachment, ...] = ()  # email and Telegram; WhatsApp gets the text only
    sent_jobs: tuple[SentJob, ...] = ()  # what the daily report counts and lists; empty for a list on request


class Notifier(Protocol):
    name: Channel

    async def send(self, message: Message) -> None:
        """Returns once the provider accepted the message. Raises an AppError of this channel."""
        ...


# A longer wait would hold the whole cycle: the next channel takes the message instead.
MAX_WAIT_SECONDS = 30.0


def asks_long_wait(error: AppError) -> bool:
    """A rate limit too long to wait for here. The provider answered, so it is not an outage."""
    return error.kind is ErrorKind.rate_limited and (error.retry_after or 0) > MAX_WAIT_SECONDS


# Raised before the request is written: nothing reached the provider, so repeating cannot duplicate.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def unanswered(channel: Channel, call: str, error: httpx.HTTPError) -> AppError:
    """A request without an answer, for a provider that does not dedupe: only one that never left may be repeated.
    Never `str(error)`: the URL may hold a token."""
    kind = ErrorKind.network if isinstance(error, _NOT_SENT) else ErrorKind.no_answer
    return AppError(channel, kind, f"{call}: {type(error).__name__}")
