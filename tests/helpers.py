import json
from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime, timedelta

import httpx
from pydantic import SecretStr

from app.channels.base import Attachment, Message
from app.config.settings import Channel, Settings
from app.errors import SourceUnavailableError, UnusableReplyError
from app.schemas.job import Assessment, Job, JobDetails, PendingCause, Source, Workplace
from app.schemas.resume import TailoredResume
from app.services.dispatcher import Dispatcher
from app.services.llm import ChatClient
from app.services.tailor import TailoredFile
from app.services.watcher import Watcher
from app.services.workplace import WorkplaceFilter
from app.sources.base import JobSource
from app.state.seen_store import SeenStore

WHATSAPP: dict[str, object] = {
    "evolution_api_url": "https://evolution.example.com",
    "evolution_api_key": "evo_test_key",
    "evolution_instance": "job-alerts",
    "whatsapp_to": "5511999999999",
}
# Made-up token in the BotFather format.
TELEGRAM_TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghij"  # secrets-ok gitleaks:allow
TELEGRAM: dict[str, object] = {"telegram_bot_token": TELEGRAM_TOKEN, "telegram_chat_id": "987654321"}


GROQ_URL = "https://api.groq.com/openai/v1"
FALLBACK: dict[str, object] = {
    "llm_fallback_api_url": "https://openrouter.ai/api/v1",
    "llm_fallback_api_key": "sk-or-test-key",  # secrets-ok gitleaks:allow
    "llm_fallback_model": "openai/gpt-oss-20b:free",
}


def build_chat(
    client: httpx.AsyncClient, *, model: str, url: str = GROQ_URL, retry_base_delay: float = 0.0
) -> ChatClient:
    return ChatClient(
        client, url=url, api_key=SecretStr("gsk_test_key"), model=model, retry_base_delay=retry_base_delay
    )


def knowing_versions(
    handler: Callable[[httpx.Request], httpx.Response], versioned: Collection[str] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """Answers what each skill of the resume is, with `versioned` as software (None: every one); `handler` gets the
    rest."""

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["response_format"]["json_schema"]["name"] != "skill_kinds":
            return handler(request)
        names = json.loads(body["messages"][1]["content"])["skills"] if versioned is None else versioned
        content = json.dumps({"skills": [{"name": name, "kind": "software"} for name in names]})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}]})

    return answer


def make_settings(**overrides: object) -> Settings:
    """Validated without reading the environment: model_validate skips the env and .env sources."""
    values: dict[str, object] = {
        "job_keywords": "python",
        "job_location": "Brazil",
        "workplace_onsite_in": "",
        "resend_api_key": "re_test_key",
        "email_to": "me@example.com",
        "llm_api_key": "gsk_test_key",
        "resume_file": "curriculo.yaml",
        **overrides,
    }
    return Settings.model_validate(values)


def job(n: int, title: str = "Python Developer") -> Job:
    return Job(id=str(4400000000 + n), title=f"{title} {n}", company="Acme", location="São Paulo, Brazil")


def card(job_id: str, title: str = "Python Developer", company: str = "Acme Corp") -> str:
    """A job card with the markup observed on the live search page (trimmed)."""
    return f"""
<li>
  <div class="base-card base-search-card job-search-card" data-entity-urn="urn:li:jobPosting:{job_id}">
    <a class="base-card__full-link" href="https://www.linkedin.com/jobs/view/x-{job_id}?trk=1">
      <span class="sr-only">{title}</span>
    </a>
    <div class="base-search-card__info">
      <h3 class="base-search-card__title">
        {title}
      </h3>
      <h4 class="base-search-card__subtitle">
        <a class="hidden-nested-link" href="https://www.linkedin.com/company/acme">{company}</a>
      </h4>
      <div class="base-search-card__metadata">
        <span class="job-search-card__location">São Paulo, Brazil</span>
        <div class="job-posting-benefits"><span class="job-posting-benefits__text">Be an early applicant</span></div>
        <time class="job-search-card__listdate--new" datetime="2026-10-25">1 minute ago</time>
      </div>
    </div>
  </div>
</li>"""


# A made-up resume (nobody's real data) with a contact block, to prove the contact never reaches the prompt.
RESUME_YAML = """
contato: {nome: Ana Exemplo, telefone: "(00) 00000-0000", email: ana@example.com}
titulo: Engenheira de Dados
idioma: pt
idiomas: [Espanhol (B1)]
perfil_busca: {niveis: [Estágio], modelos_trabalho: [Remoto]}
resumo: Engenheira de dados com foco em pipelines.
experiencias:
  - id: padaria
    empresa: Padaria Modelo
    cargo: Estagiária de Dados
    inicio: 2024-03
    tecnologias: [Go, Kafka]
    destaques:
      - {id: padaria-etl, texto: Pipeline de vendas diárias em Go., skills: [Go]}
      - {id: padaria-fila, texto: Fila de pedidos com Kafka., skills: [Kafka]}
projetos:
  - id: clima
    nome: Painel do Clima
    fixo: true
    tecnologias: [Rust]
    destaques: [{id: clima-api, texto: Coleta de dados meteorológicos.}]
  - id: feira
    nome: Mapa da Feira
    tipo: freelance
    cliente: Feira Livre Exemplo
    inicio: 2025-01
    fim: 2025-06
    tecnologias: [Go]
    destaques: [{id: feira-mapa, texto: Mapa das barracas da feira.}]
  - id: horta
    nome: Diário da Horta
    tecnologias: [Kafka]
    destaques: [{id: horta-log, texto: Registro de regas.}]
formacao: [{curso: Estatística, instituicao: Universidade Exemplo, periodo: 2022 - 2026, status: Cursando}]
habilidades: {dados: [Go, Kafka, Rust]}
habilidades_sob_demanda: [Airflow]
"""

