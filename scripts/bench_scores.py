# ruff: noqa: T201  (a CLI: printing is its output)
"""Bench: each job's score against the base resume next to its score against the tailored file, on real jobs,
with the job's language (and the attachment's, when translated), what is still missing after tailoring and the
gaps most jobs ask for.

Reads .env like the worker (LLM key, searches, location) and uses its first search on LinkedIn and Gupy.
Spends quota: 1 LLM call per job, 3 per job scored MIN_SCORE or more (4 when translated). Nothing is sent and
nothing is marked.
Run from the repo root: uv run python -m scripts.bench_scores [jobs per source, default 5]
"""

import asyncio
import random
import sys
from collections import Counter

import httpx

from app.config.settings import get_settings
from app.errors import AppError, ErrorKind
from app.services.ai import build_ai
from app.services.profile import load_profile
from app.services.tailor import MIN_SCORE
from app.sources.base import JobSource
from app.sources.gupy_portal import GupyPortalSource
from app.sources.linkedin_guest import LinkedInGuestSource


async def bench(limit: int) -> None:
    settings = get_settings()
    async with httpx.AsyncClient() as client:
        assessor, tailor = build_ai(client, settings, load_profile(settings))
        sources: list[JobSource] = [LinkedInGuestSource(client), GupyPortalSource(client)]
        deltas: list[int] = []
        missing: Counter[str] = Counter()  # gaps left after tailoring: what the resume itself lacks
        for source in sources:
            try:
                jobs = await source.fetch_recent(settings.searches[0], settings.job_location, window_seconds=None)
            except AppError as e:
                print(f"{source.name}: busca indisponível ({e})")
                continue
            for index, job in enumerate(jobs[:limit]):
                if index and source.pages_need_requests:
                    await asyncio.sleep(random.uniform(5.0, 10.0))  # noqa: S311  same spacing as the worker
                try:
                    details = await source.fetch_details(job)
                except AppError as e:
                    print(f"{source.name} {job.title}: página indisponível ({e})")
                    continue
                if details.closed:
                    continue
                try:
                    base = await assessor.assess(job, details)
                except AppError as e:
                    if e.kind is not ErrorKind.unusable_reply:
                        raise
                    print(f"{source.name} {job.title}: sem nota (resposta inválida: {e})")
                    continue
                if base is None:
                    print(f"{source.name} {job.title}: sem nota (IA fora)")
                    continue
                tailored = await tailor.tailor(job, details, base) if base.score >= MIN_SCORE else None
                after = tailored.assessment if tailored else None
                shown = "-" if after is None else f"{after.score} ({after.score - base.score:+d})"
                print(
                    f"{source.name:8} base {base.score:3} | ajustado {shown:10} | {base.language or '?'} | {job.title}"
                )
                if tailored is not None and (tailored.translated_to or tailored.untranslated):
                    print(f"{'':8} anexo: {tailored.translated_to or 'tradução falhou, idioma do currículo'}")
                if after is not None:
                    deltas.append(after.score - base.score)
                    missing.update(gap.casefold() for gap in after.gaps)
                    print(f"{'':8} {after.reasons}")
                    if after.gaps:
                        print(f"{'':8} ainda falta: {', '.join(after.gaps)}")
        if deltas:
            print(f"\n{len(deltas)} vaga(s) {MIN_SCORE}+: diferença média {sum(deltas) / len(deltas):+.1f}")
            print(f"menor {min(deltas):+d}, maior {max(deltas):+d}")
        if missing:
            print("\nO que mais falta no currículo, mesmo ajustado (vagas que pedem):")
            for gap, count in missing.most_common(10):
                print(f"{count:3}  {gap}")


if __name__ == "__main__":
    asyncio.run(bench(int(sys.argv[1]) if len(sys.argv) > 1 else 5))
