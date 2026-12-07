"""Notifier interface and a safe dispatch helper."""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable

logger = logging.getLogger("fund_monitor.alerts.base")


class Notifier(ABC):
    """A destination for user-facing alert messages."""

    name: str = "base"

    @abstractmethod
    def send(self, message: str) -> bool:
        """Send ``message``. Returns ``True`` on success."""


def dispatch(notifiers: Iterable[Notifier], message: str) -> bool:
    """Send ``message`` to all notifiers; True if at least one delivered.

    A failing notifier must never raise into the caller (scheduler/CLI).
    """
    delivered = False
    for notifier in notifiers:
        try:
            if notifier.send(message):
                delivered = True
        except Exception:  # noqa: BLE001 - delivery must never crash the run
            logger.exception("Notifier %s raised while sending", getattr(notifier, "name", "?"))
    return delivered
