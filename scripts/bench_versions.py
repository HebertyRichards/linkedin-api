# ruff: noqa: T201  (a CLI: printing is its output)
"""Bench: does the model tell software (PHP 8: a version) from the rest (CPA 20: part of the name)? Asks about made-up
resumes of several professions, prints each wrong answer, and then what it says of your own resume (BR-005).

Uses the worker's settings and spends 1 LLM call per profession, plus 1. Nothing is sent and nothing is marked.
Run from the repo root: uv run python -m scripts.bench_versions
"""

import asyncio

import httpx

from app.config.settings import get_settings
from app.errors import AppError, ErrorKind
from app.services.assessor import skill_names, versioned_skills
from app.services.llm import build_chats
from app.services.profile import load_profile

# title -> (names whose number is a version, names whose number is not). The prompt names Java and NR as examples:
# the other names are the real test.
CASES: dict[str, tuple[set[str], set[str]]] = {
    "Desenvolvedor Full-Stack": (
        {"Java 11", "PHP 8", "MySQL", ".NET", "Node JS", "PL/SQL", "kafka", "Angular 15", "Office 365"},
        {"ISO 27001"},
    ),
    "Eletricista": ({"AutoCAD 2020"}, {"NR 10", "nr 35", "NBR 5410", "Média tensão"}),
    "Contadora": ({"Excel 2016", "Protheus 12"}, {"CPC 47", "IFRS 16", "CRC ativo"}),
    "Gerente de Relacionamento Bancário": ({"Excel"}, {"CPA 10", "CPA 20"}),
    "Enfermeira": ({"Windows"}, {"UTI", "COREN ativo", "Enfermagem", "NR 32"}),
    "Analista da Qualidade": ({"Minitab 19"}, {"ISO 9001", "ISO 14001", "ISO/IEC 17025"}),
}


async def bench() -> None:
    settings = get_settings()
    async with httpx.AsyncClient() as client:
        chat, _ = build_chats(client, settings)

        async def ask(title: str, names: set[str]) -> set[str] | None:
            try:
                answer = await versioned_skills(chat, title, names)
            except AppError as e:
                if e.kind is not ErrorKind.unusable_reply:
                    raise
                answer = None
            if answer is None:
                print(f"{title}: sem resposta válida da IA")
            return answer

        right = total = 0
        for title, (versions, others) in CASES.items():
            answer = await ask(title, versions | others)
            if answer is None:
                continue
            wrong = answer ^ versions
            total += len(versions | others)
            right += len(versions | others) - len(wrong)
            for name in sorted(wrong):
                print(f"{title}: ERRO em {name!r}: a IA disse {'versão' if name in answer else 'parte do nome'}")
        print(f"\nAcertos: {right} de {total}")

        resume = load_profile(settings).resume
        names = skill_names(resume)
        mine = await ask(resume.titulo, names)
        if mine is not None:
            print(f"\nSeu currículo, número apagado: {', '.join(sorted(mine)) or '-'}")
            print(f"Seu currículo, número mantido: {', '.join(sorted(names - mine)) or '-'}")


if __name__ == "__main__":
    asyncio.run(bench())
