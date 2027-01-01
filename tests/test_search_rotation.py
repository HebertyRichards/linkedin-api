"""BR-024: a source that blocks midway must not leave the last searches of JOB_KEYWORDS unread, and a search back
from a block catches up on what was posted meanwhile."""

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.channels.base import Message
from app.errors import AppError, ErrorKind, SourceUnavailableError
from app.schemas.job import Job
from app.services.dispatcher import Dispatcher
from app.sources.workable import WorkableSource
from app.state.seen_store import SeenStore
from tests.helpers import Clock, FakeAssessor, FakeNotifier, FakeSource, assessment, job, make_watcher
from tests.test_workable_source import answer, item

BLOCKED = SourceUnavailableError("blocked (429)", blocked=True)
HOUR = 3600


class _Board(FakeSource):
    """A site with jobs and their posting time: answers the ones inside the window, or fails the searches in
    `down`. `asked` keeps each search and its window."""

    def __init__(self, clock: Clock) -> None:
        super().__init__([[]])
        self._clock = clock
        self.posted: list[tuple[Job, datetime]] = []
        self.down: dict[str, SourceUnavailableError] = {}
        self.asked: list[tuple[str, int | None]] = []

    async def fetch_recent(self, keywords: str, location: str, *, window_seconds: int | None) -> list[Job]:
        self.asked.append((keywords, window_seconds))
        if keywords in self.down:
            raise self.down[keywords]
        assert window_seconds is not None
        since = self._clock.now - timedelta(seconds=window_seconds)
        return [posted for posted, at in self.posted if at >= since]

    def searches(self) -> list[str]:
        """The searches asked since the last call, in order."""
        asked = [keywords for keywords, _ in self.asked]
        self.asked.clear()
        return asked


