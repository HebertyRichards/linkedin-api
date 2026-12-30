"""BR-025: which sources are read is chosen by the SOURCE_* variables."""

import httpx
import pytest

from app.schemas.job import Source
from app.sources.factory import build_sources
from tests.helpers import FakeNotifier, make_settings, make_watcher

HOSTS: dict[Source, str] = {
    "linkedin": "www.linkedin.com",
    "gupy": "portal.gupy.io",
    "remotar": "api.remotar.com.br",
    "himalayas": "himalayas.app",
    "workable": "jobs.workable.com",
    "solides": "mcp.solides.com.br",
    "infojobs": "www.infojobs.com.br",
}


async def _hosts_read(**variables: object) -> list[set[str]]:
    """The hosts asked by a cycle, a digest and /vagas, each with its own sources: a breaker opens after 3 failures."""
    reads: list[set[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        reads[-1].add(request.url.host)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for action in ("cycle", "digest", "list"):
            sources, _ = build_sources(client, make_settings(**variables).sources)
            watcher = make_watcher(None, [FakeNotifier("email")], sources=sources)
            reads.append(set())
            if action == "cycle":
                await watcher.cycle()
            elif action == "digest":
                await watcher.digest_now()
            else:
                await watcher.list_now()
    return reads


async def test_without_the_variables_every_source_is_read() -> None:
    assert await _hosts_read() == [set(HOSTS.values())] * 3


@pytest.mark.parametrize("off", HOSTS)
async def test_a_source_that_is_off_gets_no_request(off: Source) -> None:
    others = {host for name, host in HOSTS.items() if name != off}
    assert await _hosts_read(**{f"source_{off}": "false"}) == [others] * 3


async def test_with_gupy_off_linkedin_jobs_are_not_looked_up_there() -> None:
    async with httpx.AsyncClient() as client:
        sources, gupy = build_sources(client, make_settings().sources)
        assert gupy is not None and gupy in sources  # the same one: a single breaker for the search and the lookup
        assert build_sources(client, make_settings(source_gupy=False).sources)[1] is None
