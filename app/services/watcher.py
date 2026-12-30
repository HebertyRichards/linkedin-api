import asyncio
import contextlib
import itertools
import logging
import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.errors import CircuitOpenError, SourceUnavailableError, UnusableReplyError
from app.schemas.job import Assessment, Job, JobDetails, Source
from app.services.assessor import Assessor
from app.services.dispatcher import Dispatcher
from app.services.messages import MAX_PER_MESSAGE, batches, job_message, source_down_message
from app.services.tailor import MIN_SCORE, Tailor, TailoredFile
from app.services.workplace import WorkplaceFilter
from app.sources.base import JobSource
from app.state.seen_store import SeenStore
from app.utils.search_query import excluded_terms, is_excluded

logger = logging.getLogger(__name__)

# LinkedIn's 429s on a datacenter IP usually clear within 30 min, and the digest catches up on what was missed.
SOURCE_DOWN_ALERT_AFTER = timedelta(hours=1)
# The poll interval moves ±20% so requests do not land on the same second every time.
INTERVAL_JITTER = 0.2
# The cycle reads each search since its last read plus a margin: a job can reach the search a while after its
# posting time, and the seen-set already drops the repeats. At least the last hour, and at most a day: more
# would bring a flood of jobs to score at once, and Workable only filters by whole days.
CYCLE_WINDOW_SECONDS = 3600
MAX_CYCLE_WINDOW_SECONDS = 24 * 3600
_LATE_JOB_MARGIN = timedelta(minutes=30)
# The digest reads the jobs of the last 7 days: what fits the resume and is still open, not a year-old posting.
# At boot, so a deploy finds the jobs at once (the first cycle only takes the baseline), then every 6 hours.
DIGEST_WINDOW_SECONDS = 7 * 24 * 3600
DIGEST_EVERY = timedelta(hours=6)
# A digest scores the unseen jobs 10 at a time and goes on until one scores MIN_SCORE or more (the ones below
# are marked as seen, so each round moves forward). At most this many rounds: each one spends up to 10 LLM
# scores and 10 job pages on LinkedIn.
MAX_DIGEST_ROUNDS = 5
# /vagas on Telegram: this many jobs of any date, each with its score, whatever the score.
LIST_SIZE = 20
# A job page failing this many times without a block (broken page), or a job whose score reply is invalid JSON this
# many times, is given up: marked as seen, never sent.
_MAX_JOB_FAILURES = 3
# Bound for each failure count; past it they are forgotten (worst case a broken page gets 3 more tries).
_FAILURES_LIMIT = 1000
_ANY_BUT_ONSITE = WorkplaceFilter()
# The seconds back that a read asks for, by source and search (None: any date).
_Window = Callable[[Source, str], int | None]


def stall_after(interval_seconds: int) -> float:
    """How long the loop may go without a heartbeat. The longest normal silence is one sleep (the interval
    +20%): a step beats on each job it scores. At least two hours, so only a real stall restarts the worker."""
    return max(interval_seconds * (1 + INTERVAL_JITTER), 3600.0) + 3600.0


def _interleaved(answered: list[list[Job]]) -> list[Job]:
    """The jobs of every search, one of each search in turn, without repeats: read one search after the other,
    the first source (LinkedIn, up to 30 jobs a search) would fill /vagas and the digest's first rounds alone."""
    jobs: dict[str, Job] = {}
    for row in itertools.zip_longest(*answered):
        for job in row:
            if job is not None:
                jobs.setdefault(job.key, job)
    return list(jobs.values())


@dataclass
class _Batch:
    """Jobs to send, best score first, with what was found for them."""

    jobs: list[Job]
    scores: dict[str, Assessment] = field(default_factory=dict)
    tailored: dict[str, TailoredFile] = field(default_factory=dict)
    pending: int = 0  # not scored yet (job page or LLM down): neither sent nor marked, so a later run scores them


@dataclass(frozen=True)
class DigestResult:
    sent: int  # jobs scored MIN_SCORE or more, delivered
    checked: int  # jobs not seen yet that this digest looked at (up to MAX_DIGEST_ROUNDS x MAX_PER_MESSAGE)
    pending: int  # of those, the ones left without a score for now
    complete: bool = True  # every source answered; False keeps the automatic digest due


@dataclass
class _Pages:
    """The job pages of one run, per source: spaced from the same source's previous one, and none after its
    block (a LinkedIn block does not hold the other sources' pages)."""

    fetched: set[Source] = field(default_factory=set)
    blocked: set[Source] = field(default_factory=set)


