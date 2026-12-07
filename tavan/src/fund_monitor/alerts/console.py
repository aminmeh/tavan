"""Console notifier: writes alerts to the logger."""
from __future__ import annotations

from fund_monitor.alerts.base import Notifier
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)


class ConsoleNotifier(Notifier):
    """Logs each alert message at INFO level."""

    name = "console"

    def send(self, message: str) -> bool:
        logger.info("ALERT\n%s", message)
        return True
