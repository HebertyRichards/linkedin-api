from collections.abc import Collection

import httpx

from app.schemas.job import Source
from app.sources.base import JobSource
from app.sources.gupy_portal import GupyPortalSource
from app.sources.himalayas import HimalayasSource
from app.sources.infojobs import InfoJobsSource
from app.sources.linkedin_guest import LinkedInGuestSource
from app.sources.remotar import RemotarSource
from app.sources.solides import SolidesSource
from app.sources.workable import WorkableSource


def build_sources(
    client: httpx.AsyncClient, enabled: Collection[Source]
) -> tuple[list[JobSource], GupyPortalSource | None]:
    """The enabled sources (BR-025), all read on every cycle; and the Gupy one again, which also looks up the LinkedIn
    jobs that apply on Gupy (ADR 0013). None when it is off: no lookup either."""
    gupy = GupyPortalSource(client)
    sources: list[JobSource] = [
        LinkedInGuestSource(client),
        gupy,
        RemotarSource(client),
        HimalayasSource(client),
        WorkableSource(client),
        SolidesSource(client),
        InfoJobsSource(client),
    ]
    return [source for source in sources if source.name in enabled], gupy if "gupy" in enabled else None
