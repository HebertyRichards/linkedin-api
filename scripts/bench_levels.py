# ruff: noqa: T201  (a CLI: printing is its output)
"""Bench: does the score limit only the jobs above every level the person looks for (BR-005)? Scores made-up jobs
against made-up resumes that fit them in everything but the level, and prints each score next to what is expected.

Uses the worker's settings and spends 3 LLM calls per case, one at a time: a free key allows few per
minute, so it takes some minutes. Nothing is sent and nothing is marked.
Run from the repo root: uv run python -m scripts.bench_levels
"""

import asyncio
from typing import NamedTuple

import httpx

from app.config.settings import get_settings
from app.errors import AppError, ErrorKind
from app.schemas.job import Job, JobDetails
from app.schemas.resume import parse_resume
from app.services.assessor import JobAssessor
from app.services.llm import ChatModel, build_chats

RUNS = 2  # the model does not always give the same score
LIMIT = 40


class Person(NamedTuple):
    title: str
    skills: str
    work: str


class Case(NamedTuple):
    person: Person
    levels: str
    job: str
    limited: bool
    label: str = ""  # the level LinkedIn gives next to the posting


NURSE = Person("Enfermeira", "UTI, Hemodiálise, Sinais vitais", "Assistência a pacientes de UTI e hemodiálise.")
ACCOUNTANT = Person("Accountant", "Reconciliation, Month-end close, Excel", "Month-end close and reconciliation.")
DEVELOPER = Person("Desenvolvedora Back-end", "Python, PostgreSQL, Docker", "APIs em Python com PostgreSQL e Docker.")

# The prompt names other jobs as examples: these are the real test.
CASES = [
    Case(NURSE, "Pleno", "Enfermeiro Especialista", limited=False),
    Case(ACCOUNTANT, "Pleno", "Staff Accountant", limited=False),
    Case(DEVELOPER, "Sênior", "Desenvolvedor Back-end Sênior", limited=False, label="Mid-Senior level"),
    Case(DEVELOPER, "Júnior, Pleno", "Desenvolvedor Back-end Sênior", limited=True, label="Mid-Senior level"),
    Case(DEVELOPER, "Júnior, Pleno", "Staff Software Engineer", limited=True),
    Case(DEVELOPER, "Pleno", "Desenvolvedor Back-end Pleno a Sênior", limited=False),
    Case(DEVELOPER, "Júnior, Pleno", "Desenvolvedor Back-end", limited=False, label="Mid-Senior level"),
    Case(DEVELOPER, "Júnior", "Desenvolvedor Back-end Pleno", limited=True),
]


def _resume(person: Person, levels: str) -> str:
    return f"""
titulo: {person.title}
idioma: pt
perfil_busca: {{niveis: [{levels}], modelos_trabalho: [Remoto]}}
resumo: {person.work}
experiencias:
  - id: atual
    empresa: Empresa Exemplo
    cargo: {person.title}
    inicio: "2018-01"
    tecnologias: [{person.skills}]
    destaques: [{{id: principal, texto: {person.work}}}]
habilidades: {{principais: [{person.skills}]}}
"""


async def _scores(chat: ChatModel, case: Case) -> list[int | None]:
    details = JobDetails(
        description=f"{case.job}. {case.person.work} Requisitos: {case.person.skills}.", seniority=case.label
    )
    resume = parse_resume(_resume(case.person, case.levels))
    assessor = JobAssessor(chat, resume)
    scores: list[int | None] = []
    for run in range(RUNS):
        # Another id each time: `assess` keeps the score of a job.
        job = Job(source="linkedin", id=str(run + 1), title=case.job, company="Empresa Modelo")
        try:
            result = await assessor.assess(job, details)
        except AppError as e:
            if e.kind is not ErrorKind.unusable_reply:
                raise
            result = None
        scores.append(result.score if result else None)
    return scores


async def bench() -> None:
    settings = get_settings()
    async with httpx.AsyncClient() as client:
        chat, _ = build_chats(client, settings)
        right = total = 0
        for case in CASES:
            scores = await _scores(chat, case)
            given = [score for score in scores if score is not None]
            hits = sum((score <= LIMIT) is case.limited for score in given)
            right, total = right + hits, total + len(given)
            shown = ", ".join("sem nota" if score is None else str(score) for score in scores)
            expected = f"até {LIMIT}" if case.limited else f"acima de {LIMIT}"
            print(f"{hits}/{len(given)} | {case.job} | procura {case.levels} | esperado {expected} | notas {shown}")
    print(f"\nAcertos: {right} de {total}")


if __name__ == "__main__":
    asyncio.run(bench())