DETAILS = JobDetails(
    description="Buscamos pessoa de dados com Go.", seniority="Internship", employment_type="Full-time"
)


def assessment(score: int, workplace: Workplace = "remote") -> Assessment:
    return Assessment(score=score, workplace=workplace, reasons="Stack parecida.", gaps=["Kubernetes"])


class FakeSource:
    """Answers each fetch with the next scripted result; job pages with `details` (public: a test may swap it)."""

    def __init__(
        self,
        results: list[list[Job] | SourceUnavailableError],
        details: JobDetails | SourceUnavailableError = DETAILS,
        *,
        name: Source = "linkedin",
    ) -> None:
        self.name: Source = name
        self.pages_need_requests = True
        self._results = results
        self.details = details
        self.calls = 0
        self.requests = 0
        self.windows: list[int | None] = []
        self.detail_calls: list[str] = []

    async def fetch_details(self, job: Job) -> JobDetails:
        self.detail_calls.append(job.key)
        self.requests += 1
        if isinstance(self.details, SourceUnavailableError):
            raise self.details
        return self.details

    async def fetch_recent(self, keywords: str, location: str, *, window_seconds: int | None) -> list[Job]:
        result = self._results[min(self.calls, len(self._results) - 1)]
        self.calls += 1
        self.requests += 1
        self.windows.append(window_seconds)
        if isinstance(result, SourceUnavailableError):
            raise result
        return result


class FakeAssessor:
    """Scores from a table by job key; a key missing from the table gets `default` (None: could not be scored)."""

    def __init__(
        self,
        scores: dict[str, Assessment],
        cache: dict[str, Assessment] | None = None,
        default: Assessment | None = None,
    ) -> None:
        self._scores = scores
        self._cache = cache or {}
        self._default = default
        self.down = False  # True: every model is known to be down (public: a test may change it)
        self.cause = PendingCause.ai_error  # what `failure` answers (public: a test may change it)
        self.unusable: set[str] = set()  # job keys whose reply is not the JSON asked (public: a test may change it)
        self.calls: list[str] = []

    def available(self) -> bool:
        return not self.down

    def failure(self) -> PendingCause:
        return self.cause

    def cached(self, job: Job) -> Assessment | None:
        return self._cache.get(job.key)

    async def assess(self, job: Job, details: JobDetails) -> Assessment | None:
        self.calls.append(job.key)
        if job.key in self.unusable:
            raise UnusableReplyError("not JSON")
        return self._scores.get(job.key, self._default)


class FakeTailor:
    """Builds a small fake file for any job and records which jobs asked for one."""

    def __init__(self, *, down: bool = False) -> None:
        self.calls: list[str] = []
        self._down = down  # the LLM did not answer: no file

    def cached(self, job: Job) -> TailoredFile | None:
        return None

    async def tailor(self, job: Job, details: JobDetails, base: Assessment | None = None) -> TailoredFile | None:
        self.calls.append(job.key)
        if self._down:
            return None
        resume = TailoredResume(resumo="Resumo ajustado.", experiencias=[], projetos=[], habilidades=["Go"])
        attachment = Attachment(f"Curriculo-{job.id}.pdf", b"%PDF-fake", f"Currículo para: {job.title}")
        return TailoredFile(resume=resume, attachment=attachment)


class FakeNotifier:
    def __init__(self, name: Channel, fail_with: Exception | None = None) -> None:
        self.name: Channel = name
        self.fail_with = fail_with
        self.sent: list[Message] = []

    async def send(self, message: Message) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append(message)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, minutes: int) -> None:
        self.now += timedelta(minutes=minutes)


def make_watcher(
    source: FakeSource | None,
    channels: list[FakeNotifier],
    *,
    sources: Sequence[JobSource] | None = None,
    store: SeenStore | None = None,
    clock: Clock | None = None,
    searches: list[str] | None = None,
    location: str = "Brazil",
    assessor: FakeAssessor | None = None,
    tailor: FakeTailor | None = None,
    workplaces: WorkplaceFilter | None = None,
    alerts: Dispatcher | None = None,
) -> Watcher:
    """Without an assessor every job scores 80: it goes out. Several sources: `None` and `sources=[...]`."""
    return Watcher(
        sources=[source] if source is not None else sources or [],
        dispatcher=Dispatcher(channels),
        store=store or SeenStore(None),
        searches=searches or ["python"],
        location=location,
        interval_seconds=60,
        search_spacing=(0.0, 0.0),
        job_page_spacing=(0.0, 0.0),
        clock=clock or Clock(),
        assessor=assessor or FakeAssessor({}, default=assessment(80)),
        tailor=tailor,
        workplaces=workplaces or WorkplaceFilter(),
        alerts=alerts,
        service="alert-surprise",
    )
