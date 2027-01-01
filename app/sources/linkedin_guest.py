"""LinkedIn's public (logged-out) job search, the endpoint behind linkedin.com/jobs for visitors.

It is not an official API: LinkedIn's terms forbid automated access, and the markup can change without
notice. Requests carry no login and no cookies on purpose. See docs/adr/0002-busca-publica-do-linkedin-sem-login.md.
"""

import asyncio
import logging
from html.parser import HTMLParser

import httpx
from pydantic import ValidationError

from app.errors import AppError, ErrorKind
from app.schemas.job import Job, JobDetails, Source
from app.sources.base import layout_changed, refused, unreachable
from app.utils.circuit_breaker import CircuitBreaker

logger = logging.getLogger(__name__)

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
DETAIL_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"
PAGE_SIZE = 10
MAX_PAGES = 3
_TIMEOUT_SECONDS = 10.0
# This many jobs refused (403) with no other answer in between: the site refuses the pages, not one job.
_REFUSED_JOBS_TO_PAUSE = 2
_URN_PREFIX = "urn:li:jobPosting:"
_HEADERS = {"User-Agent": "linkedin-api-job-alert/0.1", "Accept": "text/html"}
_FIELDS = {
    "base-search-card__title": "title",
    "base-search-card__subtitle": "company",
    "job-search-card__location": "location",
}
_FIELD_TAGS = frozenset({"h3", "h4", "span"})
_DESCRIPTION_CLASS = "show-more-less-html__markup"
_CRITERIA_LABEL_CLASS = "description__job-criteria-subheader"
_CRITERIA_VALUE_CLASS = "description__job-criteria-text"
_CRITERIA = {"Seniority level": "seniority", "Employment type": "employment_type"}
_CLOSED_CLASS = "closed-job__flavor--closed"
# In the tracking name of the apply button's sign-in modal. The destination itself is only shown after a login.
_EXTERNAL_APPLY = "apply-link-offsite"
_REMOVED = JobDetails(description="Vaga removida do LinkedIn.", closed=True)
# Block tags end a line, so words of two paragraphs do not run together.
_BLOCK_TAGS = frozenset({"p", "li", "br", "div", "ul", "ol", "h1", "h2", "h3", "h4"})


class _CardParser(HTMLParser):
    """Collects the job cards of a search page, reading only the fields the alert needs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, str]] = []
        self.tags = 0
        self._field: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags += 1
        attributes = dict(attrs)
        urn = attributes.get("data-entity-urn") or ""
        if urn.startswith(_URN_PREFIX):
            self.cards.append({"id": urn.removeprefix(_URN_PREFIX)})
            self._field = None
            return
        if not self.cards or tag not in _FIELD_TAGS:
            return
        for css_class in (attributes.get("class") or "").split():
            if css_class in _FIELDS:
                self._field = _FIELDS[css_class]
                return

    def handle_endtag(self, tag: str) -> None:
        if tag in _FIELD_TAGS:
            self._field = None

    def handle_data(self, data: str) -> None:
        if self._field is not None:
            card = self.cards[-1]
            card[self._field] = f"{card.get(self._field, '')} {data}"


class _DetailParser(HTMLParser):
    """Collects the description text and the criteria (seniority, employment type) of a job page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.description: list[str] = []
        self.criteria: dict[str, str] = {}
        self.closed = False
        self.external_apply = False
        self._description_depth = 0  # >0 while inside the description element
        self._label: str | None = None
        self._capture: str | None = None  # "label" or "value" while inside a criteria element

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if _CLOSED_CLASS in classes:
            self.closed = True
        if _EXTERNAL_APPLY in (attributes.get("data-impression-id") or ""):
            self.external_apply = True
        if self._description_depth:
            if tag == "div":
                self._description_depth += 1
            if tag in _BLOCK_TAGS:
                self.description.append("\n")
        elif tag == "div" and _DESCRIPTION_CLASS in classes:
            self._description_depth = 1
        elif _CRITERIA_LABEL_CLASS in classes:
            self._capture, self._label = "label", ""
        elif _CRITERIA_VALUE_CLASS in classes and self._label is not None:
            self._capture = "value"

    def handle_endtag(self, tag: str) -> None:
        if self._description_depth and tag == "div":
            self._description_depth -= 1
        if self._capture == "label" and tag == "h3":
            self._capture = None
        elif self._capture == "value" and tag == "span":
            self._capture, self._label = None, None

    def handle_data(self, data: str) -> None:
        if self._description_depth:
            self.description.append(data)
        elif self._capture == "label" and self._label is not None:
            self._label += data
        elif self._capture == "value" and self._label is not None:
            field = _CRITERIA.get(" ".join(self._label.split()))
            if field:
                self.criteria[field] = self.criteria.get(field, "") + data


