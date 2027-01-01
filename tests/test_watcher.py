import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.errors import AppError, ErrorKind, from_status
from app.schemas.job import Assessment, Job, JobDetails, Source
from app.services.dispatcher import Dispatcher
from app.services.messages import RESUME_DOWN, job_message
from app.services.watcher import Watcher
from app.services.workplace import WorkplaceFilter
from app.state.seen_store import SeenStore
from app.utils.search_query import excluded_terms, is_excluded
from tests.helpers import (
    DETAILS,
    Clock,
    FakeAssessor,
    FakeNotifier,
    FakeSource,
    FakeTailor,
    assessment,
    job,
    make_watcher,
)


async def test_first_cycle_sends_nothing_then_each_job_goes_out_once() -> None:
    email = FakeNotifier("email")
    watcher = make_watcher(FakeSource([[job(1), job(2)], [job(1), job(2), job(3)], [job(1), job(2), job(3)]]), [email])

    await watcher.cycle()
    assert email.sent == []

    await watcher.cycle()
    await watcher.cycle()
    assert [message.keys for message in email.sent] == [(job(1).key,), (job(2).key,), (job(3).key,)]


async def _run(watcher: Watcher, clock: Clock, loops: int) -> None:
    """The steps of Watcher.run, in its order, `loops` times."""
    for _ in range(loops):
        await watcher.digest_if_due()
        await watcher.cycle()
        clock.advance(minutes=30)


def _keys(email: FakeNotifier) -> list[str]:
    return sorted(key for message in email.sent for key in message.keys)


async def test_jobs_the_boot_digest_did_not_reach_go_out_later() -> None:
    """The digest stops at its first round with a job scored 50+; the first read must not hide the others (BR-004)."""
    email, clock = FakeNotifier("email"), Clock()
    jobs = [job(n) for n in range(1, 16)]
    watcher = make_watcher(FakeSource([jobs]), [email], clock=clock)

    await _run(watcher, clock, 1)
    assert _keys(email) == [job(n).key for n in range(1, 11)]  # the digest's round; the first cycle sends nothing

    await _run(watcher, clock, 2)
    assert _keys(email) == [job(n).key for n in range(1, 16)]  # each one once


async def test_a_source_down_in_the_boot_digest_and_back_in_the_first_cycle_loses_no_job() -> None:
    email, clock = FakeNotifier("email"), Clock()
    source = FakeSource([from_status("linkedin", 500), [job(1), job(2)]])

    await _run(make_watcher(source, [email], clock=clock), clock, 2)

    assert _keys(email) == [job(1).key, job(2).key]


async def test_a_job_left_without_a_score_at_boot_goes_out_when_the_ai_is_back() -> None:
    email, clock = FakeNotifier("email"), Clock()
    scores: dict[str, Assessment] = {}
    watcher = make_watcher(FakeSource([[job(1)]]), [email], clock=clock, assessor=FakeAssessor(scores))

    await _run(watcher, clock, 1)
    scores[job(1).key] = assessment(80)
    await _run(watcher, clock, 1)

    assert _keys(email) == [job(1).key]


async def test_a_job_no_channel_took_at_boot_goes_out_when_one_is_back() -> None:
    email, clock = FakeNotifier("email", fail_with=AppError("email", ErrorKind.network)), Clock()
    watcher = make_watcher(FakeSource([[job(1)]]), [email], clock=clock)

    await _run(watcher, clock, 1)
    email.fail_with = None
    await _run(watcher, clock, 1)

    assert _keys(email) == [job(1).key]


async def test_fallback_channel_delivers_when_the_primary_fails() -> None:
    whatsapp = FakeNotifier("whatsapp", fail_with=AppError("whatsapp", ErrorKind.not_connected))
    email = FakeNotifier("email")
    watcher = make_watcher(FakeSource([[], [job(1)], [job(1)]]), [whatsapp, email])

    await watcher.cycle()
    await watcher.cycle()
    await watcher.cycle()

    assert [message.keys for message in email.sent] == [(job(1).key,)]


async def test_unexpected_error_in_the_primary_still_reaches_the_fallback() -> None:
    whatsapp = FakeNotifier("whatsapp", fail_with=AttributeError("'list' object has no attribute 'get'"))
    email = FakeNotifier("email")
    watcher = make_watcher(FakeSource([[], [job(1)]]), [whatsapp, email])

    await watcher.cycle()
    await watcher.cycle()

    assert [message.keys for message in email.sent] == [(job(1).key,)]


async def test_email_gets_a_copy_of_what_the_primary_delivered() -> None:
    telegram, email = FakeNotifier("telegram"), FakeNotifier("email")
    message = job_message([job(1)], {})

    assert await Dispatcher([telegram, email], copy="email").deliver(message) == "telegram"

    assert telegram.sent == email.sent == [message]


async def test_email_as_fallback_is_not_sent_twice() -> None:
    telegram = FakeNotifier("telegram", fail_with=AppError("telegram", ErrorKind.network))
    email = FakeNotifier("email")
    message = job_message([job(1)], {})

    assert await Dispatcher([telegram, email], copy="email").deliver(message) == "email"

    assert email.sent == [message]


async def test_a_failed_copy_keeps_the_message_delivered() -> None:
    telegram = FakeNotifier("telegram")
    email = FakeNotifier("email", fail_with=AppError("email", ErrorKind.rate_limited))

    assert await Dispatcher([telegram, email], copy="email").deliver(job_message([job(1)], {})) == "telegram"


async def test_email_as_primary_leaves_the_other_channels_as_fallback_only() -> None:
    email, telegram = FakeNotifier("email"), FakeNotifier("telegram")

    await Dispatcher([email, telegram], copy="email").deliver(job_message([job(1)], {}))

    assert telegram.sent == []


async def test_a_command_reply_gets_no_copy() -> None:
    telegram, email = FakeNotifier("telegram"), FakeNotifier("email")

    await Dispatcher([telegram, email], copy="email").deliver(job_message([job(1)], {}), copy=False)

    assert email.sent == []


