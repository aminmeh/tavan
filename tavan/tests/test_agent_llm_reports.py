"""Agent LLM clients + performance report tests (no real network)."""
from __future__ import annotations

import httpx
import pytest

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.llm import AnthropicClient, LLMError, OpenAICompatibleClient
from fund_monitor.agent.reports import (
    CAVEAT,
    compute_metrics,
    generate_report,
    mismatch_check,
    rule_based_summary,
    time_weighted_return,
)
from fund_monitor.agent.store import AgentStore


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_openai_compatible_success():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":1}'}}]})

    cfg = AgentConfig.model_validate({"api_key": "SECRET", "model": "m"})
    client = OpenAICompatibleClient(cfg, client=_client(handler))
    assert client.complete("s", "u") == '{"ok":1}'
    assert "/chat/completions" in captured["url"]
    assert captured["auth"] == "Bearer SECRET"


def test_anthropic_success():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"content": [{"type": "text", "text": "hello"}]})

    cfg = AgentConfig.model_validate({"api_key": "SECRET", "provider": "anthropic"})
    client = AnthropicClient(cfg, client=_client(handler))
    assert client.complete("s", "u") == "hello"


def test_llm_retries_on_500():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    cfg = AgentConfig.model_validate({"api_key": "SECRET"})
    client = OpenAICompatibleClient(cfg, client=_client(handler))
    assert client.complete("s", "u") == "ok"
    assert calls["n"] == 2


def test_llm_missing_key():
    cfg = AgentConfig.model_validate({"api_key": None})
    client = OpenAICompatibleClient(cfg, client=_client(lambda r: httpx.Response(200, json={})))
    with pytest.raises(LLMError):
        client.complete("s", "u")


def test_test_connection_failure_reports():
    cfg = AgentConfig.model_validate({"api_key": "SECRET"})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="unauthorized")

    client = OpenAICompatibleClient(cfg, client=_client(handler))
    ok, message = client.test_connection()
    assert ok is False
    assert "401" in message


def test_twr_with_midperiod_deposit():
    points = [("2026-01-01", 100.0), ("2026-01-02", 200.0)]
    assert time_weighted_return(points, {"2026-01-02": 100.0}) == pytest.approx(0.0)
    assert time_weighted_return(points, {}) == pytest.approx(100.0)


def test_compute_metrics_synthetic(tmp_path):
    with AgentStore(tmp_path / "r.db") as store:
        sid = store.default_session_id
        store.set_cash(sid, 998_995)
        store.add_transaction(sid, "initial", 1_000_000)
        store.save_position(sid, "X", "X", quantity=10, avg_cost=100)
        store.add_trade(sid, ins_code="X", symbol="X", side="BUY", quantity=10, price=100, fee=5)
        store.add_equity(sid, 1_000_000, 0, 1_000_000)
        store.add_equity(sid, 998_995, 1100, 1_000_095)
        m = compute_metrics(store, sid, prices={"X": 110})
        assert m["net_contributions_rial"] == 1_000_000
        assert m["equity_rial"] == pytest.approx(1_000_095)
        assert m["profit_rial"] == pytest.approx(95)
        assert m["unrealized_pnl_rial"] == pytest.approx(100)
        assert m["trades"] == 1
        assert m["low_trade_count"] is True


def test_mismatch_check():
    numbers = {"return_pct": 5.0, "profit_rial": 1000}
    assert mismatch_check("بازده 5% بود", numbers) == []
    assert mismatch_check("بازده 99% بود", numbers) != []


class FakeLLM:
    def __init__(self, text):
        self.text = text

    def complete(self, system, user, *, json_mode=True):
        return self.text


def test_generate_report_with_fake_llm(tmp_path):
    with AgentStore(tmp_path / "s.db") as store:
        sid = store.default_session_id
        store.add_transaction(sid, "initial", 1_000_000)
        store.set_cash(sid, 1_000_000)
        cfg = AgentConfig.model_validate({"api_key": "SECRET", "mode": "llm"})
        report = generate_report(store, sid, cfg, FakeLLM("تحلیل ساده: بازده 0%"))
        assert report["status"] == "ok"
        assert report["analysis"]
        assert store.get_report(report["id"]) is not None


def test_generate_report_no_llm_fallback(tmp_path):
    with AgentStore(tmp_path / "t.db") as store:
        sid = store.default_session_id
        store.add_transaction(sid, "initial", 1_000_000)
        store.set_cash(sid, 1_000_000)
        cfg = AgentConfig.model_validate({"mode": "rule_based"})
        report = generate_report(store, sid, cfg, None)
        assert report["status"] == "numeric_only"
        assert CAVEAT in report["analysis"]
        assert CAVEAT in rule_based_summary(report["numbers"])
