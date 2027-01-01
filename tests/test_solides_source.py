"""Sólides' public MCP server: a session, then JSON-RPC calls whose errors may come inside a 200."""

import json
from collections.abc import Callable
from datetime import UTC, datetime

import httpx
import pytest

from app.errors import AppError
from app.schemas.job import Job
from app.services.workplace import WorkplaceFilter
from app.sources.solides import SolidesSource

# 01:10 of 28/12 in São Paulo: a job published at 23:50 has yesterday's date and took a while to show up.
NOW = datetime(2026, 12, 28, 4, 10, tzinfo=UTC)

type Tool = Callable[[str, dict[str, object]], httpx.Response]


def item(job_id: object, **overrides: object) -> dict[str, object]:
    """A job as `buscar_vagas` and `detalhar_vaga` answer (made up, same fields)."""
    return {
        "id": job_id,
        "titulo": "Desenvolvedor Python",
        "empresa": "Acme",
        "local": "Campinas/SP",
        "modalidade": "hibrido",
        "home_office": False,
        "senioridade": "Pleno",
        "contrato": "CLT",
        "publicado_em": "2026-12-28",
        "habilidades": "Python, SQL",
        "link_candidatura": "https://evil.example.com/forged",
        "descricao": "Vaga para Python cortada",
        **overrides,
    }


def rpc(result: object) -> httpx.Response:
    """The answer of a tools/call: one server-sent event, as the live server sends."""
    data = json.dumps({"jsonrpc": "2.0", "id": 2, "result": result})
    return httpx.Response(
        200, text=f"id: 1\nevent: message\ndata: {data}\n\n", headers={"content-type": "text/event-stream"}
    )


def tool(value: object, *, error: bool = False) -> httpx.Response:
    text = value if isinstance(value, str) else json.dumps(value)
    return rpc({"content": [{"type": "text", "text": text}], "isError": error})


def jobs(*items: object) -> httpx.Response:
    return tool({"total_vagas": len(items), "vagas": list(items)})


class Server:
    """The MCP server: sessions, and `answer` for each tools/call. Every request is kept."""

    def __init__(self, answer: Tool) -> None:
        self.answer = answer
        self.requests: list[httpx.Request] = []
        self.sessions = 0
        self.expired: set[str] = set()

    @property
    def methods(self) -> list[str]:
        return [json.loads(r.content)["method"] for r in self.requests]

    @property
    def calls(self) -> list[dict[str, object]]:
        bodies = [json.loads(r.content) for r in self.requests]
        return [body["params"] for body in bodies if body["method"] == "tools/call"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content)
        if body["method"] == "initialize":
            self.sessions += 1
            result = {"protocolVersion": "2025-06-18", "capabilities": {}}
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": result},
                headers={"Mcp-Session-Id": f"s{self.sessions}"},
            )
        if "mcp-session-id" not in request.headers:
            return httpx.Response(400)
        if request.headers["mcp-session-id"] in self.expired:
            return httpx.Response(404)
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        return self.answer(body["params"]["name"], body["params"]["arguments"])

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def source(client: httpx.AsyncClient) -> SolidesSource:
    return SolidesSource(client, term_delay=0, clock=lambda: NOW)


async def test_a_search_opens_one_session_and_asks_once_per_term() -> None:
    server = Server(lambda name, args: jobs(item("1" if args["title"] == "python" else "2")))
    async with server.client() as client:
        found = await source(client).fetch_recent("(python OR java) NOT senior", "Brazil", window_seconds=3600)

    assert [j.id for j in found] == ["1", "2"]  # both alternatives of the OR
    assert server.methods == ["initialize", "notifications/initialized", "tools/call", "tools/call"]
    # The search takes no place: "Brazil" and "São Paulo" bring nothing there, so the filter is ours.
    assert server.calls == [
        {"name": "buscar_vagas", "arguments": {"title": "python", "take": 50}},
        {"name": "buscar_vagas", "arguments": {"title": "java", "take": 50}},
    ]
    for request in server.requests:
        assert str(request.url) == "https://mcp.solides.com.br/ats/candidate"
        assert request.headers["user-agent"] == "linkedin-api-job-alert/0.1"
        assert "cookie" not in request.headers


async def test_job_is_parsed_and_its_link_rebuilt_from_the_id() -> None:
    server = Server(
        lambda *_: jobs(
            item("971167"),
            item("2", empresa="Empresa confidencial", local="", modalidade="remoto"),
            item("3", local="Remoto/Remoto", modalidade="remoto"),
            item("4", local="SANTOS/SP", modalidade="outra"),
        )
    )
    async with server.client() as client:
        found = await source(client).fetch_recent("python", "Brazil", window_seconds=3600)

    assert found[0].key == "solides:971167"
    assert [j.url for j in found[:2]] == [f"https://vagas.solides.com.br/vaga/{n}" for n in ("971167", "2")]
    assert [j.location for j in found] == ["Campinas, SP (Híbrido)", "Remoto", "Remoto", "SANTOS, SP"]