async def test_each_cycle_logs_a_summary(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    watcher = make_watcher(FakeSource([[], [job(1)]]), [FakeNotifier("email")])

    await watcher.cycle()
    await watcher.cycle()

    assert "Cycle done: 1 of 1 search(es) answered, 1 new job(s)" in caplog.text
    assert "Cycle done: 1 of 1 search(es) answered, 0 new job(s)" not in caplog.text


async def test_a_block_stops_the_read_with_one_warning(caplog: pytest.LogCaptureFixture) -> None:
    source = FakeSource([from_status("linkedin", 429)])
    watcher = make_watcher(source, [FakeNotifier("email")], searches=["python", "node", "react"])

    await watcher.cycle()

    assert source.calls == 1
    assert caplog.text.count("failed: linkedin.rate_limited") == 1


@pytest.mark.parametrize("read", ["search", "page"])
async def test_an_error_of_another_service_is_a_bug_and_goes_on(read: str) -> None:
    bug = AppError("email", ErrorKind.network)
    source = FakeSource([bug]) if read == "search" else FakeSource([[job(1)]], details=bug)

    with pytest.raises((AppError, ExceptionGroup)) as raised:
        await make_watcher(source, [FakeNotifier("email")]).digest_now()

    assert raised.value is bug or (isinstance(raised.value, ExceptionGroup) and raised.value.exceptions == (bug,))


async def test_job_stays_pending_when_every_channel_fails(caplog: pytest.LogCaptureFixture) -> None:
    email = FakeNotifier("email", fail_with=AppError("email", ErrorKind.circuit_open))
    watcher = make_watcher(FakeSource([[], [job(1)]]), [email])

    await watcher.cycle()
    await watcher.cycle()
    assert "NOTIFY_FAILED" in caplog.text

    email.fail_with = None
    await watcher.cycle()
    assert [message.keys for message in email.sent] == [(job(1).key,)]


async def test_many_new_jobs_are_grouped() -> None:
    email = FakeNotifier("email")
    watcher = make_watcher(FakeSource([[], [job(n) for n in range(12)]]), [email])

    await watcher.cycle()
    await watcher.cycle()

    assert [len(message.keys) for message in email.sent] == [10, 2]


async def test_source_down_alert_goes_out_once() -> None:
    email = FakeNotifier("email")
    clock = Clock()
    watcher = make_watcher(FakeSource([from_status("linkedin", 429)]), [email], clock=clock)

    for _ in range(12):
        await watcher.cycle()
        clock.advance(minutes=5)
    assert email.sent == []  # 55 minutes: a usual 429 clears before this

    for _ in range(3):
        await watcher.cycle()
        clock.advance(minutes=5)

    assert len(email.sent) == 1
    assert email.sent[0].keys == ()
    assert "12:00 UTC" in email.sent[0].text


@pytest.mark.parametrize("read", ["digest_now", "list_now"])
async def test_a_good_read_outside_the_cycle_restarts_the_clock_of_the_source_down_alert(read: str) -> None:
    """BR-020: the cycle alone finds the source blocked (issue #11), but the digest read it in the meantime."""
    email, clock = FakeNotifier("email"), Clock()
    blocked = AppError("linkedin", ErrorKind.circuit_open)
    source = FakeSource([*[blocked] * 6, [], blocked])
    watcher = make_watcher(source, [email], clock=clock)

    for _ in range(6):
        await watcher.cycle()
        clock.advance(minutes=5)
    await getattr(watcher, read)()  # 30 minutes in: the source answers
    for _ in range(12):
        await watcher.cycle()
        clock.advance(minutes=5)
    assert email.sent == []  # 85 minutes of failed cycles, but only 55 since the good read

    await watcher.cycle()
    assert len(email.sent) == 1 and "12:30 UTC" in email.sent[0].text


async def test_a_source_silent_in_the_digest_and_in_the_cycle_alerts_once() -> None:
    email, clock = FakeNotifier("email"), Clock()
    source = FakeSource([from_status("linkedin", 429)])
    watcher = make_watcher(source, [email], clock=clock)

    await watcher.digest_now()  # the outage starts here, not at the first cycle
    clock.advance(minutes=60)
    for _ in range(3):
        await watcher.digest_now()
        await watcher.cycle()
        clock.advance(minutes=30)

    assert len(email.sent) == 1 and "12:00 UTC" in email.sent[0].text


async def test_with_an_admin_the_source_down_alert_goes_only_there_and_waits_for_it() -> None:
    """BR-020: who gets the jobs does not get the technical alert, not even when the admin's email is down."""
    telegram = FakeNotifier("telegram")
    admin = FakeNotifier("email", fail_with=AppError("email", ErrorKind.network))
    clock = Clock()
    source = FakeSource([from_status("linkedin", 429)])
    watcher = make_watcher(source, [telegram], clock=clock, alerts=Dispatcher([admin]))

    await watcher.cycle()
    clock.advance(minutes=60)
    await watcher.cycle()
    assert admin.sent == telegram.sent == []

    admin.fail_with = None
    for _ in range(3):
        clock.advance(minutes=30)
        await watcher.cycle()

    assert [message.subject for message in admin.sent] == [
        "Alerta do alert-surprise: busca de vagas do LinkedIn falhando"
    ]
    assert telegram.sent == []


async def test_state_file_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "data" / "seen.json"
    email = FakeNotifier("email")
    first = SeenStore(path)
    watcher = make_watcher(FakeSource([[], [job(2)]]), [email], store=first)
    await watcher.cycle()
    await watcher.cycle()
    assert len(email.sent) == 1

    restarted = SeenStore(path)
    restarted.load()
    assert restarted.is_seen(job(2).key) and restarted.has_baseline("linkedin|python|brazil")
    await make_watcher(FakeSource([[job(2)]]), [email], store=restarted).cycle()

    assert len(email.sent) == 1
    assert "Python Developer" not in path.read_text(encoding="utf-8")


async def test_digest_runs_at_boot_and_scores_up_to_10_unseen_jobs_of_the_last_7_days() -> None:
    """BR-013: a deploy finds the jobs at once; the next digest comes 6 hours later."""
    email = FakeNotifier("email")
    clock = Clock()
    source = FakeSource([[job(n) for n in range(12)]])
    store = SeenStore(None)
    store.mark([job(0).key], datetime(2026, 10, 25, tzinfo=UTC))
    watcher = make_watcher(source, [email], store=store, clock=clock)

    await watcher.digest_if_due()  # just deployed

    assert source.windows == [7 * 24 * 3600]
    assert [message.keys for message in email.sent] == [tuple(job(n).key for n in range(1, 11))]
    assert store.is_seen(job(10).key)
    assert not store.is_seen(job(11).key)
    assert watcher.next_digest_at == clock.now + timedelta(hours=6)


async def test_digest_runs_every_six_hours_and_sends_only_what_is_still_unseen() -> None:
    email = FakeNotifier("email")
    clock = Clock()
    watcher = make_watcher(FakeSource([[job(1)], [job(1), job(2)]]), [email], clock=clock)

    clock.advance(minutes=360)
    await watcher.digest_if_due()
    clock.advance(minutes=359)
    await watcher.digest_if_due()
    assert len(email.sent) == 1

    clock.advance(minutes=1)
    await watcher.digest_if_due()
    assert [message.keys for message in email.sent] == [(job(1).key,), (job(2).key,)]


async def test_digest_stays_due_while_one_source_is_down() -> None:
    # The other source answering must not push LinkedIn's catch-up 6 hours away.
    email = FakeNotifier("email")
    clock = Clock()
    linkedin = FakeSource([from_status("linkedin", 429), [job(1)]])
    gupy = FakeSource([[gupy_job(2)]], name="gupy")
    watcher = make_watcher(None, [email], clock=clock, sources=[linkedin, gupy])

    clock.advance(minutes=360)
    await watcher.digest_if_due()
    assert [message.keys for message in email.sent] == [(gupy_job(2).key,)]

    await watcher.digest_if_due()  # LinkedIn is back on the next loop: due still, so it runs again
    assert [message.keys for message in email.sent] == [(gupy_job(2).key,), (job(1).key,)]
    assert watcher.next_digest_at == clock.now + timedelta(hours=6)


async def test_digest_stays_due_when_delivery_fails() -> None:
    email = FakeNotifier("email", fail_with=AppError("email", ErrorKind.circuit_open))
    clock = Clock()
    watcher = make_watcher(FakeSource([[job(1)]]), [email], clock=clock)

    clock.advance(minutes=360)
    await watcher.digest_if_due()
    email.fail_with = None
    await watcher.digest_if_due()

    assert [message.keys for message in email.sent] == [(job(1).key,)]


async def test_digest_with_nothing_from_50_up_sends_no_message() -> None:
    email = FakeNotifier("email")
    clock = Clock()
    store = SeenStore(None)
    source = FakeSource([[job(1), job(2)]])
    scores = {job(1).key: assessment(49), job(2).key: assessment(30)}
    watcher = make_watcher(source, [email], store=store, clock=clock, assessor=FakeAssessor(scores))

    clock.advance(minutes=360)
    await watcher.digest_if_due()
    clock.advance(minutes=360)
    await watcher.digest_if_due()

    assert email.sent == []
    assert store.is_seen(job(1).key) and store.is_seen(job(2).key)
    assert source.detail_calls == [job(1).key, job(2).key]  # scored once: marked, never scored again


async def test_digest_scores_10_more_until_one_job_scores_50_or_more() -> None:
    email = FakeNotifier("email")
    clock = Clock()
    store = SeenStore(None)
    source = FakeSource([[job(n) for n in range(25)]])
    scores = {job(n).key: assessment(30) for n in range(25)}
    scores[job(15).key] = assessment(80)
    watcher = make_watcher(source, [email], store=store, clock=clock, assessor=FakeAssessor(scores))

    clock.advance(minutes=360)
    await watcher.digest_if_due()

    assert [message.keys for message in email.sent] == [(job(15).key,)]
    assert len(source.detail_calls) == 20  # 2 rounds of 10: the third is never scored
    assert store.is_seen(job(0).key) and not store.is_seen(job(20).key)


async def test_digest_stops_after_5_rounds_without_a_job_from_50_up() -> None:
    email = FakeNotifier("email")
    clock = Clock()
    store = SeenStore(None)
    source = FakeSource([[job(n) for n in range(60)]])
    watcher = make_watcher(source, [email], store=store, clock=clock, assessor=FakeAssessor({}, default=assessment(30)))

    clock.advance(minutes=360)
    await watcher.digest_if_due()

    assert email.sent == []
    assert len(source.detail_calls) == 50
    assert not store.is_seen(job(55).key)


async def test_a_job_left_unscored_does_not_end_the_digest() -> None:
    source = FakeSource([[job(n) for n in range(25)]])
    scores = {job(n).key: assessment(30) for n in range(25) if n != 3}  # job 3: no answer for it, but the AI is up
    store = SeenStore(None)
    watcher = make_watcher(source, [FakeNotifier("email")], store=store, assessor=FakeAssessor(scores))

    result = await watcher.digest_now()

    assert result is not None and (result.sent, result.checked, result.pending) == (0, 25, 1)
    assert [n for n in range(25) if not store.is_seen(job(n).key)] == [3]


async def test_a_blocked_source_does_not_keep_the_digest_from_scoring_the_others() -> None:
    """BR-013, issue #13: LinkedIn blocks its first job page, and Gupy's 20 jobs are scored all the same."""
    linkedin = FakeSource([[job(n) for n in range(20)]], details=from_status("linkedin", 429))
    gupy = FakeSource([[gupy_job(n) for n in range(20)]], name="gupy")
    store = SeenStore(None)
    assessor = FakeAssessor({}, default=assessment(30))
    watcher = make_watcher(None, [FakeNotifier("email")], store=store, sources=[linkedin, gupy], assessor=assessor)

    result = await watcher.digest_now()

    assert all(store.is_seen(gupy_job(n).key) for n in range(20))
    assert not any(store.is_seen(job(n).key) for n in range(20))
    assert len(linkedin.detail_calls) == 1
    assert result is not None and (result.checked, result.pending) == (40, 20)


@pytest.mark.parametrize("read", ["cycle", "digest_now"])
async def test_with_the_ai_down_no_job_page_is_opened_and_the_jobs_wait(read: str) -> None:
    store, email = SeenStore(None), FakeNotifier("email")
    store.add_baseline("linkedin|python|brazil")
    source = FakeSource([[job(1), job(2), job(3)]])
    assessor = FakeAssessor({}, default=assessment(80))
    assessor.down = True
    watcher = make_watcher(source, [email], store=store, assessor=assessor)

    result = await getattr(watcher, read)()
    assert source.detail_calls == [] and email.sent == [] and not store.is_seen(job(1).key)
    assert result is None or (result.checked, result.pending) == (3, 3)  # /resumo does not say "no new job"

    assessor.down = False
    await getattr(watcher, read)()
    assert _keys(email) == [job(1).key, job(2).key, job(3).key]


class _GoesDown(FakeAssessor):
    """Answers nothing, and is known to be down after 3 jobs, as the breaker of a model (3 failures)."""

    async def assess(self, job: Job, details: JobDetails) -> Assessment | None:
        self.down = len(self.calls) >= 2
        return await super().assess(job, details)


async def test_an_ai_that_goes_down_during_the_digest_stops_the_job_pages() -> None:
    source = FakeSource([[job(n) for n in range(30)]])

    result = await make_watcher(source, [FakeNotifier("email")], assessor=_GoesDown({})).digest_now()

    assert len(source.detail_calls) == 3
    assert result is not None and (result.checked, result.pending) == (30, 30)


async def test_a_job_scored_before_goes_out_even_with_the_ai_down() -> None:
    email = FakeNotifier("email")
    assessor = FakeAssessor({}, cache={job(12).key: assessment(80)})
    assessor.down = True

    await make_watcher(FakeSource([[job(n) for n in range(15)]]), [email], assessor=assessor).digest_now()

    assert _keys(email) == [job(12).key]


async def test_only_the_source_that_did_not_answer_is_read_again() -> None:
    email, clock = FakeNotifier("email"), Clock()
    linkedin = FakeSource([from_status("linkedin", 429)] * 3 + [[job(1)]])
    gupy = FakeSource([[]], name="gupy")
    watcher = make_watcher(None, [email], clock=clock, sources=[linkedin, gupy])
    next_digest = clock.now + timedelta(hours=6)

    for _ in range(6):
        await watcher.digest_if_due()
        clock.advance(minutes=30)

    assert gupy.calls == 1  # its 6-hour clock is its own
    assert linkedin.calls == 4  # until it answers, and no more after that
    assert _keys(email) == [job(1).key]
    assert watcher.next_digest_at == next_digest


async def test_a_restart_with_a_source_behind_repeats_no_job_and_loses_none(tmp_path: Path) -> None:
    """What is left to read again lives in memory: the boot digest replaces it, and the STATE_FILE stops a repeat."""
    email, clock = FakeNotifier("email"), Clock()
    blocked = from_status("linkedin", 429)
    sent = job(1).model_copy(update={"source": "gupy"})
    gupy = FakeSource([[sent]], name="gupy")
    before = make_watcher(
        None, [email], clock=clock, sources=[FakeSource([blocked]), gupy], store=SeenStore(tmp_path / "state.json")
    )
    await before.digest_if_due()

    restarted = SeenStore(tmp_path / "state.json")
    restarted.load()
    after = make_watcher(None, [email], clock=clock, sources=[FakeSource([[job(2)]]), gupy], store=restarted)
    for _ in range(3):
        await after.digest_if_due()
        clock.advance(minutes=30)

    assert _keys(email) == sorted([sent.key, job(2).key])


async def test_a_source_down_for_long_does_not_hold_the_digest_of_the_others() -> None:
    clock = Clock()
    linkedin = FakeSource([from_status("linkedin", 429)])
    gupy = FakeSource([[]], name="gupy")
    watcher = make_watcher(None, [FakeNotifier("email")], clock=clock, sources=[linkedin, gupy])

    for _ in range(13):  # 6 hours
        await watcher.digest_if_due()
        clock.advance(minutes=30)

    assert gupy.calls == 2


async def test_a_digest_with_pending_jobs_runs_again_every_hour_at_most_3_times() -> None:
    email, clock = FakeNotifier("email"), Clock()
    linkedin = FakeSource([[job(1)]], details=from_status("linkedin", 429))
    gupy = FakeSource([[]], name="gupy")
    watcher = make_watcher(None, [email], clock=clock, sources=[linkedin, gupy])

    read_at = []
    for minutes in range(0, 12 * 60, 30):
        before = linkedin.calls
        await watcher.digest_if_due()
        if linkedin.calls > before:
            read_at.append(minutes / 60)
        clock.advance(minutes=30)

    assert read_at == [0, 1, 2, 3, 6, 7, 8, 9]
    assert gupy.calls == 2  # nothing pending from it: only the digests at 0 and 6 hours

    linkedin.details = DETAILS
    await watcher.digest_if_due()
    assert _keys(email) == [job(1).key]


async def test_digest_now_keeps_the_six_hour_clock() -> None:
    email = FakeNotifier("email")
    clock = Clock()
    source = FakeSource([[job(1)], [job(1), job(2)]])
    watcher = make_watcher(source, [email], clock=clock)

    clock.advance(minutes=60)
    result = await watcher.digest_now()
    assert result is not None and result.sent == 1

    clock.advance(minutes=300)  # 6 hours after the boot, 5 after /resumo
    await watcher.digest_if_due()
    assert [message.keys for message in email.sent] == [(job(1).key,), (job(2).key,)]


async def test_digest_now_is_none_when_the_source_is_down() -> None:
    source = FakeSource([from_status("linkedin", 429)])
    assert await make_watcher(source, [FakeNotifier("email")]).digest_now() is None


async def test_vagas_lists_20_jobs_with_any_score_best_first_and_marks_nothing() -> None:
    email = FakeNotifier("email")
    store = SeenStore(None)
    source = FakeSource([[job(n) for n in range(25)]])
    scores = {job(n).key: assessment(n * 4) for n in range(25)}  # job 19 scores 76, job 0 scores 0
    tailor = FakeTailor()
    watcher = make_watcher(source, [email], store=store, assessor=FakeAssessor(scores), tailor=tailor)

    result = await watcher.list_now()

    assert result is not None and (result.shown, result.scored) == (20, 20)
    [message] = email.sent
    assert message.keys == tuple(job(n).key for n in range(19, -1, -1))
    assert message.subject == "20 vagas, todas as notas"
    assert RESUME_DOWN not in message.text  # no resume in a list: the digest still sends it
    assert tailor.calls == [] and not any(store.is_seen(job(n).key) for n in range(25))


async def test_vagas_with_the_job_pages_blocked_lists_them_without_a_score() -> None:
    email = FakeNotifier("email")
    source = FakeSource([[job(1), job(2), job(3)]], details=from_status("linkedin", 429))
    assessor = FakeAssessor({}, cache={job(3).key: assessment(70)})
    watcher = make_watcher(source, [email], assessor=assessor)

    result = await watcher.list_now()

    assert result is not None and (result.shown, result.scored) == (3, 1)
    assert email.sent[0].keys == (job(3).key, job(1).key, job(2).key)
    assert source.detail_calls == [job(1).key]  # a block stops the job pages; job 3 came from the cache


async def test_a_job_scored_by_vagas_still_gets_its_resume_in_the_digest() -> None:
    email = FakeNotifier("email")
    source = FakeSource([[job(1)]])
    tailor = FakeTailor()
    # Scored before without a file (by /vagas): the digest opens the page once to build it.
    assessor = FakeAssessor({}, cache={job(1).key: assessment(80)})
    watcher = make_watcher(source, [email], assessor=assessor, tailor=tailor)

    await watcher.digest_now()

    assert tailor.calls == [job(1).key] and source.detail_calls == [job(1).key]
    assert RESUME_DOWN not in email.sent[0].text and len(email.sent[0].attachments) == 1


async def test_vagas_is_none_when_the_source_is_down() -> None:
    source = FakeSource([from_status("linkedin", 429)])
    assert await make_watcher(source, [FakeNotifier("email")]).list_now() is None


async def test_cycle_reads_the_last_hour() -> None:
    source = FakeSource([[]])
    await make_watcher(source, [FakeNotifier("email")]).cycle()
    assert source.windows == [3600]


def test_unreadable_state_file_starts_clean(tmp_path: Path) -> None:
    path = tmp_path / "seen.json"
    path.write_text("not json", encoding="utf-8")
    store = SeenStore(path)
    store.load()
    assert not store.is_seen(job(1).key)


def test_prune_drops_keys_older_than_a_year() -> None:
    now = datetime(2026, 10, 25, tzinfo=UTC)
    store = SeenStore(None)
    store.mark([job(1).key], now - timedelta(days=366))
    store.mark([job(2).key], now - timedelta(days=364))
    assert store.prune(now)
    assert not store.is_seen(job(1).key)
    assert store.is_seen(job(2).key)


def test_message_is_stable_escaped_and_links_by_id() -> None:
    risky = job(1, title="<script>alert(1)</script>")
    first, again = job_message([risky]), job_message([risky])
    assert (first.text, first.idempotency_key) == (again.text, again.idempotency_key)
    assert "<script>" not in first.html
    assert risky.url in first.text


async def test_only_jobs_from_50_up_go_out_best_first_and_on_site_ones_never() -> None:
    email = FakeNotifier("email")
    store = SeenStore(None)
    scores = {
        job(1).key: assessment(55),
        job(2).key: assessment(90, "onsite"),
        job(3).key: assessment(82),
        job(4).key: assessment(49),
    }
    # job(5) has no score (LLM down or quota used up): it waits, neither sent nor marked.
    watcher = make_watcher(
        FakeSource([[], [job(n) for n in range(1, 6)]]), [email], store=store, assessor=FakeAssessor(scores)
    )

    await watcher.cycle()
    await watcher.cycle()

    # Up to 3 jobs go out one message each, the best score first.
    assert [message.keys for message in email.sent] == [(job(3).key,), (job(1).key,)]
    assert email.sent[0].subject.startswith("Nova vaga (82/100)")
    assert "Nota 82/100: Stack parecida." in email.sent[0].text
    assert "Falta: Kubernetes" in email.sent[0].text
    assert store.is_seen(job(2).key) and store.is_seen(job(4).key)
    assert not store.is_seen(job(5).key)


async def test_hybrid_goes_out_only_in_the_wanted_states_and_on_site_when_asked() -> None:
    email = FakeNotifier("email")
    store = SeenStore(None)
    tailor = FakeTailor()
    jobs = [
        Job(id="4400000001", title="Dev 1", location="Campinas, SP"),
        Job(id="4400000002", title="Dev 2", location="Recife, PE"),
        Job(id="4400000003", title="Dev 3", location="Rio de Janeiro, RJ"),
        Job(id="4400000004", title="Dev 4", location="Brazil"),
    ]
    scores = {
        jobs[0].key: assessment(70, "hybrid"),
        jobs[1].key: assessment(90, "hybrid"),
        jobs[2].key: assessment(80, "onsite"),
        jobs[3].key: assessment(60, "remote"),
    }
    workplaces = WorkplaceFilter(remote=True, hybrid_in=frozenset({"SP"}), onsite_in=frozenset({"RJ"}))
    watcher = make_watcher(
        FakeSource([[], jobs]),
        [email],
        store=store,
        assessor=FakeAssessor(scores),
        tailor=tailor,
        workplaces=workplaces,
    )

    await watcher.cycle()
    await watcher.cycle()

    assert [message.keys for message in email.sent] == [(jobs[2].key,), (jobs[0].key,), (jobs[3].key,)]
    assert tailor.calls == [jobs[0].key, jobs[2].key, jobs[3].key]
    assert store.is_seen(jobs[1].key)


async def test_job_page_down_holds_the_job_until_it_can_be_scored() -> None:
    email = FakeNotifier("email")
    store = SeenStore(None)
    source = FakeSource([[], [job(1)]], details=from_status("linkedin", 500))
    watcher = make_watcher(source, [email], store=store)

    await watcher.cycle()
    await watcher.cycle()
    assert email.sent == []
    assert not store.is_seen(job(1).key)

    source.details = DETAILS
    await watcher.cycle()
    assert [message.keys for message in email.sent] == [(job(1).key,)]
    assert "Nota 80/100" in email.sent[0].text


async def test_a_job_page_that_changed_is_given_up() -> None:
    store = SeenStore(None)
    source = FakeSource([[], [job(1)]], details=AppError("linkedin", ErrorKind.layout_changed))
    watcher = make_watcher(source, [FakeNotifier("email")], store=store)

    for _ in range(5):
        await watcher.cycle()

    assert store.is_seen(job(1).key)
    assert source.detail_calls == [job(1).key] * 3


async def test_a_job_whose_score_reply_is_always_unusable_is_given_up(caplog: pytest.LogCaptureFixture) -> None:
    store, email = SeenStore(None), FakeNotifier("email")
    source = FakeSource([[], [job(1), job(2)]])
    assessor = FakeAssessor({}, default=assessment(80))
    assessor.unusable = {job(1).key}
    watcher = make_watcher(source, [email], store=store, assessor=assessor)

    for _ in range(3):
        await watcher.cycle()
    assert not store.is_seen(job(1).key)  # 2 unusable replies: it still waits

    await watcher.cycle()
    await watcher.cycle()
    assert store.is_seen(job(1).key)
    assert assessor.calls.count(job(1).key) == 3
    assert _keys(email) == [job(2).key]  # the good job is not held by the other one
    assert f"{job(1).key} failed 3 times: given up" in caplog.text


async def test_the_ai_down_never_gives_a_job_up() -> None:
    store, email = SeenStore(None), FakeNotifier("email")
    assessor = FakeAssessor({job(1).key: assessment(80)})
    source = FakeSource([[], [job(1)]])
    watcher = make_watcher(source, [email], store=store, assessor=FakeAssessor({}))

    for _ in range(20):
        await watcher.cycle()
    assert not store.is_seen(job(1).key)

    watcher._assessor = assessor
    await watcher.cycle()
    assert _keys(email) == [job(1).key]


async def test_a_broken_page_and_an_unusable_reply_are_counted_apart() -> None:
    store = SeenStore(None)
    source = FakeSource([[], [job(1)]], details=AppError("linkedin", ErrorKind.layout_changed))
    assessor = FakeAssessor({}, default=assessment(80))
    assessor.unusable = {job(1).key}
    watcher = make_watcher(source, [FakeNotifier("email")], store=store, assessor=assessor)

    for _ in range(3):
        await watcher.cycle()  # the baseline, then 2 page failures
    source.details = DETAILS
    await watcher.cycle()
    await watcher.cycle()  # and 2 unusable replies

    assert not store.is_seen(job(1).key)


async def test_vagas_lists_a_job_with_an_unusable_reply_and_never_gives_it_up() -> None:
    store, email = SeenStore(None), FakeNotifier("email")
    assessor = FakeAssessor({}, default=assessment(80))
    assessor.unusable = {job(1).key}
    watcher = make_watcher(FakeSource([[job(1), job(2)]]), [email], store=store, assessor=assessor)

    for _ in range(4):
        result = await watcher.list_now()
        assert result is not None and (result.shown, result.scored) == (2, 1)

    assert not store.is_seen(job(1).key)


async def test_a_job_already_scored_skips_its_job_page() -> None:
    source = FakeSource([[], [job(1)]])
    watcher = make_watcher(
        source, [FakeNotifier("email")], assessor=FakeAssessor({}, cache={job(1).key: assessment(70)})
    )

    await watcher.cycle()
    await watcher.cycle()

    assert source.detail_calls == []


def test_new_score_for_the_same_jobs_is_a_new_message_key() -> None:
    first = job_message([job(1)], {job(1).key: assessment(60)})
    rescored = job_message([job(1)], {job(1).key: assessment(70)})
    assert first.idempotency_key != rescored.idempotency_key
    assert first.idempotency_key == job_message([job(1)], {job(1).key: assessment(60)}).idempotency_key


async def test_a_blocked_job_page_never_sends_the_job_without_a_score() -> None:
    # Seen on Railway: LinkedIn answers 429 on the 2nd job page and the circuit opens for the rest.
    email = FakeNotifier("email")
    store = SeenStore(None)
    blocked = from_status("linkedin", 429)
    source = FakeSource([[], [job(1), job(2)]], details=blocked)
    watcher = make_watcher(source, [email], store=store, assessor=FakeAssessor({job(1).key: assessment(90)}))

    for _ in range(5):
        await watcher.cycle()

    assert email.sent == []  # a block is not a broken page: the job waits however long it takes
    assert not store.is_seen(job(1).key) and not store.is_seen(job(2).key)
    assert source.detail_calls == [job(1).key] * 4  # a block stops the job pages for the rest of the batch


async def test_every_job_sent_gets_its_tailored_resume() -> None:
    email = FakeNotifier("email")
    tailor = FakeTailor()
    scores = {job(1).key: assessment(50), job(2).key: assessment(49), job(3).key: assessment(95, "onsite")}
    watcher = make_watcher(
        FakeSource([[], [job(n) for n in range(1, 4)]]), [email], assessor=FakeAssessor(scores), tailor=tailor
    )

    await watcher.cycle()
    await watcher.cycle()

    assert tailor.calls == [job(1).key]
    (sent,) = email.sent
    assert [a.filename for a in sent.attachments] == ["Curriculo-4400000001.pdf"]
    assert "Currículo ajustado em anexo: Curriculo-4400000001.pdf" in sent.text
    assert "Resumo: Resumo ajustado." in sent.text and "Currículo ajustado" in sent.html


async def test_resume_down_says_so_and_the_job_still_goes() -> None:
    email = FakeNotifier("email")
    watcher = make_watcher(
        FakeSource([[], [job(1)]]),
        [email],
        assessor=FakeAssessor({job(1).key: assessment(70)}),
        tailor=FakeTailor(down=True),
    )

    await watcher.cycle()
    await watcher.cycle()

    (sent,) = email.sent
    assert RESUME_DOWN in sent.text and sent.attachments == ()


def test_not_terms_are_read_with_quotes_and_without_accents() -> None:
    search = '("desenvolvedor react" OR fullstack) NOT sênior NOT "menor aprendiz" NOT consultor'
    assert excluded_terms(search) == ["senior", "menor aprendiz", "consultor"]
    assert excluded_terms("python developer") == []


@pytest.mark.parametrize(
    ("title", "dropped"),
    [
        ("Consultores e Menores aprendizes de Plataformas Digitais", True),  # plural of "consultor"
        ("Desenvolvedor Full Stack Sênior", True),
        ("Desenvolvedor Full Stack Pleno", False),
        ("Engenheiro de Software - Seniority Flexível", True),  # a word starting with the term
        ("Desenvolvedora Python (Consultoria interna)", True),
        ("Desenvolvedor Python para time de consultas", False),
    ],
)
def test_a_title_with_a_not_term_is_dropped(title: str, dropped: bool) -> None:
    assert is_excluded(title, ["senior", "consultor"]) is dropped


async def test_jobs_with_a_not_term_in_the_title_never_go_out() -> None:
    email = FakeNotifier("email")
    noise = job(2, "Consultores e Menores aprendizes de Plataformas e Soluções Digitais")
    source = FakeSource([[], [noise, job(3)]])
    watcher = make_watcher(source, [email], searches=["fullstack NOT consultor"])

    await watcher.cycle()
    await watcher.cycle()

    assert [message.keys for message in email.sent] == [(job(3).key,)]


async def test_a_closed_job_is_dropped_before_the_ai_and_never_goes_out() -> None:
    email = FakeNotifier("email")
    closed = JobDetails(description="Vaga de Python.", closed=True)
    source = FakeSource([[], [job(1)], [job(1)]], details=closed)
    store = SeenStore(None)
    watcher = make_watcher(source, [email], store=store, assessor=FakeAssessor({job(1).key: assessment(90)}))

    await watcher.cycle()
    await watcher.cycle()
    await watcher.cycle()

    assert email.sent == []
    assert store.is_seen(job(1).key)
    assert source.detail_calls == [job(1).key]  # marked as seen: its page is not read again


class _NoAi(FakeAssessor):
    async def assess(self, job: Job, details: JobDetails) -> Assessment | None:
        pytest.fail(f"the AI was asked about {job.key}")


@pytest.mark.parametrize("read", ["cycle", "digest_now", "list_now"])
async def test_a_closed_job_never_reaches_the_ai(read: str) -> None:
    email, store = FakeNotifier("email"), SeenStore(None)
    store.add_baseline("linkedin|python|brazil")
    source = _ClosedJobs([[job(1)]], closed={job(1).key})

    await getattr(make_watcher(source, [email], store=store, assessor=_NoAi({})), read)()

    assert email.sent == [] and store.is_seen(job(1).key)


class _ClosedJobs(FakeSource):
    """The pages of the `closed` keys say the job no longer takes applications."""

    def __init__(self, results: list[list[Job] | AppError], *, closed: set[str]) -> None:
        super().__init__(results)
        self._closed = closed

    async def fetch_details(self, job: Job) -> JobDetails:
        details = await super().fetch_details(job)
        return details.model_copy(update={"closed": job.key in self._closed})


@pytest.mark.parametrize("read", ["cycle", "digest_now"])
async def test_a_job_that_closed_after_its_score_never_goes_out(read: str) -> None:
    """Scored earlier without a file (/vagas, or the LLM was down): its page, read again, says it closed (BR-001)."""
    email, store, tailor = FakeNotifier("email"), SeenStore(None), FakeTailor()
    store.add_baseline("linkedin|python|brazil")
    source = _ClosedJobs([[job(1), job(2)]], closed={job(1).key})
    assessor = FakeAssessor({}, cache={job(1).key: assessment(90), job(2).key: assessment(80)})
    watcher = make_watcher(source, [email], store=store, assessor=assessor, tailor=tailor)

    await getattr(watcher, read)()

    [sent] = email.sent
    assert sent.keys == (job(2).key,) and len(sent.attachments) == 1
    assert store.is_seen(job(1).key)
    assert tailor.calls == [job(2).key]  # no AI for the closed one
    assert sorted(source.detail_calls) == [job(1).key, job(2).key]  # each page once


def gupy_job(n: int) -> Job:
    """A Gupy job with the same id as job(n): only the source tells them apart."""
    return Job(
        id=job(n).id, title=f"Python Developer {n}", company="Acme", location="Remoto", source="gupy", site="acme"
    )


async def test_every_source_is_read_with_its_own_baseline_per_search() -> None:
    email = FakeNotifier("email")
    store = SeenStore(None)
    store.mark([job(1).key, gupy_job(1).key], datetime(2026, 10, 25, tzinfo=UTC))
    linkedin = FakeSource([[job(1)], [job(1)], [job(1), job(3)]])
    gupy = FakeSource([[gupy_job(1)], [gupy_job(1)], [gupy_job(1), gupy_job(3)]], name="gupy")
    watcher = make_watcher(None, [email], store=store, sources=[linkedin, gupy], searches=["python", "node"])

    await watcher.cycle()
    assert email.sent == []
    assert all(
        store.has_baseline(f"{name}|{search}|brazil") for name in ("linkedin", "gupy") for search in ("python", "node")
    )

    await watcher.cycle()
    assert (linkedin.calls, gupy.calls) == (4, 4)
    assert [message.keys for message in email.sent] == [(job(3).key,), (gupy_job(3).key,)]
    assert job(3).key != gupy_job(3).key


class _Asked(FakeSource):
    """Sets `asked` on its first search."""

    def __init__(self, name: Source) -> None:
        super().__init__([[]], name=name)
        self.asked = asyncio.Event()

    async def fetch_recent(self, keywords: str, location: str, *, window_seconds: int | None) -> list[Job]:
        self.asked.set()
        return await super().fetch_recent(keywords, location, window_seconds=window_seconds)


class _WaitsFor(FakeSource):
    """Answers only after `other` was asked: read one after the other, the first source would wait forever."""

    def __init__(self, other: _Asked) -> None:
        super().__init__([[]], name="gupy")
        self._other = other

    async def fetch_recent(self, keywords: str, location: str, *, window_seconds: int | None) -> list[Job]:
        await self._other.asked.wait()
        return await super().fetch_recent(keywords, location, window_seconds=window_seconds)


@pytest.mark.parametrize("read", ["cycle", "digest_now", "list_now"])
async def test_every_source_is_read_at_the_same_time(read: str) -> None:
    linkedin = _Asked("linkedin")
    first = _WaitsFor(linkedin)  # listed first: a sequential read never gets to LinkedIn
    watcher = make_watcher(None, [FakeNotifier("email")], sources=[first, linkedin])

    await asyncio.wait_for(getattr(watcher, read)(), timeout=1)

    assert (first.calls, linkedin.calls) == (1, 1)


async def test_one_source_down_alerts_once_naming_it_and_recovers(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    email = FakeNotifier("email")
    clock = Clock()
    blocked = from_status("linkedin", 429)
    linkedin = FakeSource([blocked] * 15 + [[]])
    gupy = FakeSource([[]], name="gupy")
    watcher = make_watcher(None, [email], clock=clock, sources=[linkedin, gupy])

    for _ in range(16):  # 75 minutes failing, then it answers
        await watcher.cycle()
        clock.advance(minutes=5)

    [alert] = email.sent
    assert alert.keys == () and alert.subject == "Alerta do alert-surprise: busca de vagas do LinkedIn falhando"
    assert "Gupy" not in alert.text
    assert "Job source linkedin recovered" in caplog.text
    assert "Job source gupy recovered" not in caplog.text


async def test_a_blocked_linkedin_job_page_does_not_hold_the_other_source() -> None:
    email = FakeNotifier("email")
    linkedin = FakeSource([[], [job(1), job(2)]], details=from_status("linkedin", 429))
    gupy = FakeSource([[], [gupy_job(1), gupy_job(2)]], name="gupy")
    watcher = make_watcher(None, [email], sources=[linkedin, gupy])

    await watcher.cycle()
    await watcher.cycle()

    assert linkedin.detail_calls == [job(1).key]
    assert gupy.detail_calls == [gupy_job(1).key, gupy_job(2).key]
    assert [message.keys for message in email.sent] == [(gupy_job(1).key,), (gupy_job(2).key,)]


@pytest.mark.parametrize("read", ["digest_now", "list_now"])
async def test_a_source_with_many_jobs_does_not_fill_the_digest_and_vagas_alone(read: str) -> None:
    email = FakeNotifier("email")
    linkedin = FakeSource([[job(n) for n in range(25)]])
    gupy = FakeSource([[gupy_job(n) for n in range(3)]], name="gupy")
    watcher = make_watcher(None, [email], sources=[linkedin, gupy])

    await getattr(watcher, read)()

    [message] = email.sent
    assert {gupy_job(n).key for n in range(3)} <= set(message.keys)


def test_messages_name_the_source_and_not_easy_apply() -> None:
    one = job_message([job(1)], {job(1).key: assessment(82)})
    many = job_message([job(1), gupy_job(2)])

    assert one.subject == "Nova vaga (82/100): Python Developer 1 · Acme"
    assert many.subject == "2 novas vagas"
    for message in (one, many):
        assert "Easy Apply" not in message.subject + message.text + message.html
    assert "Acme · São Paulo, Brazil · LinkedIn" in many.text
    assert "Acme · Remoto · Gupy" in many.text
    assert "Acme · Remoto · Gupy" in many.html and "Acme · Remoto · Gupy" in many.telegram_blocks[2]


async def test_job_pages_are_spaced_only_when_they_cost_a_request(monkeypatch: pytest.MonkeyPatch) -> None:
    # Gupy-like sources keep each job's page from their search: waiting between them would only stall the run.
    waits: list[float] = []

    async def no_wait(seconds: float) -> None:
        waits.append(seconds)

    linkedin = FakeSource([[job(1), job(2), job(3)]])
    gupy = FakeSource([[gupy_job(1), gupy_job(2), gupy_job(3)]], name="gupy")
    gupy.pages_need_requests = False
    clock = Clock()
    watcher = make_watcher(None, [FakeNotifier("email")], clock=clock, sources=[linkedin, gupy])
    watcher._job_page_spacing = (5.0, 5.0)
    monkeypatch.setattr("app.services.watcher.asyncio.sleep", no_wait)

    clock.advance(minutes=360)
    await watcher.digest_if_due()

    assert len(gupy.detail_calls) == 3 and len(linkedin.detail_calls) == 3
    assert waits.count(5.0) == 2  # LinkedIn's 2nd and 3rd pages; none between Gupy's


class _Broken(FakeSource):
    async def fetch_recent(self, keywords: str, location: str, *, window_seconds: int | None) -> list[Job]:
        raise RuntimeError("a bug in this source's parser")


class _Hangs(FakeSource):
    """Never answers; `cancelled` tells whether its read was stopped."""

    cancelled = False

    async def fetch_recent(self, keywords: str, location: str, *, window_seconds: int | None) -> list[Job]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return []


async def test_a_bug_in_one_source_stops_the_other_reads() -> None:
    # Left running, the other reads would outlive the failed step and overlap the next one on the same site.
    hangs = _Hangs([[]], name="gupy")
    watcher = make_watcher(None, [FakeNotifier("email")], sources=[_Broken([[]]), hangs])

    with pytest.raises((RuntimeError, ExceptionGroup)):
        await asyncio.wait_for(watcher.cycle(), timeout=1)
    await asyncio.sleep(0)
    assert hangs.cancelled


# --- BR-002: a page the site refuses, or does not give, must not hold the others of its source ---

SITE_ERRORS = [
    from_status("linkedin", 403),
    from_status("linkedin", 500),
    AppError("linkedin", ErrorKind.network),
]
site_error = pytest.mark.parametrize("error", SITE_ERRORS, ids=lambda error: error.kind)


class _Failing(FakeSource):
    """The pages of the jobs in `failing` give their error; the others open."""

    def __init__(self, jobs: list[Job], failing: dict[str, AppError]) -> None:
        super().__init__([jobs])
        self.failing = failing

    async def fetch_details(self, job: Job) -> JobDetails:
        self.details = self.failing.get(job.key, DETAILS)
        return await super().fetch_details(job)


@site_error
async def test_one_page_that_fails_holds_no_other_job(error: AppError) -> None:
    jobs = [job(n) for n in range(1, 6)]
    source = _Failing(jobs, {jobs[0].key: error, jobs[2].key: error})  # not in a row: the site is up
    email, store = FakeNotifier("email"), SeenStore(None)

    result = await make_watcher(source, [email], store=store).digest_now()

    assert {key for message in email.sent for key in message.keys} == {j.key for j in jobs} - source.failing.keys()
    assert result is not None and (result.pending, result.complete) == (2, False)


@site_error
async def test_two_pages_in_a_row_stop_the_source_and_only_it(error: AppError) -> None:
    linkedin = _Failing([job(n) for n in range(1, 6)], {job(n).key: error for n in range(1, 6)})
    gupy = FakeSource([[gupy_job(n) for n in range(1, 6)]], name="gupy")
    email = FakeNotifier("email")

    result = await make_watcher(None, [email], sources=[linkedin, gupy]).digest_now()

    assert linkedin.detail_calls == [job(1).key, job(2).key]
    assert sorted(_keys(email)) == [gupy_job(n).key for n in range(1, 6)]
    assert result is not None and result.pending == 5


async def test_a_page_that_changed_says_the_site_is_up() -> None:
    jobs = [job(n) for n in range(1, 5)]
    down = from_status("linkedin", 500)
    source = _Failing(
        jobs, {jobs[0].key: down, jobs[1].key: AppError("linkedin", ErrorKind.layout_changed), jobs[2].key: down}
    )

    await make_watcher(source, [FakeNotifier("email")]).digest_now()

    assert source.detail_calls == [j.key for j in jobs]


@site_error
@pytest.mark.parametrize("read", ["digest_now", "cycle"])
async def test_pages_that_always_fail_go_after_the_others(read: str, error: AppError) -> None:
    jobs = [job(n) for n in range(1, 7)]
    source = _Failing(jobs, {jobs[1].key: error, jobs[2].key: error})
    email, store = FakeNotifier("email"), SeenStore(None)
    store.add_baseline("linkedin|python|brazil")
    watcher = make_watcher(source, [email], store=store)

    for _ in range(5):  # together, they stop the first two reads
        await getattr(watcher, read)()

    assert {key for message in email.sent for key in message.keys} == {j.key for j in jobs} - source.failing.keys()
    assert not any(store.is_seen(key) for key in source.failing)  # they wait: never given up


@site_error
async def test_a_page_that_always_fails_does_not_have_its_source_read_all_day(error: AppError) -> None:
    clock = Clock()
    source = _Failing([job(1)], {job(1).key: error})
    watcher = make_watcher(source, [FakeNotifier("email")], clock=clock)

    for _ in range(24):  # a day of hours, one whole digest every 6
        await watcher.digest_if_due()
        clock.advance(minutes=60)

    assert source.detail_calls == [job(1).key] * 5  # the 4 digests, and the one retry after the first failure


async def test_a_page_that_failed_once_keeps_its_place() -> None:
    """Behind the others, a job that met a passing 403 would wait for days: a digest stops at the first good round."""
    jobs = [job(n) for n in range(1, 4)]
    source = _Failing(jobs, {j.key: from_status("linkedin", 403) for j in jobs[:2]})
    watcher = make_watcher(source, [FakeNotifier("email")])

    await watcher.digest_now()
    source.failing.clear()
    await watcher.digest_now()

    assert source.detail_calls == [jobs[0].key, jobs[1].key, *(j.key for j in jobs)]


@site_error
async def test_a_site_down_for_a_while_loses_no_job(error: AppError) -> None:
    jobs = [job(n) for n in range(1, 6)]
    source = _Failing(jobs, {j.key: error for j in jobs})
    email = FakeNotifier("email")
    watcher = make_watcher(source, [email])

    for _ in range(10):
        await watcher.digest_now()
    assert email.sent == [] and len(source.detail_calls) == 20  # two pages each time
    source.failing.clear()
    await watcher.digest_now()

    assert {key for message in email.sent for key in message.keys} == {j.key for j in jobs}


async def test_failing_pages_do_not_leave_the_list_without_scores() -> None:
    jobs = [job(n) for n in range(1, 6)]
    down = from_status("linkedin", 403)
    watcher = make_watcher(_Failing(jobs, {jobs[1].key: down, jobs[2].key: down}), [FakeNotifier("email")])

    lists = [await watcher.list_now() for _ in range(3)]

    assert [(done.shown, done.scored) for done in lists if done] == [(5, 1), (5, 1), (5, 3)]


async def test_vagas_does_not_hide_an_error_that_is_not_an_unusable_reply() -> None:
    class _Broken(FakeAssessor):
        async def assess(self, job: Job, details: JobDetails) -> Assessment | None:
            raise AppError("llm", ErrorKind.network)

    watcher = make_watcher(FakeSource([[job(1)]]), [FakeNotifier("email")], assessor=_Broken({}))

    with pytest.raises(AppError, match=r"llm\.network"):
        await watcher.list_now()


async def test_a_failing_page_keeps_its_turn_among_the_other_sources() -> None:
    """Behind the jobs of every source, it would wait for days: a digest stops at the first good round."""
    gupy = [Job(id=str(n), title="Dev", source="gupy", site="acme") for n in range(1, 21)]
    linkedin = _Failing([job(1), job(2)], {job(1).key: from_status("linkedin", 403)})
    low = FakeAssessor({j.key: assessment(10) for j in (*gupy, job(2))})
    watcher = make_watcher(
        None, [FakeNotifier("email")], sources=[linkedin, FakeSource([gupy], name="gupy")], assessor=low
    )

    await watcher.list_now()
    await watcher.list_now()
    linkedin.detail_calls.clear()
    await watcher.list_now()

    assert linkedin.detail_calls == [job(2).key, job(1).key]  # both still among the 20 of the list


@pytest.mark.parametrize("read", ["cycle", "digest_now"])
@pytest.mark.parametrize("status", [403, 429, 500])
async def test_a_scored_job_waits_while_its_page_cannot_be_read(read: str, status: int) -> None:
    """Scored by /vagas, it may have closed since: unread, its page cannot tell, so the job is not sent (BR-002)."""
    email, store = FakeNotifier("email"), SeenStore(None)
    store.add_baseline("linkedin|python|brazil")
    source = FakeSource([[job(1)]], details=from_status("linkedin", status))
    assessor = FakeAssessor({}, cache={job(1).key: assessment(90)})
    watcher = make_watcher(source, [email], store=store, assessor=assessor, tailor=FakeTailor())

    await getattr(watcher, read)()
    assert email.sent == [] and not store.is_seen(job(1).key)

    source.details = DETAILS
    await getattr(watcher, read)()
    [sent] = email.sent
    assert sent.keys == (job(1).key,) and len(sent.attachments) == 1


async def test_a_scored_job_that_closed_during_the_block_never_goes_out() -> None:
    email, store = FakeNotifier("email"), SeenStore(None)
    source = FakeSource([[job(1)]], details=from_status("linkedin", 403))
    assessor = FakeAssessor({}, cache={job(1).key: assessment(90)})
    watcher = make_watcher(source, [email], store=store, assessor=assessor, tailor=FakeTailor())

    held = await watcher.digest_now()
    source.details = JobDetails(description="Vaga de Python.", closed=True)
    await watcher.digest_now()

    assert held is not None and (held.sent, held.pending, held.complete) == (0, 1, False)
    assert email.sent == [] and store.is_seen(job(1).key)


async def test_a_scored_job_whose_page_is_broken_is_given_up() -> None:
    store, email = SeenStore(None), FakeNotifier("email")
    source = FakeSource([[job(1)]], details=AppError("linkedin", ErrorKind.layout_changed))
    assessor = FakeAssessor({}, cache={job(1).key: assessment(90)})
    watcher = make_watcher(source, [email], store=store, assessor=assessor, tailor=FakeTailor())

    for _ in range(5):
        await watcher.digest_now()

    assert store.is_seen(job(1).key) and email.sent == []
    assert source.detail_calls == [job(1).key] * 3


async def test_scored_jobs_of_a_blocked_source_take_no_round_from_the_others() -> None:
    linkedin_jobs = [job(n) for n in range(1, 81)]
    linkedin = FakeSource([linkedin_jobs], details=from_status("linkedin", 429))
    gupy = FakeSource([[gupy_job(n) for n in range(1, 81)]], name="gupy")
    scores = {gupy_job(40).key: assessment(80)}
    assessor = FakeAssessor(scores, cache={j.key: assessment(90) for j in linkedin_jobs}, default=assessment(10))
    email = FakeNotifier("email")
    watcher = make_watcher(None, [email], sources=[linkedin, gupy], assessor=assessor, tailor=FakeTailor())

    result = await watcher.digest_now()

    assert _keys(email) == [gupy_job(40).key]
    assert result is not None and result.pending == 80
    assert linkedin.detail_calls == [job(1).key]
