import logging
import time
from collections import deque

import httpx

from app.channels.base import MAX_WAIT_SECONDS, Message, asks_long_wait, unanswered
from app.config.settings import Channel, Settings
from app.errors import AppError, ErrorKind, Remedy, from_status
from app.utils.circuit_breaker import CircuitBreaker
from app.utils.mask import mask_phone
from app.utils.retry import parse_retry_after, retrying

logger = logging.getLogger(__name__)

_TIMEOUT_SECONDS = 15.0
_ATTEMPTS = 3
# Messages the bot starts are what gets a Baileys number banned; a burst looks like bulk sending.
HOURLY_CAP = 6


class WhatsAppNotifier:
    """Sends through the Evolution API, only ever to WHATSAPP_TO."""

    name: Channel = "whatsapp"

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
        *,
        retry_base_delay: float = 1.0,
        hourly_cap: int = HOURLY_CAP,
    ) -> None:
        self._client = client
        self._base_url = settings.evolution_api_url
        self._instance = settings.evolution_instance
        self._api_key = settings.evolution_api_key
        self._recipient = settings.whatsapp_to
        self._retry_base_delay = retry_base_delay
        self._hourly_cap = hourly_cap
        self._sent_at: deque[float] = deque()
        self._breaker = CircuitBreaker(failure_threshold=5, recovery_timeout=30.0, name="evolution")

    async def send(self, message: Message) -> None:
        if not self._within_hourly_cap():
            raise AppError("whatsapp", ErrorKind.hourly_cap, f"{self._hourly_cap} messages sent")
        if not self._breaker.allow():
            raise AppError("whatsapp", ErrorKind.circuit_open)
        try:
            state = await self._connection_state()
            if state != "open":
                raise AppError("whatsapp", ErrorKind.not_connected, f"state {state}")
            await self._call(
                "POST", "message/sendText", {"number": self._recipient, "text": message.text, "linkPreview": False}
            )
        except AppError as e:
            if e.remedy is Remedy.fix or e.kind is ErrorKind.not_connected or asks_long_wait(e):
                self._breaker.record_success()  # Evolution answered: none of these is an outage
            else:
                self._breaker.record_failure()
            raise

        self._breaker.record_success()
        self._sent_at.append(time.monotonic())
        logger.info("WhatsApp accepted for %s", mask_phone(self._recipient))

    def _within_hourly_cap(self) -> bool:
        hour_ago = time.monotonic() - 3600
        while self._sent_at and self._sent_at[0] < hour_ago:
            self._sent_at.popleft()
        return len(self._sent_at) < self._hourly_cap

    async def _connection_state(self) -> str:
        response = await self._call("GET", "instance/connectionState")
        try:
            state = response.json()["instance"]["state"]
        except (ValueError, KeyError, TypeError):
            return "unknown"
        return state if isinstance(state, str) else "unknown"

    async def _call(self, method: str, path: str, body: dict[str, object] | None = None) -> httpx.Response:
        return await retrying(
            lambda: self._request(method, path, body),
            attempts=_ATTEMPTS,
            base_delay=self._retry_base_delay,
            max_wait=MAX_WAIT_SECONDS,
        )

    async def _request(self, method: str, path: str, body: dict[str, object] | None) -> httpx.Response:
        try:
            response = await self._client.request(
                method,
                f"{self._base_url}/{path}/{self._instance}",
                headers={"apikey": self._api_key.get_secret_value()},
                json=body,
                timeout=_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as e:
            raise unanswered("whatsapp", path, e) from e
        if response.is_error:
            wait = parse_retry_after(response.headers.get("retry-after"))
            raise from_status("whatsapp", response.status_code, f"{path}: {response.text[:300]}", retry_after=wait)
        return response
