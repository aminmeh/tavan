"""Phase 21: web token + CSRF protection."""
from __future__ import annotations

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
        return []

    def get_daily_history(self, ins_code: str) -> list[DailyBar]:
        return []

    def get_last_price(self, ins_code: str) -> Quote | None:
        return None

    def get_adjustments(self, ins_code: str) -> list[Adjustment]:
        return []

    def get_share_changes(self, ins_code: str) -> list[ShareChange]:
        return []

    def get_nav(self, ins_code: str) -> NavInfo | None:
        return None


def _app(tmp_path, token=None):
    config = Config.model_validate(
        {
            "app": {"database_path": str(tmp_path / "sec.db").replace("\\", "/")},
            "funds": [],
            "web": {"token": token},
        }
    )
    return create_app(config, provider_factory=lambda api: FakeProvider())


def test_token_required(tmp_path):
    client = TestClient(_app(tmp_path, token="secret"))
    assert client.get("/api/funds").status_code == 401
    assert client.get("/api/funds", headers={"X-Web-Token": "secret"}).status_code == 200
    meta = client.get("/api/meta").json()
    assert meta["token_required"] is True


def test_no_token_configured(tmp_path):
    client = TestClient(_app(tmp_path, token=None))
    assert client.get("/api/funds").status_code == 200
    assert client.get("/api/meta").json()["token_required"] is False


def test_csrf_required_for_post(tmp_path):
    client = TestClient(_app(tmp_path, token="secret"))
    client.get("/")  # sets csrf cookie
    csrf = client.cookies.get("csrf_token")
    assert csrf

    no_csrf = client.post("/api/refresh", headers={"X-Web-Token": "secret"})
    assert no_csrf.status_code == 403

    ok = client.post(
        "/api/refresh",
        headers={"X-Web-Token": "secret", "X-CSRF-Token": csrf},
    )
    assert ok.status_code == 200
