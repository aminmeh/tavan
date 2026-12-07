"""Telegram notifier using the Bot API via httpx."""
from __future__ import annotations

import httpx

from fund_monitor.alerts.base import Notifier
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

_TELEGRAM_API = "https://api.telegram.org"


class TelegramNotifier(Notifier):
    """Sends messages through a Telegram bot.

    The bot token and chat id come from ``.env`` (never hardcoded). A custom
    ``httpx.Client`` can be injected for testing.
    """

    name = "telegram"

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
        proxy: str | None = None,
    ) -> None:
        if not bot_token or not chat_id:
            raise ValueError("Telegram bot token and chat id are required.")
        self.bot_token = bot_token
        self.chat_id = chat_id
        self.proxy = proxy
        self._owns_client = client is None
        if client is not None:
            self._client = client
        else:
            try:
                self._client = httpx.Client(timeout=timeout, proxy=proxy)
            except (ImportError, ValueError) as exc:
                # e.g. socks5 proxy without the socksio extra installed.
                logger.warning("Could not create Telegram client with proxy %r: %s", proxy, exc)
                self._client = httpx.Client(timeout=timeout)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def send(self, message: str) -> bool:
        url = f"{_TELEGRAM_API}/bot{self.bot_token}/sendMessage"
        payload = {"chat_id": self.chat_id, "text": message, "disable_web_page_preview": True}
        try:
            response = self._client.post(url, json=payload)
            if response.status_code == 200 and response.json().get("ok"):
                return True
            logger.warning(
                "Telegram send failed: HTTP %s %s",
                response.status_code,
                response.text[:200],
            )
        except (httpx.HTTPError, ValueError, ImportError) as exc:
            logger.warning("Telegram send error: %s", exc)
        except Exception:  # noqa: BLE001 - delivery must never crash the caller
            logger.exception("Telegram send failed unexpectedly")
        return False
