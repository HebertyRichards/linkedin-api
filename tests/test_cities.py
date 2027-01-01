"""The cities of WORKPLACE_*_IN against the IBGE list, once at boot (BR-001). Never the real site."""

import asyncio
import logging
from collections.abc import Callable

import httpx
import pytest

from app import main
from app.services.cities import UnknownCityError, check_cities
from app.services.profile import load_profile
from app.services.workplace import WorkplaceFilter
from tests.helpers import RESUME_YAML, make_settings

IBGE = {
    "SP": ["São Paulo", "Santo André", "Campinas", "Estrela d'Oeste", "Embu-Guaçu"],
    "RJ": ["Rio de Janeiro", "Niterói"],
    "PB": ["João Pessoa", "Santo André"],
}


def ibge(request: httpx.Request) -> httpx.Response:
    states = request.url.path.split("/")[-2].split("|")
    return httpx.Response(200, json=[{"municipio-nome": n, "UF-sigla": s} for s in states for n in IBGE.get(s, [])])


async def check(places: set[str], answer: Callable[[httpx.Request], httpx.Response] = ibge) -> list[httpx.Request]:
    """The requests the check sent."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return answer(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await check_cities(client, WorkplaceFilter(onsite_in=frozenset(places)), retry_base_delay=0)
    return sent


@pytest.mark.parametrize("places", [set[str](), {"SP"}, {"SP", "RJ"}, {"BR"}])
async def test_without_a_city_nothing_is_asked(places: set[str]) -> None:
    assert await check(places) == []


@pytest.mark.parametrize(
    "places",
    [
        {"São Paulo/SP"},
        {"São Paulo/SP", "Santo André/SP"},
        {"São Paulo/SP", "Niterói/RJ"},
        {"Santo André/PB", "RJ"},
        {"sao paulo/SP", "ESTRELA D\u2019OESTE/SP", "Embu Guacu/SP"},
    ],
)
async def test_cities_that_exist_let_the_worker_start(places: set[str], caplog: pytest.LogCaptureFixture) -> None:
    assert len(await check(places)) == 1  # one request, whatever the number of cities
    assert not caplog.records


async def test_only_the_states_of_the_cities_are_sent() -> None:
    [request] = await check({"Santo André/SP", "Niterói/RJ", "MG"})
    assert request.url.path.endswith("/estados/RJ|SP/municipios")
    assert "Andr" not in str(request.url) and not request.content


async def test_hybrid_cities_are_checked_too() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(ibge)) as client:
        with pytest.raises(UnknownCityError, match="Niteroy/RJ"):
            await check_cities(client, WorkplaceFilter(hybrid_in=frozenset({"Niteroy/RJ"})))


async def test_a_city_that_is_not_in_the_state_stops_the_boot_with_the_closest_names() -> None:
    with pytest.raises(UnknownCityError) as error:
        await check({"Santo Andre/SP", "Sto André/SP", "Niterói/SP", "Xyz/RJ"})
    message = str(error.value)
    assert "Sto André/SP (closest name: Santo André/SP)" in message
    assert "Niterói/SP" in message and "Xyz/RJ" in message and "Santo Andre/SP" not in message
    assert "WORKPLACE_HYBRID_IN" in message and "WORKPLACE_ONSITE_IN" in message


def _offline(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route", request=request)


@pytest.mark.parametrize(
    ("answer", "requests"),
    [
        pytest.param(_offline, 3, id="offline"),
        pytest.param(lambda _: httpx.Response(503), 3, id="down"),
        pytest.param(lambda _: httpx.Response(429), 3, id="rate-limited"),
        pytest.param(lambda _: httpx.Response(404), 1, id="not-found"),
        pytest.param(lambda _: httpx.Response(302), 1, id="redirect"),
        pytest.param(lambda _: httpx.Response(200, json=[]), 1, id="empty"),
        pytest.param(lambda _: httpx.Response(200, text="<html>"), 1, id="not-json"),
        pytest.param(lambda _: httpx.Response(200, json=[{"nome": "x"}]), 1, id="another-shape"),
        pytest.param(
            lambda _: httpx.Response(200, json=[{"municipio-nome": "Niterói", "UF-sigla": "RJ"}]),
            1,
            id="a-state-missing",
        ),
    ],
)
async def test_without_the_list_the_worker_starts_with_one_warning(
    answer: Callable[[httpx.Request], httpx.Response], requests: int, caplog: pytest.LogCaptureFixture
) -> None:
    assert len(await check({"Sto André/SP", "Niterói/RJ"}, answer)) == requests
    [record] = caplog.records
    assert record.levelno == logging.WARNING and "not checked" in record.getMessage()


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (_offline, "ibge.network: ConnectError"),
        (lambda _: httpx.Response(503), "ibge.server_error: status 503"),
        (lambda _: httpx.Response(404), "ibge.rejected: status 404"),
        (lambda _: httpx.Response(200, text="<html>"), "ibge.layout_changed: status 200: ValidationError"),
    ],
)
async def test_the_warning_has_the_id_of_the_error(
    answer: Callable[[httpx.Request], httpx.Response], error: str, caplog: pytest.LogCaptureFixture
) -> None:
    await check({"Niterói/RJ"}, answer)
    assert caplog.messages == [f"Cities not checked, IBGE failed: {error}"]


async def test_a_wrong_city_stops_the_boot_before_any_source_is_built(monkeypatch: pytest.MonkeyPatch) -> None:
    async def site(_: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        return ibge(request)

    def never(*_: object) -> None:
        raise AssertionError("the boot went on")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", site)
    monkeypatch.setattr(main, "build_sources", never)
    settings = make_settings(resume_file="", resume_yaml=RESUME_YAML, workplace_onsite_in="Sto André/SP")
    with pytest.raises(UnknownCityError):
        await main.run(settings, load_profile(settings))


def test_the_process_ends_with_the_message_and_no_traceback(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run(*_: object) -> None:
        await asyncio.sleep(0)
        raise UnknownCityError("unknown city")

    settings = make_settings()
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "load_profile", lambda _: None)
    monkeypatch.setattr(main, "setup_logging", lambda *_, **__: None)
    monkeypatch.setattr(main, "run", run)
    with pytest.raises(SystemExit) as stopped:
        main.main()
    assert stopped.value.code == "unknown city"