def parse_details(html: str) -> JobDetails:
    """Raises when the page has no description: LinkedIn changed the markup or answered with a challenge."""
    parser = _DetailParser()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.description).splitlines())
    try:
        return JobDetails(
            description="\n".join(line for line in lines if line),
            closed=parser.closed,
            external_apply=parser.external_apply,
            **parser.criteria,
        )
    except ValidationError:
        raise layout_changed("linkedin", "job page without a description") from None


def parse_cards(html: str) -> tuple[list[Job], int]:
    """The valid jobs on a page and how many cards it had (a short page means it was the last).

    A search with no results comes back with no tags at all ("<!DOCTYPE html><!---->"). Markup without a
    usable card means LinkedIn changed the page or answered with a challenge: that raises, so it counts as
    a source failure instead of passing for "no new jobs".
    """
    parser = _CardParser()
    parser.feed(html)
    parser.close()
    if not parser.cards:
        if parser.tags:
            raise layout_changed("linkedin", "no job card in the page")
        return [], 0
    jobs: list[Job] = []
    for card in parser.cards:
        try:
            jobs.append(
                Job(
                    id=card.get("id", ""),
                    title=card.get("title", ""),
                    company=card.get("company", ""),
                    location=card.get("location", ""),
                )
            )
        except ValidationError:
            logger.warning("Skipped a job card that failed validation (markup changed?)")
    if not jobs:
        raise layout_changed("linkedin", f"none of the {len(parser.cards)} job cards passed validation")
    return jobs, len(parser.cards)


class LinkedInGuestSource:
    name: Source = "linkedin"
    pages_need_requests = True

    def __init__(self, client: httpx.AsyncClient, *, page_delay: float = 1.5) -> None:
        self._client = client
        self._page_delay = page_delay
        self._breaker = CircuitBreaker(
            failure_threshold=3, recovery_timeout=300.0, max_recovery_timeout=3600.0, name="linkedin"
        )
        self._refused_jobs: set[str] = set()  # since the last job page with another answer
        self.requests = 0

    async def fetch_recent(self, keywords: str, location: str, *, window_seconds: int | None) -> list[Job]:
        # Results are not sorted by date, so the whole window is read instead of only the first page.
        if not self._breaker.allow():
            raise AppError(self.name, ErrorKind.circuit_open)
        jobs: list[Job] = []
        for page in range(MAX_PAGES):
            if page:
                await asyncio.sleep(self._page_delay)
            page_jobs, cards = await self._fetch_page(keywords, location, window_seconds, start=page * PAGE_SIZE)
            jobs.extend(page_jobs)
            if cards < PAGE_SIZE:
                break
        self._breaker.record_success()
        return jobs

    async def fetch_details(self, job: Job) -> JobDetails:
        """One job page. Only a block of the site touches the breaker: a page that fails to parse, or the only one
        refused (403), must not stop the search itself (BR-002)."""
        if not self._breaker.allow():
            raise AppError(self.name, ErrorKind.circuit_open)
        self.requests += 1
        try:
            response = await self._client.get(DETAIL_URL.format(id=job.id), headers=_HEADERS, timeout=_TIMEOUT_SECONDS)
        except httpx.HTTPError as e:
            raise unreachable(self.name, e) from e
        if response.status_code != 403:
            self._refused_jobs.clear()
        if response.status_code == 404:
            return _REMOVED
        if response.status_code != 200:
            error = refused(self.name, response)
            if error.kind is ErrorKind.forbidden:
                self._refused_jobs.add(job.id)  # a set: the same job refused again says nothing of the site
            if error.kind is ErrorKind.rate_limited or len(self._refused_jobs) >= _REFUSED_JOBS_TO_PAUSE:
                self._refused_jobs.clear()
                self._breaker.trip(error.retry_after)
            raise error
        return parse_details(response.text)

    async def _fetch_page(
        self, keywords: str, location: str, window_seconds: int | None, *, start: int
    ) -> tuple[list[Job], int]:
        params = {"keywords": keywords, "location": location, "start": str(start)}
        if window_seconds is not None:
            params["f_TPR"] = f"r{window_seconds}"
        self.requests += 1
        try:
            response = await self._client.get(SEARCH_URL, params=params, headers=_HEADERS, timeout=_TIMEOUT_SECONDS)
        except httpx.HTTPError as e:
            self._breaker.record_failure()
            raise unreachable(self.name, e) from e

        if start and response.status_code == 400:
            # Asking past the last page.
            return [], 0
        if response.status_code != 200:
            error = refused(self.name, response)
            if error.blocked:
                self._breaker.trip(error.retry_after)
            else:
                self._breaker.record_failure()
            raise error
        try:
            return parse_cards(response.text)
        except AppError:
            self._breaker.record_failure()
            raise
