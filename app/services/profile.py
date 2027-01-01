import logging
import re
from pathlib import Path

from app.config.settings import Settings
from app.schemas.resume import Profile, Resume, parse_contact, parse_resume, read_resume_file, unknown_keys
from app.services.assessor import technologies
from app.services.resume_pdf import LABEL_KEYS, labels_for, unprintable_fields

logger = logging.getLogger(__name__)

# Six digits or more, as in "COREN-SP 123.456": a registration number. "ISO 27001" and "12/2030" are not one.
_NUMBER = re.compile(r"\d(?:[. -]?\d){5}")


def _numbered_names(resume: Resume) -> list[str]:
    return [f"registros.{index}.nome" for index, item in enumerate(resume.registros) if _NUMBER.search(item.nome)]


def load_profile(settings: Settings) -> Profile:
    """The resume, checked at boot: what the PDF could not print stops the worker instead of failing every job."""
    text = settings.resume_yaml.get_secret_value() or read_resume_file(Path(settings.resume_file))
    resume, contact = parse_resume(text), parse_contact(text)
    # Errors name fields, never content: the resume is personal data.
    if not technologies(resume):
        raise RuntimeError(
            "the resume has no skill: fill habilidades, habilidades_sob_demanda or tecnologias, which the score needs"
        )
    if numbered := _numbered_names(resume):
        raise RuntimeError(f"the resume has a number in {', '.join(numbered)}: move it to numero, which no AI reads")
    needed = LABEL_KEYS if resume.registros else LABEL_KEYS - {"registros"}
    missing = sorted(needed - labels_for(resume).keys())
    if missing:
        raise RuntimeError(
            f"the resume language {resume.idioma} has no built-in PDF labels: add rotulos with {', '.join(missing)}"
        )
    printed = contact.model_dump()
    unprintable = unprintable_fields(resume.model_dump() | {"registros": printed.pop("registros"), "contato": printed})
    if unprintable:
        raise RuntimeError(f"the resume has characters the PDF font cannot print in: {', '.join(unprintable)}")
    if unknown := unknown_keys(text):
        logger.warning("The resume has unknown key(s), left out of everything: %s", ", ".join(unknown))
    return Profile(resume, contact)
