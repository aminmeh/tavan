"""Agent web endpoints + engine smoke tests (offline)."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.engine import run_cycle
from fund_monitor.agent.store import AgentStore
from fund_monitor.config import Config
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.web.app import create_app

TEHRAN = ZoneInfo("Asia/Tehran")


class FakeProvider(MarketDataProvider):
    def search_instruments(self, term):
        return []

    def get_daily_history(self, ins_code):
        return []

    def get_last_price(self, ins_code):
        return None

    def get_adjustments(self, ins_code):
        return []

    def get_share_changes(self, ins_code):
        return []

    def get_nav(self, ins_code):
        return None

    def get_order_book(self, ins_code):
        return None


@pytest.fixture
def client(tmp_path):
    config = Config.model_validate(
        {"app": {"database_path": str(tmp_path / "agent.db").replace("\\", "/")}, "funds": []}
    )
    app = create_app(config, provider_factory=lambda api: FakeProvider())
    c = TestClient(app)
    c.get("/")  # csrf cookie
    return c


def _h(c):
    return {"X-CSRF-Token": c.cookies.get("csrf_token")}


def test_agent_page(client):
    res = client.get("/agent")
    assert res.status_code == 200
    assert "PAPER" in res.text


def test_agent_status(client):
    res = client.get("/api/agent/status")
    assert res.status_code == 200
    data = res.json()
    assert "cash" in data and "market_state" in data


def test_agent_settings_roundtrip(client):
    res = client.post(
        "/api/agent/settings",
        json={"values": {"interval_minutes": 10, "mode": "rule_based"}},
        headers=_h(client),
    )
    assert res.status_code == 200
    assert client.get("/api/agent/settings").json()["interval_minutes"] == 10


def test_agent_wallet_set_and_withdraw(client):
    res = client.post(
        "/api/agent/wallet",
        json={"action": "set", "amount": "1000000"},
        headers=_h(client),
    )
    assert res.status_code == 200
    assert res.json()["cash"] == 10_000_000
    too_much = client.post(
        "/api/agent/wallet",
        json={"action": "withdraw", "amount": "999999999"},
        headers=_h(client),
    )
    assert too_much.status_code == 400


def test_agent_skills_seeded_and_toggle(client):
    skills = client.get("/api/agent/skills").json()
    assert len(skills) >= 6
    name = skills[0]["name"]
    res = client.post(f"/api/agent/skills/{name}/toggle", headers=_h(client))
    assert res.status_code == 200


def test_agent_dry_run_route(client):
    res = client.post("/api/agent/dry-run", headers=_h(client))
    assert res.status_code == 200
    assert "result" in res.json()


def test_agent_report_numeric_fallback(client):
    res = client.get("/api/agent/report")
    assert res.status_code == 200
    assert res.json()["status"] == "numeric_only"


def test_agent_simulate(client):
    res = client.post(
        "/api/agent/simulate", json={"max_bars": 40, "step": 10}, headers=_h(client)
    )
    assert res.status_code == 200
    assert res.json()["resolution"] == "daily_approximate"


def test_engine_skips_when_market_closed(tmp_path):
    config = Config.model_validate(
        {"app": {"database_path": str(tmp_path / "e.db").replace("\\", "/")}, "funds": []}
    )
    with AgentStore(config.app.database_path) as store:
        cfg = AgentConfig()
        thursday = dt.datetime(2026, 11, 12, 10, 0, tzinfo=TEHRAN)
        result = run_cycle(store, config, cfg, FakeProvider(), now=thursday)
        assert result["skipped"] == "market_closed"


def test_engine_dry_run_no_funds(tmp_path):
    config = Config.model_validate(
        {"app": {"database_path": str(tmp_path / "f.db").replace("\\", "/")}, "funds": []}
    )
    with AgentStore(config.app.database_path) as store:
        cfg = AgentConfig()
        saturday = dt.datetime(2026, 11, 14, 10, 0, tzinfo=TEHRAN)
        result = run_cycle(store, config, cfg, FakeProvider(), now=saturday, dry_run=True)
        assert result["skipped"] is None
        assert result["decisions"] == []
