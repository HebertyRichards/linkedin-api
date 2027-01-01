"""The tailored resume as text to paste into the profile of a site where the application is typed into fields, and
those fields are what counts, not a PDF. Such a site has no projects field, so every project goes in as an experience
item, labelled for what it is: a client's name for freelance work, "Projeto próprio" for a personal one. A section the
resume does not have is left out."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.schemas.job import Source
from app.schemas.resume import Project, ProjectKind, Registration, Resume, TailoredResume
from app.services.resume_pdf import LABELS, month_label

# The skills field takes up to 30, as seen on its form (not published by Gupy).
MAX_SKILLS = 30
_MISSING = "(preencha: o currículo não tem a data)"
# These forms are in Portuguese, whatever the language of the text typed into them.
_CURRENT = LABELS["pt"]["atual"]


def _item(empresa: str, cargo: str, inicio: str | None, fim: str | None, lines: list[str]) -> str:
    period = (
        [f"Início: {month_label(inicio, 'pt', _CURRENT)}", f"Fim: {month_label(fim, 'pt', _CURRENT)}"]
        if inicio
        else [f"Início: {_MISSING}", f"Fim: {_MISSING}"]
    )
    return "\n".join([f"Empresa: {empresa}", f"Cargo: {cargo}", *period, "Descrição:", *lines])


def _project_label(kind: ProjectKind) -> str:
    match kind:  # no default: mypy refuses a new kind without its label
        case ProjectKind.personal:
            return "Projeto próprio"
        case ProjectKind.freelance:
            return "Projeto freelance"
        case ProjectKind.volunteer:
            return "Projeto voluntário"
        case ProjectKind.academic:
            return "Projeto acadêmico"


def _project(project: Project, title: str) -> str:
    name = f"{_project_label(project.tipo)}: {project.nome}"
    lines = [f"- {item.texto}" for item in project.destaques]
    if project.tecnologias:
        lines.append(f"Tecnologias: {', '.join(project.tecnologias)}")
    if project.tipo is ProjectKind.freelance:
        empresa = project.cliente or "Freelancer (autônomo)"
        cargo = project.cargo or f"{title} (freelance)"
        lines.insert(0, name)
    else:
        empresa = name
        cargo = project.cargo or title
    return _item(empresa, cargo, project.inicio, project.fim, lines)


def _every_project(resume: Resume, tailored: TailoredResume) -> TailoredResume:
    """Every project, not only the ones the PDF keeps: each one is more proof in the field that counts. The ones the
    tailoring kept come first, with their highlights in its order."""
    kept = {project.id for project in tailored.projetos}
    return tailored.model_copy(
        update={"projetos": [*tailored.projetos, *(p for p in resume.projetos if p.id not in kept)]}
    )


def _experience(resume: Resume, tailored: TailoredResume) -> list[str]:
    jobs = [
        _item(
            job.empresa,
            job.cargo,
            job.inicio,
            job.fim,
            [f"- {item.texto}" for item in job.destaques]
            + ([f"Tecnologias: {', '.join(job.tecnologias)}"] if job.tecnologias else []),
        )
        for job in tailored.experiencias
    ]
    return ["EXPERIÊNCIA", *jobs, *(_project(project, resume.titulo) for project in tailored.projetos)]


def _projects_note(resume: Resume, note: str) -> str:
    return f" ({note})" if resume.projetos else ""


def _registrations(registrations: Sequence[Registration]) -> list[str]:
    if not registrations:
        return []
    return ["REGISTROS E HABILITAÇÕES", "\n".join(item.text for item in registrations)]


def gupy_resume(resume: Resume, tailored: TailoredResume) -> TailoredResume:
    """Only what Gupy's ranking reads: no summary (no field for it), the skills the field takes, every project. The
    registrations open the skills, without their numbers: the ranking reads no other field they fit in."""
    skills = dict.fromkeys([*(item.nome for item in resume.registros), *tailored.habilidades])
    return _every_project(resume, tailored).model_copy(update={"resumo": "", "habilidades": list(skills)[:MAX_SKILLS]})


def gupy_text(resume: Resume, tailored: TailoredResume, label: str, registrations: Sequence[Registration] = ()) -> str:
    tailored = gupy_resume(resume, tailored)
    blocks = [
        f"{label}\nTexto para colar na Gupy. A IA dela só lê Experiência e Habilidades: cada bloco abaixo é um "
        f"item de Experiência{_projects_note(resume, 'projetos e freelances incluídos')}.",
        *_experience(resume, tailored),
        f"HABILIDADES (as {MAX_SKILLS} primeiras, da mais ligada à vaga)",
        ", ".join(tailored.habilidades),
        *_registrations(registrations),
    ]
    return "\n\n".join(blocks) + "\n"


def _profile_fields(resume: Resume, tailored: TailoredResume, registrations: Sequence[Registration]) -> list[str]:
    """The fields the profiles of Sólides and InfoJobs share. What an item lacks is asked for."""
    return [
        *_experience(resume, tailored),
        *(["FORMAÇÃO"] if resume.formacao else []),
        *(
            f"Grau: (preencha)\nCurso: {course.curso}\nInstituição: {course.instituicao}\n"
            f"Período: {course.periodo} ({course.status})"
            for course in resume.formacao
        ),
        *_registrations(registrations),
        "HABILIDADES (da mais ligada à vaga; preencha o nível de cada uma)",
        ", ".join(tailored.habilidades),
        *(["IDIOMAS", "\n".join(resume.idiomas)] if resume.idiomas else []),
    ]


def solides_text(
    resume: Resume, tailored: TailoredResume, label: str, registrations: Sequence[Registration] = ()
) -> str:
    tailored = _every_project(resume, tailored)
    blocks = [
        f"{label}\nTexto para colar na Sólides. Cada bloco abaixo é um item do seu perfil, que é o mesmo em todas as "
        f"vagas de lá{_projects_note(resume, 'projetos e freelances entram como Experiência')}.",
        *_profile_fields(resume, tailored, registrations),
        "SOBRE MIM",
        tailored.resumo,
    ]
    return "\n\n".join(blocks) + "\n"


def infojobs_text(
    resume: Resume, tailored: TailoredResume, label: str, registrations: Sequence[Registration] = ()
) -> str:
    """The summary comes first: recruiters search by the words in it and in the experience items."""
    tailored = _every_project(resume, tailored)
    blocks = [
        f"{label}\nTexto para preencher o seu currículo no InfoJobs, que é o mesmo em todas as vagas de lá. Cada bloco "
        f"de Experiência é um item{_projects_note(resume, 'projetos e freelances incluídos')}.",
        "RESUMO PROFISSIONAL",
        tailored.resumo,
        *_profile_fields(resume, tailored, registrations),
    ]
    return "\n\n".join(blocks) + "\n"


@dataclass(frozen=True)
class Form:
    where: str  # as the message says it: "Texto para colar na Gupy"
    file_prefix: str
    content: Callable[[Resume, TailoredResume], TailoredResume]  # what the fields hold, which the second score reads
    text: Callable[[Resume, TailoredResume, str, Sequence[Registration]], str]


# The sources whose application is typed into fields (BR-009, BR-026, BR-027). The others take the PDF.
FORMS: dict[Source, Form] = {
    "gupy": Form("na Gupy", "Gupy", gupy_resume, gupy_text),
    "solides": Form("na Sólides", "Solides", _every_project, solides_text),
    "infojobs": Form("no InfoJobs", "InfoJobs", _every_project, infojobs_text),
}
