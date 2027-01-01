import json
import logging
import re
import zlib
from collections.abc import Collection
from dataclasses import replace
from datetime import date

import httpx
import pytest

from app.channels.base import Attachment
from app.errors import AppError, ErrorKind
from app.schemas.job import Assessment, Job, JobDetails, Source
from app.schemas.resume import Contact, Resume, TailoredResume, parse_contact, parse_resume
from app.services.assessor import JobAssessor, technology_names
from app.services.form_text import FORMS, MAX_SKILLS, gupy_text, infojobs_text, solides_text
from app.services.llm import FallbackChat
from app.services.messages import job_message
from app.services.resume_pdf import LABELS, latin1, render_pdf
from app.services.tailor import (
    ResumeTailor,
    TailorChoice,
    TailoredFile,
    _choices_text,
    _filename,
    asked_names,
    build_tailored,
    safe_summary,
    unfaithful,
)
from tests.helpers import DETAILS, RESUME_YAML, assessment, build_chat, job, knowing_versions

TODAY = date(2026, 11, 12)
LLM = {"llm_api_key": "gsk_test_key", "resume_file": "curriculo.yaml"}


@pytest.fixture
def resume() -> Resume:
    return parse_resume(RESUME_YAML)


@pytest.fixture
def contact() -> Contact:
    return parse_contact(RESUME_YAML)


def choice(**overrides: object) -> TailorChoice:
    values: dict[str, object] = {
        "resumo": "Engenheira de dados com Go e Kafka.",
        "destaques": ["padaria-fila"],
        "projeto": "horta",
        "habilidades": ["Kafka"],
        **overrides,
    }
    return TailorChoice.model_validate(values)


def tailored(resume: Resume, description: str = "Vaga com Go.", **overrides: object) -> TailoredResume:
    return build_tailored(resume, choice(**overrides), description, resume.prompt_text(TODAY))


def test_chosen_highlights_come_first_and_unknown_ids_are_ignored(resume: Resume) -> None:
    result = tailored(resume, destaques=["inventado", "padaria-fila"])

    assert [item.id for item in result.experiencias[0].destaques] == ["padaria-fila", "padaria-etl"]
    # Companies, roles and dates come from the base, never from the LLM.
    assert result.experiencias[0].empresa == "Padaria Modelo"


def test_the_fixed_project_stays_and_one_more_is_picked(resume: Resume) -> None:
    assert [p.id for p in tailored(resume).projetos] == ["clima", "horta"]
    # An id that does not exist falls back to the first project that can be chosen.
    assert [p.id for p in tailored(resume, projeto="nao-existe").projetos] == ["clima", "feira"]


def test_with_every_project_fixed_all_of_them_stay(resume: Resume) -> None:
    fixed = resume.model_copy(update={"projetos": [p.model_copy(update={"fixo": True}) for p in resume.projetos]})

    result = build_tailored(fixed, choice(projeto=""), "Vaga com Go.", fixed.prompt_text(TODAY))

    assert [p.id for p in result.projetos] == ["clima", "feira", "horta"]
    assert 'none (answer projeto "")' in _choices_text(fixed)


def test_skills_are_only_the_resume_ones_and_on_demand_only_when_the_job_names_them(resume: Resume) -> None:
    plain = tailored(resume, habilidades=["Kafka", "Kubernetes"])
    assert plain.habilidades == ["Kafka", "Go", "Rust"]

    asked = tailored(resume, description="Usamos Airflow e Go.", habilidades=["airflow"])
    assert asked.habilidades == ["Airflow", "Go", "Kafka", "Rust"]


@pytest.mark.parametrize(
    "candidate",
    [
        "Engenheira de dados com Go e Kubernetes.",  # a technology the resume does not have
        "Engenheira de dados pleno com Go.",  # a seniority level
        "Pipelines com Go/Kubernetes.",  # an unknown term joined to a known one
        "Engenheira de dados. Spark e Go.",  # a term copied from the job, at a sentence start
        "",
        "x" * 700,
    ],
)
def test_a_summary_that_is_not_safe_falls_back_to_the_base_one(resume: Resume, candidate: str) -> None:
    job_description = "Vaga com Spark e Go."
    assert safe_summary(candidate, resume, resume.prompt_text(TODAY), job_description) == resume.resumo


def test_plain_words_at_a_sentence_start_and_joined_known_terms_are_kept(resume: Resume) -> None:
    candidate = "Atuei com Go/Kafka em pipelines. Otimizei filas de pedidos."
    assert safe_summary(candidate, resume, resume.prompt_text(TODAY), "Vaga com Spark e Go.") == candidate


