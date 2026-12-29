"""Sólides' job board (vagas.solides.com.br), read through the public MCP server Sólides offers for job search.

MCP here is only JSON-RPC over POST: open a session, then call a tool. It takes no key, no login and no cookies. A tool
that fails still answers 200, with the error in the body.
"""

import json
from datetime import date, datetime, timedelta

import httpx
from pydantic import BaseModel, ValidationError

from app.errors import CircuitOpenError, SourceUnavailableError
from app.schemas.job import Job, JobDetails, Source
from app.services.workplace import STATES
from app.sources.base import JSON_HEADERS, TIMEOUT_SECONDS, Listed, TermSearchSource
from app.utils.local_time import LOCAL
from app.utils.place import in_place

MCP_URL = "https://mcp.solides.com.br/ats/candidate"
_PROTOCOL = "2025-06-18"
_CLIENT = {"name": "linkedin-api-job-alert", "version": "0.1"}
# The server refuses a client that does not take both.
_HEADERS = {**JSON_HEADERS, "Accept": "application/json, text/event-stream"}
_PAGE_SIZE = 50  # the most it gives; the newest come first
# The search brings only open jobs, and the details have no status: a job that left the board is just not found.
_NOT_FOUND = "Vaga não encontrada"
_REMOVED = JobDetails(description="Vaga removida da Sólides.", closed=True)
_WORKPLACES = {"remoto": "Remoto", "hibrido": "Híbrido", "presencial": "Presencial"}


class _JobNotFoundError(SourceUnavailableError):
    """The server does not know the job (anymore)."""


class _Item(BaseModel):
    """One job of the search, only the fields read here."""

    id: str
    titulo: str
    empresa: str | None = None
    local: str  # "Campinas/SP"; empty or "Remoto/Remoto" for a job without a place
    modalidade: str | None = None
    publicado_em: date
    descricao: str | None = None

    def place(self) -> tuple[str, str]:
        """City and state code. Raises ValueError on another shape: every job would fall out of JOB_LOCATION."""
        city, slash, state = self.local.partition("/")
        if self.local and not slash:
            raise ValueError("place is not city/state")
        return (city, state) if state in STATES else ("", "")

    def job(self, job_id: str) -> Job:
        location = ", ".join(filter(None, self.place()))
        workplace = _WORKPLACES.get(self.modalidade or "")
        if workplace:
            location = f"{location} ({workplace})" if location else workplace
        return Job(id=job_id, title=self.titulo, company=self.empresa or "", location=location, source="solides")

    def in_location(self, location: str) -> bool:
        city, state = self.place()
        return in_place(location, city=city, state=STATES[state][0] if state else "")

    @property
    def visible_until(self) -> datetime:
        """The date has only the day, so the job counts as published up to the end of the next one: none is lost, and
        the ones already seen are not sent again (BR-003)."""
        return datetime.combine(self.publicado_em, datetime.min.time(), LOCAL) + timedelta(days=2)


class _Details(BaseModel):
    descricao: str
    habilidades: str | None = None
    senioridade: str | None = None
    contrato: str | None = None

    def details(self) -> JobDetails:
        text = self.descricao.strip()
        return JobDetails(
            description=f"{text} Habilidades: {self.habilidades}" if text and self.habilidades else text,
            seniority=self.senioridade or "",
            employment_type=self.contrato or "",
        )


def _rpc_answer(response: httpx.Response) -> object:
    """The JSON-RPC message, sent as JSON or as a server-sent event. None when it is neither."""
    events = [line.removeprefix("data:") for line in response.text.splitlines() if line.startswith("data:")]
    for text in events or [response.text]:
        try:
            message: object = json.loads(text)
        except ValueError:
            continue
        if isinstance(message, dict) and "id" in message:  # one without it is a notice, not the answer
            return message
    return None


