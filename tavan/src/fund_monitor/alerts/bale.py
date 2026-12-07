"""Bale (بله) bot notifier using the official Bot API via httpx.

Docs: https://docs.bale.ai
- Base URL: ``https://tapi.bale.ai/bot<token>/<method>`` (e.g. ``getMe``,
  ``sendMessage``, ``getUpdates``).
- ``sendMessage`` takes ``chat_id`` and ``text`` (1..4096 characters). There is
  no ``parse_mode`` parameter: Bale renders text as its own Markdown (single
  ``*bold*`` / ``_italic_``), so we send plain text and avoid ``*``/``_``.
- Responses are JSON with an ``ok`` boolean; failures carry ``error_code`` and
  ``description`` (and sometimes ``parameters.retry_after``).

Long messages are split at line boundaries to respect the 4096-character limit.
Rate limits (HTTP 429) and 5xx errors are retried with exponential backoff.
"""
from __future__ import annotations

import time

import httpx

from fund_monitor.alerts.base import Notifier
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

DEFAULT_BASE_URL = "https://tapi.bale.ai"
MAX_MESSAGE_LEN = 4000  # safe margin under the documented 4096 limit


def split_message(text: str, limit: int = MAX_MESSAGE_LEN) -> list[str]:
    """Split ``text`` into chunks of at most ``limit`` chars at line boundaries."""
    if text is None:
        return []
    if len(text) <= limit:
        return [text] if text else []

    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            # A single very long line: hard-split it.
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = line if not current else current + "\n" + line
        if len(candidate) <= limit:
            current = candidate
        else:
            chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    return chunks


class BaleClient:
    """Minimal Bale Bot API client."""

    def __init__(
        self,
        token: str,
        base_url: str = DEFAULT_BASE_URL,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
    ) -> None:
        if not token:
            raise ValueError("Bale bot token is required.")
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.max_retries = max(1, max_retries)
        self.backoff_base = backoff_base
        self._owns_client = client is None
        self._client = client or httpx.Client(timeout=timeout)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _url(self, method: str) -> str:
        return f"{self.base_url}/bot{self.token}/{method}"

    def _request(self, method: str, payload: dict | None = None) -> dict | None:
        """Call a Bale method with retries. Returns the parsed JSON on success."""
        url = self._url(method)
        payload = payload or {}
        for attempt in range(1, self.max_retries + 1):
            try:
                response = self._client.post(url, json=payload)
            except (httpx.HTTPError, ImportError) as exc:
                logger.warning("Bale %s request error (attempt %d/%d): %s", method, attempt, self.max_retries, exc)
                self._sleep(attempt)
                continue

            status = response.status_code
            if status == 200:
                try:
                    data = response.json()
                except ValueError:
                    logger.warning("Bale %s returned non-JSON response.", method)
                    return None
                if isinstance(data, dict) and data.get("ok"):
                    return data
                # ok == false: retry only on rate-limit / server errors.
                error_code = data.get("error_code") if isinstance(data, dict) else None
                if error_code == 429 or (isinstance(error_code, int) and 500 <= error_code < 600):
                    retry_after = _retry_after(data)
                    logger.warning(
                        "Bale %s rate-limited/server error %s (attempt %d/%d).",
                        method, error_code, attempt, self.max_retries,
                    )
                    self._sleep(attempt, retry_after)
                    continue
                description = data.get("description") if isinstance(data, dict) else None
                logger.warning("Bale %s failed: %s %s", method, error_code, description)
                return None

            if status == 429 or 500 <= status < 600:
                retry_after = _retry_after_safe(response)
                logger.warning(
                    "Bale %s HTTP %s (attempt %d/%d).", method, status, attempt, self.max_retries
                )
                self._sleep(attempt, retry_after)
                continue

            logger.warning("Bale %s HTTP %s: %s", method, status, response.text[:200])
            return None

        logger.error("Bale %s failed after %d attempts.", method, self.max_retries)
        return None

    def _sleep(self, attempt: int, retry_after: float | None = None) -> None:
        delay = retry_after if retry_after is not None else self.backoff_base * (2 ** (attempt - 1))
        if delay > 0:
            time.sleep(delay)

    def get_me(self) -> dict | None:
        data = self._request("getMe")
        return data.get("result") if data else None

    def get_updates(self, offset: int | None = None, timeout: int = 0) -> list[dict]:
        payload: dict = {"timeout": timeout}
        if offset is not None:
            payload["offset"] = offset
        data = self._request("getUpdates", payload)
        result = data.get("result") if data else None
        return result if isinstance(result, list) else []

    def send_message(self, chat_id: str, text: str) -> bool:
        data = self._request("sendMessage", {"chat_id": chat_id, "text": text})
        return data is not None


def _retry_after(data: dict) -> float | None:
    params = data.get("parameters")
    if isinstance(params, dict):
        value = params.get("retry_after")
        if isinstance(value, (int, float)):
            return float(value)
    return None


def _retry_after_safe(response: httpx.Response) -> float | None:
    try:
        data = response.json()
    except ValueError:
        return None
    return _retry_after(data) if isinstance(data, dict) else None


class BaleNotifier(Notifier):
    """Sends messages to one or more Bale chats, splitting long reports."""

    name = "bale"

    def __init__(
        self,
        bot_token: str,
        chat_ids: list[str],
        base_url: str = DEFAULT_BASE_URL,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
        max_retries: int = 3,
        backoff_base: float = 1.0,
        max_message_len: int = MAX_MESSAGE_LEN,
    ) -> None:
        if not bot_token:
            raise ValueError("Bale bot token is required.")
        if not chat_ids:
            raise ValueError("At least one Bale chat id is required.")
        self.chat_ids = list(chat_ids)
        self.max_message_len = max_message_len
        self.client = BaleClient(
            bot_token,
            base_url=base_url,
            client=client,
            timeout=timeout,
            max_retries=max_retries,
            backoff_base=backoff_base,
        )

    def close(self) -> None:
        self.client.close()

    def send(self, message: str) -> bool:
        try:
            chunks = split_message(message, self.max_message_len)
            if not chunks:
                return False
            all_ok = True
            for chat_id in self.chat_ids:
                for chunk in chunks:
                    if not self.client.send_message(chat_id, chunk):
                        all_ok = False
            return all_ok
        except Exception:  # noqa: BLE001 - delivery must never crash the caller
            logger.exception("Bale send failed unexpectedly")
            return False


def extract_chat_ids(updates: list[dict]) -> list[str]:
    """Pull unique chat ids from a ``getUpdates`` result (preserving order)."""
    seen: set[str] = set()
    out: list[str] = []
    for update in updates:
        message = update.get("message") or update.get("edited_message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if chat_id is None:
            continue
        key = str(chat_id)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def bale_setup(
    token: str,
    base_url: str = DEFAULT_BASE_URL,
    client: httpx.Client | None = None,
    timeout: float = 20.0,
) -> dict:
    """Validate a token with ``getMe`` and discover chat ids via ``getUpdates``."""
    bale_client = BaleClient(token, base_url=base_url, client=client, timeout=timeout)
    try:
        me = bale_client.get_me()
        if me is None:
            return {"ok": False, "error": "invalid token or Bale unreachable", "bot": None, "chat_ids": []}
        updates = bale_client.get_updates()
        return {"ok": True, "bot": me, "chat_ids": extract_chat_ids(updates)}
    finally:
        bale_client.close()
