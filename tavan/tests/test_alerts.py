"""Notifier tests (console, Telegram with a mock transport, factory)."""
from __future__ import annotations

import httpx

from fund_monitor.alerts.console import ConsoleNotifier
from fund_monitor.alerts.factory import build_notifiers
from fund_monitor.alerts.telegram import TelegramNotifier
from fund_monitor.config import Config, TelegramConfig


def test_console_notifier():
    assert ConsoleNotifier().send("hello") is True


def test_telegram_success():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = request.content
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier("TOKEN123", "999", client=client)
    assert notifier.send("سلام") is True
    assert "botTOKEN123/sendMessage" in captured["url"]
    assert "999" in captured["body"].decode("utf-8")


def test_telegram_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False, "description": "bad"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier("TOKEN", "1", client=client)
    assert notifier.send("x") is False


def test_telegram_requires_credentials():
    try:
        TelegramNotifier("", "")
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_factory_console_only():
    config = Config.model_validate({"alerts": {"notifiers": ["console"]}})
    notifiers = build_notifiers(config)
    assert len(notifiers) == 1
    assert isinstance(notifiers[0], ConsoleNotifier)


def test_factory_telegram_skipped_without_credentials():
    config = Config.model_validate({"alerts": {"notifiers": ["telegram"]}})
    assert build_notifiers(config) == []


def test_factory_telegram_with_credentials():
    config = Config.model_validate(
        {
            "alerts": {"notifiers": ["console", "telegram"]},
            "telegram": {"enabled": True},
        }
    )
    config.telegram = TelegramConfig(bot_token="T", chat_id="C")
    notifiers = build_notifiers(config)
    assert len(notifiers) == 2
    assert any(isinstance(n, TelegramNotifier) for n in notifiers)


def test_factory_passes_proxy():
    config = Config.model_validate(
        {
            "alerts": {"notifiers": ["telegram"]},
            "telegram": {"enabled": True, "proxy": "http://127.0.0.1:8080"},
        }
    )
    config.telegram.bot_token = "T"
    config.telegram.chat_id = "C"
    notifiers = build_notifiers(config)
    assert len(notifiers) == 1
    assert notifiers[0].proxy == "http://127.0.0.1:8080"


def test_telegram_with_injected_client_and_proxy():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    notifier = TelegramNotifier("T", "C", client=client, proxy="socks5://127.0.0.1:1080")
    assert notifier.send("x") is True