class _Workable:
    """The real Workable source on a fake site that takes `budget` requests per cycle and answers 429 after that."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, clock: Clock, *, budget: int, retry_after: str = "") -> None:
        self.clock = clock
        self.budget = budget
        self.headers = {"Retry-After": retry_after} if retry_after else {}
        self.requests: list[tuple[str, int]] = []
        # Only the breaker's clock: the event loop keeps the real one.
        breaker_time = SimpleNamespace(monotonic=lambda: clock.now.timestamp())
        monkeypatch.setattr("app.utils.circuit_breaker.time", breaker_time)

    def handler(self, request: httpx.Request) -> httpx.Response:
        term = request.url.params["query"]
        status = 200 if len(self.requests) < self.budget else 429
        self.requests.append((term, status))
        created = self.clock.now.isoformat()
        body = answer(item(f"job{term}000", created=created))
        return httpx.Response(status, json=body, headers=self.headers)

    def cycle_requests(self) -> list[tuple[str, int]]:
        requests, self.requests = self.requests, []
        return requests


async def test_every_search_is_read_within_3_cycles_when_the_source_blocks_the_6th_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    site = _Workable(monkeypatch, clock, budget=5)
    store = SeenStore(None)
    email = FakeNotifier("email")
    searches = ["a1 OR a2 OR a3 OR a4", "b1 OR b2 OR b3 OR b4", "c1 OR c2 OR c3 OR c4"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(site.handler)) as client:
        workable = WorkableSource(client, term_delay=0, clock=clock)
        watcher = make_watcher(None, [email], sources=[workable], store=store, clock=clock, searches=searches)
        for _ in range(3):
            await watcher.cycle()
            statuses = [status for _, status in site.cycle_requests()]
            assert statuses == [200] * 5 + [429]  # it stops at the block: nothing is asked after it
            clock.advance(minutes=30)

    assert [store.has_baseline(f"workable|{search}|brazil".lower()) for search in searches] == [True, True, True]
    assert email.sent == []  # each one was the search's first read: baseline (BR-004)


async def test_an_open_breaker_does_not_take_the_turn_of_the_search_left_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    site = _Workable(monkeypatch, clock, budget=1, retry_after=str(HOUR))
    async with httpx.AsyncClient(transport=httpx.MockTransport(site.handler)) as client:
        workable = WorkableSource(client, term_delay=0, clock=clock)
        watcher = make_watcher(None, [FakeNotifier("email")], sources=[workable], clock=clock, searches=["a", "b", "c"])
        await watcher.cycle()
        assert site.cycle_requests() == [("a", 200), ("b", 429)]

        clock.advance(minutes=30)
        await watcher.cycle()
        assert site.cycle_requests() == []  # breaker open for an hour: nothing asked

        clock.advance(minutes=31)
        await watcher.cycle()
        assert site.cycle_requests()[0] == ("b", 200)


async def test_a_search_that_is_always_blocked_does_not_starve_the_others() -> None:
    clock = Clock()
    board = _Board(clock)
    board.down = {"a": BLOCKED}
    watcher = make_watcher(board, [FakeNotifier("email")], clock=clock, searches=["a", "b", "c"])

    await watcher.cycle()
    assert board.searches() == ["a"]
    await watcher.cycle()
    assert board.searches() == ["b", "c", "a"]


async def test_a_failure_that_is_not_a_block_keeps_the_order() -> None:
    clock = Clock()
    board = _Board(clock)
    board.down = {"a": SourceUnavailableError("status 500")}
    watcher = make_watcher(board, [FakeNotifier("email")], clock=clock, searches=["a", "b"])

    for _ in range(2):
        await watcher.cycle()
        assert board.searches() == ["a", "b"]


async def test_a_search_back_after_3_hours_brings_the_job_posted_2_hours_ago_once() -> None:
    clock = Clock()
    board = _Board(clock)
    email = FakeNotifier("email")
    alerts = Dispatcher([FakeNotifier("email")])  # the source-down alert goes apart from the jobs
    watcher = make_watcher(board, [email], clock=clock, alerts=alerts)
    await watcher.cycle()  # baseline

    board.down = {"python": BLOCKED}
    board.posted = [(job(1), clock.now + timedelta(hours=1))]
    for _ in range(5):
        clock.advance(minutes=30)
        await watcher.cycle()
    assert email.sent == []

    board.down = {}
    clock.advance(minutes=30)
    await watcher.cycle()
    assert [message.keys for message in email.sent] == [(job(1).key,)]

    clock.advance(minutes=30)
    await watcher.cycle()
    assert len(email.sent) == 1


@pytest.mark.parametrize(
    ("minutes", "window"),
    [
        (30, HOUR),  # the usual cycle: the last hour
        (90, 2 * HOUR),  # since the last read, plus 30 min for a job that takes long to reach the search
        (3 * 24 * 60, 24 * HOUR),
    ],
)
async def test_the_window_goes_back_to_the_last_read_up_to_a_day(minutes: int, window: int) -> None:
    clock = Clock()
    board = _Board(clock)
    watcher = make_watcher(board, [FakeNotifier("email")], clock=clock)

    await watcher.cycle()
    clock.advance(minutes=minutes)
    await watcher.cycle()

    assert board.asked == [("python", HOUR), ("python", window)]


async def test_a_digest_is_not_a_read_of_the_cycle() -> None:
    # The digest may stop with jobs still unscored: counting it would shorten the window over them.
    clock = Clock()
    board = _Board(clock)
    watcher = make_watcher(board, [FakeNotifier("email")], clock=clock)
    await watcher.cycle()

    clock.advance(minutes=180)
    await watcher.digest_now()
    await watcher.cycle()

    assert board.asked[-1] == ("python", 3 * HOUR + 1800)


async def test_the_last_read_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "seen.json"
    clock = Clock()
    board = _Board(clock)
    email = FakeNotifier("email")
    await make_watcher(board, [email], store=SeenStore(path), clock=clock).cycle()
    board.posted = [(job(1), clock.now + timedelta(hours=1))]

    clock.advance(minutes=180)
    restarted = SeenStore(path)
    restarted.load()
    await make_watcher(board, [email], store=restarted, clock=clock).cycle()

    assert [message.keys for message in email.sent] == [(job(1).key,)]


async def test_after_a_restart_the_search_unread_for_longest_goes_first(tmp_path: Path) -> None:
    path = tmp_path / "seen.json"
    clock = Clock()
    board = _Board(clock)
    board.down = {"c": BLOCKED}
    searches = ["a", "b", "c"]
    email = FakeNotifier("email")
    await make_watcher(board, [email], store=SeenStore(path), clock=clock, searches=searches).cycle()
    assert board.searches() == ["a", "b", "c"]

    restarted = SeenStore(path)
    restarted.load()
    await make_watcher(board, [email], store=restarted, clock=clock, searches=searches).cycle()

    assert board.searches()[0] == "c"


async def test_a_state_file_from_before_the_last_read_keeps_its_jobs_and_baselines(tmp_path: Path) -> None:
    path = tmp_path / "seen.json"
    clock = Clock()
    old = {"version": 1, "searches": ["linkedin|python|brazil"], "seen": {job(1).key: "2026-10-20"}}
    path.write_text(json.dumps(old), encoding="utf-8")
    store = SeenStore(path)
    store.load()
    board = _Board(clock)
    board.posted = [(job(1), clock.now), (job(2), clock.now)]
    email = FakeNotifier("email")

    await make_watcher(board, [email], store=store, clock=clock).cycle()

    assert board.asked == [("python", HOUR)]
    assert [message.keys for message in email.sent] == [(job(2).key,)]


class _Killed(FakeNotifier):
    """The process dies while the message is being sent."""

    async def send(self, message: Message) -> None:
        raise asyncio.CancelledError


async def test_a_worker_killed_before_the_delivery_reads_the_same_jobs_again(tmp_path: Path) -> None:
    path = tmp_path / "seen.json"
    clock = Clock()
    board = _Board(clock)
    await make_watcher(board, [FakeNotifier("email")], store=SeenStore(path), clock=clock).cycle()

    # job 2 scores low: it is dropped and the state saved before job 1 is sent.
    board.posted = [(job(1), clock.now + timedelta(hours=1)), (job(2), clock.now + timedelta(hours=1))]
    clock.advance(minutes=180)
    store = SeenStore(path)
    store.load()
    assessor = FakeAssessor({job(1).key: assessment(80), job(2).key: assessment(10)})
    with pytest.raises(asyncio.CancelledError):
        await make_watcher(board, [_Killed("email")], store=store, clock=clock, assessor=assessor).cycle()
    assert job(2).key in path.read_text(encoding="utf-8")

    email = FakeNotifier("email")
    restarted = SeenStore(path)
    restarted.load()
    await make_watcher(board, [email], store=restarted, clock=clock, assessor=assessor).cycle()
    assert [message.keys for message in email.sent] == [(job(1).key,)]


async def test_a_read_whose_jobs_reached_no_channel_does_not_count() -> None:
    clock = Clock()
    board = _Board(clock)
    email = FakeNotifier("email", fail_with=AppError("email", ErrorKind.network))
    watcher = make_watcher(board, [email], clock=clock)
    await watcher.cycle()

    board.posted = [(job(1), clock.now + timedelta(minutes=20))]
    for _ in range(5):  # every channel down for 2 and a half hours
        clock.advance(minutes=30)
        await watcher.cycle()
    email.fail_with = None
    clock.advance(minutes=30)
    await watcher.cycle()

    assert [message.keys for message in email.sent] == [(job(1).key,)]


async def test_a_cycle_with_many_jobs_beats_on_each_one() -> None:
    # A search back from a long block brings many jobs at once: without a beat per job the watchdog sees a stall.
    clock = Clock()
    board = _Board(clock)
    beats: list[int] = []
    watcher = make_watcher(board, [FakeNotifier("email")], clock=clock)
    watcher._heartbeat = lambda: beats.append(1)
    await watcher.cycle()
    assert beats == []

    board.posted = [(job(n), clock.now) for n in range(1, 13)]
    await watcher.cycle()
    assert len(beats) == 12
