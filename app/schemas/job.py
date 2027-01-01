import base64
import json
import re
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.schemas.resume import LANGUAGE

Source = Literal["linkedin", "gupy", "remotar", "himalayas", "workable", "solides", "infojobs"]
SOURCE_LABELS: dict[Source, str] = {
    "linkedin": "LinkedIn",
    "gupy": "Gupy",
    "remotar": "Remotar",
    "himalayas": "Himalayas",
    "workable": "Workable",
    "solides": "Sólides",
    "infojobs": "InfoJobs",
}
_DIGITS = re.compile(r"\d{1,20}")
# The id is all the link is built from, so each source's id has the exact shape of its link's variable part.
_ID_SHAPES: dict[Source, re.Pattern[str]] = {
    "linkedin": _DIGITS,
    "gupy": _DIGITS,
    "remotar": _DIGITS,
    "himalayas": re.compile(r"[a-z0-9-]{1,100}/[a-z0-9-]{1,100}"),  # company slug / job slug
    "workable": re.compile(r"[A-Za-z0-9]{6,40}"),  # the short code of jobs.workable.com/view/<code>
    "solides": _DIGITS,
    "infojobs": _DIGITS,
}

MAX_TEXT = 200
# The description is cut so one assessment fits the LLM free-tier token budget (~1,500 tokens).
# Requirements usually come last, so a shorter cut loses what matters most.
MAX_DESCRIPTION = 6000
MAX_GAPS = 5
MAX_GAP = 80
MAX_EVIDENCE = 2


