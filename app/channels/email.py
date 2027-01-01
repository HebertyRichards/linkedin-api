import base64
import logging

import httpx

from app.channels.base import Message
from app.config.settings import Channel, Settings
from app.errors import AppError, ErrorKind, Remedy, from_status
from app.utils.circuit_breaker import CircuitBreaker
from app.utils.mask import mask_email
from app.utils.retry import parse_retry_after, retrying

logger = logging.getLogger(__name__)

# HTTP API instead of SMTP: Railway's egress drops ports 465 and 587 on the current plan.
_ENDPOINT = "https://api.resend.com/emails"
_TIMEOUT_SECONDS = 10.0
_ATTEMPTS = 3


def _provider_message(response: httpx.Response) -> str:
    # The body is the only place where Resend says why (unverified domain, sender, key permission).
    try:
        message = response.json().get("message")
    except (ValueError, AttributeError):  # not JSON, or JSON that is not an object
        message = None
    return str(message) if message else response.text[:300]


def _attachments(message: Message) -> dict[str, list[dict[str, str]]]:
    # Only when there is one: a message without files keeps the payload it always had.
    if not message.attachments:
        return {}
    files = [{"filename": a.filename, "content": base64.b64encode(a.content).decode()} for a in message.attachments]
    return {"attachments": files}


class EmailNotifier:
    """Sends through the Resend HTTP API."""

    name: Channel = "email"

    def __init__(
        self, client: httpx.AsyncClient, settings: Settings, *, recipient: str = "", retry_base_delay: float = 1.0
    ) -> None:
        self._client = client
        self._api_key = settings.resend_api_key
        self._sender = settings.email_from
        self._recipient = recipient or settings.email_to  # the daily report has its own
        self._retry_base_delay = retry_base_delay
        self._breaker = CircuitBreaker(failure_threshold=5, recovery_timeout=60.0, name="resend")

    async def send(self, message: Message) -> None:
        if not self._breaker.allow():
            raise AppError("email", ErrorKind.circuit_open)
        try:
            await retrying(lambda: self._post(message), attempts=_ATTEMPTS, base_delay=self._retry_base_delay)
        except AppError as e:
            if e.remedy is Remedy.fix:
                self._breaker.record_success()  # Resend answered: a refusal is not an outage
            else:
                self._breaker.record_failure()
            raise

        self._breaker.record_success()
        logger.info("Email accepted for %s", mask_email(self._recipient))

    async def _post(self, message: Message) -> None:
        try:
            response = await self._client.post(
                _ENDPOINT,
                headers={
                    "Authorization": f"Bearer {self._api_key.get_secret_value()}",
                    "Idempotency-Key": message.idempotency_key,
                },
                json={
                    "from": self._sender,
                    "to": [self._recipient],
                    "subject": message.subject,
                    "html": message.html,
                    "text": message.text,
                    **_attachments(message),
                },
                timeout=_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as e:
            # Safe to repeat: the idempotency key makes Resend answer a repeat with the first email.
            raise AppError("email", ErrorKind.network, type(e).__name__) from e
        if response.is_error:
            wait = parse_retry_after(response.headers.get("retry-after"))
            raise from_status("email", response.status_code, _provider_message(response), retry_after=wait)
