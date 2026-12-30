"""InfoJobs' public search page and job page: HTML with no login, no cookie and no filter of the site."""

from collections.abc import Callable
from datetime import UTC, datetime
from html import escape

import httpx
import pytest

from app.errors import SourceUnavailableError
from app.schemas.job import Job
from app.services.workplace import WorkplaceFilter
from app.sources.infojobs import InfoJobsSource
from app.state.seen_store import SeenStore
from tests.helpers import FakeNotifier, make_watcher

# 01:10 of 28/12 in São Paulo: a job published at 23:50 has yesterday's date and took a while to show up.
NOW = datetime(2026, 12, 28, 4, 10, tzinfo=UTC)
EMPTY = '<div>Ops! Nenhuma vaga foi encontrada</div><img src="/images/common/not-found/not-found.svg" />'

type Page = Callable[[httpx.Request], httpx.Response]


def card(
    job_id: str,
    *,
    title: str = "Desenvolvedor Python",
    company: str = "Acme",
    place: str = "Campinas - SP",
    workplace: str = "Híbrido",
    date: str = "2026/12/28 06:01:00",
    snippet: str = "Vaga para Python cort...",
) -> str:
    """A job of the list, with the markup of the live page around made-up data."""
    distance = (
        '<span hidden class="js_divUserVagaDistance">, <span class="js_UserVagaDistance">0</span> Km de você.</span>'
    )
    return f"""
    <div data-typesimilar="" class="card card-shadow js_rowCard ">
      <div id="vacancy{job_id}" data-id="{job_id}" class="pt-24 js_cardLink" data-href="/evil__{job_id}.aspx">
        <div hidden class="js_date" data-value="{date}"><div class="tag"><span>NOVA</span></div></div>
        <a href="https://evil.example.com/forged"><h2 class="h3 text-body mb-2 js_vacancyTitle">
          {escape(title)}
        </h2></a>
        <div class="text-medium small text-nowrap">28 dez</div>
        <div class="mr-8"><span class="font-weight-bold text-body">4,5</span></div>
        <div class="text-body"><a class="text-body" href="/acme">{escape(company)}
          <span class="text-nowrap">SA <span data-bs-title="<div class='mb-8'>Selo</div>"></span></span></a></div>
        <div class="mb-8">
          {escape(place)}{distance if " - " in place else ""}
        </div>
        <div class="d-inline-flex flex-wrap mb-8 text-medium">
          <div><svg class="icon"></svg> A combinar</div><div><svg class="icon"></svg> {workplace}</div>
        </div>
        <div class="text-medium">{escape(snippet)}</div>
      </div>
      <a class="js_linkGroupedVacanciesCollapsible" data-id="{job_id}">+2 vagas</a>
    </div>"""


def results(*cards: str) -> httpx.Response:
    return httpx.Response(200, text=f'<html><div id="resumeVacancies"></div>{"".join(cards)}</html>')


def job_page(description: str = "Vaga para Python.\nCom a descrição inteira.") -> httpx.Response:
    return httpx.Response(
        200,
        text=f"""<html><h2 class="js_vacancyHeaderTitle">Dev</h2><p>Fora do painel</p>
        <div class="pt-24 js_vacancyDataPanels"><a>Veja se esta vaga combina com você</a>
          <p class="mb-16 white-space-pre-line">{escape(description)}</p>
          <p><span>Tipo de contrato e Jornada:</span> Efetivo &#x2013; CLT</p>
          <ul class="custom-list"><li>Escolaridade Mínima: Ensino Superior</li><li>Inglês</li></ul>
          <form id="RegisterAlertForm"><span>Denunciar vaga</span></form></div>
        <div class="js_similarVacancies">{card("99", title="Outra vaga")}<p>Outra empresa</p></div></html>""",
    )


# As the live site answers for a job that left: 200, a notice, and jobs of other companies.
GONE = httpx.Response(
    200,
    text=f'<div class="mt-16 js_VacancyNotFound"><h2>Ops!</h2></div><div>{card("99", title="Outra vaga")}</div>',
)