@dataclass(frozen=True)
class ListResult:
    shown: int  # jobs listed in the message
    scored: int  # of those, the ones with a score (the others: job page or LLM down)


def _given_up(job: Job, failures: dict[str, int], what: str) -> bool:
    """Counts one more failure of the job in `failures` (job key -> count). True when the job is given up."""
    if len(failures) > _FAILURES_LIMIT:
        failures.clear()
    count = failures.get(job.key, 0) + 1
    failures[job.key] = count
    if count < _MAX_JOB_FAILURES:
        return False
    logger.warning(f"{what} of %s failed %d times: given up", job.key, count)
    del failures[job.key]
    return True


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Watcher:
    """One cycle: read every search, score the jobs not seen yet, deliver the ones scored MIN_SCORE or more,
    remember what was handled. A job below it is marked as seen and never goes out."""

    def __init__(
        self,
        *,
        sources: Sequence[JobSource],
        dispatcher: Dispatcher,
        store: SeenStore,
        searches: Sequence[str],
        location: str,
        interval_seconds: int,
        assessor: Assessor,
        search_spacing: tuple[float, float] = (2.0, 5.0),
        job_page_spacing: tuple[float, float] = (5.0, 10.0),
        clock: Callable[[], datetime] = _utc_now,
        tailor: Tailor | None = None,
        workplaces: WorkplaceFilter = _ANY_BUT_ONSITE,
        heartbeat: Callable[[], None] = lambda: None,
        alerts: Dispatcher | None = None,
        service: str = "linkedin-api",
    ) -> None:
        self._sources = {source.name: source for source in sources}
        self._heartbeat = heartbeat
        self._assessor = assessor
        self._tailor = tailor
        self._workplaces = workplaces
        self._dispatcher = dispatcher
        self._alerts = alerts or dispatcher  # source-down alerts: the admin's email when there is one (BR-020)
        self._service = service
        self._store = store
        self._searches = list(searches)
        self._location = location
        self._interval = interval_seconds
        self._search_spacing = search_spacing
        self._job_page_spacing = job_page_spacing
        self._clock = clock
        self._page_failures: dict[str, int] = {}
        self._reply_failures: dict[str, int] = {}
        self._failing_since: dict[Source, datetime] = {}
        self._down_alert_sent: set[Source] = set()
        self._next_search: dict[Source, int] = {}  # where each source's next read starts (BR-024)
        self._lock = asyncio.Lock()
        self.last_cycle_at: datetime | None = None
        # Due at boot: run() takes the digest before the first cycle, so what is already posted goes out at once.
        self._next_digest = clock()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            for step in (self.digest_if_due, self.cycle):
                self._heartbeat()
                try:
                    async with self._lock:
                        await step()
                except Exception:
                    # A bug in one step must not end the worker: the next loop starts clean.
                    logger.exception("%s failed", step.__name__)
            self._heartbeat()
            delay = self._interval * random.uniform(1 - INTERVAL_JITTER, 1 + INTERVAL_JITTER)  # noqa: S311
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)

    async def cycle(self) -> None:
        now = self._clock()
        new: dict[str, Job] = {}
        state_changed = False
        read = 0
        answered_ids: list[str] = []
        for source, answered in await self._read_sources(self._cycle_window):
            read += len(self._searches)
            await self._track_source_health(source.name, now, all_failed=not answered)
            for keywords, jobs in answered:
                # The old LinkedIn ids ("keywords|location") are left behind: LinkedIn takes a new baseline on its
                # first cycle after the switch. Wanted: its search changed (no Easy Apply filter), and that first
                # cycle would otherwise score a flood of jobs.
                search_id = self._search_id(source.name, keywords)
                answered_ids.append(search_id)
                if not self._store.has_baseline(search_id):
                    # First successful read of this search: nothing goes out. Its jobs are not marked: the ones the
                    # boot digest did not reach, score or deliver would be lost.
                    self._store.add_baseline(search_id)
                    state_changed = True
                    logger.info(
                        "Baseline for %s '%s': %d current jobs left for the next runs", source.name, keywords, len(jobs)
                    )
                    continue
                for job in jobs:
                    if not self._store.is_seen(job.key):
                        new.setdefault(job.key, job)

        # Only after the delivery: a worker stopped before it, or with every channel down, reads these jobs again.
        if (not new or await self._notify(list(new.values()), now)) and answered_ids:
            self._store.set_last_read(answered_ids, now)
            state_changed = True
        if self._store.prune(now) or state_changed:
            await self._store.save()
        self.last_cycle_at = now
        # A quiet cycle logs at DEBUG; the digest line every 6 hours shows the worker is alive.
        logger.log(
            logging.INFO if new or len(answered_ids) < read else logging.DEBUG,
            "Cycle done: %d of %d search(es) answered, %d new job(s)",
            len(answered_ids),
            read,
            len(new),
        )

    @property
    def next_digest_at(self) -> datetime:
        return self._next_digest

    async def digest_if_due(self) -> None:
        """Every DIGEST_EVERY: the digest. When it fails, or a source did not answer, it stays due and the next
        loop tries again: a source back from an outage gets its catch-up then, not 6 hours later."""
        now = self._clock()
        if now < self._next_digest:
            return
        result = await self._digest(now)
        if result is not None and result.complete:
            self._next_digest = now + DIGEST_EVERY

    async def digest_now(self) -> DigestResult | None:
        """The digest on request (/resumo on Telegram). The 6-hour clock does not move: the next automatic
        digest keeps its time. None: every source or every channel is down."""
        async with self._lock:
            return await self._digest(self._clock())

    async def list_now(self) -> ListResult | None:
        """/vagas on Telegram: the first LIST_SIZE jobs of any date, seen or not, each with its score, best first.
        Only a view: no resume is tailored and only a closed job (left out of the list) is marked as seen, so the
        cycle and the digest go on as before: a job from MIN_SCORE up still comes in the digest, with its resume.
        None: every source or every channel is down."""
        async with self._lock:
            answered, _ = await self._read_every_source(None)
            if not answered:
                return None
            listed: list[Job] = []
            scores: dict[str, Assessment] = {}
            closed: list[str] = []
            pages = _Pages()
            for job in _interleaved(answered):
                if len(listed) == LIST_SIZE:
                    break
                self._heartbeat()  # 20 job pages and scores can take long: the watchdog must not see a stall
                assessment = self._assessor.cached(job)
                if assessment is None:
                    details = await self._page(job, pages)  # None: listed without a score
                    if details is not None and details.closed:
                        closed.append(job.key)  # marked, so the next /vagas does not open its page again
                        continue
                    if details is not None:
                        with contextlib.suppress(UnusableReplyError):  # listed without a score, and not counted
                            assessment = await self._assessor.assess(job, details)
                listed.append(job)
                if assessment is not None:
                    scores[job.key] = assessment
            if closed:
                self._store.mark(closed, self._clock())
                await self._store.save()
            if listed:
                listed.sort(key=lambda job: scores[job.key].score if job.key in scores else -1, reverse=True)
                message = job_message(listed, scores, heading=f"{len(listed)} vagas, todas as notas")
                if await self._dispatcher.deliver(message, copy=False) is None:
                    return None
            logger.info("List done: %d job(s) sent, %d scored", len(listed), len(scores))
            return ListResult(len(listed), len(scores))

    async def _digest(self, now: datetime) -> DigestResult | None:
        """Scores the jobs of the last 7 days not seen yet, MAX_PER_MESSAGE at a time, until a round has one scored
        MIN_SCORE or more, and sends that round's in one message. A round with a job left unscored (job page or
        LLM down) ends the digest: the next rounds would fail too. Nothing from MIN_SCORE up after
        MAX_DIGEST_ROUNDS: no message. None: every source or every channel is down."""
        answered, complete = await self._read_every_source(DIGEST_WINDOW_SECONDS)
        if not answered:
            return None
        unseen = [job for job in _interleaved(answered) if not self._store.is_seen(job.key)]
        queue = unseen[: MAX_DIGEST_ROUNDS * MAX_PER_MESSAGE]
        batch = _Batch([])
        checked = pending = 0
        for start in range(0, len(queue), MAX_PER_MESSAGE):
            group = queue[start : start + MAX_PER_MESSAGE]
            batch = await self._assess(group, now)
            checked += len(group)
            pending += batch.pending
            if batch.jobs or batch.pending:
                break
        if batch.jobs:
            message = job_message(batch.jobs, batch.scores, batch.tailored)
            channel = await self._dispatcher.deliver(message)
            if channel is None:
                return None  # left unmarked: the jobs go out in a later run
            self._store.mark(message.keys, now)
            await self._store.save()
        logger.info("Digest done: %d job(s) sent, %d scored of %d not seen yet", len(batch.jobs), checked, len(unseen))
        return DigestResult(len(batch.jobs), checked, pending, complete)

    async def _read_every_source(self, window_seconds: int | None) -> tuple[list[list[Job]], bool]:
        """The jobs of each search that answered, from every source (digest, /vagas), and whether every source
        answered at least one search."""
        answered: list[list[Job]] = []
        complete = True
        for _, searches in await self._read_sources(lambda *_: window_seconds):
            complete = complete and bool(searches)
            answered += [jobs for _, jobs in searches]
        return answered, complete

    def _search_id(self, source: Source, keywords: str) -> str:
        return f"{source}|{keywords}|{self._location}".lower()

    def _cycle_window(self, source: Source, keywords: str) -> int:
        """Seconds back to this search's last read, plus the margin: a search left out by a block catches up."""
        last_read = self._store.last_read(self._search_id(source, keywords))
        if last_read is None:
            return CYCLE_WINDOW_SECONDS
        since_last = int((self._clock() - last_read + _LATE_JOB_MARGIN).total_seconds())
        return min(max(since_last, CYCLE_WINDOW_SECONDS), MAX_CYCLE_WINDOW_SECONDS)

    def _first_search(self, source: Source) -> int:
        """Where this read starts: the search left behind by the last block. At boot, the one unread for longest."""
        if source not in self._next_search:
            last_reads = [self._store.last_read(self._search_id(source, keywords)) for keywords in self._searches]
            never = datetime.min.replace(tzinfo=UTC)
            self._next_search[source] = min(range(len(last_reads)), key=lambda i: last_reads[i] or never)
        return self._next_search[source]

    async def _read_sources(self, window: _Window) -> list[tuple[JobSource, list[tuple[str, list[Job]]]]]:
        """Every source at the same time: each waits on its own site, so a slow one does not hold the others.
        Within a source the searches stay one after another, spaced. Results come in the order of the sources.
        A bug in one read stops the others (TaskGroup): left running, they would overlap the next step's reads."""
        sources = list(self._sources.values())
        async with asyncio.TaskGroup() as group:
            reads = [group.create_task(self._read_searches(source, window)) for source in sources]
        return [(source, read.result()) for source, read in zip(sources, reads, strict=True)]

    async def _read_searches(self, source: JobSource, window: _Window) -> list[tuple[str, list[Job]]]:
        """Each search that `source` answered, with its jobs. A failed search is logged and left out.

        A block stops this source's read: its other searches would only fail too, one warning each. The next read
        starts at the search it cut. Blocked at the very first one, it starts at the following one: a search too big
        for the site would hold the others forever. An open breaker there takes no turn: nothing was asked.
        """
        answered: list[tuple[str, list[Job]]] = []
        first = self._first_search(source.name)
        for turn in range(len(self._searches)):
            index = (first + turn) % len(self._searches)
            keywords = self._searches[index]
            if turn:
                await asyncio.sleep(random.uniform(*self._search_spacing))  # noqa: S311
            try:
                window_seconds = window(source.name, keywords)
                jobs = await source.fetch_recent(keywords, self._location, window_seconds=window_seconds)
            except SourceUnavailableError as e:
                logger.warning("%s search '%s' failed: %s", source.name, keywords, e)
                if e.blocked:
                    if turn:
                        self._next_search[source.name] = index
                    elif not isinstance(e, CircuitOpenError):
                        self._next_search[source.name] = (index + 1) % len(self._searches)
                    break
                continue
            terms = excluded_terms(keywords)
            kept = [job for job in jobs if not is_excluded(job.title, terms)]
            if len(kept) < len(jobs):
                logger.info("Search '%s': %d job(s) dropped by a NOT term", keywords, len(jobs) - len(kept))
            answered.append((keywords, kept))
        return answered

    async def _assess(self, jobs: list[Job], now: datetime) -> _Batch:
        """Scores each job and keeps the ones scored MIN_SCORE or more, best first, each with its tailored resume.

        Low-scored, unwanted-workplace (BR-001) and closed jobs are dropped and marked as seen: they never go out.
        A job without a score (job page or LLM down) is pending: neither sent nor marked, so the next run scores it.
        A job gives up after _MAX_JOB_FAILURES only when its page keeps failing without a block or its score reply
        keeps coming as invalid JSON (BR-002), so it cannot fill every digest. The LLM down never counts.
        """
        scores: dict[str, Assessment] = {}
        tailored: dict[str, TailoredFile] = {}
        closed: set[str] = set()
        unwanted: set[str] = set()
        pending = 0
        pages = _Pages()
        for job in jobs:
            self._heartbeat()  # a page, a score and a resume per job: the watchdog must not see a stall
            assessment = self._assessor.cached(job)
            details = None
            if assessment is None and job.source not in pages.blocked:
                details = await self._page(job, pages)
                if details is None:
                    if job.source not in pages.blocked and _given_up(job, self._page_failures, "Job page"):
                        closed.add(job.key)
                        continue
                elif details.closed:
                    closed.add(job.key)  # no score needed: it is dropped, so no quota spent
                    continue
                else:
                    try:
                        assessment = await self._assessor.assess(job, details)
                    except UnusableReplyError as e:
                        logger.warning("Score of %s: unusable reply: %s", job.key, e)
                        if _given_up(job, self._reply_failures, "Score"):
                            closed.add(job.key)
                            continue
            if assessment is None:
                pending += 1
                continue
            scores[job.key] = assessment
            if not self._workplaces.accepts(assessment.workplace, job.location):
                unwanted.add(job.key)
            elif assessment.score >= MIN_SCORE and self._tailor is not None:
                # The score came from the cache: the file built then, or the page to build one now.
                resume = self._tailor.cached(job) if details is None else None
                if resume is None and details is None:
                    details = await self._page(job, pages)  # scored without a file (/vagas, or the LLM was down)
                    if details is not None and details.closed:
                        closed.add(job.key)  # closed after its score: no resume either, so no quota spent
                        continue
                if resume is None and details is not None:
                    resume = await self._tailor.tailor(job, details, assessment)
                if resume is not None:
                    tailored[job.key] = resume
        low = {key for key, assessment in scores.items() if assessment.score < MIN_SCORE} - unwanted
        dropped = low | unwanted | closed
        if dropped:
            self._store.mark(dropped, now)
            await self._store.save()
            logger.info(
                "Dropped %d job(s) scored below %d, %d outside the wanted workplace and %d closed or given up",
                len(low),
                MIN_SCORE,
                len(unwanted),
                len(closed),
            )
        if pending:
            logger.warning("%d job(s) not scored yet: they wait for the next run", pending)
        kept = [job for job in jobs if job.key in scores and job.key not in dropped]
        kept.sort(key=lambda job: scores[job.key].score, reverse=True)
        return _Batch(kept, scores, tailored, pending)

    async def _page(self, job: Job, pages: _Pages) -> JobDetails | None:
        """The job page from the job's own source, spaced from that source's previous request in the run (a source
        whose pages come from its search makes none). None: unavailable, or a block of that source earlier in the
        run (it stops that source's pages for the run)."""
        if job.source in pages.blocked:
            return None
        source = self._sources[job.source]
        if job.source in pages.fetched and source.pages_need_requests:
            await asyncio.sleep(random.uniform(*self._job_page_spacing))  # noqa: S311
        pages.fetched.add(job.source)
        try:
            return await source.fetch_details(job)
        except SourceUnavailableError as e:
            logger.warning("Job page of %s unavailable: %s", job.key, e)
            if e.blocked:
                pages.blocked.add(job.source)
            return None

    async def _notify(self, jobs: list[Job], now: datetime) -> bool:
        """False: every channel is down, and the jobs left are not marked as seen."""
        batch = await self._assess(jobs, now)
        for group in batches(batch.jobs):
            message = job_message(group, batch.scores, batch.tailored)
            channel = await self._dispatcher.deliver(message)
            if channel is None:
                return False  # left unmarked on purpose: the next cycle tries these jobs again
            self._store.mark(message.keys, now)
            await self._store.save()
            logger.info("Notified %d job(s) via %s", len(group), channel)
        return True

    async def _track_source_health(self, name: Source, now: datetime, *, all_failed: bool) -> None:
        """For a source the cycle read: an alert once per outage, after SOURCE_DOWN_ALERT_AFTER of failures."""
        if not all_failed:
            if self._failing_since.pop(name, None) is not None:
                logger.info("Job source %s recovered", name)
            self._down_alert_sent.discard(name)
            return
        since = self._failing_since.setdefault(name, now)
        if name not in self._down_alert_sent and now - since >= SOURCE_DOWN_ALERT_AFTER:
            if await self._alerts.deliver(source_down_message(since, name, self._service)) is not None:
                self._down_alert_sent.add(name)
