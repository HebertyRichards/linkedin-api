"""InfoJobs Brasil's public job search (infojobs.com.br), read from the HTML any visitor gets.

It is not an API, and its terms forbid automated reading: one search page per term, a job page only for a new job that
passed the filters, no login, no cookie, and a block is never worked around. See
docs/adr/0017-infojobs-pela-busca-publica-com-o-risco-de-termos.md.
"""

import re
from datetime import date, datetime
from html.parser import HTMLParser

import httpx
from pydantic import BaseModel, ValidationError

from app.errors import CircuitOpenError, SourceUnavailableError
from app.schemas.job import Job, JobDetails, Source
from app.services.workplace import STATES
from app.sources.base import JSON_HEADERS, TIMEOUT_SECONDS, Listed, TermSearchSource
from app.utils.local_time import end_of_next_day
from app.utils.place import in_place

SEARCH_URL = "https://www.infojobs.com.br/empregos.aspx"
_HEADERS = {**JSON_HEADERS, "Accept": "text/html"}
_REMOVED = JobDetails(description="Vaga removida do InfoJobs.", closed=True)
_WHOLE_COUNTRY = "Todo Brasil"
_WORKPLACES = {"Home office": "Remoto", "Híbrido": "Híbrido", "Presencial": "Presencial"}
_CARD_ID = re.compile(r"vacancy(\d+)")
_TITLE_CLASS = "js_vacancyTitle"
_DATE_CLASS = "js_date"
# The other fields have no class of their own: each is the first <div> of the card with exactly these layout classes.
_FIELD_DIVS = {"text-body": "company", "mb-8": "place", "text-medium": "snippet"}
_NO_RESULTS_IMAGE = "/not-found.svg"
_PANEL_CLASS = "js_vacancyDataPanels"
_PANEL_END_ID = "RegisterAlertForm"
_GONE_CLASS = "js_VacancyNotFound"
_TEXT_TAGS = frozenset({"p", "li"})


class _ListParser(HTMLParser):
    """The cards of a search page, and whether the page says the search found nothing."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, str]] = []
        self.no_results = False
        self._field: str | None = None
        self._field_tag = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        css = attributes.get("class") or ""
        if tag == "img" and (attributes.get("src") or "").endswith(_NO_RESULTS_IMAGE):
            self.no_results = True
        if found := _CARD_ID.fullmatch(attributes.get("id") or ""):
            self.cards.append({"id": found[1]})
            self._field = None
            return
        if not self.cards:
            return
        card = self.cards[-1]
        if _DATE_CLASS in css.split():
            # Its hour has 12 hours and no AM/PM: only the day can be trusted.
            card["day"] = (attributes.get("data-value") or "").split(" ")[0].replace("/", "-")
        elif self._field == "place":
            self._field = None  # what follows is the distance to a visitor who said where they are
        elif self._field is None:
            field = "title" if _TITLE_CLASS in css.split() else _FIELD_DIVS.get(css) if tag == "div" else None
            if field and field not in card:
                self._field, self._field_tag = field, tag

    def handle_endtag(self, tag: str) -> None:
        if tag == self._field_tag:
            self._field = None

    def handle_data(self, data: str) -> None:
        if not self.cards:
            return
        card = self.cards[-1]
        if self._field is not None:
            card[self._field] = f"{card.get(self._field, '')} {data}"
        elif (label := data.strip()) in _WORKPLACES:
            card["workplace"] = _WORKPLACES[label]


class _PageParser(HTMLParser):
    """The text of a job page: the description, the contract and the requirements. Jobs of other companies come on the
    same page, out of the panel read here."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.gone = False
        self.text: list[str] = []
        self._in_panel = False
        self._depth = 0  # >0 inside a text element of the panel

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if _GONE_CLASS in classes:
            self.gone = True
        if _PANEL_CLASS in classes:
            self._in_panel = True
        elif attributes.get("id") == _PANEL_END_ID:
            self._in_panel, self._depth = False, 0
        if self._in_panel:
            self.text.append(" ")
            self._depth += tag in _TEXT_TAGS

    def handle_endtag(self, tag: str) -> None:
        if self._depth and tag in _TEXT_TAGS:
            self._depth -= 1

    def handle_data(self, data: str) -> None:
        if self._depth:
            self.text.append(data)


class _Card(BaseModel):
    """One job of the list, as its page wrote it."""

    id: str
    title: str
    company: str = ""
    place: str  # "Campinas - SP", or "Todo Brasil"
    workplace: str = ""
    day: date
    snippet: str = ""

    def city_and_state(self) -> tuple[str, str]:
        """Both empty for a job open to the whole country. Raises ValueError on another shape: every job would fall out
        of JOB_LOCATION."""
        place = self.place.strip()
        if place == _WHOLE_COUNTRY:
            return "", ""
        city, _, state = place.rpartition(" - ")
        if not city or state not in STATES:
            raise ValueError("place is not city - state")
        return city, state

    def job(self) -> Job:
        location = ", ".join(filter(None, self.city_and_state())) or "Brasil"
        if self.workplace:
            location = f"{location} ({self.workplace})"
        return Job(id=self.id, title=self.title, company=self.company, location=location, source="infojobs")

    def in_location(self, location: str) -> bool:
        city, state = self.city_and_state()
        return in_place(location, city=city, state=STATES[state][0] if state else "")


class InfoJobsSource(TermSearchSource):
    # The list cuts the description at ~150 characters, so a new job's page is opened. Its text is read, and not its
    # JobPosting block (schema.org): a job open to the whole country, as most remote ones, comes without it.
    name: Source = "infojobs"
    pages_need_requests = True

    async def _fetch_term(self, term: str, window_seconds: int | None) -> list[object]:
        response = await self._get(SEARCH_URL, headers=_HEADERS, params={"palabra": term})
        parser = _ListParser()
        parser.feed(response.text)
        parser.close()
        if not parser.cards and not parser.no_results:
            raise self._layout_changed("no job list in the answer")
        return list(parser.cards)

    def _read(self, raw: object, now: datetime, location: str) -> Listed:
        card = _Card.model_validate(raw)
        return Listed(
            card.job(),
            end_of_next_day(card.day),
            bool(card.snippet.strip()),
            None,
            wanted=card.in_location(location),
        )

    async def fetch_details(self, job: Job) -> JobDetails:
        """The whole description, or a closed job when the page says it is gone (with a 200). An error here is of this
        job only: it must not stop the search."""
        if not self._breaker.allow():
            raise CircuitOpenError
        response = await self._answer(self._client.get(job.url, headers=_HEADERS, timeout=TIMEOUT_SECONDS))
        if response.status_code != 200:
            raise SourceUnavailableError(f"status {response.status_code}")
        return _details(response)


def _details(response: httpx.Response) -> JobDetails:
    parser = _PageParser()
    parser.feed(response.text)
    parser.close()
    if parser.gone:
        return _REMOVED
    try:
        return JobDetails(description="".join(parser.text))
    except ValidationError:
        raise SourceUnavailableError("job page without a description: layout changed") from None
