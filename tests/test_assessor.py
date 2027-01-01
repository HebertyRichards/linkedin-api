import json
import logging
from collections.abc import Callable, Collection
from datetime import date
from pathlib import Path

import httpx
import pytest

from app.errors import AppError
from app.schemas.job import JobDetails, Source
from app.schemas.resume import Resume, load_resume, parse_contact, parse_resume
from app.services.assessor import JobAssessor, technologies, versioned_skills, without_versions
from app.services.llm import FallbackChat
from tests.helpers import DETAILS, RESUME_YAML, build_chat, job, knowing_versions

Handler = Callable[[httpx.Request], httpx.Response]
LLM = {"llm_api_key": "gsk_test_key", "resume_file": "curriculo.yaml"}


def reply(content: str) -> httpx.Response:
    """A chat-completions answer in the OpenAI shape that Groq returns."""
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}]})


def invalid_json(message: str = "Generated JSON does not match the expected schema.", **extra: str) -> httpx.Response:
    """Groq's 400 for a reply its own strict schema refused, or cut at the token limit (seen in production)."""
    return httpx.Response(400, json={"error": {"message": message, "type": "invalid_request_error", **extra}})


GOOD = json.dumps({"score": 82, "workplace": "hybrid", "reasons": "Stack parecida.", "gaps": ["Kubernetes"]})


@pytest.fixture
def resume(tmp_path: Path) -> Resume:
    path = tmp_path / "curriculo.yaml"
    path.write_text(RESUME_YAML, encoding="utf-8")
    return load_resume(path)


def assessor_for(
    handler: Handler, resume: Resume, versioned: Collection[str] | None = None
) -> tuple[JobAssessor, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(knowing_versions(handler, versioned)))
    chat = build_chat(client, model="openai/gpt-oss-20b", retry_base_delay=0)
    assessor = JobAssessor(chat, resume, today=lambda: date(2026, 11, 12))
    return assessor, client


async def test_scores_a_job_without_sending_contact_data(resume: Resume) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return reply(GOOD)

    assessor, client = assessor_for(handler, resume)
    async with client:
        result = await assessor.assess(job(1), DETAILS)

    assert result is not None
    assert (result.score, result.workplace, result.gaps) == (82, "hybrid", ("Kubernetes",))
    request = requests[0]
    assert str(request.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer gsk_test_key"
    body = json.loads(request.content)
    assert body["model"] == "openai/gpt-oss-20b"
    assert body["reasoning_effort"] == "low"
    assert body["response_format"]["json_schema"]["strict"] is True
    prompt = body["messages"][1]["content"]
    assert "Pipeline de vendas diárias em Go." in prompt and "Buscamos pessoa de dados com Go." in prompt
    assert "current (2026-11)" in prompt
    for contact in ("Ana Exemplo", "00000-0000", "ana@example.com"):
        assert contact not in prompt


async def test_another_resume_is_scored_on_its_own_text_and_leaves_the_base_score_alone(resume: Resume) -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["messages"][1]["content"])
        return reply(GOOD)

    other = resume.model_copy(update={"resumo": "Resumo ajustado para a vaga."})
    assessor, client = assessor_for(handler, resume)
    async with client:
        result = await assessor.score_resume(job(1), DETAILS, other)

    assert result is not None and result.score == 82
    assert "Summary: Resumo ajustado para a vaga." in prompts[0]
    assert assessor.cached(job(1)) is None  # the base score is still to be given


async def test_a_scored_job_is_not_sent_to_the_llm_again(resume: Resume) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return reply(GOOD)

    assessor, client = assessor_for(handler, resume)
    async with client:
        first = await assessor.assess(job(1), DETAILS)
        again = await assessor.assess(job(1), DETAILS)

    assert first == again == assessor.cached(job(1))
    assert calls == 1


