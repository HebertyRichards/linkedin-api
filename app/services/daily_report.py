import asyncio
import hashlib
import logging
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx

from app.channels.base import Attachment, Message, Notifier
from app.channels.email import EmailNotifier
from app.config.settings import Channel, Settings
from app.errors import AppError
from app.schemas.job import Source
from app.services.messages import report_message
from app.services.report_pdf import render_report, summary_lines
from app.state.daily_stats import DailyStats, DayCounts, FailureCounter
from app.utils.mask import mask_email, mask_phone

logger = logging.getLogger(__name__)

# How late the report can go after midnight, and how much of the count a crash can lose.
_TICK_SECONDS = 60.0
_RETRY_AFTER = timedelta(hours=1)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class DailyReport:
    """Emails the PDF of each day that ended (BR-023). Its own task: a long cycle does not hold it, and a report
    that fails never touches the job alerts."""

    def __init__(
        self,
        stats: DailyStats,
        notifier: Notifier,
        *,
        service: str,
        destinations: Mapping[Channel, str],
        sources: Collection[Source],
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.stats = stats
        self.notifier = notifier
        self._service = service
        self._destinations = destinations
        self._sources = sources
        self._clock = clock
        self._retry_at: datetime | None = None

    async def run(self) -> None:
        """Until cancelled."""
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("Daily report failed")
            await asyncio.sleep(_TICK_SECONDS)

    async def tick(self) -> None:
        self.stats.today()  # a day without a single event is reported too
        now = self._clock()
        finished = self.stats.finished()
        if finished and (self._retry_at is None or now >= self._retry_at):
            self._retry_at = now + _RETRY_AFTER  # set first: a bug below must not repeat every minute
            for day, counts in finished:
                try:
                    await self.notifier.send(self.message(day, counts))
                except AppError as e:
                    if e.service != self.notifier.name:
                        raise
                    logger.error("Daily report not delivered: %s", e)
                    break
                self.stats.forget(day)
                logger.info("Daily report of %s sent", day)
            else:
                self._retry_at = None
        await self.stats.save()

    def message(self, day: date, counts: DayCounts) -> Message:
        pdf = render_report(day, counts, self._service, self._destinations, self._sources)
        failures = counts.errors + counts.warnings
        subject = (
            f"Relatório diário {day:%d/%m/%Y} ({self._service}): "
            f"{len(counts.jobs)} {'vaga enviada' if len(counts.jobs) == 1 else 'vagas enviadas'}, "
            f"{failures} {'falha' if failures == 1 else 'falhas'}"
        )
        return report_message(
            subject,
            summary_lines(counts),
            Attachment(f"relatorio-{day.isoformat()}.pdf", pdf),
            key=f"report-{hashlib.sha256(subject.encode() + pdf).hexdigest()[:32]}",
        )


def build_report(settings: Settings, client: httpx.AsyncClient) -> DailyReport | None:
    """The daily report (BR-023), counting from now on. None without ADMIN_EMAIL_TO: nothing is counted nor written."""
    if not settings.admin_email_to:
        return None
    path = Path(settings.state_file).with_name("daily-report.json") if settings.state_file else None
    stats = DailyStats(path, clock=_utc_now)
    app_logger = logging.getLogger("app")
    app_logger.addHandler(FailureCounter(stats))
    if app_logger.getEffectiveLevel() > logging.WARNING:
        app_logger.setLevel(logging.WARNING)  # LOG_LEVEL=ERROR hides the warnings from the output, not from the count
    stats.start()
    addresses: dict[Channel, str] = {
        "email": mask_email(settings.email_to),
        "whatsapp": mask_phone(settings.whatsapp_to),
        "telegram": "",  # a chat id says nothing to who reads the report
    }
    return DailyReport(
        stats,
        EmailNotifier(client, settings, recipient=settings.admin_email_to),
        service=settings.service_name,
        destinations={name: addresses[name] for name in settings.channels},
        sources=settings.sources,
    )
