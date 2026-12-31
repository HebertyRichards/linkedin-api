import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from html import escape

from app.channels.base import Attachment, Message
from app.schemas.job import SOURCE_LABELS, Assessment, Job, SentJob, Source, clip
from app.services.tailor import MIN_SCORE, TailoredFile
from app.utils.templates import render

# Up to this many new jobs in one cycle go out one message each; more than that are grouped.
SINGLE_LIMIT = 3
MAX_PER_MESSAGE = 10
RESUME_DOWN = "Currículo ajustado indisponível no momento."
UNTRANSLATED = "Tradução indisponível: o currículo vai no idioma original."
_JOB_ALERT = "job_alert.html"


def batches(jobs: Sequence[Job]) -> list[list[Job]]:
    if len(jobs) <= SINGLE_LIMIT:
        return [[job] for job in jobs]
    return [list(jobs[i : i + MAX_PER_MESSAGE]) for i in range(0, len(jobs), MAX_PER_MESSAGE)]


def _details(job: Job) -> str:
    # The source last: it tells where to apply.
    return " · ".join(part for part in (job.company, job.location, SOURCE_LABELS[job.source]) if part)


def _score_lines(assessment: Assessment | None) -> list[str]:
    if assessment is None:
        return []
    lines = [f"Nota {assessment.score}/100: {assessment.reasons}"]
    if assessment.gaps:
        lines.append("Falta: " + ", ".join(assessment.gaps))
    return lines


def _resume_lines(tailored: TailoredFile | None, assessment: Assessment | None = None) -> list[str]:
    """A preview of what the tailored resume leads with; the full one is the attached file (for a form, such
    as Gupy's: the text to paste into it, no PDF)."""
    if tailored is None:
        due = assessment is not None and assessment.score >= MIN_SCORE
        return [RESUME_DOWN] if due else []
    resume = tailored.resume
    top = [item.texto for job in resume.experiencias for item in job.destaques][:3]
    form = tailored.form
    kind, held = (f"Texto para colar {form.where}", "texto") if form else ("Currículo ajustado", "currículo")
    score: list[str] = []
    if tailored.standard:
        kind = f"Texto padrão para colar {form.where}" if form else "Currículo padrão"
        score.append(
            f"Falha ao montar o {held} ajustado. O padrão vai em anexo."
            if tailored.tailor_failed
            else f"O {held} ajustado tirou nota menor que o padrão, então vai o padrão."
        )
    elif (after := tailored.assessment) is not None and after.score > 0:
        # The gaps left after tailoring are what the resume itself lacks: what to study or add to it.
        diff = f" ({after.score - assessment.score:+d})" if assessment else ""
        score.append(f"Nota com o {held} ajustado: {after.score}/100{diff}: {after.reasons}")
        if after.gaps:
            score.append("Ainda falta: " + ", ".join(after.gaps))
    language = f" ({tailored.translated_to.upper()})" if tailored.translated_to else ""
    on_gupy = tailored.on_gupy
    place = f" ({on_gupy.location})" if on_gupy and on_gupy.location else ""
    return [
        f"{kind} em anexo{language}: {tailored.attachment.filename}",
        *([f"Candidatura na Gupy{place}: {on_gupy.url}"] if on_gupy else []),
        *([UNTRANSLATED] if tailored.untranslated else []),
        *score,
        *([f"Resumo: {clip(resume.resumo, 220)}"] if resume.resumo else []),
        "Destaques: " + "; ".join(clip(text, 90) for text in top),
        *(["Projetos: " + " + ".join(project.nome for project in resume.projetos)] if resume.projetos else []),
    ]


@dataclass(frozen=True)
class JobView:
    """One job as templates/job_alert.html shows it: every text ready, nothing escaped."""

    title: str
    url: str
    details: str
    score: int | None
    score_lines: list[str]
    resume_lines: list[str]


