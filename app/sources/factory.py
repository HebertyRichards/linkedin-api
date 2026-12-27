import httpx

from app.sources.base import JobSource
from app.sources.gupy_portal import GupyPortalSource
from app.sources.himalayas import HimalayasSource
from app.sources.linkedin_guest import LinkedInGuestSource
from app.sources.remotar import RemotarSource
from app.sources.workable import WorkableSource


def build_sources(client: httpx.AsyncClient) -> tuple[list[JobSource], GupyPortalSource]:
    """Every source, all read on every cycle; and the Gupy one again, which also looks up the LinkedIn jobs that
    apply on Gupy (ADR 0013)."""
    gupy = GupyPortalSource(client)
    return [
        LinkedInGuestSource(client),
        gupy,
        RemotarSource(client),
        HimalayasSource(client),
        WorkableSource(client),
    ], gupy