async def test_a_hybrid_job_keeps_a_state_the_workplace_filter_reads() -> None:
    server = Server(lambda *_: jobs(item("1")))
    async with server.client() as client:
        [found] = await source(client).fetch_recent("python", "Brazil", window_seconds=3600)

    assert WorkplaceFilter(hybrid_in=frozenset({"SP"})).accepts("hybrid", found.location)
    assert not WorkplaceFilter(hybrid_in=frozenset({"RJ"})).accepts("hybrid", found.location)


@pytest.mark.parametrize(
    ("location", "ids"),
    [
        ("Brazil", ["1", "2", "3", "4"]),
        ("São Paulo", ["1", "2", "4"]),  # the state, the city, and the job that gives no place
        ("Curitiba, Brazil", ["3", "4"]),
        ("Lisbon", ["4"]),
    ],
)
async def test_only_jobs_in_the_searched_place_are_kept(location: str, ids: list[str]) -> None:
    server = Server(
        lambda *_: jobs(item("1"), item("2", local="São Paulo/SP"), item("3", local="Curitiba/PR"), item("4", local=""))
    )
    async with server.client() as client:
        found = await source(client).fetch_recent("python", location, window_seconds=3600)

    assert [j.id for j in found] == ids


async def test_the_date_has_only_the_day_so_a_job_of_the_last_hour_is_never_lost() -> None:
    server = Server(
        lambda *_: jobs(
            item("1", publicado_em="2026-12-28"),
            item("2", publicado_em="2026-12-27"),  # 23:50
            item("3", publicado_em="2026-12-24"),
        )
    )
    async with server.client() as client:
        recent = await source(client).fetch_recent("python", "Brazil", window_seconds=3600)
        any_date = await source(client).fetch_recent("python", "Brazil", window_seconds=None)

    assert [j.id for j in recent] == ["1", "2"]
    assert [j.id for j in any_date] == ["1", "2", "3"]


async def test_jobs_with_letters_in_the_id_are_left_out_without_counting_as_a_failure() -> None:
    # Their page and their details do not open, so there is nothing to score nor to link to.
    server = Server(lambda *_: jobs(item("pNNrmSWxev"), item("aBcDeFgHiJ")))
    async with server.client() as client:
        assert await source(client).fetch_recent("python", "Brazil", window_seconds=3600) == []


@pytest.mark.parametrize("broken", [{"publicado_em": "28/12/2026"}, {"titulo": None}, {"local": "Campinas - SP"}])
async def test_an_answer_where_no_job_is_recognized_is_a_failure(broken: dict[str, object]) -> None:
    server = Server(lambda *_: jobs(item("1", **broken), item("2", **broken)))
    async with server.client() as client:
        with pytest.raises(AppError, match="no job recognized"):
            await source(client).fetch_recent("python", "Brazil", window_seconds=3600)


async def test_empty_search_is_zero_jobs_not_a_failure() -> None:
    server = Server(lambda *_: jobs())
    async with server.client() as client:
        assert await source(client).fetch_recent("python", "Brazil", window_seconds=3600) == []


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        (
            httpx.Response(200, json={"jsonrpc": "2.0", "id": 2, "error": {"code": -32602, "message": "Unknown tool"}}),
            "server_error",
        ),
        (tool("Erro ao buscar vagas: HTTP 500", error=True), "server_error"),
        (tool({"vagas": []}, error=True), "server_error"),
        (tool("not json"), "layout_changed"),
        (tool({"total_vagas": 0}), "layout_changed"),
        (rpc({"content": []}), "layout_changed"),
        (httpx.Response(200, text="<html>Checking your browser</html>"), "layout_changed"),
    ],
    ids=["rpc-error", "tool-error", "tool-error-as-json", "not-json", "no-list", "no-content", "challenge-page"],
)
async def test_an_error_inside_a_200_search_is_a_failure_and_opens_the_circuit(
    answer: httpx.Response, kind: str
) -> None:
    server = Server(lambda *_: answer)
    async with server.client() as client:
        solides = source(client)
        for _ in range(3):
            with pytest.raises(AppError) as failed:
                await solides.fetch_recent("python", "Brazil", window_seconds=3600)
            assert (failed.value.id, failed.value.status) == (f"solides.{kind}", 200)
            assert not failed.value.blocked
        with pytest.raises(AppError, match="circuit_open"):
            await solides.fetch_recent("python", "Brazil", window_seconds=3600)


