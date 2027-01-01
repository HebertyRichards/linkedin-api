import logging
import re
from collections.abc import Mapping
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from app.config.settings import Settings
from app.errors import AppError, ErrorKind, Remedy, from_status
from app.schemas.job import PendingCause
from app.utils.circuit_breaker import CircuitBreaker
from app.utils.retry import parse_retry_after, retrying

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 60.0
_ATTEMPTS = 4
# Groq's token-per-minute window answers 429 with a Retry-After of up to ~60 s (observed: 1 to 59 s with an
# 8,000 tokens/min limit, i.e. 2-3 jobs a minute). That is waited out; only a longer one is the daily quota.
_MINUTE_WINDOW_SECONDS = 60.0
_GEMINI_HOST = "generativelanguage.googleapis.com"  # its OpenAI-compatible endpoint
# Groq's 400 when the model's own output broke the strict schema or was cut at the token limit. The code is not in
# its docs, so the two texts seen in production count too.
_INVALID_JSON_CODE = "json_validate_failed"
_INVALID_JSON_TEXTS = (
    "generated json does not match the expected schema",
    "max completion tokens reached before generating a valid document",
)


# Gemini refuses a wrong key with a 400 whose only clue is the text ("Please pass a valid API key"); Groq, with a 401.
_KEY_TEXT = "api key"
# The short name of an error ("model_not_found"). Any other text of the provider stays out of the log: it can carry
# resume text.
_ERROR_NAME = re.compile(r"\w{1,60}", re.ASCII)
_CAUSES = {
    ErrorKind.unauthorized: PendingCause.ai_key_refused,
    ErrorKind.rate_limited: PendingCause.ai_quota,
    ErrorKind.network: PendingCause.ai_down,
    ErrorKind.server_error: PendingCause.ai_down,
    ErrorKind.unusable_reply: PendingCause.ai_unusable,
}


class ChatModel(Protocol):
    """What the assessor and the tailor need from an LLM."""

    model: str
    failure: PendingCause  # why the last `complete` without an answer had none; it means nothing before one

    def available(self) -> bool:
        """False while every model is known to be down (open breaker): asking now would give None."""
        ...

    async def complete[Reply: BaseModel](
        self, system: str, user: str, response_format: Mapping[str, object], schema: type[Reply]
    ) -> Reply | None:
        """The reply, read as `schema` (the same shape as `response_format`). None when no model could answer now
        (down, quota used up, refused). Raises AppError, always `llm.unusable_reply`, when one answered, but not with
        that JSON."""
        ...


def _error(response: httpx.Response) -> dict[str, object]:
    """The `error` of a refused call, which Gemini sends inside a list. Empty: another shape."""
    try:
        data: object = response.json()
    except ValueError:
        return {}
    if isinstance(data, list) and data:
        data = data[0]
    error = data.get("error") if isinstance(data, dict) else None
    return error if isinstance(error, dict) else {}


