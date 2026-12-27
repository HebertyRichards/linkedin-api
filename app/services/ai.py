import httpx

from app.config.settings import Settings
from app.schemas.resume import Profile
from app.services.assessor import JobAssessor
from app.services.llm import build_chats
from app.services.tailor import GupyLookup, ResumeTailor


def build_ai(
    client: httpx.AsyncClient,
    settings: Settings,
    profile: Profile,
    find_on_gupy: GupyLookup | None = None,
) -> tuple[JobAssessor, ResumeTailor]:
    """The job score and the tailored resume, both from the same resume."""
    resume, contact = profile
    score, tailor = build_chats(client, settings)
    assessor = JobAssessor(score, resume)
    return assessor, ResumeTailor(tailor, resume, contact, score=assessor.score_resume, find_on_gupy=find_on_gupy)