class Job(BaseModel):
    """A job read from the source. Source data is untrusted, so every field is bounded here."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=201)
    title: str = Field(min_length=1, max_length=MAX_TEXT)
    company: str = Field(default="", max_length=MAX_TEXT)
    location: str = Field(default="", max_length=MAX_TEXT)
    source: Source = "linkedin"
    site: str = Field(default="", pattern=r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?$")

    @field_validator("title", "company", "location", mode="before")
    @classmethod
    def _single_line(cls, v: object) -> object:
        # Collapses newlines and runs of spaces (they would break an email subject) and cuts long text.
        return " ".join(v.split())[:MAX_TEXT] if isinstance(v, str) else v

    @model_validator(mode="after")
    def _id_and_site_fit_the_source(self) -> Self:
        if not _ID_SHAPES[self.source].fullmatch(self.id):
            raise ValueError(f"id does not fit a {self.source} job")
        if (self.source == "gupy") != bool(self.site):
            raise ValueError("site is required for a Gupy job, and only for it")
        return self

    @property
    def key(self) -> str:
        return f"{self.source}:{self.id}"

    @property
    def url(self) -> str:
        # Built from the id, never copied from the page: a tampered link cannot reach the message.
        if self.source == "gupy":
            # Gupy's token is this JSON in URL-safe base64, as seen on its job links.
            payload = json.dumps({"jobId": int(self.id), "source": "gupy_portal"}, separators=(",", ":"))
            return f"https://{self.site}.gupy.io/job/{base64.urlsafe_b64encode(payload.encode()).decode()}"
        if self.source == "remotar":
            return f"https://remotar.com.br/job/{self.id}"
        if self.source == "himalayas":
            company, slug = self.id.split("/")
            return f"https://himalayas.app/companies/{company}/jobs/{slug}"
        if self.source == "workable":
            return f"https://jobs.workable.com/view/{self.id}"
        if self.source == "solides":
            return f"https://vagas.solides.com.br/vaga/{self.id}"
        if self.source == "infojobs":
            # The site reads only the id: any words open the same page.
            return f"https://www.infojobs.com.br/vaga-de-emprego__{self.id}.aspx"
        return f"https://www.linkedin.com/jobs/view/{self.id}/"


class JobDetails(BaseModel):
    """What the job page adds to the card. Read only to assess the job, never stored."""

    model_config = ConfigDict(frozen=True)

    description: str = Field(min_length=1, max_length=MAX_DESCRIPTION)
    seniority: str = Field(default="", max_length=MAX_TEXT)
    employment_type: str = Field(default="", max_length=MAX_TEXT)
    closed: bool = False
    external_apply: bool = False

    @field_validator("description", mode="before")
    @classmethod
    def _cut(cls, v: object) -> object:
        return " ".join(v.split())[:MAX_DESCRIPTION] if isinstance(v, str) else v

    @field_validator("seniority", "employment_type", mode="before")
    @classmethod
    def _single_line(cls, v: object) -> object:
        return " ".join(v.split())[:MAX_TEXT] if isinstance(v, str) else v


class PendingCause(StrEnum):
    """Why a job waits for the next run, as the log says it. The daily report has one line for each."""

    page_blocked = "Page blocked"
    page_unavailable = "Page unavailable"
    ai_quota = "AI quota"
    ai_key_refused = "AI key refused"
    ai_down = "AI down"  # no answer, a 5xx, or an error inside a 200
    ai_error = "AI error"  # any other refusal: a wrong model name, for one
    ai_unusable = "AI reply unusable"


Workplace = Literal["remote", "hybrid", "onsite", "unknown"]


class Evidence(BaseModel):
    """What the job asks next to what the resume shows for it, as the LLM copied them: the code checks both."""

    model_config = ConfigDict(frozen=True)

    job: str = Field(max_length=MAX_TEXT)
    resume: str = Field(max_length=MAX_TEXT)


class Assessment(BaseModel):
    """The LLM's verdict on one job. Its output is untrusted: bounded here like source data."""

    model_config = ConfigDict(frozen=True)

    score: int = Field(ge=0, le=100)
    workplace: Workplace
    reasons: str = Field(max_length=MAX_TEXT)
    gaps: tuple[str, ...] = Field(default=(), max_length=MAX_GAPS)
    english_above_resume: bool = False  # the job requires English above the resume's level
    level_above: str = ""  # the level of a role above every one the person looks for, as the job says it
    missing_registration: str = (
        ""  # a registration or licence the job requires and the resume lacks, as the job says it
    )
    language: str | None = None  # ISO 639-1 code of the posting's language; None when unreadable
    evidence: tuple[Evidence, ...] = ()

    @field_validator("reasons", mode="before")
    @classmethod
    def _single_line(cls, v: object) -> object:
        return clip(v, MAX_TEXT) if isinstance(v, str) else v

    @field_validator("missing_registration", "level_above", mode="before")
    @classmethod
    def _readable(cls, v: object) -> object:
        return clip(v, MAX_TEXT) if isinstance(v, str) else ""  # unreadable: it only limits nothing

    @field_validator("language", mode="before")
    @classmethod
    def _code(cls, v: object) -> object:
        # An unusable code must not throw the whole score away: the job only loses the translation.
        code = v.strip().lower() if isinstance(v, str) else ""
        return code if LANGUAGE.fullmatch(code) else None

    @field_validator("gaps", mode="before")
    @classmethod
    def _short_items(cls, v: object) -> object:
        if not isinstance(v, list):
            return v
        return tuple(clip(item, MAX_GAP) for item in v if isinstance(item, str) and item.strip())[:MAX_GAPS]

    @field_validator("evidence", mode="before")
    @classmethod
    def _readable_pairs(cls, v: object) -> object:
        # A broken pair must not throw the whole score away: it only proves nothing.
        pairs: list[Evidence] = []
        for item in v if isinstance(v, list) else []:
            try:
                pairs.append(Evidence.model_validate(item))
            except ValidationError:
                continue
        return tuple(pairs[:MAX_EVIDENCE])


class SentJob(BaseModel):
    """What the daily report lists about a job sent (BR-023)."""

    model_config = ConfigDict(frozen=True)

    title: str
    company: str
    source: Source
    score: int | None  # None: sent without one, which only a test does
    reasons: str


def clip(text: str, limit: int) -> str:
    """One line, cut at a word boundary with an ellipsis: the LLM does not always respect a length limit."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0].rstrip(",;:") + "…"
