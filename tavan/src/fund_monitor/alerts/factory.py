"""Build notifiers from configuration."""
from __future__ import annotations

from fund_monitor.alerts.bale import BaleNotifier
from fund_monitor.alerts.base import Notifier
from fund_monitor.alerts.console import ConsoleNotifier
from fund_monitor.alerts.telegram import TelegramNotifier
from fund_monitor.config import Config
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)


def build_notifiers(config: Config) -> list[Notifier]:
    """Return the configured notifiers.

    ``console`` is always available. ``telegram`` is added when requested and
    both a bot token and chat id are present; otherwise a warning is logged.
    """
    notifiers: list[Notifier] = []
    requested = config.alerts.notifiers or ["console"]

    for name in requested:
        if name == "console":
            notifiers.append(ConsoleNotifier())
        elif name == "bale":
            bale = config.alerts.bale
            if not bale.enabled:
                logger.info("Bale notifier disabled; skipping.")
            elif bale.bot_token and bale.chat_ids:
                notifiers.append(
                    BaleNotifier(
                        bale.bot_token,
                        bale.chat_ids,
                        base_url=bale.base_url,
                        timeout=bale.timeout_seconds,
                        max_retries=bale.retries,
                    )
                )
            else:
                logger.warning(
                    "Bale notifier requested but BALE_BOT_TOKEN/BALE_CHAT_IDS missing; skipping."
                )
        elif name == "telegram":
            token = config.telegram.bot_token
            chat_id = config.telegram.chat_id
            if token and chat_id:
                notifiers.append(
                    TelegramNotifier(token, chat_id, proxy=config.telegram.proxy)
                )
            else:
                logger.warning(
                    "Telegram notifier requested but TELEGRAM_BOT_TOKEN/CHAT_ID missing; skipping."
                )
        else:
            logger.warning("Unknown notifier %r; skipping.", name)

    return notifiers
