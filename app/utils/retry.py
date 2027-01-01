import asyncio
import math
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from app.errors import AppError, Remedy, RetryableError

MAX_DELAY_SECONDS = 30.0


def parse_retry_after(value: str | None) -> float | None:
    """Seconds from a Retry-After header: a number, or an HTTP date as the whole seconds left until it (0 when it
    passed; without a time zone it is UTC). None: no header, or neither of the two."""
    text = (value or "").strip()
    if text.isdecimal():
        return float(text)
    try:
        at = parsedate_to_datetime(text)
    except (ValueError, OverflowError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return float(max(0, math.ceil((at - datetime.now(UTC)).total_seconds())))


def backoff(attempt: int, base: float, retry_after: float | None = None, max_delay: float = MAX_DELAY_SECONDS) -> float:
    """Delay before retry `attempt` (1-based): exponential with jitter, Retry-After wins when longer."""
    ceiling = min(max_delay, base * 2.0 ** (attempt - 1))
    delay = ceiling / 2 + random.uniform(0, ceiling / 2)  # noqa: S311 - jitter, not security
    if retry_after is not None:
        delay = max(delay, min(retry_after, max_delay))
    return delay


async def retrying[T](
    call: Callable[[], Awaitable[T]],
    *,
    attempts: int,
    base_delay: float,
    max_delay: float = MAX_DELAY_SECONDS,
    max_wait: float | None = None,
) -> T:
    """Runs `call` up to `attempts` times while it raises RetryableError or an AppError to be retried. The last one
    propagates, and so does one that asks for a wait longer than `max_wait`."""
    attempt = 1
    while True:
        try:
            return await call()
        except (RetryableError, AppError) as e:
            if isinstance(e, AppError) and e.remedy is not Remedy.retry:
                raise
            too_long = max_wait is not None and e.retry_after is not None and e.retry_after > max_wait
            if too_long or attempt >= attempts:
                raise
            await asyncio.sleep(backoff(attempt, base_delay, e.retry_after, max_delay))
            attempt += 1
