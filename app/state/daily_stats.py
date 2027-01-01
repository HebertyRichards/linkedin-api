import asyncio
import logging
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime, time, timedelta
from pathlib import Path

from pydantic import BaseModel, ValidationError

from app.config.settings import Channel
from app.errors import AppError, error_name
from app.schemas.job import SentJob, Source, clip
from app.state.seen_store import write_atomic
from app.utils.local_time import LOCAL
from app.utils.mask import redact

logger = logging.getLogger(__name__)

# A day whose report could not be sent is given up after this long.
KEEP_DAYS = 7
_MAX_EXAMPLE = 300


class Failure(BaseModel):
    """The log lines of one kind: same level, place, text, subject (source, channel or model) and error id."""

    level: int
    logger: str
    count: int = 0
    last_at: datetime
    example: str


class DayCounts(BaseModel):
    since: datetime
    boots: int = 0
    jobs: list[SentJob] = []
    channels: dict[Channel, int] = {}
    failures: dict[str, Failure] = {}

    @property
    def sources(self) -> Counter[Source]:
        return Counter(job.source for job in self.jobs)

    @property
    def errors(self) -> int:
        return sum(failure.count for failure in self.failures.values() if failure.level >= logging.ERROR)

    @property
    def warnings(self) -> int:
        return sum(failure.count for failure in self.failures.values() if failure.level < logging.ERROR)


class _State(BaseModel):
    days: dict[date, DayCounts]


class DailyStats:
    """What the daily report tells (BR-023), one entry per day not reported yet: the jobs sent and masked log
    lines. A day is erased once its report is sent.

    Memory only without a path, as SeenStore. `save` is called every minute and at the stop, not after each event.
    """

    def __init__(self, path: Path | None, *, clock: Callable[[], datetime]) -> None:
        self._path = path
        self._clock = clock
        self._dirty = False
        self.days: dict[date, DayCounts] = {}

    def start(self) -> None:
        """Once per process: loads the file and opens today, which counts from now unless the file has it."""
        if self._path is not None and self._path.exists():
            try:
                self.days = _State.model_validate_json(self._path.read_bytes()).days
            except (OSError, ValidationError) as e:
                logger.error("Unreadable daily report file (%s): the count starts again", type(e).__name__)
        now = self._now()
        self.days.setdefault(now.date(), DayCounts(since=now)).boots += 1
        self._dirty = True

    def _now(self) -> datetime:
        return self._clock().astimezone(LOCAL)

    def today(self) -> DayCounts:
        """Today's entry, opened at midnight when the process came running from the day before."""
        day = self._now().date()
        if day not in self.days:
            self.days[day] = DayCounts(since=datetime.combine(day, time(), LOCAL))
            self._dirty = True
        return self.days[day]

    def delivered(self, jobs: Sequence[SentJob], channels: Iterable[Channel]) -> None:
        """Jobs one message delivered, and every channel that accepted it (the copy too)."""
        if not jobs:  # an alert, or a reply to a command
            return
        counts = self.today()
        counts.jobs += jobs
        for channel in channels:
            counts.channels[channel] = counts.channels.get(channel, 0) + len(jobs)
        self._dirty = True

    def failed(self, record: logging.LogRecord) -> None:
        # The first text argument says what failed: a source, a channel, a model, or a job key cut to its source.
        args = record.args if isinstance(record.args, tuple) else ()
        first = args[0] if args else None
        subject = first.partition(":")[0] if isinstance(first, str) else ""
        text = record.getMessage()
        raised = record.exc_info[1] if record.exc_info else None
        if raised is not None:
            text = f"{text} ({error_name(raised)})"
        kind = f"{record.levelno}|{record.name}|{record.msg}|{subject}"
        if error := next((arg for arg in (*args, raised) if isinstance(arg, AppError)), None):
            kind += f"|{error.id}"
        now = self._now()
        example = clip(redact(text), _MAX_EXAMPLE)
        failure = self.today().failures.setdefault(
            kind,
            Failure(level=record.levelno, logger=record.name, last_at=now, example=example),
        )
        failure.count += 1
        failure.last_at = now
        failure.example = example
        self._dirty = True

    def finished(self) -> list[tuple[date, DayCounts]]:
        """The days that ended and were not reported, the oldest first. Drops the ones past KEEP_DAYS."""
        today = self._now().date()
        for day in [day for day in self.days if day < today - timedelta(days=KEEP_DAYS)]:
            self.forget(day)
        return sorted((day, counts) for day, counts in self.days.items() if day < today)

    def forget(self, day: date) -> None:
        del self.days[day]
        self._dirty = True

    async def save(self) -> None:
        if (content := self._unsaved()) is not None:
            await asyncio.to_thread(_write, *content)

    def save_now(self) -> None:
        """Blocks: only for a process about to end."""
        if (content := self._unsaved()) is not None:
            _write(*content)

    def _unsaved(self) -> tuple[Path, str] | None:
        if self._path is None or not self._dirty:
            return None
        self._dirty = False
        return self._path, _State(days=self.days).model_dump_json()


def _write(path: Path, payload: str) -> None:
    try:
        write_atomic(path, payload)
    except OSError as e:
        logger.error("Could not write the daily report file: %s", type(e).__name__)


class FailureCounter(logging.Handler):
    """Counts every warning and error of the worker's log, so a new failure is reported without more code."""

    def __init__(self, stats: DailyStats) -> None:
        super().__init__(logging.WARNING)
        self._stats = stats

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._stats.failed(record)
            if record.levelno >= logging.CRITICAL:  # the watchdog ends the process right after this line
                self._stats.save_now()
        except Exception:
            self.handleError(record)