def test_a_summary_with_a_word_of_the_job_title_the_resume_lacks_falls_back(resume: Resume) -> None:
    # "plataforma de trading" read as experience the candidate does not have (seen on 2026-11-18).
    known = resume.prompt_text(TODAY)
    title = "Full Stack Engineer — Trading Platform (AI-Native)"
    borrowed = "Atuei com Go em plataforma de trading."
    assert safe_summary(borrowed, resume, known, "Python and React.", title) == resume.resumo
    assert safe_summary("Atuei com Go em pipelines.", resume, known, "Python and React.", title) != resume.resumo


def test_a_safe_summary_is_kept(resume: Resume) -> None:
    candidate = "Engenheira de dados  com Go e Kafka."
    assert safe_summary(candidate, resume, resume.prompt_text(TODAY)) == "Engenheira de dados com Go e Kafka."


def test_filename_is_plain_ascii() -> None:
    assert (
        _filename(job(1).model_copy(update={"company": "Café & Cia / São Paulo"})) == "Curriculo-Cafe-Cia-Sao-Paulo.pdf"
    )
    assert _filename(job(1).model_copy(update={"company": "!!!"})) == "Curriculo-vaga.pdf"


def test_pdf_renders_llm_punctuation_and_is_the_same_every_time(resume: Resume, contact: Contact) -> None:
    result = tailored(resume).model_copy(update={"resumo": "Dados — pipelines… “rápidos” • ok"})

    first = render_pdf(contact, resume.titulo, result, resume.formacao, resume.idiomas, "pt", LABELS["pt"])
    again = render_pdf(contact, resume.titulo, result, resume.formacao, resume.idiomas, "pt", LABELS["pt"])

    assert first.startswith(b"%PDF")
    assert first == again


@pytest.mark.parametrize("filled", [True, False], ids=["filled", "empty"])
def test_pdf_has_a_title_only_for_a_section_with_content(resume: Resume, contact: Contact, filled: bool) -> None:
    if not filled:
        resume = resume.model_copy(update={"projetos": [], "formacao": [], "idiomas": []})

    pdf = render_pdf(contact, resume.titulo, tailored(resume), resume.formacao, resume.idiomas, "pt", LABELS["pt"])

    streams = re.findall(rb"/FlateDecode.*?stream\n(.*?)\nendstream", pdf, re.DOTALL)
    text = b"".join(zlib.decompress(stream) for stream in streams).decode("latin-1")
    assert "EXPERIÊNCIA" in text and "HABILIDADES" in text
    assert [title in text for title in ("PROJETOS", "FORMAÇÃO", "Idiomas:")] == [filled] * 3


@pytest.mark.parametrize("char", ["\u2010", "\u2011", "\u2012", "\u2212", "\u2013"])
def test_pdf_text_turns_any_dash_into_a_hyphen_not_a_question_mark(char: str) -> None:
    # The PDF showed "full?stack" and "Front?end" for a hyphen the LLM wrote (seen on 2026-11-18).
    assert latin1(f"full{char}stack\u202fe\u2009Front{char}end") == "full-stack e Front-end"


async def test_tailor_builds_the_pdf_once_and_never_sends_contact_data(resume: Resume, contact: Contact) -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["messages"][1]["content"])
        content = choice().model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": content}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY)
        first = await tailor.tailor(job(1), DETAILS)
        again = await tailor.tailor(job(1), DETAILS)

    assert first is not None
    assert first == again == tailor.cached(job(1))
    assert len(prompts) == 1
    assert first.attachment.filename == "Curriculo-Acme.pdf"
    assert first.attachment.content.startswith(b"%PDF")
    assert "Buscamos pessoa de dados com Go." in prompts[0]
    for private in ("Ana Exemplo", "00000-0000", "ana@example.com"):
        assert private not in prompts[0]


async def test_the_fallback_tailors_when_the_primary_reply_is_unusable(resume: Resume, contact: Contact) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        content = '{"resumo": 1}' if request.url.host == "api.groq.com" else choice().model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = FallbackChat(
            build_chat(client, model="openai/gpt-oss-120b"),
            build_chat(client, model="openai/gpt-oss-20b:free", url="https://openrouter.ai/api/v1"),
        )
        result = await ResumeTailor(chat, resume, contact).tailor(job(1), DETAILS)

    assert result is not None


async def test_a_pdf_that_fails_to_render_gives_no_file_instead_of_failing_the_cycle(
    resume: Resume, contact: Contact, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object) -> bytes:
        raise RuntimeError("render bug")

    def handler(request: httpx.Request) -> httpx.Response:
        content = choice().model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr("app.services.tailor.render_pdf", broken)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        result = await ResumeTailor(chat, resume, contact).tailor(job(1), DETAILS)

    assert result is None


def gupy_job() -> Job:
    return Job(id="123", title="Pessoa de Dados", company="Acme", source="gupy", site="acme")


