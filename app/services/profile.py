from pathlib import Path

from app.config.settings import Settings
from app.schemas.resume import Profile, parse_contact, parse_resume, read_resume_file
from app.services.assessor import technologies
from app.services.resume_pdf import LABEL_KEYS, labels_for, unprintable_fields


def load_profile(settings: Settings) -> Profile:
    """The resume, checked at boot: what the PDF could not print stops the worker instead of failing every job."""
    text = settings.resume_yaml.get_secret_value() or read_resume_file(Path(settings.resume_file))
    resume, contact = parse_resume(text), parse_contact(text)
    # Errors name fields, never content: the resume is personal data.
    if not technologies(resume):
        raise RuntimeError(
            "the resume has no skill: fill habilidades, habilidades_sob_demanda or tecnologias, which the score needs"
        )
    missing = sorted(LABEL_KEYS - labels_for(resume).keys())
    if missing:
        raise RuntimeError(
            f"the resume language {resume.idioma} has no built-in PDF labels: add rotulos with {', '.join(missing)}"
        )
    unprintable = [*unprintable_fields(resume.model_dump()), *unprintable_fields(contact.model_dump(), "contato")]
    if unprintable:
        raise RuntimeError(f"the resume has characters the PDF font cannot print in: {', '.join(unprintable)}")
    return Profile(resume, contact)
