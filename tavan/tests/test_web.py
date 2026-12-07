"""Web API tests using FastAPI TestClient and a seeded SQLite database."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fund_monitor.config import Config
from fund_monitor.data.models import (
    Adjustment,
    DailyBar,
    NavInfo,
    Quote,
    SearchResult,
    ShareChange,
)
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.data.storage import Storage
from fund_monitor.web.app import create_app

INS_CODE = "17914401175772326"


class FakeProvider(MarketDataProvider):
    def __init__(self, bars):
        self.bars = bars

    def search_instruments(self, term: str) -> list[SearchResult]:
        return []

    def get_daily_history(self, ins_code: str) -> list[DailyBar]:
        return list(self.bars)

    def get_last_price(self, ins_code: str) -> Quote | None:
        return None

    def get_adjustments(self, ins_code: str) -> list[Adjustment]:
        return []

    def get_share_changes(self, ins_code: str) -> list[ShareChange]:
        return []

    def get_nav(self, ins_code: str) -> NavInfo | None:
        return NavInfo(ins_code, self.bars[-1].date, 120.0, 121.0)


def _bars(n=80):
    import datetime as _dt

    bars = []
    base = _dt.date(2025, 8, 1)
    for i in range(n):
        close = 100 + i
        day = base + _dt.timedelta(days=i)
        bars.append(
            DailyBar(
                date=day.year * 10000 + day.month * 100 + day.day,
                open=close - 1,
                high=close + 2,
                low=close - 2,
                close=close,
                last=close,
                prev_close=close - 1,
                volume=1000.0,
                value=close * 1000.0,
                trades=10.0,
            )
        )
    return bars


@pytest.fixture
def client(tmp_path):
    db_path = tmp_path / "web.db"
    config = Config.model_validate(
        {
            "app": {"database_path": str(db_path)},
            "funds": [
                {
                    "symbol": "اهرم",
                    "display_name": "اهرم",
                    "ins_code": INS_CODE,
                    "start_date": "2025-08-01",
                    "thresholds": [-10, 20],
                }
            ],
        }
    )
    bars = _bars()
    with Storage(db_path) as storage:
        storage.upsert_prices(INS_CODE, bars)
        storage.upsert_nav(INS_CODE, NavInfo(INS_CODE, bars[-1].date, 120.0, 121.0))

    app = create_app(
        config,
        config_path=str(tmp_path / "config.yaml"),
        provider_factory=lambda api: FakeProvider(bars),
    )
    client = TestClient(app)
    client.get("/")  # sets the csrf cookie
    return client, db_path


def test_index_page(client):
    c, _ = client
    res = c.get("/")
    assert res.status_code == 200
    assert "پایش صندوق" in res.text


def test_list_funds(client):
    c, _ = client
    res = c.get("/api/funds")
    assert res.status_code == 200
    data = res.json()
    assert len(data) == 1
    assert data[0]["symbol"] == "اهرم"
    assert data[0]["verdict"] is not None
    assert data[0]["last_price"] == 179.0


def test_fund_detail(client):
    c, _ = client
    res = c.get("/api/funds/اهرم")
    assert res.status_code == 200
    data = res.json()
    assert data["history"]
    assert "sma20" in data["history"][-1]
    assert data["stops"] is not None
    assert data["indicators"]


def test_fund_detail_not_found(client):
    c, _ = client
    assert c.get("/api/funds/ناموجود").status_code == 404


def test_alerts_endpoint(client):
    c, _ = client
    res = c.get("/api/alerts")
    assert res.status_code == 200
    assert isinstance(res.json(), list)


def test_update_settings(client):
    c, db_path = client
    csrf = c.cookies.get("csrf_token")
    res = c.post(
        "/api/funds/اهرم/settings",
        json={"start_date": "1404-07-01", "thresholds": [-5, 10], "manual_stop": 150},
        headers={"X-CSRF-Token": csrf},
    )
    assert res.status_code == 200
    assert res.json()["ok"] is True
    with Storage(db_path) as storage:
        settings = storage.get_fund_settings()
        assert settings["اهرم"]["start_date"] == "1404-07-01"
        assert settings["اهرم"]["thresholds"] == [-5, 10]


def test_refresh(client):
    c, _ = client
    csrf = c.cookies.get("csrf_token")
    res = c.post("/api/refresh", headers={"X-CSRF-Token": csrf})
    assert res.status_code == 200
    assert res.json()["status"] == "started"
    status = c.get("/api/refresh/status").json()
    assert status["ok"] is True
    assert status["funds"][0]["symbol"] == "اهرم"