def _tool_answer(response: httpx.Response) -> object:
    """What the tool returned: JSON, inside the text of the answer. Raises SourceUnavailableError for an error inside
    a 200. The error text is not repeated: it is the server's, and may carry anything."""
    answer = _rpc_answer(response)
    result = answer.get("result") if isinstance(answer, dict) else None
    content = result.get("content") if isinstance(result, dict) else None
    first = content[0] if isinstance(content, list) and content else None
    text = first.get("text") if isinstance(first, dict) else None
    if isinstance(result, dict) and result.get("isError") and isinstance(text, str) and _NOT_FOUND in text:
        raise _JobNotFoundError("job not found")
    if not isinstance(result, dict) or result.get("isError") or not isinstance(text, str):
        raise SourceUnavailableError("error inside a 200 answer")
    try:
        value: object = json.loads(text)
    except ValueError:
        raise SourceUnavailableError("tool answer is not JSON: layout changed") from None
    return value


class SolidesSource(TermSearchSource):
    # The search takes no place: it only knows "Cidade - UF" and answers zero jobs to "Brazil", with no error. The
    # description it brings is cut at ~600 characters, so a new job's details are asked for.
    name: Source = "solides"
    pages_need_requests = True

    _session: str | None = None

    async def _fetch_term(self, term: str, window_seconds: int | None) -> list[object]:
        response = self._ok(await self._call("buscar_vagas", {"title": term, "take": _PAGE_SIZE}))
        try:
            answer = _tool_answer(response)
        except SourceUnavailableError:
            self._breaker.record_failure()
            raise
        return self._list_in(answer, "vagas")

    def _read(self, raw: object, now: datetime, location: str) -> Listed:
        item = _Item.model_validate(raw)
        # An id with letters opens neither its page nor its details: there is nothing to score nor to link to.
        opens = item.id.isdecimal()
        return Listed(
            item.job(item.id if opens else "0"),  # left out below; the rest of it is still checked
            item.visible_until,
            bool((item.descricao or "").strip()),
            None,
            wanted=opens and item.in_location(location),
        )

    async def fetch_details(self, job: Job) -> JobDetails:
        """The whole description, or a closed job when the server no longer finds it. An error here is of this job only:
        it must not stop the search."""
        if not self._breaker.allow():
            raise CircuitOpenError
        response = await self._call("detalhar_vaga", {"id": job.id})
        if response.status_code != 200:
            raise SourceUnavailableError(f"status {response.status_code}")
        try:
            return _Details.model_validate(_tool_answer(response)).details()
        except _JobNotFoundError:
            return _REMOVED
        except ValidationError:
            raise SourceUnavailableError("no description in the job details") from None

    async def _call(self, tool: str, arguments: dict[str, object]) -> httpx.Response:
        """The answer of a tool, with any status but a block. A session the server forgot (404) is opened again once;
        after any other refusal it is dropped, so the next call starts over."""
        params: dict[str, object] = {"name": tool, "arguments": arguments}
        response = await self._post("tools/call", params, self._session or await self._open_session())
        if response.status_code == 404:
            response = await self._post("tools/call", params, await self._open_session())
        if response.status_code != 200:
            self._session = None
        return response

    async def _open_session(self) -> str:
        params: dict[str, object] = {"protocolVersion": _PROTOCOL, "capabilities": {}, "clientInfo": _CLIENT}
        response = self._ok(await self._post("initialize", params))
        session: str | None = response.headers.get("mcp-session-id")
        if not session:
            raise self._layout_changed("no session in the answer")
        await self._post("notifications/initialized", None, session)
        self._session = session
        return session

    async def _post(self, method: str, params: dict[str, object] | None, session: str | None = None) -> httpx.Response:
        headers = _HEADERS | ({"Mcp-Session-Id": session, "Mcp-Protocol-Version": _PROTOCOL} if session else {})
        # Only a message without `params` here is a notice, which has no id: nothing is answered to it.
        body: dict[str, object] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body |= {"id": 1, "params": params}
        return await self._answer(self._client.post(MCP_URL, json=body, headers=headers, timeout=TIMEOUT_SECONDS))
