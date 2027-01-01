import asyncio
import logging
from datetime import UTC, datetime

import httpx
import pytest

from app.channels.telegram import TelegramInbox
from app.errors import AppError, ErrorKind
from app.services.commands import HELP, Commands
from app.services.watcher import DigestResult, ListResult
from tests.helpers import TELEGRAM, TELEGRAM_TOKEN, Clock, make_settings


class FakeInbox:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def receive(self) -> list[str]:
        return []

    async def reply(self, text: str) -> None:
        self.replies.append(text)


class FakeRunner:
    def __init__(self, result: DigestResult | None) -> None:
        self.last_cycle_at: datetime | None = None
        self.next_digest_at = datetime(2026, 10, 25, 18, 0, tzinfo=UTC)
        self.result = result
        self.calls = 0
        self.listing: ListResult | None = ListResult(shown=20, scored=18)
        self.list_calls = 0

    async def digest_now(self) -> DigestResult | None:
        self.calls += 1
        return self.result

    async def list_now(self) -> ListResult | None:
        self.list_calls += 1
        return self.listing


async def test_resumo_runs_the_digest_and_answers_how_many_went_out() -> None:
    inbox, runner = FakeInbox(), FakeRunner(DigestResult(sent=2, checked=20, pending=0))
    await Commands(inbox, runner).handle("/resumo@MeuBot")

    assert runner.calls == 1
    assert inbox.replies[-1] == "Resumo pronto: 2 vaga(s) com nota 50+ enviada(s)."


async def test_second_resumo_within_30_min_waits() -> None:
    clock = Clock()
    inbox, runner = FakeInbox(), FakeRunner(DigestResult(sent=0, checked=50, pending=0))
    commands = Commands(inbox, runner, clock=clock)

    await commands.handle("/resumo")
    assert "nenhuma vaga com nota 50+ entre as 50 olhadas" in inbox.replies[-1]
    clock.advance(minutes=10)
    await commands.handle("/resumo")

    assert runner.calls == 1
    assert inbox.replies[-1] == "O resumo rodou há pouco. Tente de novo em 20 min."


async def test_resumo_with_the_source_down_says_so() -> None:
    inbox = FakeInbox()
    await Commands(inbox, FakeRunner(None)).handle("/resumo")
    assert inbox.replies[-1].startswith("Não consegui rodar o resumo agora")


async def test_status_and_unknown_text() -> None:
    inbox = FakeInbox()
    commands = Commands(inbox, FakeRunner(None))

    await commands.handle("/start")
    await commands.handle("oi")

    assert "Próximo resumo automático: 25/10 18:00 UTC" in inbox.replies[0]
    assert "Último ciclo: ainda não rodou" in inbox.replies[0]
    assert inbox.replies[1] == HELP


async def test_vagas_lists_and_has_its_own_cooldown() -> None:
    clock = Clock()
    inbox, runner = FakeInbox(), FakeRunner(DigestResult(sent=1, checked=10, pending=0))
    commands = Commands(inbox, runner, clock=clock)

    await commands.handle("/resumo")
    await commands.handle("/vagas@MeuBot")  # right after /resumo: still runs
    assert inbox.replies[-1] == "Lista pronta: 20 vaga(s), 2 sem nota (IA ou busca de vagas fora)."
    clock.advance(minutes=5)
    await commands.handle("/vagas")

    assert (runner.calls, runner.list_calls) == (1, 1)
    assert inbox.replies[-1] == "A lista rodou há pouco. Tente de novo em 25 min."


async def test_vagas_with_the_source_down_says_so() -> None:
    inbox, runner = FakeInbox(), FakeRunner(None)
    runner.listing = None
    await Commands(inbox, runner).handle("/vagas")
    assert inbox.replies[-1].startswith("Não consegui listar as vagas agora")


# --- the reading loop ---


async def _run_until(commands: Commands, done: asyncio.Event) -> None:
    task = asyncio.create_task(commands.run())
    try:
        await asyncio.wait_for(done.wait(), timeout=2)
    finally:
        task.cancel()


@pytest.mark.parametrize(
    ("status", "level"), [(401, logging.ERROR), (403, logging.ERROR), (409, logging.WARNING), (500, logging.WARNING)]
)
async def test_a_refused_key_is_an_error_an_outage_a_warning_and_both_keep_reading(
    status: int, level: int, caplog: pytest.LogCaptureFixture
) -> None:
    reads, read_again = 0, asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        reads += 1
        if reads == 3:
            read_again.set()
        return httpx.Response(status, json={"ok": False, "description": f"bot {TELEGRAM_TOKEN}"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        inbox = TelegramInbox(client, make_settings(**TELEGRAM), poll_seconds=0)
        await _run_until(Commands(inbox, FakeRunner(None), error_pause=0), read_again)

    records = [r for r in caplog.records if r.name == "app.services.commands"]
    assert records and {r.levelno for r in records} == {level}
    assert all(r.exc_info is None for r in records)  # a known failure: one line, no traceback
    assert TELEGRAM_TOKEN not in "".join(r.getMessage() for r in records)


@pytest.mark.parametrize("error", [KeyError("bug"), AppError("email", ErrorKind.network)], ids=["bug", "other-service"])
async def test_an_error_it_does_not_know_is_logged_as_a_bug_and_never_ends_the_loop(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    read_again = asyncio.Event()

    class BrokenInbox(FakeInbox):
        reads = 0

        async def receive(self) -> list[str]:
            self.reads += 1
            if self.reads == 2:
                read_again.set()
            raise error

    await _run_until(Commands(BrokenInbox(), FakeRunner(None), error_pause=0), read_again)

    assert caplog.records[0].getMessage() == "Telegram commands failed"
    assert caplog.records[0].exc_info is not None
