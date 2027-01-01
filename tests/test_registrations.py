"""`registros`: professional registrations and licences (BR-028). The AI reads the names, never the numbers."""

import json
import logging
import re
import zlib
from datetime import date
from pathlib import Path

import httpx
import pytest
import yaml

from app import main
from app.schemas.job import Job, Source
from app.schemas.resume import Profile, Resume
from app.services.assessor import JobAssessor
from app.services.form_text import MAX_SKILLS
from app.services.profile import load_profile
from app.services.resume_pdf import LABELS
from app.services.tailor import ResumeTailor
from tests.helpers import DETAILS, RESUME_YAML, assessment, build_chat, job, knowing_versions, make_settings

TODAY = date(2026, 11, 12)
NUMBER = "000.111"
REGISTRATIONS: list[object] = [{"nome": "COREN-SP ativo", "numero": NUMBER}, "CNH E"]
JAVA = "Oracle Certified Java SE 11"


def profile_with(registrations: object = None, **changes: object) -> Profile:
    data = yaml.safe_load(RESUME_YAML) | ({} if registrations is None else {"registros": registrations}) | changes
    return load_profile(make_settings(resume_file="", resume_yaml=yaml.safe_dump(data, allow_unicode=True)))


def said(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def verdict(**fields: object) -> httpx.Response:
    return said(json.dumps({"score": 90, "workplace": "remote", "reasons": "Atende.", "gaps": [], **fields}))


async def scored(resume: Resume, description: str, missing: str | None) -> tuple[int, list[dict[str, object]]]:
    """The score of a job that the AI gave 90, and the requests made for it."""
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return verdict() if missing is None else verdict(missing_registration=missing)

    details = DETAILS.model_copy(update={"description": f"Requisitos: Go. {description}"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(knowing_versions(handler))) as client:
        assessor = JobAssessor(build_chat(client, model="m"), resume, today=lambda: TODAY)
        result = await assessor.assess(job(1), details)
    assert result is not None
    return result.score, bodies


async def file_for(profile: Profile, source: Source, *, language: str = "pt") -> tuple[str, list[str]]:
    """The text of the file a job of `source` gets, and every prompt sent to build it."""
    prompts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        prompts.append(request.content.decode())
        prompt = json.loads(request.content)["messages"][1]["content"]
        if prompt.startswith("FROM: pt"):
            items = json.loads(prompt.split("ITEMS:\n")[1].split("\n\nJOB:")[0])
            return said(json.dumps({"items": items, "labels": LABELS[language]}))
        return said(json.dumps({"resumo": "", "destaques": [], "projeto": "", "habilidades": []}))

    target: Job = job(1)
    if source != "linkedin":
        target = target.model_copy(update={"source": source})
    base = assessment(80).model_copy(update={"language": language})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = build_chat(client, model="m")
        file = await ResumeTailor(chat, *profile, today=lambda: TODAY).tailor(target, DETAILS, base)
    assert file is not None and not file.standard
    assert file.translated_to == (language if language != "pt" else None)
    content = file.attachment.content
    if source != "linkedin":
        return content.decode(), prompts
    streams = re.findall(rb"/FlateDecode.*?stream\n(.*?)\nendstream", content, re.DOTALL)
    return b"".join(map(zlib.decompress, streams)).decode("latin-1"), prompts


# --- reading the YAML ---


def test_a_registration_is_a_name_alone_or_a_name_with_a_number() -> None:
    resume, contact = profile_with(REGISTRATIONS)

    assert [item.nome for item in resume.registros] == ["COREN-SP ativo", "CNH E"]
    assert [(item.nome, item.numero) for item in contact.registros] == [("COREN-SP ativo", NUMBER), ("CNH E", "")]
    assert NUMBER not in resume.model_dump_json()  # the part that reaches a prompt


def test_an_empty_list_is_the_same_as_no_field() -> None:
    assert profile_with([]) == profile_with()
    blank = load_profile(make_settings(resume_file="", resume_yaml=f"{RESUME_YAML}\nregistros:\n"))
    assert blank == profile_with()


@pytest.mark.parametrize("name", ["COREN-SP 123456", "OAB/SP 123.456", "CRC 1SP123456/O-7", "CREA 123-456-789"])
def test_a_number_written_in_the_name_stops_the_worker_without_showing_it(name: str) -> None:
    with pytest.raises(RuntimeError, match=r"registros\.1\.nome: move it to numero") as error:
        profile_with(["CNH E", name])
    assert "123" not in str(error.value)


@pytest.mark.parametrize("name", ["ISO 27001", "NR 10 e NR 35", "CNH B (válida até 12/2030)", JAVA])
def test_a_number_that_is_part_of_the_name_is_accepted(name: str) -> None:
    assert profile_with([name]).resume.registros[0].nome == name


@pytest.mark.parametrize("written", ["registro", "Registros", "REGISTROS"])
def test_a_misspelt_field_stops_the_worker(written: str) -> None:
    """Like the other optional sections: the person would think that the field is filled."""
    with pytest.raises(RuntimeError, match=r"misspelt section: rename it to registros$"):
        profile_with(**{written: ["CNH E"]})


def test_a_character_the_font_cannot_print_is_named_once_by_its_path() -> None:
    with pytest.raises(RuntimeError, match=r"cannot print in: registros\.0\.nome, registros\.1\.numero$"):
        profile_with(["Łódź", {"nome": "CNH E", "numero": "Ł1"}])


def test_only_a_filled_field_needs_its_own_label() -> None:
    labels = {key: text for key, text in LABELS["en"].items() if key != "registros"}
    profile_with(idioma="pl", rotulos=labels)
    with pytest.raises(RuntimeError, match=r"add rotulos with registros$"):
        profile_with(REGISTRATIONS, idioma="pl", rotulos=labels)


# --- unknown keys ---


def test_an_unknown_key_is_warned_about_by_path_and_never_by_value(caplog: pytest.LogCaptureFixture) -> None:
    data = yaml.safe_load(RESUME_YAML)
    data["contato"]["cnh"] = "SEGREDO"
    data["experiencias"][0]["local"] = "SEGREDO"
    data |= {"certificados": ["SEGREDO"], "registros": [{"nome": "CNH E", "orgao": "SEGREDO"}], 2026: "SEGREDO"}

    load_profile(make_settings(resume_file="", resume_yaml=yaml.safe_dump(data, allow_unicode=True)))

    [warning] = [record for record in caplog.records if record.levelno == logging.WARNING]
    for path in ("contato.cnh", "experiencias.0.local", "certificados", "registros.0.orgao", "2026"):
        assert path in warning.getMessage()
    assert "SEGREDO" not in caplog.text


def test_a_resume_with_only_known_keys_gives_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    profile_with(REGISTRATIONS, rotulos={"qualquer": "x"}, habilidades={"Grupo livre": ["Go"]})
    example = Path(__file__).parents[1] / "curriculo.example.yaml"
    load_profile(make_settings(resume_file=str(example)))
    assert not caplog.records


def test_the_log_is_ready_before_the_resume_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Otherwise the warning about an unknown key would not have the format nor the service of the others."""
    order: list[str] = []

    def load(_: object) -> None:
        order.append("resume")
        raise RuntimeError("broken resume")

    monkeypatch.setattr(main, "get_settings", make_settings)
    monkeypatch.setattr(main, "setup_logging", lambda *_, **__: order.append("log"))
    monkeypatch.setattr(main, "load_profile", load)
    with pytest.raises(SystemExit, match="broken resume"):
        main.main()
    assert order == ["log", "resume"]


# --- the score ---


async def test_without_the_field_nothing_is_asked_nor_capped() -> None:
    resume = profile_with().resume
    score, [body] = await scored(resume, "Obrigatório CNH E.", "CNH E")
    assert score == 90
    assert "registration" not in json.dumps(body).lower()


async def test_with_the_field_the_ai_reads_the_names_and_never_a_number() -> None:
    _, [body] = await scored(profile_with(REGISTRATIONS).resume, "COREN ativo.", "")
    sent = json.dumps(body, ensure_ascii=False)
    assert "Registrations: COREN-SP ativo; CNH E" in sent and NUMBER not in sent
    schema = json.loads(sent)["response_format"]["json_schema"]["schema"]
    assert "missing_registration" in schema["required"]
    assert sorted(schema["properties"]) == sorted(schema["required"])  # strict mode refuses an optional field


@pytest.mark.parametrize(
    ("registrations", "description", "missing", "score"),
    [
        pytest.param(["COREN-SP ativo"], "Obrigatório CNH E.", "CNH E", 40, id="required-and-missing"),
        pytest.param(["COREN-SP ativo"], "Obrigatório CNH-E.", "cnh e", 40, id="written-another-way"),
        pytest.param(["CNH B"], "Obrigatório CNH E.", "CNH E", 40, id="lower-category"),
        pytest.param(["COREN-SP ativo"], "CNH E desejável.", "", 90, id="nice-to-have"),
        pytest.param(["COREN-SP ativo"], "Trabalho em equipe.", "CNH E", 90, id="not-in-the-job"),
        pytest.param(["COREN-SP ativo"], "Exige COREN ativo.", "COREN ativo", 90, id="the-resume-has-it"),
        pytest.param(["CNH B"], "Exige CNH categoria B.", "CNH categoria B", 90, id="category-spelt-out"),
        pytest.param(["CNH categoria B"], "EXIGE CNH CAT. B.", "CNH CAT. B", 90, id="all-in-capitals"),
        pytest.param(["cnh b"], "Exige CNH B.", "CNH B", 90, id="resume-in-lower-case"),
        pytest.param(["COREN-SP ativo"], "Com registro ativo no COREN.", "registro ativo no COREN", 90, id="a-phrase"),
        pytest.param(
            ["COREN-SP ativo"], "Com registro ativo no CREA.", "registro ativo no CREA", 40, id="other-council"
        ),
        pytest.param(["CNH B"], "Exige CNH categoria E.", "CNH categoria E", 40, id="other-category"),
        pytest.param(["NR 10"], "Exige NR 35.", "NR 35", 40, id="other-number"),
        pytest.param(["CNH B"], "Exige CNH E.", 7, 90, id="unreadable"),
    ],
)
async def test_a_required_registration_the_resume_lacks_scores_at_most_40(
    registrations: list[str], description: str, missing: str, score: int
) -> None:
    assert (await scored(profile_with(registrations).resume, description, missing))[0] == score


@pytest.mark.parametrize(("proof", "score"), [("CNH B", 30), ("pipelines", 90)])
async def test_a_registration_does_not_prove_that_the_resume_fits(proof: str, score: int) -> None:
    """BR-005: anyone may have a CNH B, so it cannot release a job of another field."""
    pair = [{"job": "Exige CNH B", "resume": proof}]
    details = DETAILS.model_copy(update={"description": "Vendedor externo. Exige CNH B."})
    handler = knowing_versions(lambda _: verdict(evidence=pair))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assessor = JobAssessor(build_chat(client, model="m"), profile_with(["CNH B"]).resume, today=lambda: TODAY)
        result = await assessor.assess(job(1, "Vendedor"), details)
    assert result is not None and result.score == score


async def test_a_training_the_resume_shows_in_another_section_is_not_missing() -> None:
    resume = profile_with(["CNH B"], resumo="Trabalho em altura, com NR 35 em dia.").resume
    assert (await scored(resume, "Exige NR-35.", "NR-35"))[0] == 90


@pytest.mark.parametrize("registrations", [["CNH B"], [JAVA]], ids=["skill-only", "certified-in-java-11"])
@pytest.mark.parametrize("asked", ["Java 17", "certificação Java 17", "Oracle Certified Java SE 17"])
async def test_another_version_of_java_never_hides_a_job(registrations: list[str], asked: str) -> None:
    """Even when the AI answers that the Java certification is the registration that lacks."""
    resume = profile_with(registrations, habilidades={"backend": ["Java 11", "Go"]}).resume
    for missing in (asked, asked.replace("Java 17", "Java")):  # as the job has it, and as the AI read it
        assert (await scored(resume, f"Exige {asked}.", missing))[0] == 90


# --- the files ---


@pytest.mark.parametrize("source", ["linkedin", "gupy", "solides", "infojobs"])
async def test_every_file_shows_the_registrations_and_no_prompt_has_the_number(source: Source) -> None:
    text, prompts = await file_for(profile_with(REGISTRATIONS), source)
    assert "REGISTROS E HABILITAÇÕES" in text
    assert f"COREN-SP ativo: {NUMBER}" in text and "CNH E" in text
    assert prompts and all(NUMBER not in prompt for prompt in prompts)


@pytest.mark.parametrize("source", ["linkedin", "gupy", "solides", "infojobs"])
async def test_a_file_without_registrations_does_not_mention_them(source: Source) -> None:
    text, _ = await file_for(profile_with(), source)
    assert "REGISTROS" not in text


async def test_gupy_also_lists_them_first_among_the_skills_its_ai_reads() -> None:
    skills = {"dados": [f"S{n}" for n in range(40)]}
    text, _ = await file_for(profile_with(REGISTRATIONS, habilidades=skills), "gupy")
    listed = next(line for line in text.splitlines() if "S0" in line).split(", ")
    assert listed[:3] == ["COREN-SP ativo", "CNH E", "S0"] and len(listed) == MAX_SKILLS


@pytest.mark.parametrize("source", ["linkedin", "solides"])
async def test_a_translation_keeps_the_registration_as_written_and_never_reads_it(source: Source) -> None:
    text, prompts = await file_for(profile_with(REGISTRATIONS), source, language="en")
    assert f"COREN-SP ativo: {NUMBER}" in text
    assert ("REGISTRATIONS AND LICENSES" in text) is (source == "linkedin")  # a form is in Portuguese
    [translation] = [prompt for prompt in prompts if "FROM: pt" in prompt]
    assert "COREN-SP" not in translation and NUMBER not in translation
