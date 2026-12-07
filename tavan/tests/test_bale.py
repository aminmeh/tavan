"""Bale notifier tests with a mocked httpx transport (no network)."""
from __future__ import annotations

import os

import httpx
import pytest

from fund_monitor.alerts.bale import (
    BaleClient,
    BaleNotifier,
    bale_setup,
    extract_chat_ids,
    split_message,
)


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_split_short():
    assert split_message("سلام", 100) == ["سلام"]
    assert split_message("", 100) == []


def test_split_long_multiline():
    text = "\n".join(f"line {i} " + "x" * 30 for i in range(20))
    chunks = split_message(text, limit=100)
    assert len(chunks) > 1
    assert all(len(c) <= 100 for c in chunks)
    assert "\n".join(chunks) == text


def test_split_long_single_line():
    text = "y" * 250
    chunks = split_message(text, limit=100)
    assert all(len(c) <= 100 for c in chunks)
    assert "".join(chunks) == text


def test_send_success():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = request.content
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    notifier = BaleNotifier("TOKEN", ["123"], client=_client(handler))
    assert notifier.send("سلام") is True
    assert "tapi.bale.ai/botTOKEN/sendMessage" in captured["url"]
    assert "123" in captured["body"].decode("utf-8")


def test_send_retries_on_429():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                429,
                json={"ok": False, "error_code": 429, "parameters": {"retry_after": 0}},
            )
        return httpx.Response(200, json={"ok": True, "result": {}})

    notifier = BaleNotifier(
        "TOKEN", ["1"], client=_client(handler), max_retries=3, backoff_base=0
    )
    assert notifier.send("x") is True
    assert calls["n"] == 2


def test_send_invalid_token_no_retry():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(
            401, json={"ok": False, "error_code": 401, "description": "Unauthorized"}
        )

    notifier = BaleNotifier("BAD", ["1"], client=_client(handler), max_retries=3, backoff_base=0)
    assert notifier.send("x") is False
    assert calls["n"] == 1


def test_long_message_sends_multiple_chunks():
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content.decode("utf-8"))
        return httpx.Response(200, json={"ok": True, "result": {}})

    text = "\n".join(f"line {i} " + "z" * 40 for i in range(10))
    notifier = BaleNotifier(
        "T", ["1"], client=_client(handler), max_message_len=100, backoff_base=0
    )
    assert notifier.send(text) is True
    assert len(bodies) > 1


def test_multiple_chat_ids():
    targets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        targets.append(request.content.decode("utf-8"))
        return httpx.Response(200, json={"ok": True, "result": {}})

    notifier = BaleNotifier("T", ["1", "2"], client=_client(handler), backoff_base=0)
    assert notifier.send("hi") is True
    assert len(targets) == 2


def test_extract_chat_ids_dedupes():
    updates = [
        {"message": {"chat": {"id": 111}}},
        {"message": {"chat": {"id": 222}}},
        {"edited_message": {"chat": {"id": 111}}},
        {"message": {"chat": {"id": 333}}},
    ]
    assert extract_chat_ids(updates) == ["111", "222", "333"]


def test_bale_setup_success():
    def handler(request: httpx.Request) -> httpx.Response:
        if "getMe" in str(request.url):
            return httpx.Response(
                200, json={"ok": True, "result": {"id": 1, "username": "my_bot"}}
            )
        if "getUpdates" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {"message": {"chat": {"id": 42}}},
                        {"message": {"chat": {"id": 43}}},
                    ],
                },
            )
        return httpx.Response(404, json={"ok": False, "error_code": 404})

    result = bale_setup("TOKEN", client=_client(handler))
    assert result["ok"] is True
    assert result["bot"]["username"] == "my_bot"
    assert result["chat_ids"] == ["42", "43"]


def test_bale_setup_invalid_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"ok": False, "error_code": 401})

    result = bale_setup("BAD", client=_client(handler))
    assert result["ok"] is False
    assert result["chat_ids"] == []


def test_client_requires_token():
    with pytest.raises(ValueError):
        BaleClient("")


@pytest.mark.live
def test_live_bale_send():
    token = os.environ.get("BALE_BOT_TOKEN")
    chat_ids = [c for c in os.environ.get("BALE_CHAT_IDS", "").split(",") if c.strip()]
    if not token or not chat_ids:
        pytest.skip("BALE_BOT_TOKEN/BALE_CHAT_IDS not set")
    notifier = BaleNotifier(token, chat_ids)
    assert notifier.send("✅ پیام آزمایشی fund_monitor") is True
