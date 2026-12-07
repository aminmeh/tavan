"""Web fund-management API tests with a mocked provider."""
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
from fund_monitor.web.app import create_app


class FakeProvider(MarketDataProvider):
    def search_instruments(self, term: str) -> list[SearchResult]:
        if term == "تست":
            return [
                SearchResult("111", "تست", "صندوق تست یک", 1),
                SearchResult("222", "تست", "صندوق تست دو", 2),
            ]
        return [
            SearchResult("111", "اهرمی تست", "صندوق اهرمی تست", 1),
            SearchResult("333", "دیگر", "چیز دیگر", 1),
        ]

    def get_daily_history(self, ins_code: str) -> list[DailyBar]:
        return []

    def get_last_price(self, ins_code: str) -> Quote | None:
        return Quote(ins_code, 20250101, 100, 100, 99, 1, 99, 101, 98, 1000, 100000, 10)

    def get_adjustments(self, ins_code: str) -> list[Adjustment]:
        return []

    def get_share_changes(self, ins_code: str) -> list[ShareChange]:
        return []

    def get_nav(self, ins_code: str) -> NavInfo | None:
        return None


@pytest.fixture
def client(tmp_path):
    config = Config.model_validate(
        {"app": {"database_path": str(tmp_path / "manage.db").replace("\\", "/")}, "funds": []}
    )
    app = create_app(
        config,
        config_path=str(tmp_path / "config.yaml"),
        provider_factory=lambda api: FakeProvider(),
    )
    client = TestClient(app)
    client.get("/")  # sets csrf cookie
    return client


def _h(client):
    return {"X-CSRF-Token": client.cookies.get("csrf_token")}


def test_manage_empty(client):
    res = client.get("/api/funds/manage")
    assert res.status_code == 200
    assert res.json() == []


def test_add_toggle_delete(client):
    res = client.post(
        "/api/funds", json={"symbol": "اهرمی تست", "ins_code": "111"}, headers=_h(client)
    )
    assert res.status_code == 200
    assert res.json()["ok"] is True

    manage = client.get("/api/funds/manage").json()
    assert len(manage) == 1
    assert manage[0]["symbol"] == "اهرمی تست"
    assert manage[0]["active"] is True

    toggle = client.post("/api/funds/اهرمی تست/toggle", headers=_h(client))
    assert toggle.status_code == 200
    assert toggle.json()["active"] is False

    delete = client.delete("/api/funds/اهرمی تست", headers=_h(client))
    assert delete.status_code == 200
    assert client.get("/api/funds/manage").json() == []


def test_add_duplicate(client):
    client.post("/api/funds", json={"symbol": "اهرمی تست", "ins_code": "111"}, headers=_h(client))
    res = client.post(
        "/api/funds", json={"symbol": "اهرمی تست", "ins_code": "111"}, headers=_h(client)
    )
    assert res.status_code == 409


def test_add_ambiguous_requires_ins_code(client):
    res = client.post("/api/funds", json={"symbol": "تست"}, headers=_h(client))
    assert res.status_code == 409
    assert "candidates" in res.json()["detail"]


def test_symbol_search(client):
    res = client.get("/api/symbols/search", params={"q": "اهرم"})
    assert res.status_code == 200
    assert any(r["ticker"] == "اهرمی تست" for r in res.json())


def test_discover(client):
    res = client.get("/api/funds/discover")
    assert res.status_code == 200
    data = res.json()
    assert any(r["ins_code"] == "111" for r in data)
    assert all("اهرمی" in r["name"] for r in data)
    assert data[0]["tracked"] is False


def test_delete_missing(client):
    assert client.delete("/api/funds/nope", headers=_h(client)).status_code == 404