def test_gupy_text_lists_every_project_as_an_experience_item(resume: Resume) -> None:
    text = gupy_text(resume, tailored(resume), "Currículo para: Pessoa de Dados · Acme")
    items = text.split("\n\n")

    # The job, the two projects the PDF keeps (clima fixed, horta picked) and then the one it leaves out.
    empresas = [block.splitlines()[0] for block in items if block.startswith("Empresa: ")]
    assert empresas == [
        "Empresa: Padaria Modelo",
        "Empresa: Projeto próprio: Painel do Clima",
        "Empresa: Projeto próprio: Diário da Horta",
        "Empresa: Feira Livre Exemplo",
    ]
    assert "Início: Mar/2024\nFim: Atual" in text
    freelance = next(block for block in items if block.startswith("Empresa: Feira Livre Exemplo"))
    assert "Cargo: Engenheira de Dados (freelance)" in freelance
    assert "Início: Jan/2025\nFim: Jun/2025" in freelance
    assert "Projeto freelance: Mapa da Feira" in freelance
    # A personal project without dates asks for them instead of passing for a current job.
    assert "Início: (preencha" in next(block for block in items if "Painel do Clima" in block)
    assert "Ana Exemplo" not in text


@pytest.mark.parametrize(
    ("kind", "label"),
    [("pessoal", "Projeto próprio"), ("voluntario", "Projeto voluntário"), ("academico", "Projeto acadêmico")],
)
def test_a_project_is_labelled_for_what_it_is(kind: str, label: str) -> None:
    resume = parse_resume(RESUME_YAML.replace("tipo: freelance", f"tipo: {kind}"))

    for form in FORMS.values():
        assert f"Empresa: {label}: Mapa da Feira\n" in form.text(resume, tailored(resume), "x", ())


def test_nothing_sent_mentions_a_section_the_resume_does_not_have(resume: Resume) -> None:
    resume = resume.model_copy(update={"projetos": [], "formacao": [], "idiomas": []})
    result = tailored(resume)

    for form in FORMS.values():
        text = form.text(resume, result, "x", ())
        assert "Empresa: Padaria Modelo" in text and "HABILIDADES" in text
        assert not re.search("projeto|freelance|formação|idiomas", text, re.IGNORECASE)
        assert "\n\n\n" not in text
    file = TailoredFile(resume=result, attachment=Attachment("Curriculo-Acme.pdf", b"%PDF", "x"))
    message = job_message([job(1)], tailored={job(1).key: file})
    assert "Destaques: " in message.text and "Projetos" not in message.text + message.html


def test_gupy_text_keeps_at_most_the_skills_the_field_takes(resume: Resume) -> None:
    many = tailored(resume).model_copy(update={"habilidades": [f"S{n}" for n in range(40)]})

    skills = gupy_text(resume, many, "x").rstrip("\n").rsplit("\n", 1)[1].split(", ")

    assert skills == [f"S{n}" for n in range(MAX_SKILLS)]


async def test_a_gupy_job_gets_only_the_text_to_paste_and_no_pdf(resume: Resume, contact: Contact) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        content = choice().model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY)
        linkedin = await tailor.tailor(job(1), DETAILS)
        gupy = await tailor.tailor(gupy_job(), DETAILS)

    assert linkedin is not None and linkedin.attachment.media_type == "application/pdf"
    assert gupy is not None
    assert gupy.attachment.filename == "Gupy-Acme.txt" and gupy.attachment.media_type == "text/plain"
    assert gupy.attachment.content.decode().startswith("Currículo para: Pessoa de Dados · Acme")
    # What Gupy reads: every project, no summary (it has no field for one).
    assert [p.id for p in gupy.resume.projetos] == ["clima", "horta", "feira"] and gupy.resume.resumo == ""
    message = job_message([gupy_job()], tailored={gupy_job().key: gupy})
    assert [a.filename for a in message.attachments] == ["Gupy-Acme.txt"]
    assert "Texto para colar na Gupy em anexo: Gupy-Acme.txt" in message.text
    assert "Currículo ajustado" not in message.text and "Resumo:" not in message.text


def solides_job() -> Job:
    return Job(id="971167", title="Pessoa de Dados", company="Acme", source="solides")


def test_solides_text_has_every_field_of_the_profile_and_asks_for_what_the_resume_lacks(resume: Resume) -> None:
    text = solides_text(resume, tailored(resume), "Currículo para: Pessoa de Dados · Acme")
    titles = ["EXPERIÊNCIA", "FORMAÇÃO", "HABILIDADES", "IDIOMAS", "SOBRE MIM"]
    assert [
        block.split(" (")[0] for block in text.rstrip("\n").split("\n\n") if block.split(" (")[0] in titles
    ] == titles

    # The same experience items as on Gupy, with the same honest labels.
    gupy = gupy_text(resume, tailored(resume), "x")
    experience = text.split("EXPERIÊNCIA\n\n")[1].split("\n\nFORMAÇÃO")[0]
    assert experience == gupy.split("EXPERIÊNCIA\n\n")[1].split("\n\nHABILIDADES")[0]
    assert "Projeto próprio: Painel do Clima" in experience

    course = resume.formacao[0]
    assert f"Grau: (preencha)\nCurso: {course.curso}\nInstituição: {course.instituicao}" in text
    assert f"Período: {course.periodo} ({course.status})" in text
    assert "preencha o nível de cada uma" in text
    assert "\n".join(resume.idiomas) in text
    assert text.endswith("Engenheira de dados com Go e Kafka.\n")  # the tailored summary, which Gupy has no field for


