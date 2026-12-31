import re
from datetime import date
from difflib import get_close_matches
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.utils.place import plain

# An ISO 639-1 code: the language the resume is written in, and the one the score reads from a job posting.
LANGUAGE = re.compile(r"^[a-z]{2}$")


class _Model(BaseModel):
    # Unknown keys are dropped: `contato` is never read here, so it cannot reach a prompt.
    model_config = ConfigDict(frozen=True, extra="ignore")


class Highlight(_Model):
    id: str
    texto: str
    skills: list[str] = []


class Experience(_Model):
    id: str
    empresa: str
    cargo: str
    inicio: str
    fim: str | None = None
    tecnologias: list[str] = []
    destaques: list[Highlight]


class ProjectKind(StrEnum):
    personal = "pessoal"
    freelance = "freelance"
    volunteer = "voluntario"
    academic = "academico"


class Project(_Model):
    id: str
    nome: str
    fixo: bool = False
    # Gupy has no projects field and its ranking reads only Experiência and Habilidades, so the Gupy text lists
    # each project as an experience item: these fill its Empresa, Cargo and period.
    tipo: ProjectKind = ProjectKind.personal
    cliente: str = ""
    cargo: str = ""
    inicio: str | None = None
    fim: str | None = None
    tecnologias: list[str] = []
    destaques: list[Highlight]


class Education(_Model):
    curso: str
    instituicao: str
    periodo: str
    status: str


class SearchProfile(_Model):
    niveis: list[str]
    modelos_trabalho: list[str]

    @property
    def wants_onsite(self) -> bool:
        # Only for the warning at boot: WORKPLACE_* alone decides what goes out (BR-001). "Semipresencial" is hybrid.
        return any(item.strip().lower().startswith("presencial") for item in self.modelos_trabalho)


class Resume(_Model):
    """The resume without contact data: the only part an LLM ever sees."""

    titulo: str
    idioma: str = Field(pattern=LANGUAGE.pattern)  # the language this resume is written in, not one it lists
    rotulos: dict[str, str] = {}  # PDF labels, needed only for a language without built-in ones
    idiomas: list[str] = []
    perfil_busca: SearchProfile
    resumo: str
    experiencias: list[Experience]
    projetos: list[Project] = []
    formacao: list[Education] = []
    habilidades: dict[str, list[str]]
    habilidades_sob_demanda: list[str] = []

    @field_validator("idioma", mode="before")
    @classmethod
    def _lower(cls, v: object) -> object:
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("idiomas", "projetos", "formacao", mode="before")
    @classmethod
    def _blank_is_empty(cls, v: object) -> object:
        return [] if v is None else v  # `projetos:` with nothing after it

    @property
    def empty_sections(self) -> list[str]:
        sections = {"projetos": self.projetos, "formacao": self.formacao, "idiomas": self.idiomas}
        return [name for name, items in sections.items() if not items]

    def prompt_text(self, today: date) -> str:
        """Compact plain text for the prompt (fewer tokens than the YAML)."""
        lines = [
            f"Title: {self.titulo}",
            f"Resume language: {self.idioma}",
            f"Sought levels: {', '.join(self.perfil_busca.niveis)}",
            f"Languages: {', '.join(self.idiomas)}",
            f"Summary: {self.resumo}",
            "Experience:",
        ]
        for job in self.experiencias:
            end = job.fim or f"current ({today:%Y-%m})"
            lines.append(f"- {job.cargo} at {job.empresa}, {job.inicio} to {end}: {', '.join(job.tecnologias)}")
            lines.extend(f"  * {item.texto}" for item in job.destaques)
        lines.append("Projects:")
        for project in self.projetos:
            lines.append(f"- {project.nome}: {', '.join(project.tecnologias)}")
            lines.extend(f"  * {item.texto}" for item in project.destaques)
        lines.append("Education:")
        lines.extend(f"- {e.curso}, {e.instituicao}, {e.periodo} ({e.status})" for e in self.formacao)
        skills = self.habilidades | {"on demand": self.habilidades_sob_demanda}
        lines.append("Skills: " + "; ".join(f"{group}: {', '.join(items)}" for group, items in skills.items()))
        return "\n".join(lines)


class Contact(_Model):
    """Printed on the PDF only. Kept apart from Resume so no prompt can include it."""

    nome: str
    telefone: str = ""
    email: str = ""
    linkedin: str = ""
    github: str = ""
    portfolio: str = ""
    cidade: str = ""


class _ContactBlock(_Model):
    contato: Contact


class Profile(NamedTuple):
    """The person of this worker. Only `resume` may reach a prompt."""

    resume: Resume
    contact: Contact


class TailoredResume(_Model):
    """The resume for one job, assembled by code from the base: only the order, the pick and the summary change.
    Companies, roles, dates and education always come from the base, never from the LLM."""

    resumo: str
    experiencias: list[Experience]
    projetos: list[Project]
    habilidades: list[str]


class SkillKind(StrEnum):
    software = "software"
    standard = "standard"
    other = "other"


class SortedSkill(_Model):
    name: str
    kind: SkillKind


class SkillKinds(_Model):
    """The LLM's answer on what each skill of the resume is. Untrusted: only the names the resume has count."""

    skills: tuple[SortedSkill, ...]


def read_resume_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as e:
        raise RuntimeError(f"RESUME_FILE could not be read: {type(e).__name__}") from None


def load_resume(path: Path) -> Resume:
    return parse_resume(read_resume_file(path))


def parse_resume(text: str) -> Resume:
    """Read once at boot. Errors name the problem, never the content (it is personal data)."""
    data = _load(text)
    resume = _parse(Resume, data)
    if misspelt := _misspelt_sections(resume, data):
        raise RuntimeError(f"the resume has a misspelt section: rename it to {', '.join(misspelt)}")
    return resume


def parse_contact(text: str) -> Contact:
    return _parse(_ContactBlock, _load(text)).contato


def _misspelt_sections(resume: Resume, data: object) -> list[str]:
    """The empty sections that an unknown key almost names ("formação", "projeto"): that key is dropped in silence."""
    unknown = [plain(str(key)) for key in data if key not in Resume.model_fields] if isinstance(data, dict) else []
    # 0.9 is about one letter off: "informacao" is another word.
    return [section for section in resume.empty_sections if get_close_matches(section, unknown, cutoff=0.9)]


def _load(text: str) -> object:
    try:
        data: object = yaml.safe_load(text)
    except yaml.YAMLError:
        raise RuntimeError("the resume is not valid YAML") from None
    return data


def _parse[M: _Model](model: type[M], data: object) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as e:
        fields = ", ".join(".".join(str(p) for p in err["loc"]) for err in e.errors())
        raise RuntimeError(f"the resume is missing or has invalid fields: {fields}") from None
