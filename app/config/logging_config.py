import json
import logging
import sys
from datetime import UTC, datetime


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "service": self._service,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False)


def setup_logging(level: str, json_logs: bool, service: str) -> None:
    """`service` goes in every line: two workers may share one log. It is added here, and not in
    the messages, because the daily report groups the failures by their text."""
    # stdout: Railway shows every stderr line as an error, whatever its level.
    handler = logging.StreamHandler(sys.stdout)
    if json_logs:
        handler.setFormatter(JsonFormatter(service))
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s [%(levelname)s] %(service)s %(name)s: %(message)s",
                defaults={"service": service},
            )
        )
    handler.setLevel(level)  # the daily report may lower a logger's own level; what is printed stays the same
    logging.basicConfig(level=level, handlers=[handler], force=True)
    # httpx logs every request URL at INFO.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