async def test_quota_window_stops_asking_until_it_passes(resume: Resume) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"retry-after": "3600"})

    assessor, client = assessor_for(handler, resume)
    async with client:
        assert await assessor.assess(job(1), DETAILS) is None
        assert await assessor.assess(job(2), DETAILS) is None

    assert calls == 1  # no retry inside a quota window, and the second job never calls


@pytest.mark.parametrize(
    "content",
    ["not json", json.dumps({"score": 150, "workplace": "remote", "reasons": "x", "gaps": []})],
    ids=["not-json", "score-out-of-range"],
)
async def test_an_unusable_reply_is_told_apart_from_the_ai_being_down(resume: Resume, content: str) -> None:
    assessor, client = assessor_for(lambda _: reply(content), resume)
    async with client:
        for n in range(5):  # never an outage: the breaker stays closed
            with pytest.raises(AppError, match=r"llm\.unusable_reply"):
                await assessor.assess(job(n), DETAILS)


@pytest.mark.parametrize("message", [{"role": "assistant"}, {"content": None}], ids=["no-content", "null-content"])
async def test_a_200_without_text_is_unusable(resume: Resume, message: dict[str, object]) -> None:
    body = {"choices": [{"message": message, "finish_reason": "length"}]}
    assessor, client = assessor_for(lambda _: httpx.Response(200, json=body), resume)
    async with client:
        with pytest.raises(AppError, match=r"llm\.unusable_reply"):
            await assessor.assess(job(1), DETAILS)


PROVIDER_ERROR = {"code": 502, "message": "Provider disconnected"}


@pytest.mark.parametrize(
    "failed",
    [
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(200, json={"error": PROVIDER_ERROR}),
        httpx.Response(200, json={"choices": [{"message": {"content": '{"sco'}, "finish_reason": "error"}]}),
        httpx.Response(200, json={"choices": [{"message": {"content": None}, "error": PROVIDER_ERROR}]}),
    ],
    ids=["not-the-api", "no-choices", "cut-by-an-error", "error-in-the-choice"],
)
async def test_a_provider_error_inside_a_200_is_the_ai_down(resume: Resume, failed: httpx.Response) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return failed

    assessor, client = assessor_for(handler, resume)
    async with client:
        for n in range(5):
            assert await assessor.assess(job(n), DETAILS) is None  # the job waits: never counted against it

    assert calls == 3  # and like any outage, it opens the breaker


@pytest.mark.parametrize("bad", [reply("not json"), invalid_json()], ids=["200", "400"])
@pytest.mark.parametrize(
    ("primary", "fallback", "expected"),
    [
        ("bad", "good", "score"),
        ("bad", "bad", "unusable"),
        ("bad", "down", "waits"),
        ("down", "bad", "waits"),
    ],
)
async def test_the_fallback_also_covers_an_unusable_reply(
    resume: Resume, bad: httpx.Response, primary: str, fallback: str, expected: str
) -> None:
    answers = {"good": reply(GOOD), "bad": bad, "down": httpx.Response(429, headers={"retry-after": "3600"})}
    hosts = {"api.groq.com": answers[primary], "openrouter.ai": answers[fallback]}
    transport = httpx.MockTransport(knowing_versions(lambda r: hosts[r.url.host]))
    async with httpx.AsyncClient(transport=transport) as client:
        chat = FallbackChat(
            build_chat(client, model="openai/gpt-oss-20b"),
            build_chat(client, model="openai/gpt-oss-20b:free", url="https://openrouter.ai/api/v1"),
        )
        assessor = JobAssessor(chat, resume)
        if expected == "unusable":
            with pytest.raises(AppError, match=r"llm\.unusable_reply"):
                await assessor.assess(job(1), DETAILS)
        else:
            result = await assessor.assess(job(1), DETAILS)
            assert (result is not None) is (expected == "score")