def _sent(job: Job, assessment: Assessment | None) -> SentJob:
    return SentJob(
        title=job.title,
        company=job.company,
        source=job.source,
        score=assessment.score if assessment else None,
        reasons=assessment.reasons if assessment else "",
    )


def job_message(
    jobs: Sequence[Job],
    assessments: Mapping[str, Assessment] | None = None,
    tailored: Mapping[str, TailoredFile] | None = None,
    *,
    heading: str | None = None,
) -> Message:
    """No clock in the text: a repeat of the same jobs, scores and files gives the same body and key.
    `heading`: a list on request (/vagas), with that title instead of "new jobs" and no resume lines."""
    scores = assessments or {}
    files = tailored or {}
    keys = tuple(job.key for job in jobs)
    listing = heading is not None  # read before the default heading below is set

    views = [
        JobView(
            title=job.title,
            url=job.url,
            details=_details(job),
            score=scores[job.key].score if job.key in scores else None,
            score_lines=_score_lines(scores.get(job.key)),
            resume_lines=[] if listing else _resume_lines(files.get(job.key), scores.get(job.key)),
        )
        for job in jobs
    ]

    if heading is not None:
        subject = heading
    elif len(jobs) == 1:
        job = jobs[0]
        score = f" ({scores[job.key].score}/100)" if job.key in scores else ""
        subject = f"Nova vaga{score}: {job.title}" + (f" · {job.company}" if job.company else "")
        heading = "Nova vaga"
    else:
        subject = heading = f"{len(jobs)} novas vagas"

    text = render(_JOB_ALERT, layout="text", heading=heading, jobs=views)
    attachments = tuple(files[job.key].attachment for job in jobs if job.key in files)
    # Body and files are part of the key: a new score for the same jobs is a new message, never a 409 from Resend.
    fingerprint = hashlib.sha256((",".join(sorted(keys)) + text).encode())
    for attachment in attachments:
        fingerprint.update(attachment.content)
    return Message(
        subject=subject,
        text=text,
        html=render(_JOB_ALERT, layout="email", heading=heading, jobs=views),
        telegram_blocks=(
            render(_JOB_ALERT, layout="telegram_heading", heading=heading),
            *(render(_JOB_ALERT, layout="telegram_job", job=view) for view in views),
        ),
        idempotency_key=f"jobs-{fingerprint.hexdigest()[:32]}",
        keys=keys,
        attachments=attachments,
        sent_jobs=() if listing else tuple(_sent(job, scores.get(job.key)) for job in jobs),
    )


def report_message(subject: str, lines: Sequence[str], pdf: Attachment, *, key: str) -> Message:
    """The email that carries the daily report (BR-023). Email only: no Telegram blocks."""
    lines = [*lines, "O detalhe está no PDF em anexo."]
    return Message(
        subject=subject,
        text="\n".join(lines),
        html="".join(f"<p>{escape(line)}</p>" for line in lines),
        telegram_blocks=(),
        idempotency_key=key,
        keys=(),
        attachments=(pdf,),
    )


def source_down_message(since: datetime, source: Source, service: str) -> Message:
    heading = f"Alerta do {service}"
    when = since.strftime("%d/%m %H:%M UTC")
    label = SOURCE_LABELS[source]
    text = (
        f"A busca de vagas do {label} está falhando desde {when}. "
        f"Nenhuma vaga nova do {label} será avisada até ela voltar; veja os logs do worker."
    )
    return Message(
        subject=f"{heading}: busca de vagas do {label} falhando",
        text=f"*{heading}*\n\n{text}",
        html=f"<h2>{escape(heading)}</h2><p>{escape(text)}</p>",
        telegram_blocks=(f"<b>{escape(heading, quote=False)}</b>", escape(text, quote=False)),
        idempotency_key=f"source-down-{source}-{int(since.timestamp())}-{hashlib.sha256(service.encode()).hexdigest()[:8]}",
        keys=(),
    )
