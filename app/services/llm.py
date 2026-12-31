import logging
from collections.abc import Mapping
from typing import Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from app.config.settings import Settings
from app.errors import RetryableError, UnusableReplyError
from app.schemas.job import PendingCause
from app.utils.circuit_breaker import CircuitBreaker
from app.utils.mask import redact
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
        (down, quota used up, refused); UnusableReplyError when one answered, but not with that JSON."""
        ...


def _is_invalid_json(response: httpx.Response) -> bool:
    if response.status_code != 400:
        return False
    try:
        error = response.json()["error"]
        code, text = error.get("code"), str(error.get("message")).lower()
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
    return code == _INVALID_JSON_CODE or any(known in text for known in _INVALID_JSON_TEXTS)


def _message(response: httpx.Response) -> dict[str, object] | None:
    """The model's message in a 200. None: the provider failed, which can come inside a 200 (OpenRouter sends an
    `error` with no choices, or in the choice next to a text cut in the middle)."""
    try:
        choice = response.json()["choices"][0]
        message, failed = choice["message"], choice.get("error") or choice.get("finish_reason") == "error"
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None
    return message if isinstance(message, dict) and not failed else None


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
        response = await self._answer(system, user, response_format)
        if response is not None and _is_invalid_json(response):
            response = await self._answer(system, user, response_format)  # one bad sample: ask once more
        if response is None:
            return None
        if _is_invalid_json(response):
            self._breaker.record_success()
            raise self._unusable("invalid JSON (status 400)")  # never the body: it can carry resume text
        message = _message(response)
        if message is None:
            self.failure = PendingCause.ai_error
            self._breaker.record_failure()
            logger.warning("LLM %s unavailable: provider error inside a 200", self.model)
            return None
        self._breaker.record_success()
        content = message.get("content")
        if not isinstance(content, str):
            raise self._unusable("no text")
        try:
            return schema.model_validate_json(content)
        except ValidationError as e:
            raise self._unusable(f"{e.error_count()} error(s) in {schema.__name__}") from None

    def _unusable(self, reason: str) -> UnusableReplyError:
        logger.warning("LLM %s reply unusable: %s", self.model, reason)
        return UnusableReplyError(reason)

    async def _answer(self, system: str, user: str, response_format: Mapping[str, object]) -> httpx.Response | None:
        """The provider's answer (a 200, or the 400 of an invalid JSON). None: down, quota used up or refused."""
        try:
            response = await retrying(
                lambda: self._post(system, user, response_format),
                attempts=_ATTEMPTS,
                base_delay=self._retry_base_delay,
                max_delay=_MINUTE_WINDOW_SECONDS,
            )
        except RetryableError as e:
            self._breaker.record_failure()
            logger.warning("LLM %s unavailable: %s", self.model, e)
            return None
        if response.status_code == 429:
            # Quota used up for longer than a retry can wait: stop asking until the window passes.
            retry_after = parse_retry_after(response.headers.get("retry-after"))
            self._breaker.trip(retry_after)
            logger.warning("LLM %s quota used up (retry after %ss)", self.model, retry_after)
            return None
        if response.is_error and not _is_invalid_json(response):
            # 4xx: wrong key, model or request. Configuration, so it would fail for every job.
            self.failure = PendingCause.ai_error
            self._breaker.record_failure()
            logger.error("LLM %s refused: status %d: %s", self.model, response.status_code, redact(response.text[:300]))
            return None
        return response

    async def _post(self, system: str, user: str, response_format: Mapping[str, object]) -> httpx.Response:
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
            self.failure = PendingCause.ai_error
            raise RetryableError(f"network error: {type(e).__name__}") from e
        if response.status_code == 429 or response.status_code >= 500:
            self.failure = PendingCause.ai_quota if response.status_code == 429 else PendingCause.ai_error
            retry_after = parse_retry_after(response.headers.get("retry-after"))
            if response.status_code == 429 and retry_after is not None and retry_after > _MINUTE_WINDOW_SECONDS:
                return response  # a quota window, not a blip: complete() opens the breaker instead
            raise RetryableError(f"status {response.status_code}", retry_after)
        return response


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
        except UnusableReplyError:
            reply, primary_answered = None, True
        if reply is not None:
            return reply
        if not primary_answered:
            self.failure = self._primary.failure
        try:
            reply = await self._fallback.complete(system, user, response_format, schema)
        except UnusableReplyError:
            if primary_answered:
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
