import re
from functools import lru_cache
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, ValidationError, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.schemas.job import Source
from app.services.workplace import ANYWHERE, WorkplaceFilter, place_key, read_place

Channel = Literal["email", "whatsapp", "telegram"]

MAX_SEARCHES = 3
DEFAULT_SERVICE_NAME = "linkedin-api"
# A number with country and area code (5511999999999), or a WhatsApp JID (contact or group).
_WHATSAPP_TO = re.compile(r"^\d{10,15}$|^\d{10,15}@s\.whatsapp\.net$|^[\d-]+@g\.us$")
# A private chat (positive) or a group (negative). A public @channel name is refused: alerts go to the author only.
_TELEGRAM_CHAT_ID = re.compile(r"^-?\d{1,20}$")
_TELEGRAM_TOKEN = re.compile(r"^\d+:[\w-]+$")
# A sender as Resend takes it: "Name <address>". No line break, so nothing can be added to the headers.
_NAMED_SENDER = re.compile(r"^[^<>@\r\n]+<[^\s<>@]+@[^\s<>@]+>$")
# Plain http only where the traffic never leaves the machine or Railway's private network.
_PLAIN_HTTP_HOSTS = {"localhost", "127.0.0.1"}
_PRIVATE_HOST_SUFFIX = ".railway.internal"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_env: str = Field(default="development")
    log_level: str = Field(default="INFO")
    log_json: bool = Field(default=False)

    job_keywords: str = Field(...)
    job_location: str = Field(..., min_length=2)
    poll_interval_seconds: int = Field(default=1800, ge=60)
    state_file: str = Field(default="")
    # BR-001: which workplaces go out. States by code (SP,RJ), cities with their state (Santo André/SP);
    # BR is anywhere in Brazil; empty is never.
    # WORKPLACE_ONSITE_IN must be set, even if empty: on-site is the rule in some professions and unwanted in others.
    workplace_remote: bool = Field(default=True)
    workplace_hybrid_in: str = Field(default=ANYWHERE)
    workplace_onsite_in: str = Field(default="")
    # BR-025: which sources are read. On unless the variable says false.
    source_linkedin: bool = Field(default=True)
    source_gupy: bool = Field(default=True)
    source_remotar: bool = Field(default=True)
    source_himalayas: bool = Field(default=True)
    source_workable: bool = Field(default=True)
    source_solides: bool = Field(default=True)
    source_infojobs: bool = Field(default=True)

    resend_api_key: SecretStr = Field(default=SecretStr(""))
    email_to: str = Field(default="")
    email_from: str = Field(default="onboarding@resend.dev")

    evolution_api_url: str = Field(default="")
    evolution_api_key: SecretStr = Field(default=SecretStr(""))
    evolution_instance: str = Field(default="")
    whatsapp_to: str = Field(default="")

    telegram_bot_token: SecretStr = Field(default=SecretStr(""))
    telegram_chat_id: str = Field(default="")

    # Who runs the worker: gets the daily report (BR-023) and the source-down alerts (BR-020). Empty: no report,
    # and the alerts go by the channels of the jobs.
    admin_email_to: str = Field(default="")
    # Tells two workers apart, in the log, the alerts and the report. SERVICE_NAME works on any host; without it, the
    # name Railway fills in by itself.
    service_name: str = Field(
        default=DEFAULT_SERVICE_NAME, validation_alias=AliasChoices("service_name", "railway_service_name")
    )

    notify_primary: Channel = Field(default="whatsapp")

    llm_api_url: str = Field(default="https://api.groq.com/openai/v1")
    llm_api_key: SecretStr = Field(default=SecretStr(""))
    llm_model: str = Field(default="openai/gpt-oss-20b")
    llm_tailor_model: str = Field(default="openai/gpt-oss-120b")
    llm_fallback_api_url: str = Field(default="")
    llm_fallback_api_key: SecretStr = Field(default=SecretStr(""))
    llm_fallback_model: str = Field(default="")
    resume_file: str = Field(default="")
    resume_yaml: SecretStr = Field(default=SecretStr(""))

    @field_validator(
        "resend_api_key",
        "evolution_api_key",
        "llm_api_key",
        "llm_fallback_api_key",
        "telegram_bot_token",
        mode="before",
    )
    @classmethod
    def _strip_secret(cls, v: object) -> object:
        # Values pasted from a dashboard often carry a stray space or newline.
        return "".join(v.split()) if isinstance(v, str) else v

    @field_validator("service_name")
    @classmethod
    def _service(cls, v: str) -> str:
        return v.strip() or DEFAULT_SERVICE_NAME

    @field_validator("job_keywords")
    @classmethod
    def _keywords(cls, v: str) -> str:
        searches = [part.strip() for part in v.split(",") if part.strip()]
        if not 1 <= len(searches) <= MAX_SEARCHES:
            raise ValueError(f"must hold 1 to {MAX_SEARCHES} searches separated by commas")
        return ",".join(searches)

    @field_validator("workplace_hybrid_in", "workplace_onsite_in")
    @classmethod
    def _places(cls, v: str) -> str:
        places: dict[str, str] = {}
        unknown: list[str] = []
        for part in filter(None, map(str.strip, v.split(","))):
            place = read_place(part)
            if place is None:
                unknown.append(part)
            else:
                places.setdefault(place_key(place), place)
        if unknown:
            raise ValueError(
                f"must be state codes (SP,RJ), cities with their state (Santo André/SP,São Paulo/SP) or {ANYWHERE}; "
                f"unknown: {', '.join(unknown)}"
            )
        return ",".join(places.values())

    @field_validator("email_to", "email_from", "admin_email_to")
    @classmethod
    def _email(cls, v: str, info: ValidationInfo) -> str:
        v = v.strip()
        if info.field_name == "email_from" and _NAMED_SENDER.match(v):
            return v
        if v and ("@" not in v or " " in v):
            raise ValueError("must be an email address")
        return v

    @field_validator("evolution_api_url", "llm_api_url", "llm_fallback_api_url")
    @classmethod
    def _service_url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not v:
            return v
        parts = urlsplit(v)
        host = parts.hostname or ""
        private = host in _PLAIN_HTTP_HOSTS or host.endswith(_PRIVATE_HOST_SUFFIX)
        if parts.scheme != "https" and not (parts.scheme == "http" and private):
            raise ValueError("must start with https:// (http only for localhost or *.railway.internal)")
        return v

    @field_validator("whatsapp_to")
    @classmethod
    def _whatsapp_to(cls, v: str) -> str:
        v = v.strip()
        if "@" not in v:
            # A number pasted as "+55 (11) 99999-9999" keeps only its digits.
            v = "".join(ch for ch in v if ch.isdigit())
        if v and not _WHATSAPP_TO.match(v):
            raise ValueError("must be a number with country and area code (5511999999999) or a group id (...@g.us)")
        return v

    @field_validator("telegram_bot_token")
    @classmethod
    def _telegram_token(cls, v: SecretStr) -> SecretStr:
        if v.get_secret_value() and not _TELEGRAM_TOKEN.match(v.get_secret_value()):
            raise ValueError("must be the token from @BotFather (digits, a colon, then letters)")
        return v

    @field_validator("telegram_chat_id")
    @classmethod
    def _telegram_chat_id(cls, v: str) -> str:
        v = v.strip()
        if v and not _TELEGRAM_CHAT_ID.match(v):
            raise ValueError("must be the numeric chat id (message.chat.id from getUpdates), not a @name")
        return v

    @model_validator(mode="after")
    def _channels_complete(self) -> Self:
        required = {
            # ADMIN_EMAIL_TO needs the key too, and with it the key may come without EMAIL_TO.
            "email": {
                "RESEND_API_KEY": self.resend_api_key.get_secret_value(),
                "EMAIL_TO": self.email_to or self.admin_email_to,
            },
            "whatsapp": {
                "EVOLUTION_API_URL": self.evolution_api_url,
                "EVOLUTION_API_KEY": self.evolution_api_key.get_secret_value(),
                "EVOLUTION_INSTANCE": self.evolution_instance,
                "WHATSAPP_TO": self.whatsapp_to,
            },
            "telegram": {
                "TELEGRAM_BOT_TOKEN": self.telegram_bot_token.get_secret_value(),
                "TELEGRAM_CHAT_ID": self.telegram_chat_id,
            },
        }
        if "workplace_onsite_in" not in self.model_fields_set:
            raise ValueError(
                "WORKPLACE_ONSITE_IN is missing: set the states or cities where an on-site job is wanted "
                "(SP,RJ or Santo André/SP), BR for anywhere in Brazil, or leave it empty "
                "(WORKPLACE_ONSITE_IN=) for never"
            )
        if not (self.workplace_remote or self.workplace_hybrid_in or self.workplace_onsite_in):
            raise ValueError("no workplace is wanted: set WORKPLACE_REMOTE, WORKPLACE_HYBRID_IN or WORKPLACE_ONSITE_IN")
        if not self.sources:
            raise ValueError(
                "no source is on: set SOURCE_LINKEDIN, SOURCE_GUPY, SOURCE_REMOTAR, SOURCE_HIMALAYAS, "
                "SOURCE_WORKABLE, SOURCE_SOLIDES or SOURCE_INFOJOBS to true"
            )
        resume_sources = sum(map(bool, (self.resume_file, self.resume_yaml.get_secret_value())))
        if resume_sources > 1:
            raise ValueError("set RESUME_FILE or RESUME_YAML, not both")
        # Only a job scored MIN_SCORE or more goes out: without the score there is nothing to send.
        if not (self.llm_api_key.get_secret_value() and resume_sources):
            raise ValueError("the job score needs LLM_API_KEY and a resume (RESUME_FILE or RESUME_YAML)")
        fallback = {
            "LLM_FALLBACK_API_URL": self.llm_fallback_api_url,
            "LLM_FALLBACK_API_KEY": self.llm_fallback_api_key.get_secret_value(),
            "LLM_FALLBACK_MODEL": self.llm_fallback_model.strip(),
        }
        missing = [name for name, value in fallback.items() if not value]
        if missing and len(missing) < len(fallback):
            raise ValueError(f"the LLM fallback is incomplete, missing: {', '.join(missing)}")
        for channel, fields in required.items():
            missing = [name for name, value in fields.items() if not value]
            if missing and len(missing) < len(fields):
                raise ValueError(f"the {channel} channel is incomplete, missing: {', '.join(missing)}")
        if not self.channels:
            raise ValueError(
                "configure at least one channel: RESEND_API_KEY + EMAIL_TO, or "
                "EVOLUTION_API_URL + EVOLUTION_API_KEY + EVOLUTION_INSTANCE + WHATSAPP_TO, or "
                "TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID"
            )
        return self

    @property
    def searches(self) -> list[str]:
        return self.job_keywords.split(",")

    @property
    def sources(self) -> list[Source]:
        """The sources that are read (BR-025)."""
        switches: dict[Source, bool] = {
            "linkedin": self.source_linkedin,
            "gupy": self.source_gupy,
            "remotar": self.source_remotar,
            "himalayas": self.source_himalayas,
            "workable": self.source_workable,
            "solides": self.source_solides,
            "infojobs": self.source_infojobs,
        }
        return [name for name, on in switches.items() if on]

    @property
    def channels(self) -> list[Channel]:
        """Configured channels, the primary first."""
        configured: list[Channel] = []
        if self.resend_api_key.get_secret_value() and self.email_to:
            configured.append("email")
        if self.evolution_api_url and self.evolution_api_key.get_secret_value() and self.whatsapp_to:
            configured.append("whatsapp")
        if self.telegram_bot_token.get_secret_value() and self.telegram_chat_id:
            configured.append("telegram")
        return sorted(configured, key=lambda name: name != self.notify_primary)

    @property
    def workplaces(self) -> WorkplaceFilter:
        return WorkplaceFilter(
            remote=self.workplace_remote,
            hybrid_in=frozenset(filter(None, self.workplace_hybrid_in.split(","))),
            onsite_in=frozenset(filter(None, self.workplace_onsite_in.split(","))),
        )

    @property
    def llm_fallback_enabled(self) -> bool:
        key = self.llm_fallback_api_key.get_secret_value()
        return bool(self.llm_fallback_api_url and key and self.llm_fallback_model.strip())

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"


@lru_cache
def get_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as e:
        # Raised without the original traceback, which would echo values read from the environment.
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']).upper()}: {err['msg']}" if err["loc"] else err["msg"]
            for err in e.errors()
        )
        raise RuntimeError(f"Invalid or missing configuration: {problems}. See .env.example.") from None