class Site:
    """The site: `page` answers each request, and every request is kept."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.page(request)

    @property
    def urls(self) -> list[str]:
        return [str(request.url) for request in self.requests]

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def source(client: httpx.AsyncClient) -> InfoJobsSource:
    return InfoJobsSource(client, term_delay=0, clock=lambda: NOW)


async def test_each_or_alternative_is_one_plain_search() -> None:
    site = Site(lambda request: results(card("1" if request.url.params["palabra"] == "python" else "2")))
    async with site.client() as client:
        found = await source(client).fetch_recent("(python OR java) NOT senior", "Brazil", window_seconds=3600)

    assert [j.id for j in found] == ["1", "2"]
    # Only the term: neither the place nor any filter of the site.
    assert site.urls == [f"https://www.infojobs.com.br/empregos.aspx?palabra={term}" for term in ("python", "java")]
    for request in site.requests:
        assert request.headers["user-agent"] == "linkedin-api-job-alert/0.1"
        assert "cookie" not in request.headers


async def test_job_is_parsed_and_its_link_rebuilt_from_the_id() -> None:
    site = Site(
        lambda _: results(
            card("12330337", title="Dev Python & Go | Pleno"),
            card("2", place="Todo Brasil", workplace="Home office"),
            card("3", place="Poá - SP", workplace="Presencial"),
            card("4", workplace="Outro"),
        )
    )
    async with site.client() as client:
        found = await source(client).fetch_recent("python", "Brazil", window_seconds=3600)

    first = found[0]
    assert (first.key, first.title, first.company) == ("infojobs:12330337", "Dev Python & Go | Pleno", "Acme SA")
    assert first.url == "https://www.infojobs.com.br/vaga-de-emprego__12330337.aspx"
    assert [j.location for j in found] == [
        "Campinas, SP (Híbrido)",
        "Brasil (Remoto)",
        "Poá, SP (Presencial)",
        "Campinas, SP",
    ]


async def test_a_hybrid_or_onsite_job_keeps_a_state_the_workplace_filter_reads() -> None:
    async with Site(lambda _: results(card("1"))).client() as client:
        [found] = await source(client).fetch_recent("python", "Brazil", window_seconds=3600)

    only_sp = WorkplaceFilter(hybrid_in=frozenset({"SP"}), onsite_in=frozenset({"SP"}))
    only_rj = WorkplaceFilter(hybrid_in=frozenset({"RJ"}), onsite_in=frozenset({"RJ"}))
    for workplace in ("hybrid", "onsite"):
        assert only_sp.accepts(workplace, found.location)
        assert not only_rj.accepts(workplace, found.location)


@pytest.mark.parametrize(
    ("location", "ids"),
    [
        ("Brazil", ["1", "2", "3", "4"]),
        ("São Paulo", ["1", "2", "4"]),  # the state, the city, and the job open to the whole country
        ("Curitiba, Brazil", ["3", "4"]),
        ("Lisbon", ["4"]),
    ],
)
async def test_only_jobs_in_the_searched_place_are_kept(location: str, ids: list[str]) -> None:
    site = Site(
        lambda _: results(
            card("1"),
            card("2", place="São Paulo - SP"),
            card("3", place="Curitiba - PR"),
            card("4", place="Todo Brasil"),
        )
    )
    async with site.client() as client:
        found = await source(client).fetch_recent("python", location, window_seconds=3600)

    assert [j.id for j in found] == ids


async def test_only_the_day_of_the_list_counts_because_its_hour_has_no_am_or_pm() -> None:
    site = Site(
        lambda _: results(
            card("1", date="2026/12/28 12:40:00"),  # 00:40
            card("2", date="2026/12/27 11:50:00"),  # 23:50, shown as 11:50
            card("3", date="2026/12/24 11:50:00"),
        )
    )
    async with site.client() as client:
        recent = await source(client).fetch_recent("python", "Brazil", window_seconds=3600)
        any_date = await source(client).fetch_recent("python", "Brazil", window_seconds=None)

    assert [j.id for j in recent] == ["1", "2"]
    assert [j.id for j in any_date] == ["1", "2", "3"]


@pytest.mark.parametrize(
    "broken",
    [{"date": "28 dez"}, {"title": ""}, {"place": "Campinas/SP"}, {"place": "Lisboa - PT"}],
    ids=["date", "title", "place", "state"],
)
async def test_a_list_where_no_job_is_recognized_is_a_failure(broken: dict[str, str]) -> None:
    async with Site(lambda _: results(card("1", **broken), card("2", **broken))).client() as client:
        with pytest.raises(SourceUnavailableError, match="no job recognized"):
            await source(client).fetch_recent("python", "Brazil", window_seconds=3600)


async def test_the_page_of_an_empty_search_is_zero_jobs_not_a_failure() -> None:
    async with Site(lambda _: httpx.Response(200, text=EMPTY)).client() as client:
        assert await source(client).fetch_recent("python", "Brazil", window_seconds=3600) == []


async def test_a_page_with_no_job_and_no_empty_notice_is_a_failure_and_opens_the_circuit() -> None:
    site = Site(lambda _: httpx.Response(200, text="<html>Checking your browser</html>"))
    async with site.client() as client:
        infojobs = source(client)
        for _ in range(3):
            with pytest.raises(SourceUnavailableError, match="layout changed") as failed:
                await infojobs.fetch_recent("python", "Brazil", window_seconds=3600)
            assert not failed.value.blocked
        with pytest.raises(SourceUnavailableError, match="circuit open"):
            await infojobs.fetch_recent("python", "Brazil", window_seconds=3600)


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("where", ["search", "page"])
async def test_a_block_opens_the_circuit(status: int, where: str) -> None:
    site = Site(lambda _: httpx.Response(status, headers={"Retry-After": "120"}))
    job = Job(id="1", title="Dev", source="infojobs")
    async with site.client() as client:
        infojobs = source(client)
        with pytest.raises(SourceUnavailableError) as blocked:
            if where == "search":
                await infojobs.fetch_recent("python OR java", "Brazil", window_seconds=3600)
            else:
                await infojobs.fetch_details(job)
        assert blocked.value.blocked and blocked.value.retry_after == 120
        with pytest.raises(SourceUnavailableError, match="circuit open"):
            await infojobs.fetch_recent("python", "Brazil", window_seconds=3600)
        with pytest.raises(SourceUnavailableError, match="circuit open"):
            await infojobs.fetch_details(job)

    assert len(site.requests) == 1


async def test_a_timeout_is_a_failure() -> None:
    def slow(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    async with Site(slow).client() as client:
        with pytest.raises(SourceUnavailableError, match="network error: ReadTimeout") as failed:
            await source(client).fetch_recent("python", "Brazil", window_seconds=3600)

    assert not failed.value.blocked


async def test_the_job_page_brings_the_whole_description_and_the_requirements_and_nothing_else() -> None:
    # Read from the text of the page: a job of "Todo Brasil" has no JobPosting block.
    site = Site(lambda request: results(card("7")) if "empregos" in request.url.path else job_page())
    async with site.client() as client:
        infojobs = source(client)
        assert infojobs.pages_need_requests
        [found] = await infojobs.fetch_recent("python", "Brazil", window_seconds=3600)
        details = await infojobs.fetch_details(found)

    assert site.urls[-1] == found.url
    assert details.description == (
        "Vaga para Python. Com a descrição inteira. Tipo de contrato e Jornada: Efetivo \u2013 CLT "
        "Escolaridade Mínima: Ensino Superior Inglês"
    )
    assert not details.closed


async def test_a_job_that_left_the_site_counts_as_closed() -> None:
    async with Site(lambda _: GONE).client() as client:
        details = await source(client).fetch_details(Job(id="7", title="Dev", source="infojobs"))

    assert details.closed and "Outra vaga" not in details.description


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(500), httpx.Response(200, text="<html>Checking your browser</html>")],
    ids=["status", "no-description"],
)
async def test_a_job_page_that_fails_does_not_stop_the_source(answer: httpx.Response) -> None:
    site = Site(lambda request: results(card("7")) if "empregos" in request.url.path else answer)
    async with site.client() as client:
        infojobs = source(client)
        for _ in range(4):
            with pytest.raises(SourceUnavailableError) as failed:
                await infojobs.fetch_details(Job(id="7", title="Dev", source="infojobs"))
            assert not failed.value.blocked
        assert len(await infojobs.fetch_recent("python", "Brazil", window_seconds=3600)) == 1


async def test_a_job_left_out_by_the_filters_never_has_its_page_opened() -> None:
    site = Site(
        lambda request: (
            results(
                card("1"),
                card("2", place="Curitiba - PR"),  # outside JOB_LOCATION
                card("3", title="Desenvolvedor Python Sênior"),  # a NOT term in the title
                card("4", date="2026/11/01 06:01:00"),  # old
                card("5"),  # already seen
            )
            if "empregos" in request.url.path
            else GONE
        )
    )
    store = SeenStore(None)
    store.mark(["infojobs:5"], NOW)
    async with site.client() as client:
        watcher = make_watcher(
            None,
            [FakeNotifier("email")],
            sources=[source(client)],
            searches=["python NOT senior"],
            location="São Paulo",
            store=store,
        )
        await watcher.digest_now()

    assert [url for url in site.urls if "vaga-de" in url] == [
        "https://www.infojobs.com.br/vaga-de-emprego__1.aspx",
    ]
