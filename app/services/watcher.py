import asyncio
import contextlib
import itertools
import logging
import random
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.errors import AppError, ErrorKind
from app.schemas.job import Assessment, Job, JobDetails, PendingCause, Source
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
# Jobs a digest left without a score (blocked source, LLM down) do not wait 6 hours: a digest of their sources only
# runs after this long, at most this many times until the next whole one. Each may spend up to 50 LLM scores.
DIGEST_RETRY_AFTER = timedelta(hours=1)
MAX_DIGEST_RETRIES = 3
# A digest scores the unseen jobs 10 at a time and goes on until one scores MIN_SCORE or more (the ones below
# are marked as seen, so each round moves forward). At most this many rounds: each one spends up to 10 LLM
# scores and 10 job pages on LinkedIn.
MAX_DIGEST_ROUNDS = 5
# /vagas on Telegram: this many jobs of any date, each with its score, whatever the score.
LIST_SIZE = 20
# A job whose page is broken (another layout) this many times, or whose score reply is invalid JSON this many times, is
# given up: marked as seen, never sent.
_MAX_JOB_FAILURES = 3
# Bound for each failure count; past it they are forgotten (worst case a broken page gets 3 more tries).
_FAILURES_LIMIT = 1000
# A page that gives one of these may be fine: the refusal or the outage can be of the whole site. Its job is never given
# up, and two such pages in a row stop the pages of that source for the run.
_SITE_ERRORS = frozenset({ErrorKind.forbidden, ErrorKind.network, ErrorKind.server_error})
_SITE_ERRORS_TO_STOP = 2
# The first of them may be passing, or of the whole site: only from this one on does the job lose its place.
_SITE_ERRORS_TO_GO_LAST = 2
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
    # No score yet, or its page could not be read before sending: neither sent nor marked, a later run tries again.
    pending: tuple[Job, ...] = ()


@dataclass(frozen=True)
class DigestResult:
    sent: int  # jobs scored MIN_SCORE or more, delivered
    checked: int  # jobs not seen yet: the ones of its rounds, and the ones it could not try (source or LLM down)
    pending: int  # of those, the ones that wait for a later run
    complete: bool = True  # every source answered and none is in `waiting`; False leaves its sources due (BR-013)
    silent: frozenset[Source] = frozenset()  # sources that answered no search
    waiting: frozenset[Source] = frozenset()  # sources of the pending jobs worth a digest before the next whole one


@dataclass
class _Pages:
    """The job pages of one run, per source: spaced from the same source's previous one, and none after it stops
    answering (a LinkedIn block does not hold the other sources' pages)."""

    fetched: Counter[Source] = field(default_factory=Counter)
    site_errors: Counter[Source] = field(default_factory=Counter)  # in a row
    stopped: dict[Source, PendingCause] = field(default_factory=dict)  # no more pages in this run, and why


@dataclass(frozen=True)
class ListResult:
    shown: int  # jobs listed in the message
    scored: int  # of those, the ones with a score (the others: job page or LLM down)


def _log_pending(pending: Sequence[tuple[Job, PendingCause]]) -> None:
    keys: dict[PendingCause, list[str]] = {}
    for job, cause in pending:
        keys.setdefault(cause, []).append(job.key)
    for cause, waiting in keys.items():
        # The cause first: the daily report groups the lines by the first argument.
        logger.warning("%s: %d job(s) wait for the next run: %s", cause, len(waiting), ",".join(waiting))


def _position(error: AppError, position: str) -> str:
    """Where in the read the error came, to follow it in the log; none for an open breaker: nothing was asked."""
    return "" if error.kind is ErrorKind.circuit_open else f" ({position})"