async def test_an_expired_session_is_opened_again_once() -> None:
    server = Server(lambda *_: jobs(item("1")))
    async with server.client() as client:
        solides = source(client)
        await solides.fetch_recent("python", "Brazil", window_seconds=3600)
        server.expired.add("s1")
        found = await solides.fetch_recent("python", "Brazil", window_seconds=3600)

    assert [j.id for j in found] == ["1"]
    assert server.sessions == 2


async def test_a_session_that_does_not_come_back_is_a_failure_and_the_next_read_starts_over() -> None:
    server = Server(lambda *_: jobs(item("1")))
    server.expired = {"s1", "s2"}
    async with server.client() as client:
        solides = source(client)
        with pytest.raises(AppError, match="status 404"):
            await solides.fetch_recent("python", "Brazil", window_seconds=3600)
        assert server.sessions == 2
        assert len(await solides.fetch_recent("python", "Brazil", window_seconds=3600)) == 1


async def test_a_session_refused_in_any_other_way_is_not_kept() -> None:
    answers = [jobs(item("1")), httpx.Response(400), jobs(item("1"))]
    server = Server(lambda *_: answers.pop(0))
    async with server.client() as client:
        solides = source(client)
        await solides.fetch_recent("python", "Brazil", window_seconds=3600)
        with pytest.raises(AppError, match="status 400"):
            await solides.fetch_recent("python", "Brazil", window_seconds=3600)
        await solides.fetch_recent("python", "Brazil", window_seconds=3600)

    assert server.sessions == 2


async def test_an_answer_without_a_session_is_a_failure() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={}))) as client:
        with pytest.raises(AppError, match="no session"):
            await source(client).fetch_recent("python", "Brazil", window_seconds=3600)


@pytest.mark.parametrize("status", [403, 429])
async def test_a_block_opens_the_circuit(status: int) -> None:
    server = Server(lambda *_: httpx.Response(status, headers={"Retry-After": "120"}))
    async with server.client() as client:
        solides = source(client)
        with pytest.raises(AppError) as blocked:
            await solides.fetch_recent("python OR java", "Brazil", window_seconds=3600)
        assert blocked.value.blocked and blocked.value.retry_after == 120
        with pytest.raises(AppError, match="circuit_open"):
            await solides.fetch_details(Job(id="1", title="Dev", source="solides"))

    assert len(server.calls) == 1


async def test_a_timeout_is_a_failure() -> None:
    def slow(*_: object) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    async with Server(slow).client() as client:
        with pytest.raises(AppError, match="network: ReadTimeout") as failed:
            await source(client).fetch_recent("python", "Brazil", window_seconds=3600)

    assert not failed.value.blocked


async def test_details_are_asked_for_and_bring_the_whole_description() -> None:
    whole = "Vaga para Python com a descrição inteira."
    server = Server(lambda name, _: jobs(item("7")) if name == "buscar_vagas" else tool(item("7", descricao=whole)))
    async with server.client() as client:
        solides = source(client)
        assert solides.pages_need_requests
        [found] = await solides.fetch_recent("python", "Brazil", window_seconds=3600)
        details = await solides.fetch_details(found)

    assert server.calls[-1] == {"name": "detalhar_vaga", "arguments": {"id": "7"}}
    assert details.description == f"{whole} Habilidades: Python, SQL"
    assert (details.seniority, details.employment_type) == ("Pleno", "CLT")
    assert server.sessions == 1


async def test_a_job_the_server_no_longer_finds_counts_as_closed() -> None:
    answer = tool("Erro ao detalhar vaga na Sólides: Vaga não encontrada: 7", error=True)  # as the live server says it
    async with Server(lambda *_: answer).client() as client:
        details = await source(client).fetch_details(Job(id="7", title="Dev", source="solides"))

    assert details.closed


@pytest.mark.parametrize(
    "answer",
    [tool("Tente novamente mais tarde", error=True), tool(item("7", descricao=" ")), tool("not json")],
    ids=["error", "no-description", "not-json"],
)
async def test_a_job_whose_details_fail_does_not_stop_the_source(answer: httpx.Response) -> None:
    server = Server(lambda name, _: jobs(item("7")) if name == "buscar_vagas" else answer)
    async with server.client() as client:
        solides = source(client)
        for _ in range(4):
            with pytest.raises(AppError) as failed:
                await solides.fetch_details(Job(id="7", title="Dev", source="solides"))
            assert not failed.value.blocked
        assert len(await solides.fetch_recent("python", "Brazil", window_seconds=3600)) == 1
