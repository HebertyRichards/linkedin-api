"""The daily report as a PDF (BR-023). No clock in it: the same day always gives the same bytes, so Resend drops
a repeat instead of refusing it."""

import logging
from collections.abc import Collection, Mapping
from datetime import date

from app.config.settings import Channel
from app.schemas.job import SOURCE_LABELS, Source
from app.services.resume_pdf import latin1, new_pdf
from app.state.daily_stats import DayCounts
from app.utils.local_time import LOCAL
from app.utils.templates import render

CHANNEL_LABELS: dict[Channel, str] = {"email": "Email", "whatsapp": "WhatsApp", "telegram": "Telegram"}
# Where a failure happened, by the start of its logger's name.
_AREAS = {
    "app.sources": "Fontes de vagas",
    "app.channels": "Canais de envio",
    "app.services.dispatcher": "Canais de envio",
    "app.services.watcher": "Busca de vagas",
    "app.services.commands": "Comandos do Telegram",
    "app.services.daily_report": "Relatório diário",
    "app.services": "IA e currículo",
    "app.state": "Arquivo de estado",
    "app.utils.circuit_breaker": "Pausa automática",
    "app.utils.watchdog": "Worker travado",
}


def _area(name: str) -> str:
    return next((label for prefix, label in _AREAS.items() if name.startswith(prefix)), name)


def failure_rows(counts: DayCounts) -> list[tuple[str, str, str, str, str]]:
    """Level, area, count, last time and example of each kind of failure: errors first, then the most frequent."""
    ordered = sorted(counts.failures.values(), key=lambda f: (f.level < logging.ERROR, -f.count, f.example))
    return [
        (
            "Erro" if failure.level >= logging.ERROR else "Aviso",
            _area(failure.logger),
            str(failure.count),
            failure.last_at.astimezone(LOCAL).strftime("%H:%M"),
            failure.example,
        )
        for failure in ordered
    ]


def job_rows(counts: DayCounts) -> list[tuple[str, str, str, str, str]]:
    """Title, company, source, score of the base resume and its reason, for each job sent, best score first."""
    ordered = sorted(counts.jobs, key=lambda job: (-(job.score or 0), job.title))
    return [
        (job.title, job.company or "-", SOURCE_LABELS[job.source], str(job.score or "-"), job.reasons)
        for job in ordered
    ]


def source_rows(counts: DayCounts, enabled: Collection[Source]) -> list[tuple[str, int]]:
    """Jobs sent by each source. One that is off (BR-025) shows only if it sent a job before it was turned off."""
    return [
        (label, counts.sources[name])
        for name, label in SOURCE_LABELS.items()
        if name in enabled or counts.sources[name]
    ]


def summary_lines(counts: DayCounts) -> list[str]:
    since = counts.since.astimezone(LOCAL).strftime("%H:%M")
    return [
        f"Vagas enviadas: {len(counts.jobs)}",
        f"Erros: {counts.errors}",
        f"Avisos: {counts.warnings}",
        f"Vezes que o worker iniciou: {counts.boots}",
        # Not a whole day: the first one, or a restart without the count of before it.
        *([f"Contagem desde {since}: o que houve antes não aparece aqui"] if since != "00:00" else []),
    ]


def render_report(
    day: date, counts: DayCounts, service: str, destinations: Mapping[Channel, str], sources: Collection[Source]
) -> bytes:
    """`destinations`: each configured channel and its masked address ("" when there is nothing to show)."""
    html = render(
        "daily_report_pdf.html",
        service=service,
        day=day,
        summary=summary_lines(counts),
        channels=[
            (CHANNEL_LABELS[name], address or "-", counts.channels.get(name, 0))
            for name, address in destinations.items()
        ],
        sources=source_rows(counts, sources),
        jobs=job_rows(counts),
        failures=failure_rows(counts),
    )
    pdf = new_pdf()
    pdf.set_font("Helvetica", size=9)
    pdf.write_html(latin1(html), font_family="Helvetica", table_line_separators=True, li_prefix_color=(0, 0, 0))
    return bytes(pdf.output())