def test_solides_text_keeps_every_skill(resume: Resume) -> None:
    many = tailored(resume).model_copy(update={"habilidades": [f"S{n}" for n in range(40)]})

    assert ", ".join(many.habilidades) in solides_text(resume, many, "x")


@pytest.mark.parametrize(
    ("source", "where", "filename"),
    [("solides", "na Sólides", "Solides-Acme.txt"), ("infojobs", "no InfoJobs", "InfoJobs-Acme.txt")],
)
async def test_a_job_applied_to_by_a_profile_gets_only_the_text_of_its_fields_and_no_pdf(
    resume: Resume, contact: Contact, source: Source, where: str, filename: str
) -> None:
    job = solides_job().model_copy(update={"source": source})
    seen: list[Resume] = []

    async def score(job: Job, details: JobDetails, scored: Resume) -> Assessment | None:
        seen.append(scored)
        return assessment(68)

    def handler(request: httpx.Request) -> httpx.Response:
        content = choice().model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        file = await ResumeTailor(chat, resume, contact, today=lambda: TODAY, score=score).tailor(job, DETAILS)

    assert file is not None
    assert (file.attachment.filename, file.attachment.media_type) == (filename, "text/plain")
    text = file.attachment.content.decode()
    for private in ("Ana Exemplo", "00000-0000", "ana@example.com"):
        assert private not in text
    # The second score reads what goes in the fields: every project, and the summary.
    assert [p.id for p in seen[0].projetos] == ["clima", "horta", "feira"] and seen[0].resumo
    message = job_message([job], tailored={job.key: file})
    assert f"Texto para colar {where} em anexo: {filename}" in message.text
    assert "Gupy" not in message.text and "Currículo ajustado" not in message.text
    standard = job_message([job], tailored={job.key: replace(file, standard=True)})
    assert f"Texto padrão para colar {where} em anexo" in standard.text


def test_infojobs_text_has_every_field_with_the_summary_first(resume: Resume) -> None:
    many = tailored(resume).model_copy(update={"habilidades": [f"S{n}" for n in range(40)]})
    text = infojobs_text(resume, many, "Currículo para: Pessoa de Dados · Acme")
    titles = ["RESUMO PROFISSIONAL", "EXPERIÊNCIA", "FORMAÇÃO", "HABILIDADES", "IDIOMAS"]
    assert [
        block.split(" (")[0] for block in text.rstrip("\n").split("\n\n") if block.split(" (")[0] in titles
    ] == titles

    assert "RESUMO PROFISSIONAL\n\nEngenheira de dados com Go e Kafka.\n\nEXPERIÊNCIA" in text
    # The same items as on Sólides: every project with its honest label, and what the resume lacks is asked for.
    solides = solides_text(resume, many, "x")
    experience = text.split("EXPERIÊNCIA\n\n")[1].split("\n\nHABILIDADES")[0]
    assert experience == solides.split("EXPERIÊNCIA\n\n")[1].split("\n\nHABILIDADES")[0]
    assert "Projeto próprio: Painel do Clima" in experience and "Grau: (preencha)" in experience
    assert ", ".join(many.habilidades) in text  # Gupy's limit of 30 is not InfoJobs'
    assert text.endswith("IDIOMAS\n\n" + "\n".join(resume.idiomas) + "\n")
    assert "Sólides" not in text and "Gupy" not in text


@pytest.mark.parametrize("found", [True, False], ids=["on-gupy", "not-found"])
async def test_a_linkedin_job_that_applies_on_gupy_gets_the_text_and_the_link(
    resume: Resume, contact: Contact, found: bool
) -> None:
    looked_up: list[str] = []
    on_gupy = gupy_job().model_copy(update={"location": "Diadema, São Paulo"})

    async def find_on_gupy(job: Job) -> Job | None:
        looked_up.append(job.key)
        return on_gupy if found else None

    def handler(request: httpx.Request) -> httpx.Response:
        content = choice().model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    external = DETAILS.model_copy(update={"external_apply": True})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY, find_on_gupy=find_on_gupy)
        easy_apply = await tailor.tailor(job(2), DETAILS)
        file = await tailor.tailor(job(1), external)

    # An application inside LinkedIn takes the PDF: Gupy is not asked.
    assert easy_apply is not None and easy_apply.attachment.media_type == "application/pdf"
    assert looked_up == [job(1).key]
    assert file is not None
    message = job_message([job(1)], tailored={job(1).key: file})
    link = f"Candidatura na Gupy (Diadema, São Paulo): {on_gupy.url}"
    if found:
        assert file.attachment.filename == "Gupy-Acme.txt" and file.resume.resumo == ""
        assert link in message.text and "Candidatura na Gupy (Diadema, São Paulo)" in message.html
        assert job(1).url in message.text  # the LinkedIn link stays
    else:
        assert file.attachment.media_type == "application/pdf"
        assert "Gupy" not in message.text