@pytest.mark.parametrize(
    "refused",
    [
        invalid_json("any text", code="json_validate_failed"),
        invalid_json("Generated JSON does not match the expected schema. missing properties: 'language'"),
        invalid_json("max completion tokens reached before generating a valid document"),
    ],
    ids=["code", "schema-message", "cut-message"],
)
async def test_a_400_of_invalid_json_is_asked_once_more(resume: Resume, refused: httpx.Response) -> None:
    answers = iter([refused, reply(GOOD)])
    assessor, client = assessor_for(lambda _: next(answers), resume)
    async with client:
        result = await assessor.assess(job(1), DETAILS)

    assert result is not None and result.score == 82


async def test_invalid_json_never_turns_the_ai_off(resume: Resume, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000.0
    monkeypatch.setattr("app.utils.circuit_breaker.time.monotonic", lambda: now)
    answers = iter([httpx.Response(401)] * 3 + [invalid_json()] * 8 + [reply(GOOD)])
    assessor, client = assessor_for(lambda _: next(answers), resume)
    async with client:
        for n in range(3):
            assert await assessor.assess(job(n), DETAILS) is None
        now += 61  # half open: a single failure would turn the AI off again, for twice as long
        for n in range(4):
            with pytest.raises(AppError, match=r"llm\.unusable_reply"):
                await assessor.assess(job(n), DETAILS)
        result = await assessor.assess(job(9), DETAILS)

    assert result is not None


@pytest.mark.parametrize("status", [400, 401, 403])
async def test_any_other_refusal_is_not_asked_again_and_turns_the_ai_off(resume: Resume, status: int) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, json={"error": {"message": "invalid JSON schema for response_format"}})

    assessor, client = assessor_for(handler, resume)
    async with client:
        for n in range(5):
            assert await assessor.assess(job(n), DETAILS) is None

    assert calls == 3


async def test_the_text_of_an_invalid_reply_is_never_logged(resume: Resume, caplog: pytest.LogCaptureFixture) -> None:
    refused = invalid_json(code="json_validate_failed", failed_generation="Trabalhou na Padaria Modelo")
    assessor, client = assessor_for(lambda _: refused, resume)
    async with client:
        with pytest.raises(AppError, match=r"llm\.unusable_reply"):
            await assessor.assess(job(1), DETAILS)

    assert "openai/gpt-oss-20b" in caplog.text
    assert "Padaria Modelo" not in caplog.text


async def test_refused_request_is_logged_without_the_key(resume: Resume, caplog: pytest.LogCaptureFixture) -> None:
    assessor, client = assessor_for(
        lambda _: httpx.Response(401, json={"error": {"message": "Invalid API Key"}}), resume
    )
    async with client:
        assert await assessor.assess(job(1), DETAILS) is None

    assert "status 401" in caplog.text
    assert "gsk_test_key" not in caplog.text


def test_llm_output_is_bounded() -> None:
    from app.schemas.job import Assessment

    long = Assessment.model_validate(
        {"score": 50, "workplace": "unknown", "reasons": "x " * 500, "gaps": [f"gap {n}" for n in range(9)]}
    )
    assert len(long.reasons) <= 200
    assert long.reasons.endswith("x…")  # cut between words, never inside one
    assert len(long.gaps) == 5


