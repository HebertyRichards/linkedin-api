import httpx

from app.channels.base import Notifier
from app.channels.email import EmailNotifier
from app.channels.telegram import TelegramNotifier
from app.channels.whatsapp import WhatsAppNotifier
from app.config.settings import Settings


def build_channels(settings: Settings, client: httpx.AsyncClient) -> list[Notifier]:
    """The channels set in the environment, in the order they are tried."""
    notifiers = {"email": EmailNotifier, "whatsapp": WhatsAppNotifier, "telegram": TelegramNotifier}
    return [notifiers[name](client, settings) for name in settings.channels]