async def test_the_tailored_resume_gets_its_own_score_shown_next_to_the_base_one(
    resume: Resume, contact: Contact
) -> None:
    seen: list[Resume] = []

    async def score(job: Job, details: JobDetails, scored: Resume) -> Assessment | None:
        seen.append(scored)
        return assessment(68)

    def handler(request: httpx.Request) -> httpx.Response:
        content = choice(habilidades=["Kafka"]).model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY, score=score)
        result = await tailor.tailor(job(1), DETAILS)
        again = await tailor.tailor(job(1), DETAILS)

    assert result is not None and result.assessment == assessment(68)
    assert again is result and len(seen) == 1  # a retry costs no second score
    # Scored on what the PDF holds: the picked projects and the tailored skills, the chosen one first.
    assert [p.id for p in seen[0].projetos] == ["clima", "horta"]
    assert seen[0].habilidades["ajustadas"][0] == "Kafka" and seen[0].habilidades_sob_demanda == []
    message = job_message([job(1)], {job(1).key: assessment(55)}, {job(1).key: result})
    assert "Nota 55/100" in message.text
    # The second score says why and what is still missing: the tailoring could not cover it, the resume lacks it.
    assert "Nota com o currículo ajustado: 68/100 (+13): Stack parecida." in message.text
    assert "Ainda falta: Kubernetes" in message.text
    zero = replace(result, assessment=assessment(0))
    assert "ajustado:" not in job_message([job(1)], {job(1).key: assessment(55)}, {job(1).key: zero}).text


@pytest.mark.parametrize(("after", "standard"), [(50, True), (55, False)])
async def test_a_tailored_resume_scored_below_the_base_one_goes_as_the_base_resume(
    resume: Resume, contact: Contact, after: int, standard: bool
) -> None:
    async def score(job: Job, details: JobDetails, scored: Resume) -> Assessment | None:
        return assessment(after)

    def handler(request: httpx.Request) -> httpx.Response:
        content = choice(habilidades=["Kafka"]).model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY, score=score)
        result = await tailor.tailor(job(1), DETAILS, assessment(55))

    assert result is not None and result.standard is standard
    assert result.attachment.content.startswith(b"%PDF")
    message = job_message([job(1)], {job(1).key: assessment(55)}, {job(1).key: result}).text
    if standard:
        # BR-006: the base summary and skill order, and no lower score shown.
        assert result.resume.resumo == resume.resumo and result.resume.habilidades[0] != "Kafka"
        assert result.assessment is None and "ajustado:" not in message
        assert "Currículo padrão em anexo: Curriculo-Acme.pdf" in message
    else:
        # A tie keeps the tailored resume.
        assert result.resume.habilidades[0] == "Kafka" and "ajustado: 55/100 (+0)" in message


@pytest.mark.parametrize("error", [None, AppError("llm", ErrorKind.unusable_reply)], ids=["down", "unusable"])
async def test_a_tailored_resume_left_unscored_still_goes_without_the_second_score(
    resume: Resume, contact: Contact, error: AppError | None
) -> None:
    async def down(job: Job, details: JobDetails, scored: Resume) -> Assessment | None:
        if error is not None:
            raise error
        return None

    def handler(request: httpx.Request) -> httpx.Response:
        content = choice().model_dump_json()
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        result = await ResumeTailor(chat, resume, contact, today=lambda: TODAY, score=down).tailor(job(1), DETAILS)

    assert result is not None and result.assessment is None
    assert "ajustado:" not in job_message([job(1)], tailored={job(1).key: result}).text


FAILED = "Falha ao montar o {} ajustado. O padrão vai em anexo."


