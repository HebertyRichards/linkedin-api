"""The tailored resume as a PDF: one column, real text, built-in font. Recruiters' screening systems (ATS)
read this layout best, and it needs no font file nor system library (it runs the same on Windows and in
the slim Docker image)."""

import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime

from fpdf import FPDF

from app.schemas.resume import Contact, Education, Resume, TailoredResume

# Built-in PDF labels for the most common resume languages; a resume in another one brings its own (`rotulos`).
LABELS: dict[str, dict[str, str]] = {
    "pt": {
        "resumo": "Resumo",
        "experiencia": "Experiência",
        "projetos": "Projetos",
        "formacao": "Formação",
        "registros": "Registros e habilitações",
        "habilidades": "Habilidades",
        "idiomas": "Idiomas",
        "tecnologias": "Tecnologias",
        "atual": "Atual",
    },
    "en": {
        "resumo": "Summary",
        "experiencia": "Experience",
        "projetos": "Projects",
        "formacao": "Education",
        "registros": "Registrations and licenses",
        "habilidades": "Skills",
        "idiomas": "Languages",
        "tecnologias": "Technologies",
        "atual": "Present",
    },
    "es": {
        "resumo": "Resumen",
        "experiencia": "Experiencia",
        "projetos": "Proyectos",
        "formacao": "Formación",
        "registros": "Registros y licencias",
        "habilidades": "Habilidades",
        "idiomas": "Idiomas",
        "tecnologias": "Tecnologías",
        "atual": "Actual",
    },
    "fr": {
        "resumo": "Profil",
        "experiencia": "Expérience",
        "projetos": "Projets",
        "formacao": "Formation",
        "registros": "Inscriptions et habilitations",
        "habilidades": "Compétences",
        "idiomas": "Langues",
        "tecnologias": "Technologies",
        "atual": "Présent",
    },
    "de": {
        "resumo": "Profil",
        "experiencia": "Berufserfahrung",
        "projetos": "Projekte",
        "formacao": "Ausbildung",
        "registros": "Zulassungen und Lizenzen",
        "habilidades": "Kenntnisse",
        "idiomas": "Sprachen",
        "tecnologias": "Technologien",
        "atual": "Heute",
    },
    "it": {
        "resumo": "Profilo",
        "experiencia": "Esperienza",
        "projetos": "Progetti",
        "formacao": "Formazione",
        "registros": "Iscrizioni e abilitazioni",
        "habilidades": "Competenze",
        "idiomas": "Lingue",
        "tecnologias": "Tecnologie",
        "atual": "Presente",
    },
}
LABEL_KEYS = frozenset(LABELS["pt"])
MAX_LABEL = 40
# A language without months here prints dates as MM/YYYY.
_MONTHS = {
    "pt": ("Jan", "Fev", "Mar", "Abr", "Mai", "Jun", "Jul", "Ago", "Set", "Out", "Nov", "Dez"),
    "en": ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    "es": ("Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"),
    "fr": ("Jan", "Fév", "Mar", "Avr", "Mai", "Juin", "Juil", "Août", "Sep", "Oct", "Nov", "Déc"),
    "de": ("Jan", "Feb", "Mär", "Apr", "Mai", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dez"),
    "it": ("Gen", "Feb", "Mar", "Apr", "Mag", "Giu", "Lug", "Ago", "Set", "Ott", "Nov", "Dic"),
}
# The built-in Helvetica covers Latin-1 (every Portuguese accent) but not these, which LLM text often has.
_TO_LATIN1 = str.maketrans(
    {
        "\u2014": "-",  # em dash
        "\u2013": "-",  # en dash
        "\u2026": "...",  # ellipsis
        "\u2022": "-",  # bullet
        "\u201c": '"',
        "\u201d": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u2192": "->",  # arrow
        "\u2212": "-",  # minus sign
        "\u00a0": " ",  # no-break space
    }
)
_ACCENT = (40, 90, 160)
# Fixed, so the same resume always gives the same bytes (and the same email idempotency key).
_CREATED = datetime(2026, 1, 1, tzinfo=UTC)


def _plain(char: str) -> str:
    """Any dash (hyphen, non-breaking hyphen...) and any space (thin, narrow no-break...) as the ASCII one:
    a list of them always misses one, and the PDF showed "full?stack" for a non-breaking hyphen."""
    category = unicodedata.category(char)
    return "-" if category == "Pd" else " " if category == "Zs" else char


def _mapped(text: str) -> str:
    return "".join(map(_plain, text.translate(_TO_LATIN1)))


def latin1(text: str) -> str:
    return _mapped(text).encode("latin-1", "replace").decode("latin-1")


def printable(text: str) -> bool:
    """Whether the built-in font prints all of `text`, with no character turned into "?"."""
    try:
        _mapped(text).encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def unprintable_fields(data: object, path: str = "") -> list[str]:
    """The dotted path of every text in `data` (a model_dump) the font cannot print, never the text itself."""
    if isinstance(data, str):
        return [] if printable(data) else [path]
    if isinstance(data, dict):
        items: list[tuple[object, object]] = list(data.items())
    elif isinstance(data, list | tuple):
        items = list(enumerate(data))
    else:
        return []
    return [field for key, value in items for field in unprintable_fields(value, f"{path}.{key}".lstrip("."))]


def labels_for(resume: Resume) -> dict[str, str]:
    """The built-in labels of the resume's language, overridden by its `rotulos`."""
    return LABELS.get(resume.idioma, {}) | resume.rotulos


def month_label(value: str | None, language: str, current: str) -> str:
    if not value:
        return current
    year, _, month = value.partition("-")
    if not (month.isdigit() and 1 <= int(month) <= 12):
        return value
    months = _MONTHS.get(language)
    return f"{months[int(month) - 1]}/{year}" if months else f"{month}/{year}"


class _Pdf(FPDF):
    def heading(self, text: str) -> None:
        self.ln(3)
        self.set_font("Helvetica", "B", 12)
        self.set_text_color(*_ACCENT)
        self.cell(0, 7, latin1(text.upper()), new_x="LMARGIN", new_y="NEXT")
        self.set_text_color(0, 0, 0)

    def line_text(self, text: str, *, style: str = "", size: float = 10, height: float = 5) -> None:
        self.set_font("Helvetica", style, size)
        self.multi_cell(0, height, latin1(text), new_x="LMARGIN", new_y="NEXT")

    def bullet(self, text: str) -> None:
        self.set_font("Helvetica", "", 10)
        self.set_x(self.l_margin + 3)
        self.multi_cell(0, 5, latin1(f"- {text}"), new_x="LMARGIN", new_y="NEXT")


def new_pdf() -> _Pdf:
    pdf = _Pdf(format="A4")
    pdf.set_creation_date(_CREATED)
    pdf.set_margins(15, 12, 15)
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_page()
    return pdf


def render_pdf(
    contact: Contact,
    title: str,
    resume: TailoredResume,
    education: list[Education],
    languages: list[str],
    language: str,
    labels: Mapping[str, str],
) -> bytes:
    pdf = new_pdf()

    pdf.set_font("Helvetica", "B", 18)
    pdf.cell(0, 9, latin1(contact.nome), align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.line_text(title, size=11, height=6)
    details = " | ".join(part for part in (contact.telefone, contact.email, contact.cidade) if part)
    links = " | ".join(part for part in (contact.linkedin, contact.github, contact.portfolio) if part)
    for line in (details, links, f"{labels['idiomas']}: {', '.join(languages)}" if languages else ""):
        if line:
            pdf.line_text(line, size=9, height=4.5)

    pdf.heading(labels["resumo"])
    pdf.line_text(resume.resumo)

    pdf.heading(labels["experiencia"])
    for job in resume.experiencias:
        period = " - ".join(month_label(date, language, labels["atual"]) for date in (job.inicio, job.fim))
        pdf.line_text(f"{job.empresa} - {job.cargo} | {period}", style="B")
        if job.tecnologias:
            pdf.line_text(f"{labels['tecnologias']}: {', '.join(job.tecnologias)}", style="I", size=9, height=4.5)
        for item in job.destaques:
            pdf.bullet(item.texto)
        pdf.ln(1)

    if resume.projetos:
        pdf.heading(labels["projetos"])
    for project in resume.projetos:
        pdf.line_text(project.nome, style="B")
        if project.tecnologias:
            pdf.line_text(f"{labels['tecnologias']}: {', '.join(project.tecnologias)}", style="I", size=9, height=4.5)
        for item in project.destaques:
            pdf.bullet(item.texto)
        pdf.ln(1)

    if education:
        pdf.heading(labels["formacao"])
    for course in education:
        pdf.line_text(f"{course.curso} - {course.instituicao} | {course.periodo} ({course.status})")

    if contact.registros:
        pdf.heading(labels["registros"])
    for registration in contact.registros:
        pdf.line_text(registration.text)

    pdf.heading(labels["habilidades"])
    pdf.line_text(", ".join(resume.habilidades))
    return bytes(pdf.output())
