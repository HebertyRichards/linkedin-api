import asyncio
import contextlib
import logging
import signal
import sys
from datetime import timedelta
from pathlib import Path

from app.channels.factory import build_channels
from app.channels.telegram import TelegramInbox
from app.config.logging_config import setup_logging
from app.config.settings import Settings, get_settings
from app.schemas.resume import Profile, Resume
from app.services.ai import build_ai
from app.services.cities import UnknownCityError, check_cities
from app.services.commands import Commands
from app.services.daily_report import build_report
from app.services.dispatcher import Dispatcher
from app.services.profile import load_profile
from app.services.watcher import DIGEST_EVERY, Watcher, stall_after
from app.sources.base import JobSource
from app.sources.factory import build_sources
from app.state.seen_store import SeenStore
from app.utils.http_client import build_http_client
from app.utils.mask import mask_email
from app.utils.watchdog import Watchdog

logger = logging.getLogger("app")


def _stop_on_signals(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        # Windows' event loop has no signal handlers; Ctrl+C still cancels asyncio.run there.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)


def log_start(settings: Settings, sources: list[JobSource], resume: Resume) -> None:
    logger.info(
        "Watching %d search(es) on %s in '%s' every ~%ds, 7-day digest at boot and every %dh; "
        "workplaces: %s; sought levels: %s; channels: %s; state: %s; score: %s; admin email: %s",
        len(settings.searches),
        ", ".join(source.name for source in sources),
        settings.job_location,
        settings.poll_interval_seconds,
        DIGEST_EVERY // timedelta(hours=1),
        settings.workplaces,
        ", ".join(resume.perfil_busca.niveis) or "any",
        " -> ".join(settings.channels),
        "file" if settings.state_file else "memory only",
        f"{settings.llm_model} (resume: {settings.llm_tailor_model})"
        + (f", fallback {settings.llm_fallback_model}" if settings.llm_fallback_enabled else ""),
        mask_email(settings.admin_email_to) if settings.admin_email_to else "off",
    )
    if resume.empty_sections:
        logger.info(
            "The resume has no %s: left out of what is sent. If it should have, check the name of the section",
            ", ".join(resume.empty_sections),
        )
    if resume.perfil_busca.wants_onsite and not settings.workplace_onsite_in:
        logger.warning(
            "The resume asks for on-site jobs, but WORKPLACE_ONSITE_IN is empty: every on-site job is dropped and "
            "marked as seen. Set it to the wanted states or cities, such as WORKPLACE_ONSITE_IN=SP"
        )


async def run(settings: Settings, profile: Profile) -> None:
    stop = asyncio.Event()
    _stop_on_signals(stop)

    # One client for the whole process: a new one per call would redo DNS + TCP + TLS every time.
    async with build_http_client() as client:
        report = build_report(settings, client)  # before the state is read: a broken file is a failure to report
        await check_cities(client, settings.workplaces)
        store = SeenStore(Path(settings.state_file) if settings.state_file else None)
        store.load()
        sources, gupy = build_sources(client, settings.sources)
        assessor, tailor = build_ai(client, settings, profile, gupy.find_same if gupy else None)
        watchdog = Watchdog(stall_after(settings.poll_interval_seconds))
        watcher = Watcher(
            sources=sources,
            dispatcher=Dispatcher(
                build_channels(settings, client), copy="email", stats=report.stats if report else None
            ),
            alerts=Dispatcher([report.notifier]) if report else None,
            service=settings.service_name,
            store=store,
            searches=settings.searches,
            location=settings.job_location,
            interval_seconds=settings.poll_interval_seconds,
            assessor=assessor,
            tailor=tailor,
            workplaces=settings.workplaces,
            heartbeat=watchdog.beat,
        )
        log_start(settings, sources, profile.resume)
        watchdog.start()
        side_tasks: list[asyncio.Task[None]] = []
        if "telegram" in settings.channels:
            side_tasks.append(asyncio.create_task(Commands(TelegramInbox(client, settings), watcher).run()))
        if report:
            side_tasks.append(asyncio.create_task(report.run()))
        try:
            await watcher.run(stop)
        finally:
            for task in side_tasks:
                task.cancel()
            await asyncio.gather(*side_tasks, return_exceptions=True)
            watchdog.stop()
            # SIGTERM lets the cycle in flight finish; the state is written once more before leaving.
            await store.save()
            if report:
                await report.stats.save()
    logger.info("Stopped")


def main() -> None:
    try:
        settings = get_settings()
        setup_logging(
            settings.log_level, json_logs=settings.log_json or settings.is_production, service=settings.service_name
        )
        # Read before anything starts: a broken resume stops the boot instead of failing every job.
        profile = load_profile(settings)
    except RuntimeError as e:
        sys.exit(str(e))
    try:
        asyncio.run(run(settings, profile))
    except UnknownCityError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