def said(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def translation(prompt: str) -> httpx.Response:
    items = json.loads(prompt.split("ITEMS:\n")[1].split("\n\nJOB:")[0])
    for item in items:
        if item["id"] == "titulo":
            item["text"] = "Data Engineer"
    return said(json.dumps({"items": items, "labels": LABELS["en"]}))


@pytest.mark.parametrize("failure", [httpx.Response(503), said('{"resumo": 1}')], ids=["llm-down", "unusable-reply"])
@pytest.mark.parametrize(
    ("source", "kind", "held", "filename"),
    [
        ("linkedin", "Currículo padrão", "currículo", "Curriculo-Acme.pdf"),
        ("gupy", "Texto padrão para colar na Gupy", "texto", "Gupy-Acme.txt"),
        ("solides", "Texto padrão para colar na Sólides", "texto", "Solides-Acme.txt"),
        ("infojobs", "Texto padrão para colar no InfoJobs", "texto", "InfoJobs-Acme.txt"),
    ],
)
async def test_a_job_whose_tailoring_failed_goes_with_the_standard_resume_and_says_so(
    resume: Resume, contact: Contact, failure: httpx.Response, source: Source, kind: str, held: str, filename: str
) -> None:
    async def score(job: Job, details: JobDetails, scored: Resume) -> Assessment | None:
        raise AssertionError("the standard resume already has its score: the base one")

    target = {"linkedin": job(1), "gupy": gupy_job()}.get(source, solides_job().model_copy(update={"source": source}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: failure)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY, score=score)
        file = await tailor.tailor(target, DETAILS, assessment(55))

    assert file is not None and file.attachment.filename == filename
    assert file.resume.habilidades[0] == "Go"  # the base order
    message = job_message([target], {target.key: assessment(55)}, {target.key: file})
    assert message.attachments == (file.attachment,)
    # Email, WhatsApp and Telegram.
    for text in (message.html, message.text, "".join(message.telegram_blocks)):
        assert f"{kind} em anexo: {filename}" in text and FAILED.format(held) in text
        assert "nota menor" not in text and "ajustado:" not in text


@pytest.mark.parametrize("fails", [False, True], ids=["tailored", "tailoring-failed"])
async def test_a_job_that_fits_in_other_words_is_tailored_and_its_second_score_needs_no_evidence(
    resume: Resume, contact: Contact, fails: bool
) -> None:
    verdict = {"score": 80, "workplace": "remote", "reasons": "Atende.", "gaps": []}
    proof = [{"job": "vendas por dia", "resume": "vendas diárias"}]
    scores = [said(json.dumps(verdict | {"evidence": proof})), said(json.dumps(verdict | {"evidence": []}))]
    tailoring = httpx.Response(503) if fails else said(choice(habilidades=["Kafka"]).model_dump_json())
    details = DETAILS.model_copy(update={"description": "Acompanhar vendas por dia."})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(knowing_versions(lambda _: scores.pop(0)))) as scoring,
        httpx.AsyncClient(transport=httpx.MockTransport(lambda _: tailoring)) as tailoring_client,
    ):
        assessor = JobAssessor(build_chat(scoring, model="m", retry_base_delay=0), resume, today=lambda: TODAY)
        chat = build_chat(tailoring_client, model="m", retry_base_delay=0)
        base = await assessor.assess(job(1), details)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY, score=assessor.score_resume)
        file = await tailor.tailor(job(1), details, base)

    assert base is not None and base.score == 80
    assert file is not None and (file.standard, file.tailor_failed) == (fails, fails)
    text = job_message([job(1)], {job(1).key: base}, {job(1).key: file}).text
    assert "nota menor" not in text
    assert (FAILED.format("currículo") in text) is fails
    assert ("ajustado: 80/100 (+0)" in text) is not fails


async def test_a_failed_tailoring_still_gives_the_gupy_text_to_a_linkedin_job_that_applies_there(
    resume: Resume, contact: Contact
) -> None:
    async def find_on_gupy(job: Job) -> Job | None:
        return gupy_job()

    external = DETAILS.model_copy(update={"external_apply": True})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(503))) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY, find_on_gupy=find_on_gupy)
        file = await tailor.tailor(job(1), external)

    assert file is not None and file.attachment.filename == "Gupy-Acme.txt"
    assert f"Candidatura na Gupy: {gupy_job().url}" in job_message([job(1)], tailored={job(1).key: file}).text


async def test_a_retry_asks_for_the_tailored_resume_again_instead_of_reusing_the_standard_one(
    resume: Resume, contact: Contact
) -> None:
    replies = [said('{"resumo": 1}'), said(choice(habilidades=["Kafka"]).model_dump_json())]

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: replies.pop(0))) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY)
        first = await tailor.tailor(job(1), DETAILS)
        assert first is not None and tailor.cached(job(1)) is None
        again = await tailor.tailor(job(1), DETAILS)

    assert again is not None and again.resume.habilidades[0] == "Kafka"
    assert again == tailor.cached(job(1))
    assert FAILED.format("currículo") not in job_message([job(1)], tailored={job(1).key: again}).text