def _is_invalid_json(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    error = _error(response)
    text = str(error.get("message")).lower()
    return error.get("code") == _INVALID_JSON_CODE or any(known in text for known in _INVALID_JSON_TEXTS)


def _refused(response: httpx.Response) -> AppError:
    error = _error(response)
    names = (error.get("code"), error.get("status"))  # Groq's place for it, and Gemini's
    detail = next((name for name in names if isinstance(name, str) and _ERROR_NAME.fullmatch(name)), "")
    if response.status_code == 400 and _KEY_TEXT in str(error.get("message")).lower():
        return AppError("llm", ErrorKind.unauthorized, detail, status=400)
    retry_after = parse_retry_after(response.headers.get("retry-after"))
    return from_status("llm", response.status_code, detail, retry_after=retry_after)


def _message(response: httpx.Response) -> dict[str, object]:
    """The model's message in a 200. Raises AppError when the provider failed, which can come inside a 200 (OpenRouter
    sends an `error` with no choices, or in the choice next to a text cut in the middle)."""
    try:
        choice = response.json()["choices"][0]
        message, failed = choice["message"], choice.get("error") or choice.get("finish_reason") == "error"
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        message, failed = None, True
    if failed or not isinstance(message, dict):
        raise AppError("llm", ErrorKind.server_error, "provider error in the answer", status=response.status_code)
    return message


def _read[Reply: BaseModel](response: httpx.Response, schema: type[Reply]) -> Reply:
    def unusable(reason: str) -> AppError:
        # Never the reply nor the body: they can carry resume text.
        return AppError("llm", ErrorKind.unusable_reply, reason, status=response.status_code)

    if _is_invalid_json(response):
        raise unusable("invalid JSON")
    content = _message(response).get("content")
    if not isinstance(content, str):
        raise unusable("no text")
    try:
        return schema.model_validate_json(content)
    except ValidationError as e:
        raise unusable(f"{e.error_count()} error(s) in {schema.__name__}") from None


class ChatClient:
    """One model behind an OpenAI-compatible chat API (Gemini or Groq), with its own breaker and retries.

    Both limit each model separately, so each model gets its own client.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        url: str,
        api_key: SecretStr,
        model: str,
        retry_base_delay: float = 1.0,
    ) -> None:
        self._client = client
        self._endpoint = f"{url}/chat/completions"
        self._api_key = api_key
        # Groq accepts reasoning_effort only on gpt-oss; Gemini on every model, and from Gemini 3 thinking cannot
        # be turned off. Another provider may refuse the unknown field.
        host = urlsplit(url).hostname
        self._low_effort = host == _GEMINI_HOST or ("gpt-oss" in model and host == "api.groq.com")
        self.model = model
        self.failure: PendingCause = PendingCause.ai_error
        self._retry_base_delay = retry_base_delay
        self._breaker = CircuitBreaker(
            failure_threshold=3, recovery_timeout=60.0, max_recovery_timeout=3600.0, name=f"llm {model}"
        )

    def available(self) -> bool:
        return self._breaker.available()

    async def complete[Reply: BaseModel](
        self, system: str, user: str, response_format: Mapping[str, object], schema: type[Reply]
    ) -> Reply | None:
        """See ChatModel. Only the model's own bad reply is unusable, and it never counts in the breaker: the
        provider is up. Everything else (network, quota, refusal, an error inside a 200) is None."""
        if not self._breaker.allow():
            return None
        try:
            response = await self._answer(system, user, response_format)
            if _is_invalid_json(response):
                response = await self._answer(system, user, response_format)  # one bad sample: ask once more
            reply = _read(response, schema)
        except AppError as e:
            self.failure = _CAUSES.get(e.kind, PendingCause.ai_error)
            if e.kind is ErrorKind.unusable_reply:
                self._breaker.record_success()
                logger.warning("LLM %s reply unusable: %s", self.model, e)
                raise
            if e.retry_after is not None and e.retry_after > _MINUTE_WINDOW_SECONDS:
                self._breaker.trip(e.retry_after)  # the daily quota: stop asking until the window passes
            else:
                self._breaker.record_failure()
            # A refusal (key, model, request) is configuration: it would fail for every job.
            level = logging.ERROR if e.remedy is Remedy.fix else logging.WARNING
            logger.log(level, "LLM %s unavailable: %s", self.model, e)
            return None
        self._breaker.record_success()
        return reply

    async def _answer(self, system: str, user: str, response_format: Mapping[str, object]) -> httpx.Response:
        return await retrying(
            lambda: self._post(system, user, response_format),
            attempts=_ATTEMPTS,
            base_delay=self._retry_base_delay,
            max_delay=_MINUTE_WINDOW_SECONDS,
            max_wait=_MINUTE_WINDOW_SECONDS,
        )

    async def _post(self, system: str, user: str, response_format: Mapping[str, object]) -> httpx.Response:
        """A 200, or the 400 of an invalid JSON. Raises AppError for any other answer."""
        body: dict[str, object] = {
            "model": self.model,
            "temperature": 0,
            "response_format": response_format,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        }
        if self._low_effort:
            body["reasoning_effort"] = "low"  # keeps reasoning tokens off the free quota
        try:
            response = await self._client.post(
                self._endpoint,
                headers={"Authorization": f"Bearer {self._api_key.get_secret_value()}"},
                json=body,
                timeout=_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as e:
            raise AppError("llm", ErrorKind.network, type(e).__name__) from e
        if response.is_success or _is_invalid_json(response):
            return response
        raise _refused(response)


class FallbackChat:
    """The primary model first; the fallback when it gives nothing (down, quota used up, refused, unusable
    reply), so a job still gets its score when the primary provider's quota runs out."""

    def __init__(self, primary: ChatModel, fallback: ChatModel) -> None:
        self._primary = primary
        self._fallback = fallback
        self.model = primary.model
        self.failure: PendingCause = primary.failure

    def available(self) -> bool:
        return self._primary.available() or self._fallback.available()

    async def complete[Reply: BaseModel](
        self, system: str, user: str, response_format: Mapping[str, object], schema: type[Reply]
    ) -> Reply | None:
        """See ChatModel. Unusable only when both models answered with invalid JSON: with either of them down, a
        later try may still get a good reply."""
        primary_answered = False
        try:
            reply = await self._primary.complete(system, user, response_format, schema)
        except AppError as e:
            if e.kind is not ErrorKind.unusable_reply:
                raise
            reply, primary_answered = None, True
        if reply is not None:
            return reply
        self.failure = self._primary.failure
        try:
            reply = await self._fallback.complete(system, user, response_format, schema)
        except AppError as e:
            if e.kind is not ErrorKind.unusable_reply or primary_answered:
                raise
            return None
        if reply is None and primary_answered:
            self.failure = self._fallback.failure
        if reply is not None:
            logger.info("LLM %s gave no usable answer: %s answered instead", self._primary.model, self._fallback.model)
        return reply


def build_chats(
    client: httpx.AsyncClient, settings: Settings, *, retry_base_delay: float = 1.0
) -> tuple[ChatModel, ChatModel]:
    """The chats of the score and of the tailored resume, each backed by the fallback provider when set.

    One client per primary model (the quota is counted per model). The fallback is one client shared by
    both, so its breaker sees the whole load on that provider."""

    def chat(url: str, api_key: SecretStr, model: str) -> ChatClient:
        return ChatClient(client, url=url, api_key=api_key, model=model, retry_base_delay=retry_base_delay)

    score = chat(settings.llm_api_url, settings.llm_api_key, settings.llm_model)
    tailor = chat(settings.llm_api_url, settings.llm_api_key, settings.llm_tailor_model)
    if not settings.llm_fallback_enabled:
        return score, tailor
    fallback = chat(settings.llm_fallback_api_url, settings.llm_fallback_api_key, settings.llm_fallback_model)
    return FallbackChat(score, fallback), FallbackChat(tailor, fallback)
