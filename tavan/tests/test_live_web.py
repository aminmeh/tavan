"""Phase 35/36: live web endpoints, SSE once, details, markdown, skills."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from fund_monitor.config import Config
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.live.store import LiveStore
from fund_monitor.web.app import create_app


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


def _payload():
    return {
        "fund": "A", "label": "A", "price": 100.0, "change_pct": 1.0,
        "pct_since_start": 5.0, "stale": False, "available": True,
        "data_ts": "2026-01-01", "snapshot_ts": "2026-01-01T10:00:00+00:00",
        "trend": {"ema20": 100.0, "ema50": 99.0, "adx": 30.0, "adx_strength": "قوی",
                  "status": "صعودی", "above_ema20": True, "above_ema50": True,
                  "cross": "صعودی", "slope20": 1.0, "plus_di": 30.0, "minus_di": 10.0},
        "momentum": {"rsi": 55.0, "rsi_status": "خنثی", "macd": 1.0, "signal": 0.5,
                     "hist": 0.5, "hist_dir": "صعودی", "cross": "صعودی", "status": "صعودی"},
        "volatility": {"atr": 2.0, "atr_pct": 2.0, "bb_upper": 105.0, "bb_mid": 100.0,
                       "bb_lower": 95.0, "pct_b": 0.5, "bandwidth": 10.0, "squeeze": False,
                       "active_stop": None, "stops": [], "stop_active": False, "status": "عادی"},
        "volume_flow": {"anchored_vwap": 98.0, "price_vs_vwap_pct": 2.0, "cmf": 0.1,
                        "flow_available": True, "flow_label": "ورود", "flow_verdict": "ورود پول حقیقی",
                        "net_real_value": 1000.0, "net_real_5d": 5000.0, "net_real_10d": 8000.0,
                        "net_real_20d": 12000.0, "buyer_power": 1.2, "persistence_days": 3,
                        "flow_zscore": 1.5, "legal_divergence": None, "caveat": "x", "status": "ورود"},
        "market_specific": {"bubble": -0.1, "bubble_percentile": 0.3, "bubble_zscore": -0.5,
                            "bubble_label": "نرمال", "nav_source": "تقریب: pRedTran",
                            "bids": [{"price": 100.0, "volume": 10, "orders": 1}],
                            "asks": [{"price": 101.0, "volume": 20, "orders": 1}],
                            "imbalance_1": -0.33, "imbalance_5": -0.33, "spread_pct": 1.0,
                            "thick_sell_wall": False, "buy_queue_at_limit_up": False,
                            "sell_queue_at_limit_down": False, "book_low_confidence": False,
                            "bubble_reasons": []},
        "combined": {"score": 40.0, "verdict": "خرید", "confidence": 0.9,
                     "components": {}, "skipped": [], "skipped_reasons": {}, "reasons": []},
    }


@pytest.fixture
def client(tmp_path):
    config = Config.model_validate(
        {
            "app": {"database_path": str(tmp_path / "live.db").replace("\\", "/")},
            "funds": [{"symbol": "A", "ins_code": "111", "start_date": "2025-01-01"}],
        }
    )
    app = create_app(config, provider_factory=lambda api: FakeProvider())
    c = TestClient(app)
    c.get("/")  # csrf cookie
    return c, config


def _h(c):
    return {"X-CSRF-Token": c.cookies.get("csrf_token")}


def test_live_page(client):
    c, _ = client
    res = c.get("/live")
    assert res.status_code == 200
    assert "داشبورد" in res.text


def test_live_skills_page(client):
    c, _ = client
    assert c.get("/live/skills").status_code == 200


def test_api_live_rows(client):
    c, _ = client
    data = c.get("/api/live").json()
    assert len(data["rows"]) == 1
    assert data["rows"][0]["fund"] == "A"


def test_api_live_stream_once(client):
    c, _ = client
    res = c.get("/api/live/stream?once=1")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/event-stream")
    assert res.text.startswith("data:")


def test_live_settings_roundtrip(client):
    c, _ = client
    res = c.post("/api/live/settings", json={"interval_minutes": 2}, headers=_h(c))
    assert res.status_code == 200
    assert c.get("/api/live/settings").json()["interval_minutes"] == 2


def test_live_skills_scoped(client):
    c, _ = client
    skills = c.get("/api/live/skills").json()
    names = {s["name"] for s in skills}
    assert "analysis-output-format" in names
    assert "prediction" in names
    # Agent-only skills must not leak into the analysis scope.
    assert "decision-format" not in names


def test_live_toggle_skill(client):
    c, _ = client
    res = c.post("/api/live/skills/prediction/toggle", headers=_h(c))
    assert res.status_code == 200


def test_live_refresh_endpoint(client):
    c, _ = client
    res = c.post("/api/live/refresh", headers=_h(c))
    assert res.status_code == 200
    assert res.json()["status"] == "started"


def test_detail_and_markdown(client):
    c, config = client
    with LiveStore(config.app.database_path) as live_store:
        live_store.save_analysis("A", _payload())
    assert c.get("/api/live/A").status_code == 200
    assert c.get("/live/A").status_code == 200
    md = c.get("/live/A.md")
    assert md.status_code == 200
    assert "تحلیل هوش مصنوعی" in md.text


def test_detail_missing(client):
    c, _ = client
    assert c.get("/api/live/nope").status_code == 404


def test_analyze_numeric_fallback(client):
    c, config = client
    # The detail page's AI analysis is computed from the stored daily close, so the
    # fund needs daily rows (a live payload alone is not used any more).
    import datetime as _dt

    from fund_monitor.data.models import DailyBar
    from fund_monitor.data.storage import Storage

    bars, prev, day = [], 1000.0, _dt.date(2025, 1, 4)
    for i in range(80):
        close = prev * (1.01 if i % 3 else 0.99)
        bars.append(DailyBar(day.year * 10000 + day.month * 100 + day.day, prev, max(prev, close) + 5,
                             min(prev, close) - 5, close, close, prev, 1e6, close * 1e6, 50))
        prev, day = close, day + _dt.timedelta(days=1)
    with Storage(config.app.database_path) as storage:
        storage.upsert_prices("111", bars)
    res = c.post("/api/live/A/analyze", headers=_h(c))
    assert res.status_code == 200
    assert res.json()["status"] == "numeric_only"


def test_skills_dry_run(client):
    c, config = client
    with LiveStore(config.app.database_path) as live_store:
        live_store.save_analysis("A", _payload())
    res = c.post("/api/live/skills-dry-run", headers=_h(c))
    assert res.status_code == 200
    assert res.json()["status"] == "numeric_only"