@pytest.mark.parametrize("quota", [False, True], ids=["unusable-reply", "quota-used-up"])
async def test_the_standard_resume_is_translated_while_the_llm_is_up(
    resume: Resume, contact: Contact, quota: bool
) -> None:
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content)["messages"][1]["content"])
        if prompts[-1].startswith("FROM: pt"):
            return translation(prompts[-1])
        return httpx.Response(429, headers={"retry-after": "3600"}) if quota else said('{"resumo": 1}')

    base = assessment(80).model_copy(update={"language": "en"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        file = await ResumeTailor(chat, resume, contact, today=lambda: TODAY).tailor(job(1), DETAILS, base)

    assert file is not None
    assert (file.translated_to, file.untranslated) == ((None, True) if quota else ("en", False))
    assert len(prompts) == (1 if quota else 2)
    text = job_message([job(1)], {job(1).key: base}, {job(1).key: file}).text
    assert FAILED.format("currículo") in text
    assert ("Tradução indisponível" in text) is quota and ("em anexo (EN):" in text) is not quota


@pytest.mark.parametrize("after", [85, 50], ids=["tailored", "scored-below"])
async def test_a_file_that_cannot_be_rendered_goes_as_the_standard_one_in_the_language_of_the_resume(
    resume: Resume, contact: Contact, monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    languages: list[str] = []

    def no_english(*args: object) -> bytes:
        languages.append(str(args[5]))
        if args[5] == "en":
            raise RuntimeError("render bug")
        return b"%PDF-standard"

    async def score(job: Job, details: JobDetails, scored: Resume) -> Assessment | None:
        return assessment(after)

    def handler(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][1]["content"]
        tailoring = said(choice(habilidades=["Kafka"]).model_dump_json())
        return translation(prompt) if prompt.startswith("FROM: pt") else tailoring

    monkeypatch.setattr("app.services.tailor.render_pdf", no_english)
    base = assessment(80).model_copy(update={"language": "en"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        tailor = ResumeTailor(chat, resume, contact, today=lambda: TODAY, score=score)
        file = await tailor.tailor(job(1), DETAILS, base)

    assert languages == ["en", "pt"]
    assert file is not None and file.attachment.content == b"%PDF-standard"
    assert file.resume.habilidades[0] == "Go" and file.resume.resumo == resume.resumo
    assert (file.translated_to, file.untranslated, file.assessment) == (None, True, None)
    text = job_message([job(1)], {job(1).key: base}, {job(1).key: file}).text
    assert "Currículo padrão em anexo: Curriculo-Acme.pdf" in text and "Tradução indisponível" in text
    # Scored below the base one, the tailored resume did not fail: only its translation did.
    assert (FAILED.format("currículo") in text) is (after == 85) and ("nota menor" in text) is (after == 50)


async def test_the_standard_resume_that_cannot_be_rendered_is_not_tried_twice(
    resume: Resume, contact: Contact, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def broken(*args: object) -> bytes:
        nonlocal calls
        calls += 1
        raise RuntimeError("render bug")

    monkeypatch.setattr("app.services.tailor.render_pdf", broken)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(503))) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        assert await ResumeTailor(chat, resume, contact).tailor(job(1), DETAILS) is None

    assert calls == 1


def _refused(original: str, translation: str, asked: Collection[str] = ()) -> str | None:
    names = technology_names({"Docker", "MySQL", "Kafka"})
    return unfaithful({"id": original}, {"id": translation}, LABELS["en"], names, asked)


@pytest.mark.parametrize(
    ("original", "translation"),
    [
        ("Desenvolvedor Full Stack", "Full-Stack developer"),
        ("Painel em tempo real", "Real-Time dashboard"),
        ("Projetos com IA", "Projects with AI"),
        ("Projetos com IA", "AI-powered projects"),
        ("Projetos com IA", "Projekte mit KI"),
        ("Suporte de TI", "IT support"),
        ("Enfermeira de UTI", "ICU nurse"),
        ("Bancos, por exemplo MySQL", "Databases, e.g. MySQL"),
        ("Integração com API externa", "Integration with external APIs"),
        ("Cursando o 5º período", "Currently in the 5th semester"),
        ("Reduzi 1,5 hora por dia", "Cut 1.5 hours a day"),
        ("Treinamento de RCP e uso de EPI", "CPR training and use of PPE"),
        ("Laudos de RM", "MRI reports"),
        ("Contabilidade de ONGs", "Accounting for NGOs"),
        ("Estudos sobre o PIB", "Studies on GDP"),
        ("Petições ao STF e ao INSS", "Petitions to the STF and the INSS"),
        ("Gestão de RH", "HR management"),
        ("Eu cuidava de TI", "I took care of IT"),
        ("Experiência com atendimento", "Erfahrung im Kundendienst"),  # German: every noun has a capital
    ],
)
def test_a_correct_translation_is_not_refused(original: str, translation: str) -> None:
    """Issue #14: each one cost the whole translation, and the job got the resume in Portuguese."""
    assert _refused(original, translation) is None


@pytest.mark.parametrize(
    ("original", "translation", "reason"),
    [
        ("Uso Docker", "I use Docker and AWS", "technical term 'AWS'"),
        ("Uso Docker", "I use Docker and Node.js", "technical term 'Node.js'"),
        ("Uso Docker", "I use Docker and GPT-4", "technical term 'GPT'"),
        ("Uso Docker", "I use Docker and Kafka", "technology 'kafka'"),  # the resume has it, this item does not
        ("Suporte ao cliente", "IT support for the client", "technical term 'IT'"),
        ("Regras de lawtech", "Rules on AWS", "technical term 'AWS'"),  # not the plural of an "aw"
        ("Eu ia à loja", "I used AI at the store", "technical term 'AI'"),  # "ia" is a verb here
        ("Rotinas de RH", "HR routines in SAP", "technical term 'HR'"),  # two acronyms in place of one
        ("Inglês B1", "English B2", "technical term 'B2'"),
        ("Cursando o 5º período", "In the 6th semester", "numbers"),
        ("Reduzi 15 horas", "Cut 1.5 hours", "numbers"),
        ("Atendi 10 clientes", "Served many clients", "numbers"),
        ("Desenvolvedor", "Senior developer", "seniority 'senior'"),
        ("Atendimento", "  ", "length"),
        ("Atendimento", "Service " * 20, "length"),
        ("Atendimento", "Obsługa", "latin-1"),
    ],
)
def test_a_translation_that_changes_a_fact_is_refused_and_says_which_term(
    original: str, translation: str, reason: str
) -> None:
    assert _refused(original, translation) == reason


@pytest.mark.parametrize(
    ("gap", "job_text", "original", "translation", "name"),
    [
        ("Experiência com Tasy", "Records in Tasy.", "Registro em prontuário", "Charting in Tasy", "Tasy"),
        ("Domínio de Revit", "Draws in Revit.", "Projetos de casas", "House projects in Revit", "Revit"),
        ("Excel avançado", "Advanced Excel.", "Fechamento do caixa", "Cash closing in Excel", "Excel"),
        ("Kubernetes", "Kubernetes in production.", "Uso Docker", "Docker and Kubernetes-based apps", "Kubernetes"),
        ("Licença RN", "RN license required.", "Registro no COREN", "RN license", "RN"),
        ("Registro CPA", "CPA required.", "CRC ativo", "Active CPA", "CPA"),
        ("Java", "Java and SQL.", "Uso JavaScript", "I use JavaScript and Java", "Java"),
    ],
    ids=["nurse", "architect", "cashier", "developer", "nurse-license", "accountant-license", "part-of-a-name"],
)
def test_a_name_the_job_asks_and_the_resume_lacks_is_refused_in_any_profession(
    gap: str, job_text: str, original: str, translation: str, name: str
) -> None:
    asked = asked_names([gap], job_text)
    assert name in (_refused(original, translation, asked) or "")
    assert _refused(f"{original} com {name.lower()}", translation, asked) is None  # the candidate has it


def test_an_ordinary_word_of_a_gap_does_not_refuse_a_translation() -> None:
    asked = asked_names(["Data warehouse", "Experiência com vendas"], "You will model our data and lead sales.")
    assert _refused("Engenheira de dados", "Data Engineer", asked) is None
    assert _refused("Experiência com loja", "Store experience", asked) is None


def test_a_translation_with_other_ids_or_labels_is_refused() -> None:
    assert unfaithful({"a": "Uso"}, {"b": "Use"}, LABELS["en"], None) == "ids"
    assert unfaithful({"a": "Uso"}, {"a": "Use"}, {}, None) == "labels"


@pytest.mark.parametrize("invented", [False, True], ids=["faithful", "invented"])
async def test_a_job_in_another_language_gets_the_translation_only_when_it_is_faithful(
    resume: Resume, contact: Contact, caplog: pytest.LogCaptureFixture, invented: bool
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][1]["content"]
        content = choice().model_dump_json()
        if prompt.startswith("FROM: pt"):
            items = json.loads(prompt.split("ITEMS:\n")[1].split("\n\nJOB:")[0])
            for item in items:
                if item["id"] == "titulo":
                    item["text"] = "Data Engineer (Kubernetes)" if invented else "Data Engineer"
            content = json.dumps({"items": items, "labels": LABELS["en"]})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    caplog.set_level(logging.INFO, logger="app")
    base = assessment(80).model_copy(update={"language": "en", "gaps": ("Experiência com Kubernetes",)})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="openai/gpt-oss-120b", retry_base_delay=0)
        file = await ResumeTailor(chat, resume, contact, today=lambda: TODAY).tailor(job(1), DETAILS, base)

    assert file is not None
    assert (file.translated_to, file.untranslated) == ((None, True) if invented else ("en", False))
    assert ("dropped: asked by the job 'Kubernetes'" in caplog.text) is invented
