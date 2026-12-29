import httpx
import pytest

from app import main
from app.config.settings import Settings
from app.services.profile import load_profile
from app.utils.http_client import build_http_client
from tests.helpers import RESUME_YAML, make_settings

SITE = "https://jobs.example.com"
SET_COOKIE = {"set-cookie": "visitor=abc; Path=/"}


async def test_a_cookie_the_site_sends_is_never_sent_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mocked answers of the source tests carry no cookie, so they cannot see this (AGENTS.md, rule 7)."""
    sent: list[tuple[str, str | None]] = []

    async def site(_: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, request.headers.get("cookie")))
        if request.url.path == "/moved":
            return httpx.Response(302, headers={**SET_COOKIE, "location": "/job"})
        return httpx.Response(200, headers=SET_COOKIE)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", site)
    async with build_http_client() as client:
        await client.get(f"{SITE}/search")
        await client.get(f"{SITE}/search")
        await client.get(f"{SITE}/moved", follow_redirects=True)

    assert sent == [("/search", None), ("/search", None), ("/moved", None), ("/job", None)]


async def test_the_worker_uses_the_client_that_keeps_no_cookie(monkeypatch: pytest.MonkeyPatch) -> None:
    class BootStoppedError(Exception): ...

    clients: list[httpx.AsyncClient] = []

    def first_builder(_: Settings, client: httpx.AsyncClient) -> None:
        clients.append(client)
        raise BootStoppedError  # before anything touches the network

    monkeypatch.setattr(main, "build_report", first_builder)
    settings = make_settings(resume_file="", resume_yaml=RESUME_YAML)
    with pytest.raises(BootStoppedError):
        await main.run(settings, load_profile(settings))

    [client] = clients
    client.cookies.extract_cookies(httpx.Response(200, headers=SET_COOKIE, request=httpx.Request("GET", SITE)))
    assert dict(client.cookies) == {}