def _page_cause(error: AppError) -> PendingCause:
    return PendingCause.page_blocked if error.blocked else PendingCause.page_unavailable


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
        self._site_errors: dict[str, int] = {}  # job key -> _SITE_ERRORS of its page, the last one to fail at the end
        self._failing_since: dict[Source, datetime] = {}
        self._down_alert_sent: set[Source] = set()
        self._next_search: dict[Source, int] = {}  # where each source's next read starts (BR-024)
        self._lock = asyncio.Lock()
        self.last_cycle_at: datetime | None = None
        # Due at boot: run() takes the digest before the first cycle, so what is already posted goes out at once.
        self._next_digest = clock()
        self._catch_up: dict[Source, datetime] = {}  # sources the digest could not finish -> when to go back to them
        self._digest_retries: Counter[Source] = Counter()  # for pending jobs, since the last whole digest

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
        if (not new or await self._notify(self._failing_last(new.values()), now)) and answered_ids:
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
        """Every DIGEST_EVERY: the digest of every source; when it fails, it stays due and the next loop tries again.
        Between two of them, only the sources it could not finish (BR-013): one that did not answer is due on every
        loop until it does, so an outage's catch-up does not wait 6 hours; one with pending jobs, after
        DIGEST_RETRY_AFTER."""
        now = self._clock()
        if now >= self._next_digest:
            result = await self._digest(now)
            if result is None:
                return
            self._next_digest = now + DIGEST_EVERY
            self._catch_up.clear()
            self._digest_retries.clear()
        else:
            due = {source for source, at in self._catch_up.items() if at <= now}
            result = await self._digest(now, due) if due else None
            if result is None:
                return
            for source in due:
                del self._catch_up[source]
        if result.complete:
            return
        # Memory only: a restart runs the whole digest, and the seen-set keeps what was sent from going out again.
        retried = [source for source in result.waiting if self._digest_retries[source] < MAX_DIGEST_RETRIES]
        self._digest_retries.update(retried)
        self._catch_up |= dict.fromkeys(result.silent, now) | dict.fromkeys(retried, now + DIGEST_RETRY_AFTER)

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
            for job in self._failing_last(_interleaved(answered)):
                if len(listed) == LIST_SIZE:
                    break
                self._heartbeat()  # 20 job pages and scores can take long: the watchdog must not see a stall
                assessment = self._assessor.cached(job)
                if assessment is None:
                    page = None if job.source in pages.stopped else await self._page(job, pages)
                    if isinstance(page, JobDetails):  # any other: listed without a score
                        if page.closed:
                            closed.append(job.key)  # marked, so the next /vagas does not open its page again
                            continue
                        try:
                            assessment = await self._assessor.assess(job, page)
                        except AppError as e:
                            if e.kind is not ErrorKind.unusable_reply:
                                raise
                            # Listed without a score, and not counted.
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

    async def _digest(self, now: datetime, only: Collection[Source] | None = None) -> DigestResult | None:
        """Scores the jobs of the last 7 days not seen yet, MAX_PER_MESSAGE at a time, until a round has one scored
        MIN_SCORE or more, and sends that round's in one message. A source that stops giving job pages is out of the
        next rounds, which go on with the others; the LLM down leaves no job to try. Nothing from MIN_SCORE up after
        MAX_DIGEST_ROUNDS: no message. `only`: just these sources. None: every source or every channel is down."""
        answered, silent = await self._read_every_source(DIGEST_WINDOW_SECONDS, only)
        if not answered:
            return None
        unseen = self._failing_last(job for job in _interleaved(answered) if not self._store.is_seen(job.key))
        queue = unseen
        pages = _Pages()
        batch = _Batch([])
        checked = scored = 0
        pending: tuple[Job, ...] = ()
        for _ in range(MAX_DIGEST_ROUNDS):
            group = [job for job in queue if self._can_try(job, pages)][:MAX_PER_MESSAGE]
            if not group:
                break
            taken = {job.key for job in group}
            queue = [job for job in queue if job.key not in taken]
            batch = await self._assess(group, now, pages)
            checked += len(group)
            scored += len(batch.scores)
            pending += batch.pending
            if batch.jobs:
                break
        untried = tuple(job for job in queue if not self._can_try(job, pages))
        _log_pending([(job, self._held_by(job, pages)) for job in untried])
        checked += len(untried)
        pending += untried
        if batch.jobs:
            message = job_message(batch.jobs, batch.scores, batch.tailored)
            if await self._dispatcher.deliver(message) is None:
                return None  # left unmarked: the jobs go out in a later run
            self._store.mark(message.keys, now)
            await self._store.save()
        logger.info(
            "Digest done: %d job(s) sent, %d looked at, %d scored and %d pending of %d not seen yet",
            len(batch.jobs),
            checked,
            scored,
            len(pending),
            len(unseen),
        )
        # A page that keeps failing waits for the next whole digest: alone, it would have its source read all day.
        waiting = frozenset(
            job.source for job in pending if self._site_errors.get(job.key, 0) < _SITE_ERRORS_TO_GO_LAST
        )
        complete = not silent and not waiting
        return DigestResult(len(batch.jobs), checked, len(pending), complete, silent, waiting)

    def _failing_last(self, jobs: Iterable[Job]) -> list[Job]:
        """The same turns for each source, but a job whose page keeps failing by what may be the whole site
        (_SITE_ERRORS) goes after the others of its source: a page that always fails would otherwise take the first
        places on every run. It is never given up: it leaves when it is too old for the digest."""
        listed = list(jobs)
        failing = [key for key, times in self._site_errors.items() if times >= _SITE_ERRORS_TO_GO_LAST]
        place = {key: n for n, key in enumerate(failing, start=1)}
        by_source: dict[Source, list[Job]] = {}
        for job in sorted(listed, key=lambda job: place.get(job.key, 0)):
            by_source.setdefault(job.source, []).append(job)
        turns = {source: iter(own) for source, own in by_source.items()}
        return [next(turns[job.source]) for job in listed]

    def _needs_page(self, job: Job) -> bool:
        """To score the job, or to build the resume of one scored without it (/vagas, or the LLM was down): that one
        may have closed since."""
        assessment = self._assessor.cached(job)
        if assessment is None:
            return True
        return (
            self._tailor is not None
            and assessment.score >= MIN_SCORE
            and self._workplaces.accepts(assessment.workplace, job.location)
            and self._tailor.cached(job) is None
        )

    def _can_try(self, job: Job, pages: _Pages) -> bool:
        """False: its source stopped giving pages in this run or the LLM is down: no page is worth opening."""
        if job.source in pages.stopped:
            return not self._needs_page(job)
        return self._assessor.cached(job) is not None or self._assessor.available()

    def _held_by(self, job: Job, pages: _Pages) -> PendingCause:
        """Why `_can_try` is False, or why the AI gave no score."""
        return pages.stopped.get(job.source) or self._assessor.failure()

    async def _read_every_source(
        self, window_seconds: int | None, only: Collection[Source] | None = None
    ) -> tuple[list[list[Job]], frozenset[Source]]:
        """The jobs of each search that answered, from every source or just the ones in `only` (digest, /vagas), and
        the sources that answered none."""
        answered: list[list[Job]] = []
        silent: set[Source] = set()
        for source, searches in await self._read_sources(lambda *_: window_seconds, only):
            if not searches:
                silent.add(source.name)
            answered += [jobs for _, jobs in searches]
        return answered, frozenset(silent)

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

    async def _read_sources(
        self, window: _Window, only: Collection[Source] | None = None
    ) -> list[tuple[JobSource, list[tuple[str, list[Job]]]]]:
        """Every source (or the ones in `only`) at the same time: each waits on its own site, so a slow one does not
        hold the others. Within a source the searches stay one after another, spaced. Results come in the order of the
        sources.
        A bug in one read stops the others (TaskGroup): left running, they would overlap the next step's reads.
        Every read tells the source's health, not only the cycle's: a source the digest reads is not down (BR-020)."""
        now = self._clock()
        sources = [source for source in self._sources.values() if only is None or source.name in only]
        async with asyncio.TaskGroup() as group:
            reads = [group.create_task(self._read_searches(source, window)) for source in sources]
        results = [(source, read.result()) for source, read in zip(sources, reads, strict=True)]
        for source, answered in results:
            await self._track_source_health(source.name, now, all_failed=not answered)
        return results

    async def _read_searches(self, source: JobSource, window: _Window) -> list[tuple[str, list[Job]]]:
        """Each search that `source` answered, with its jobs. A failed search is logged and left out.

        A block stops this source's read: its other searches would only fail too, one warning each. The next read
        starts at the search it cut. Blocked at the very first one, it starts at the following one: a search too big
        for the site would hold the others forever. An open breaker there takes no turn: nothing was asked.
        """
        answered: list[tuple[str, list[Job]]] = []
        first = self._first_search(source.name)
        sent_before = source.requests
        for turn in range(len(self._searches)):
            index = (first + turn) % len(self._searches)
            keywords = self._searches[index]
            if turn:
                await asyncio.sleep(random.uniform(*self._search_spacing))  # noqa: S311
            try:
                window_seconds = window(source.name, keywords)
                jobs = await source.fetch_recent(keywords, self._location, window_seconds=window_seconds)
            except AppError as e:
                if e.service != source.name:
                    raise
                position = _position(e, f"request {source.requests - sent_before} of this read")
                # The error itself, not its text: the daily report counts by its id.
                logger.warning("%s search '%s' failed: %s%s", source.name, keywords, e, position)
                if e.blocked:
                    if turn:
                        self._next_search[source.name] = index
                    elif e.kind is not ErrorKind.circuit_open:
                        self._next_search[source.name] = (index + 1) % len(self._searches)
                    break
                continue
            terms = excluded_terms(keywords)
            kept = [job for job in jobs if not is_excluded(job.title, terms)]
            if len(kept) < len(jobs):
                logger.info("Search '%s': %d job(s) dropped by a NOT term", keywords, len(jobs) - len(kept))
            answered.append((keywords, kept))
        return answered

    async def _assess(self, jobs: list[Job], now: datetime, pages: _Pages) -> _Batch:
        """Scores each job and keeps the ones scored MIN_SCORE or more, best first, each with its tailored resume.

        Low-scored, unwanted-workplace (BR-001) and closed jobs are dropped and marked as seen: they never go out.
        A job without a score (job page or LLM down) is pending: neither sent nor marked, so the next run tries again.
        So is a scored one whose page, needed for its resume, cannot be read: nothing tells if it is still open.
        With the LLM known to be down, its page is not even opened.
        A job gives up after _MAX_JOB_FAILURES only when its page is broken (neither a block nor one of _SITE_ERRORS) or
        its score reply keeps coming as invalid JSON (BR-002), so it cannot fill every digest. The LLM down does not.
        """
        scores: dict[str, Assessment] = {}
        tailored: dict[str, TailoredFile] = {}
        closed: set[str] = set()
        unwanted: set[str] = set()
        pending: list[tuple[Job, PendingCause]] = []
        for job in jobs:
            self._heartbeat()  # a page, a score and a resume per job: the watchdog must not see a stall
            assessment = self._assessor.cached(job)
            details = None
            cause: PendingCause | None = None
            needs_page = self._needs_page(job)
            if needs_page and self._can_try(job, pages):
                page = await self._page(job, pages)
                if isinstance(page, AppError):
                    broken = not page.blocked and page.kind not in _SITE_ERRORS
                    if broken and _given_up(job, self._page_failures, "Job page"):
                        closed.add(job.key)
                        continue
                    cause = _page_cause(page)
                elif page.closed:
                    closed.add(job.key)  # no score nor resume needed: it is dropped, so no quota spent
                    continue
                else:
                    details = page
                if details is not None and assessment is None:
                    try:
                        assessment = await self._assessor.assess(job, details)
                    except AppError as e:
                        if e.kind is not ErrorKind.unusable_reply:
                            raise
                        logger.warning("Score of %s: unusable reply: %s", job.key, e)
                        if _given_up(job, self._reply_failures, "Score"):
                            closed.add(job.key)
                            continue
                        cause = PendingCause.ai_unusable
            if assessment is None or (needs_page and details is None):
                pending.append((job, cause or self._held_by(job, pages)))
                continue
            scores[job.key] = assessment
            if not self._workplaces.accepts(assessment.workplace, job.location):
                unwanted.add(job.key)
            elif assessment.score >= MIN_SCORE and self._tailor is not None:
                # No page: the score and the file both came from the cache.
                resume = (
                    self._tailor.cached(job) if details is None else await self._tailor.tailor(job, details, assessment)
                )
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
        _log_pending(pending)
        kept = [job for job in jobs if job.key in scores and job.key not in dropped]
        kept.sort(key=lambda job: scores[job.key].score, reverse=True)
        return _Batch(kept, scores, tailored, tuple(job for job, _ in pending))

    async def _page(self, job: Job, pages: _Pages) -> JobDetails | AppError:
        """The job page from the job's own source, spaced from that source's previous request in the run (a source
        whose pages come from its search makes none), or why it could not be read. A block stops that source's pages
        for the run; a 403, no answer or a 5xx may be of this page only, so it takes two in a row."""
        source = self._sources[job.source]
        if job.source in pages.fetched and source.pages_need_requests:
            await asyncio.sleep(random.uniform(*self._job_page_spacing))  # noqa: S311
        pages.fetched[job.source] += 1
        try:
            details = await source.fetch_details(job)
        except AppError as e:
            if e.service != job.source:
                raise
            position = _position(e, f"page {pages.fetched[job.source]} of this run")
            logger.warning("Job page of %s unavailable: %s%s", job.key, e, position)
            if e.kind in _SITE_ERRORS:
                pages.site_errors[job.source] += 1
                times = self._site_errors.pop(job.key, 0) + 1
                if len(self._site_errors) >= _FAILURES_LIMIT:
                    self._site_errors.clear()
                self._site_errors[job.key] = times
                stop = pages.site_errors[job.source] >= _SITE_ERRORS_TO_STOP
            else:
                pages.site_errors[job.source] = 0
                stop = e.blocked
            if stop:
                pages.stopped[job.source] = _page_cause(e)
            return e
        pages.site_errors[job.source] = 0
        self._site_errors.pop(job.key, None)
        return details

    async def _notify(self, jobs: list[Job], now: datetime) -> bool:
        """False: every channel is down, and the jobs left are not marked as seen."""
        batch = await self._assess(jobs, now, _Pages())
        for group in batches(batch.jobs):
            message = job_message(group, batch.scores, batch.tailored)
            if await self._dispatcher.deliver(message) is None:
                return False  # left unmarked on purpose: the next cycle tries these jobs again
            self._store.mark(message.keys, now)
            await self._store.save()
        return True

    async def _track_source_health(self, name: Source, now: datetime, *, all_failed: bool) -> None:
        """For a source just read: an alert once per outage, after SOURCE_DOWN_ALERT_AFTER of failures."""
        if not all_failed:
            if self._failing_since.pop(name, None) is not None:
                logger.info("Job source %s recovered", name)
            self._down_alert_sent.discard(name)
            return
        since = self._failing_since.setdefault(name, now)
        if name not in self._down_alert_sent and now - since >= SOURCE_DOWN_ALERT_AFTER:
            logger.warning("Job source %s down since %s: sending the alert", name, since.isoformat(timespec="minutes"))
            if await self._alerts.deliver(source_down_message(since, name, self._service)) is not None:
                self._down_alert_sent.add(name)