def test_broken_resume_names_the_problem_not_the_content(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    path = tmp_path / "curriculo.yaml"
    path.write_text("contato: {telefone: '(00) 12345-6789'}\ntitulo: Dev\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="the resume is missing or has invalid fields") as error:
        load_resume(path)
    assert "12345" not in str(error.value)

    path.write_text("titulo: [unclosed", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not valid YAML"):
        load_resume(path)
    with pytest.raises(RuntimeError, match="RESUME_FILE could not be read"):
        load_resume(tmp_path / "missing.yaml")


def test_the_example_resume_in_the_repo_is_valid() -> None:
    text = (Path(__file__).parent.parent / "curriculo.example.yaml").read_text(encoding="utf-8")
    assert parse_resume(text).titulo
    assert parse_contact(text).nome


def test_resume_from_a_variable_matches_the_file(tmp_path: Path, resume: Resume) -> None:
    # RESUME_YAML on Railway holds the same text as the local file.
    assert parse_resume(RESUME_YAML) == resume


async def test_per_minute_limit_is_waited_out_not_taken_for_the_daily_quota(
    resume: Resume, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Groq's token-per-minute window answers 429 with a Retry-After of up to ~60 s (seen live: 1 to 59 s).
    waits: list[float] = []

    async def no_sleep(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr("app.utils.retry.asyncio.sleep", no_sleep)
    answers = iter([httpx.Response(429, headers={"retry-after": "45"}), reply(GOOD), reply(GOOD)])
    assessor, client = assessor_for(lambda _: next(answers), resume)
    async with client:
        first = await assessor.assess(job(1), DETAILS)
        second = await assessor.assess(job(2), DETAILS)

    assert first is not None and second is not None  # the rest of the batch is still scored
    assert waits == [45.0]


def test_versions_of_known_technologies_are_dropped_before_the_llm(resume: Resume) -> None:
    names = technologies(resume)
    text = "Go 1.22, kafka 3.x, Rust 1.75+ e Go 5 anos de experiência; Kotlin 2 e MySQL 8."

    assert without_versions(text, names) == "Go, kafka, Rust e Go 5 anos de experiência; Kotlin 2 e MySQL 8."
    assert without_versions("Java 17", {"Java"}) == "Java"
    assert without_versions("MySQL 8", {"SQL"}) == "MySQL 8"  # a name inside another word is not touched


PROFESSIONS = ("Desenvolvedor Full-Stack", "Técnica de Enfermagem", "Padeiro", "Contadora", "Advogado")


async def test_the_field_comes_from_the_resume_title_for_any_profession(resume: Resume) -> None:
    """BR-005: the job's field is compared with the resume's title, whatever the profession. The rules are the
    same text for every resume, so they name no profession: the title reaches the model with the resume."""
    messages: list[list[dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        messages.append(json.loads(request.content)["messages"])
        return reply(GOOD)

    assessor, client = assessor_for(handler, resume)
    async with client:
        for title in PROFESSIONS:
            await assessor.score_resume(job(1), DETAILS, resume.model_copy(update={"titulo": title}))

    rules = {sent[0]["content"] for sent in messages}
    assert len(rules) == 1
    (rule_text,) = rules
    assert '"Title"' in rule_text
    for profession in ("software", "developer", "desenvolv"):
        assert profession not in rule_text.lower()
    for title, sent in zip(PROFESSIONS, messages, strict=True):
        assert f"Title: {title}" in sent[1]["content"]


async def test_the_prompt_has_no_version_gap_to_penalize(resume: Resume) -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["messages"][1]["content"])
        return reply(GOOD)

    details = DETAILS.model_copy(update={"description": "Requisitos: Go 1.22 e Kafka 3.6."})
    assessor, client = assessor_for(handler, resume)
    async with client:
        await assessor.assess(job(1), details)

    assert "Requisitos: Go e Kafka." in prompts[0]


@pytest.mark.parametrize(
    "text", ["Java 3 a 5 anos", "Java 2-3 anos", "Java 3 ou mais anos", "Java 5+ years", "Java 18 meses"]
)
def test_years_of_experience_are_never_taken_for_a_version(text: str) -> None:
    assert without_versions(text, {"Java"}) == text


def test_a_number_that_is_part_of_the_name_stays() -> None:
    assert "S3" in technologies(parse_resume(RESUME_YAML.replace("[Go, Kafka, Rust]", "[Go, Kafka, Rust, S3]")))
    assert without_versions("Java 17 e S3", {"Java", "S3"}) == "Java e S3"


@pytest.mark.parametrize(
    ("description", "score"),
    [
        ("Buscamos adultos e jovens dinâmicos para expansão de Plataformas e Redes de Negócios.", 30),
        ("Buscamos pessoa de dados com Go.", 100),
        ("Pipelines com kafka e golang.", 100),  # "Kafka" in any case
    ],
)
async def test_a_job_that_names_no_resume_technology_scores_at_most_30(
    resume: Resume, description: str, score: int
) -> None:
    perfect = json.dumps({"score": 100, "workplace": "remote", "reasons": "Não pede nada.", "gaps": []})
    assessor, client = assessor_for(lambda _: reply(perfect), resume)
    details = JobDetails(description=description, seniority="Not Applicable", employment_type="Other")
    async with client:
        result = await assessor.assess(job(1, "Consultores de Plataformas Digitais"), details)

    assert result is not None and result.score == score


def skilled(*skills: str, title: str = "Profissional") -> Resume:
    """A resume whose only skills are these: none of the terms of RESUME_YAML is left to match a job."""
    base = parse_resume(RESUME_YAML)
    return base.model_copy(
        update={
            "titulo": title,
            "resumo": "Perfil de exemplo.",
            "experiencias": [
                base.experiencias[0].model_copy(update={"cargo": title, "tecnologias": [], "destaques": []})
            ],
            "projetos": [],
            "habilidades": {"principais": list(skills)},
            "habilidades_sob_demanda": [],
        }
    )


def scored(evidence: object, score: int = 95) -> httpx.Response:
    verdict = {"score": score, "workplace": "remote", "reasons": "Atende.", "gaps": [], "evidence": evidence}
    return reply(json.dumps(verdict))


def pair(job_text: str, resume_text: str) -> list[dict[str, str]]:
    return [{"job": job_text, "resume": resume_text}]


@pytest.mark.parametrize(
    ("resume", "title", "description", "evidence"),
    [
        (
            skilled("Enfermagem", "Hemodiálise", "Sinais vitais", title="Enfermeira"),
            "Enfermeira UTI",
            "COREN ativo e experiência em terapia intensiva.",
            pair("Enfermeira UTI", "Enfermeira"),
        ),
        (
            skilled("COREN ativo", "Administração de medicamentos", "Curativos"),
            "Técnico(a)",
            "Exige COREN, administrar medicação e realizar curativo.",
            pair("administrar medicação", "Administração de medicamentos"),
        ),
        (
            skilled("CRC ativo", "Conciliação bancária"),
            "Analista",
            "Exige CRC. Fará conciliações bancárias.",
            pair("conciliacoes  BANCÁRIAS.", "conciliação bancária"),  # case, accents, spaces and marks do not count
        ),
        (
            skilled("Conciliação bancária"),
            "Analista",
            "Fará conciliac\u0327a\u0303o de contas.",  # the accents apart from the letters
            pair("conciliação de contas", "Conciliação bancária"),
        ),
        (skilled("CNH categoria E"), "Carreteiro", "Exige CNH E.", pair("CNH E", "CNH categoria E")),
        (skilled("Negociação B2B"), "Externo", "Negociar com clientes B2B.", pair("clientes B2B", "Negociação B2B")),
        (skilled("Hemodiálise"), "Nurse", "Hemodialysis experience.", pair("Hemodialysis", "Hemodiálise")),
        (
            skilled("Curativos"),
            "Técnico(a)",
            "Realizar curativo.",
            [
                *pair("troca de curativo", "Curativos"),
                *pair("Realizar curativo", "Curativos"),
            ],  # one good pair is enough
        ),
    ],
    ids=[
        "enfermeira",
        "tecnica",
        "contadora",
        "split-accents",
        "motorista",
        "vendedora",
        "english-posting",
        "second-pair",
    ],
)
async def test_a_job_that_asks_the_same_in_other_words_keeps_its_score(
    resume: Resume, title: str, description: str, evidence: object
) -> None:
    assessor, client = assessor_for(lambda _: scored(evidence), resume)
    async with client:
        result = await assessor.assess(job(1, title), JobDetails(description=description))

    assert result is not None and result.score == 95


@pytest.mark.parametrize(
    ("skill", "description", "evidence"),
    [
        ("Curativos", "Realizar curativo.", []),
        ("Curativos", "Realizar curativo.", pair("Curativos", "Curativos")),
        ("Curativos", "Venda externa.", pair("Venda externa", "Vendas")),
        ("Curativos 日本 leves", "Venda 日本 externa.", pair("", "")),  # letters `plain` drops leave no gap to match
        ("Curativos", "Venda externa.", pair("Venda", "...")),
        ("Go", "Google Ads.", pair("Go", "Go")),
        ("C", "Sistemas em C#.", pair("C", "C")),
        ("Curativos", "Espanhol (B1).", pair("Espanhol (B1)", "Espanhol (B1)")),
        ("Curativos", "Vaga de estágio.", pair("estágio", "Estágio")),
        ("Curativos", "Venda externa.", "Venda externa"),
        ("Curativos", "Venda externa.", [None, "Venda externa", {"job": "Venda externa"}, {"job": 1, "resume": 2}]),
    ],
    ids=[
        "none",
        "not-in-the-job",
        "not-in-the-resume",
        "empty",
        "only-punctuation",
        "go-in-google",
        "c-in-c-sharp",
        "language",
        "sought-level",
        "not-a-list",
        "broken-pairs",
    ],
)
async def test_evidence_that_does_not_hold_leaves_the_score_at_30(
    skill: str, description: str, evidence: object
) -> None:
    assessor, client = assessor_for(lambda _: scored(evidence), skilled(skill))
    async with client:
        result = await assessor.assess(job(1, "Consultores"), JobDetails(description=description))

    assert result is not None and result.score == 30


async def test_a_job_that_names_a_skill_needs_no_evidence_even_a_broken_one(resume: Resume) -> None:
    assessor, client = assessor_for(lambda _: scored("quebrada"), resume)
    async with client:
        result = await assessor.assess(job(1), DETAILS)

    assert result is not None and result.score == 95


async def test_the_model_is_asked_for_the_evidence(resume: Resume) -> None:
    bodies: list[dict[str, dict[str, dict[str, dict[str, object]]]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return reply(GOOD)

    assessor, client = assessor_for(handler, resume)
    async with client:
        await assessor.assess(job(1), DETAILS)

    schema = bodies[0]["response_format"]["json_schema"]["schema"]
    properties, required = schema["properties"], schema["required"]
    assert isinstance(properties, dict) and isinstance(required, list)
    assert sorted(properties) == sorted(required)  # strict mode refuses a schema with an optional field
    assert "evidence" in required


@pytest.mark.parametrize(("english_above_resume", "score"), [(True, 50), (False, 90)])
async def test_a_job_requiring_english_above_the_resume_scores_at_most_50(
    resume: Resume, english_above_resume: bool, score: int
) -> None:
    # "Professional working English" against an A2 resume passed with a high score (seen on 2026-11-18).
    content = {"score": 90, "workplace": "onsite", "reasons": "Stack parecida.", "gaps": []}
    content["english_above_resume"] = english_above_resume
    assessor, client = assessor_for(lambda _: reply(json.dumps(content)), resume)
    async with client:
        result = await assessor.assess(job(1), DETAILS)

    assert result is not None and result.score == score


def seeking(*levels: str) -> Resume:
    base = parse_resume(RESUME_YAML)
    return base.model_copy(update={"perfil_busca": base.perfil_busca.model_copy(update={"niveis": list(levels)})})


@pytest.mark.parametrize(
    ("levels", "title", "named", "score"),
    [
        (["Júnior", "Pleno"], "Dev Sênior", "Sênior", 40),
        (["Júnior", "Pleno"], "Staff Engineer", "staff", 40),
        (["Júnior"], "Dev Pleno", "Pleno", 40),
        (["Sênior"], "Senior Dev", "Senior", 90),  # the model named a sought level (seen with gpt-oss-20b)
        (["Sênior"], "Sr. Dev", "Sr.", 90),  # the same level in another spelling
        (["Pleno"], "Mid-level Dev", "Mid-level", 90),
        (["Estágio"], "Dev Intern", "Intern", 90),
        (["Pleno"], "Dev Pleno a Sênior", "Pleno a Sênior", 90),
        (["Pleno"], "Dev Pleno a Sênior", "Sênior", 90),  # only the upper end of the range
        (["Júnior"], "Dev Júnior", "sênior", 90),  # a colleague's level, in the description
        (["Júnior", "Pleno"], "Dev", "Mid-Senior level", 90),  # LinkedIn's label: the posting states no level
        (["Júnior", "Pleno"], "Dev Sênior", "", 90),
        (["Júnior", "Pleno"], "Dev Sênior", None, 90),  # unreadable
        ([], "Dev Sênior", "Sênior", 90),  # no level sought: nothing to be above of
    ],
)
async def test_only_a_job_that_states_a_level_above_every_sought_one_scores_at_most_40(
    levels: list[str], title: str, named: str | None, score: int
) -> None:
    content = {"score": 90, "workplace": "remote", "reasons": "Atende.", "gaps": [], "level_above": named}
    assessor, client = assessor_for(lambda _: reply(json.dumps(content)), seeking(*levels))
    details = JobDetails(description="Go, com apoio de um dev sênior.", seniority="Mid-Senior level")
    async with client:
        result = await assessor.assess(job(1, title), details)

    assert result is not None and result.score == score


@pytest.mark.parametrize(("source", "score"), [("solides", 40), ("linkedin", 90)])
async def test_the_level_field_of_the_source_states_the_level_except_on_linkedin(source: Source, score: int) -> None:
    content = {"score": 90, "workplace": "remote", "reasons": "Atende.", "gaps": [], "level_above": "Sênior"}
    assessor, client = assessor_for(lambda _: reply(json.dumps(content)), seeking("Júnior"))
    target = job(1, "Dev").model_copy(update={"source": source})
    async with client:
        result = await assessor.assess(target, DETAILS.model_copy(update={"seniority": "Sênior"}))

    assert result is not None and result.score == score


async def test_the_level_limits_only_the_score_that_decides_the_sending() -> None:
    """The level is the job's: judged again on the tailored resume, it would throw a good file away."""
    content = {"score": 90, "workplace": "remote", "reasons": "Atende.", "gaps": [], "level_above": "Sênior"}
    assessor, client = assessor_for(lambda _: reply(json.dumps(content)), seeking("Júnior"))
    async with client:
        second = await assessor.score_resume(job(1, "Dev Sênior"), DETAILS, seeking("Júnior"))

    assert second is not None and second.score == 90


@pytest.mark.parametrize("levels", [["Júnior"], ["Júnior", "Pleno"], []])
async def test_the_model_gets_the_level_rule_only_with_the_levels_to_compare(levels: list[str]) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.dumps(json.loads(request.content), ensure_ascii=False))
        return reply(GOOD)

    assessor, client = assessor_for(handler, seeking(*levels))
    async with client:
        await assessor.assess(job(1), DETAILS)

    [request] = requests
    assert ("level_above" in request) is bool(levels)
    assert ("Sought levels" in request) is bool(levels)
    assert not levels or f"Sought levels: {', '.join(levels)}\\n" in request
    assert "specialist role scores at most 40" not in request  # a fixed list of titles, whatever was sought


@pytest.mark.parametrize(
    ("skill", "versioned", "asked", "sent"),
    [
        ("NR 10", False, "Exige NR 35.", "Exige NR 35."),
        ("nr 10", False, "Exige NR 35.", "Exige NR 35."),
        ("CPA 10", False, "Exige CPA 20.", "Exige CPA 20."),
        ("ISO 9001", False, "Exige ISO 14001.", "Exige ISO 14001."),
        ("CPC 47", False, "Exige CPC 06.", "Exige CPC 06."),
        ("IFRS 16", False, "Exige IFRS 9.", "Exige IFRS 9."),
        ("UTI", False, "UTI 20 leitos.", "UTI 20 leitos."),
        ("Java 11", True, "Exige Java 17, Java 5 anos.", "Exige Java, Java 5 anos."),
        ("PHP", True, "Exige PHP 8.", "Exige PHP."),
        ("MySQL", True, "Exige MySQL 8.", "Exige MySQL."),
    ],
)
async def test_only_a_number_that_is_a_version_is_dropped(skill: str, versioned: bool, asked: str, sent: str) -> None:
    """BR-005: NR 10 and NR 35 are different trainings, and Java 11 and Java 17 the same skill."""
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["messages"][1]["content"])
        return reply(GOOD)

    assessor, client = assessor_for(handler, skilled(skill), [skill] if versioned else [])
    async with client:
        await assessor.assess(job(1), DETAILS.model_copy(update={"description": asked}))

    in_resume, in_job = prompts[0].split("JOB:")
    assert sent in in_job
    assert (skill in in_resume) is (not versioned or skill in ("PHP", "MySQL"))


async def test_the_skills_are_asked_about_once_and_without_contact_data(resume: Resume) -> None:
    questions: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["response_format"]["json_schema"]["name"] != "skill_kinds":
            return reply(GOOD)
        questions.append(body["messages"][1]["content"])
        return reply(json.dumps({"skills": [{"name": "Go", "kind": "software"}]}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assessor = JobAssessor(build_chat(client, model="m"), resume)
        await assessor.assess(job(1), DETAILS)
        await assessor.assess(job(2), DETAILS)

    (question,) = questions
    assert json.loads(question) == {"title": "Engenheira de Dados", "skills": ["Airflow", "Go", "Kafka", "Rust"]}


@pytest.mark.parametrize("answer", [httpx.Response(401), reply("not json")], ids=["down", "unusable"])
async def test_the_job_waits_until_the_skills_are_known(resume: Resume, answer: httpx.Response) -> None:
    """BR-002: no guess, and an unusable answer about the skills never counts against the job."""
    answers = iter([answer, reply(json.dumps({"skills": []})), reply(GOOD)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: next(answers))) as client:
        assessor = JobAssessor(build_chat(client, model="m"), resume)
        assert await assessor.assess(job(1), DETAILS) is None
        assert await assessor.assess(job(1), DETAILS) is not None


async def test_only_software_has_versions() -> None:
    kinds = {"Java 11": "software", "NR 10": "standard", "UTI": "other"}
    answer = reply(json.dumps({"skills": [{"name": name, "kind": kind} for name, kind in kinds.items()]}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: answer)) as client:
        assert await versioned_skills(build_chat(client, model="m"), "Profissional", list(kinds)) == {"Java 11"}


async def test_an_answer_about_a_skill_the_resume_lacks_changes_nothing() -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["messages"][1]["content"])
        return reply(GOOD)

    assessor, client = assessor_for(handler, skilled("Java 11", "NR 10"), ["java 11 ", "COBOL", ""])
    async with client:
        await assessor.assess(job(1), DETAILS.model_copy(update={"description": "Java 17, COBOL 85 e NR 35."}))

    assert "Java, COBOL 85 e NR 35." in prompts[0]


@pytest.mark.parametrize(
    ("skill", "description", "score"),
    [
        ("NR 10", "Exige NR 35.", 30),
        ("NR 10", "Exige NR 10.", 95),
        ("NR 10", "Exige NR-10.", 95),
        ("NR-10", "Exige NR-10.", 95),
        ("NR 10", "Exige NR 100.", 30),
    ],
)
async def test_another_standard_with_the_same_acronym_is_not_evidence(skill: str, description: str, score: int) -> None:
    assessor, client = assessor_for(lambda _: scored([]), skilled(skill), [])
    async with client:
        result = await assessor.assess(job(1), DETAILS.model_copy(update={"description": description}))

    assert result is not None and result.score == score
