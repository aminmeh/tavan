"""Central logging configuration. No bare prints anywhere in the package.

Everything goes to stdout (so ``docker compose logs`` shows it) and, when a log
file is configured (``LOG_FILE`` in ``.env``), to a size-rotated file as well.
Web-server logs (uvicorn errors and every HTTP request) use the same handlers.
"""
from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

_CONFIGURED = False
_HANDLERS: list[logging.Handler] = []

FORMAT = "%(asctime)s | %(levelname)-7s | %(name)s | %(message)s"
DATEFMT = "%Y-%m-%d %H:%M:%S"


def setup_logging(level: str = "INFO", log_file: str | None = None) -> None:
    """Configure the root ``fund_monitor`` logger once.

    Args:
        level: Logging level name (e.g. ``INFO``, ``DEBUG``).
        log_file: Optional path to also write logs to a rotating file
            (10 MB x 5 files).
    """
    global _CONFIGURED
    logger = logging.getLogger("fund_monitor")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))

    if _CONFIGURED:
        return

    fmt = logging.Formatter(FORMAT, datefmt=DATEFMT)

    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    _HANDLERS.append(stream)

    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_file, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        file_handler.setFormatter(fmt)
        _HANDLERS.append(file_handler)

    for handler in _HANDLERS:
        logger.addHandler(handler)
    logger.propagate = False
    _CONFIGURED = True


def route_external_loggers(names: tuple[str, ...] = ("uvicorn", "uvicorn.error", "uvicorn.access",
                                                     "apscheduler")) -> None:
    """Send third-party loggers (web server, scheduler) to the same handlers."""
    for name in names:
        ext = logging.getLogger(name)
        ext.handlers = list(_HANDLERS)
        ext.propagate = False


def get_logger(name: str) -> logging.Logger:
    """Return a child logger under the ``fund_monitor`` namespace."""
    if name.startswith("fund_monitor"):
        return logging.getLogger(name)
    return logging.getLogger(f"fund_monitor.{name}")
