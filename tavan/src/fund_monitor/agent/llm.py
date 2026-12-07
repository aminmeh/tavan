"""LLM clients (OpenAI-compatible and Anthropic). The API key is never logged."""
from __future__ import annotations

import time
from abc import ABC, abstractmethod

import httpx

from fund_monitor.agent.config import AgentConfig
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)


class LLMError(RuntimeError):
    """Raised when an LLM call cannot be completed."""


class LLMClient(ABC):
    def __init__(self, config: AgentConfig, client: httpx.Client | None = None) -> None:
        self.config = config
        # Diagnosis of the last call: provider, served model, finish reason, token usage.
        self.last_meta: dict = {}
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=config.timeout_seconds, proxy=config.http_proxy
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _post(self, url: str, headers: dict[str, str], payload: dict) -> dict:
        last: Exception | None = None
        for attempt in range(1, 4):
            try:
                resp = self._client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                last = exc
                logger.warning("LLM request error (attempt %d/3): %s", attempt, exc)
                time.sleep(min(2 ** attempt, 5))
                continue
            if resp.status_code in (429,) or 500 <= resp.status_code < 600:
                logger.warning("LLM HTTP %s (attempt %d/3)", resp.status_code, attempt)
                time.sleep(min(2 ** attempt, 5))
                continue
            if resp.status_code != 200:
                # Do not include headers (which carry the key) in the error.
                raise LLMError(f"LLM HTTP {resp.status_code}: {resp.text[:300]}")
            try:
                return resp.json()
            except ValueError as exc:
                raise LLMError(f"LLM returned non-JSON: {exc}") from exc
        raise LLMError(f"LLM request failed after retries: {last}")

    @abstractmethod
    def complete(self, system: str, user: str, *, json_mode: bool = True) -> str:
        ...

    def test_connection(self) -> tuple[bool, str]:
        try:
            text = self.complete("You are a health check.", "Reply with OK.", json_mode=False)
            return True, text[:100]
        except LLMError as exc:
            return False, str(exc)
        except Exception as exc:  # noqa: BLE001 - report, never leak key
            return False, f"unexpected error: {exc}"


def diagnosis_line(meta: dict) -> str:
    """One line for logs / the UI: provider, model, finish reason, usage."""
    if not meta:
        return "no LLM call"
    return (f"provider={meta.get('provider')} model={meta.get('model')} "
            f"(requested {meta.get('requested_model')}) finish_reason={meta.get('finish_reason')} "
            f"usage: input={meta.get('input_tokens')} output={meta.get('output_tokens')} "
            f"max_tokens={meta.get('max_tokens')}")


class OpenAICompatibleClient(LLMClient):
    def complete(self, system: str, user: str, *, json_mode: bool = True) -> str:
        if not self.config.api_key:
            raise LLMError("API key is not configured")
        url = self.config.base_url.rstrip("/") + "/chat/completions"
        payload: dict = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        data = self._post(url, headers, payload)
        try:
            choice = data["choices"][0]
            usage = data.get("usage") or {}
            self.last_meta = {
                "provider": "openai_compatible", "model": data.get("model") or self.config.model,
                "requested_model": self.config.model, "finish_reason": choice.get("finish_reason"),
                "input_tokens": usage.get("prompt_tokens"), "output_tokens": usage.get("completion_tokens"),
                "max_tokens": self.config.max_tokens,
            }
            return choice["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"unexpected OpenAI-compatible response shape: {exc}") from exc


class AnthropicClient(LLMClient):
    def complete(self, system: str, user: str, *, json_mode: bool = True) -> str:
        if not self.config.api_key:
            raise LLMError("API key is not configured")
        url = self.config.base_url.rstrip("/") + "/messages"
        payload = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        headers = {
            "x-api-key": self.config.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        data = self._post(url, headers, payload)
        try:
            usage = data.get("usage") or {}
            self.last_meta = {
                "provider": "anthropic", "model": data.get("model") or self.config.model,
                "requested_model": self.config.model, "finish_reason": data.get("stop_reason"),
                "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                "max_tokens": self.config.max_tokens,
            }
            blocks = data["content"]
            return "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        except (KeyError, TypeError) as exc:
            raise LLMError(f"unexpected Anthropic response shape: {exc}") from exc


def build_llm(config: AgentConfig, client: httpx.Client | None = None) -> LLMClient:
    if config.provider == "anthropic":
        return AnthropicClient(config, client=client)
    return OpenAICompatibleClient(config, client=client)
