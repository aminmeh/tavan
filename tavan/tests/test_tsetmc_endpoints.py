"""TSETMC endpoint parsers (real fixtures), disabled endpoints, update_all budget, probe script."""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from fund_monitor.agent.market import parse_order_book
from fund_monitor.config import ApiConfig, Config
from fund_monitor.data.models import ClientType, DailyBar, NavInfo, Quote
from fund_monitor.data.provider import (
    MarketDataProvider,
    TSETMCProvider,
    book_at,
    parse_client_type_live,
    parse_price_band,
    parse_quote,
)
from fund_monitor.data.storage import Storage
from fund_monitor.data.update import latest_completed_trading_day, update_all

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
TEHRAN = ZoneInfo("Asia/Tehran")


def _fixture(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


# -- parsers on real responses ------------------------------------------------
def test_info_semantics_and_trading_state():
    q = parse_quote(_fixture("info_ahrom.json"))
    assert q is not None
    assert q.close == 84243.0          # pClosing: official close
    assert q.last == 86161.0           # pDrCotVal: last trade
    assert q.prev_close == 84243.0     # priceYesterday
    assert q.date == 20261110 and q.h_even == 61119  # Tehran local HHMMSS
    assert q.state_code == "A " and q.state_title == "مجاز" and q.tradable is True
    assert q.ins_code == ""            # body says "0": callers must use the requested code


def test_halted_state_is_not_tradable():
    payload = _fixture("info_ahrom.json")
    payload["closingPriceInfo"]["instrumentState"].update(cEtaval="IS", cEtavalTitle="ممنوع-متوقف")
    q = parse_quote(payload)
    assert q is not None and q.tradable is False and q.state_title == "ممنوع-متوقف"


def test_client_type_live_fixture():
    live = parse_client_type_live(_fixture("client_type_live_ahrom.json"), "X")
    assert live is not None
    assert live.buy_i_volume == 35252604.0 and live.sell_i_volume == 44988246.0
    assert live.buy_i_count == 926 and live.sell_n_count == 11
    assert parse_client_type_live({"clientType": {}}, "X") is None


def test_book_history_replayed_not_first_rows():
    history = _fixture("bestlimits_ahrom_20261109.json")["bestLimitsHistory"]
    end = book_at(history)["bestLimits"]
    assert [r["number"] for r in end] == sorted({r["number"] for r in end})
    level1 = end[0]
    # The last level-1 update of the day (14:23:47) is the closing buy queue at 86161.
    assert level1["number"] == 1 and level1["pMeDem"] == 86161.0 and level1["qTitMeDem"] == 8618238
    early = book_at(history, 90000)["bestLimits"]
    assert all(r["hEven"] <= 90000 for r in early)
    # The agent's parser replays the log too (it used to take the first raw rows).
    book = parse_order_book({"bestLimitsHistory": history})
    assert book.bids and book.bids[0].price == 86161.0


def test_price_band_parser():
    assert parse_price_band({"x": {"staticThreshold": {"psGelStaMax": 106.0, "psGelStaMin": 94.0}}}) == (94.0, 106.0)
    assert parse_price_band({"x": {}}) is None
    assert parse_price_band({"psGelStaMax": 0, "psGelStaMin": 0}) is None


# -- disabled endpoints make no request ---------------------------------------
def _mock_provider(handler, **endpoints) -> TSETMCProvider:
    api = ApiConfig.model_validate({"rate_limit_delay_seconds": 0, "retries": 1,
                                    "endpoints": endpoints})
    client = httpx.Client(base_url=api.base_url, transport=httpx.MockTransport(handler))
    return TSETMCProvider(api, client=client)


def test_unverified_endpoints_are_disabled_by_default():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={})

    p = _mock_provider(handler)
    assert p.get_client_type_live("X") is None
    assert p.get_order_book_history("X", 20261109) is None
    assert p.get_price_band("X") is None
    assert calls == [] and p.request_count == 0


def test_configured_endpoint_is_called_and_parsed():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/ClientType/GetClientType/X/1/0")
        return httpx.Response(200, json=_fixture("client_type_live_ahrom.json"))

    p = _mock_provider(handler, client_type_live="ClientType/GetClientType/{ins_code}/1/0")
    live = p.get_client_type_live("X")
    assert live is not None and live.buy_i_count == 926 and p.request_count == 1


# -- update_all ------------------------------------------------------------------
class CountingProvider(MarketDataProvider):
    """Fake TSETMC: every call counts as one request, like the real provider."""

    def __init__(self, days: list[int], halted: set[str] | None = None, band: bool = False):
        self.days = days
        self.halted = halted or set()
        self.band = band
        self.request_count = 0
        self.calls: list[str] = []

    def _hit(self, name: str) -> None:
        self.request_count += 1
        self.calls.append(name)

    def search_instruments(self, term):
        self._hit("search")
        return []

    def get_daily_history(self, ins_code):
        self._hit("daily")
        prev = 1000.0
        bars = []
        for d in self.days:
            bars.append(DailyBar(d, prev, prev + 5, prev - 5, prev + 1, prev + 1, prev, 1e6, 1e9, 10))
            prev += 1
        return bars

    def get_last_price(self, ins_code):
        self._hit("info")
        halted = ins_code in self.halted
        return Quote(ins_code, self.days[-1], 1001.0, 1000.0, 990.0, 10.0, 995.0, 1005.0, 985.0,
                     1e6, 1e9, 10, state_code="IS" if halted else "A ",
                     state_title="متوقف" if halted else "مجاز", h_even=123000)

    def get_adjustments(self, ins_code):
        self._hit("adjustments")
        return []

    def get_share_changes(self, ins_code):
        self._hit("share_changes")
        return []

    def get_nav(self, ins_code):
        self._hit("nav")
        return NavInfo(ins_code, self.days[-1], 1100.0, 1110.0)

    def get_client_type_history(self, ins_code, date):
        self._hit("flow")
        return ClientType(ins_code, date, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1)

    def get_order_book(self, ins_code):
        self._hit("book")
        return {"bestLimits": []}

    def get_price_band(self, ins_code):
        if not self.band:
            return None
        self._hit("band")
        return (931.0, 1049.0)


def _config(tmp_path, n: int = 9) -> Config:
    funds = [{"symbol": f"F{i}", "ins_code": f"IC{i}", "start_date": "2026-01-01"} for i in range(n)]
    return Config.model_validate({"app": {"database_path": str(tmp_path / "u.db").replace("\\", "/")},
                                  "funds": funds})


AFTER_CLOSE = dt.datetime(2026, 11, 11, 14, 0, tzinfo=TEHRAN)   # Wednesday
IN_SESSION = dt.datetime(2026, 11, 11, 10, 0, tzinfo=TEHRAN)


def test_latest_completed_trading_day():
    assert latest_completed_trading_day(AFTER_CLOSE, set()) == 20261111
    assert latest_completed_trading_day(IN_SESSION, set()) == 20261110
    friday = dt.datetime(2026, 11, 13, 15, 0, tzinfo=TEHRAN)
    assert latest_completed_trading_day(friday, set()) == 20261111


def test_full_update_for_9_funds_stays_within_60_requests(tmp_path):
    config = _config(tmp_path)
    provider = CountingProvider([20261109, 20261110, 20261111], halted={"IC3"})
    with Storage(config.app.database_path) as storage:
        first = update_all(config, provider, storage, now=AFTER_CLOSE)
        # daily, NAV, flow, info, adjustments, share changes + the closing book: the budget
        # caps the first run at 60; what did not fit comes on the next run.
        assert first["requests"] <= 60
        assert provider.calls.count("book") >= 8  # closing book stored after the close
        f3 = next(f for f in first["funds"] if f["symbol"] == "F3")
        assert f3["tradable"] is False and f3["state_title"] == "متوقف"
        state = storage.get_market_state("IC3")
        assert state["tradable"] == 0 and state["state_code"] == "IS"
        assert state["prev_close"] == 990.0
        assert state["band_source"].startswith("prev_close") and state["band_lo"] < 990.0 < state["band_hi"]
        assert storage.get_latest_nav("IC0") is not None
        second = update_all(config, provider, storage, now=AFTER_CLOSE)
        assert second["requests"] <= 60
        third = update_all(config, provider, storage, now=AFTER_CLOSE)
        assert third["requests"] == 9 * 2  # info + NAV only: everything else is up to date
        assert provider.calls.count("book") == 9  # one closing book per fund per day


def test_session_run_fetches_book_and_uses_exchange_band(tmp_path):
    config = _config(tmp_path, n=2)
    provider = CountingProvider([20261109, 20261110], band=True)
    with Storage(config.app.database_path) as storage:
        res = update_all(config, provider, storage, now=IN_SESSION)
        assert provider.calls.count("book") == 2
        assert all(f["band_source"] == "exchange" for f in res["funds"])
        assert storage.get_market_state("IC0")["band_hi"] == 1049.0


def test_budget_is_enforced(tmp_path):
    config = _config(tmp_path)
    provider = CountingProvider([20261109, 20261110, 20261111])
    with Storage(config.app.database_path) as storage:
        res = update_all(config, provider, storage, now=AFTER_CLOSE, budget=10)
    assert res["requests"] <= 10
    assert any("budget" in s for f in res["funds"] for s in f["skipped"])


# -- probe script ----------------------------------------------------------------
def _load_probe():
    spec = importlib.util.spec_from_file_location("probe_tsetmc", ROOT / "scripts" / "probe_tsetmc.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_probe_marks_only_complete_responses_verified(tmp_path, monkeypatch, capsys):
    probe = _load_probe()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "GetClosingPriceInfo" in path:
            return httpx.Response(200, json=_fixture("info_ahrom.json"))
        if "GetClientType/" in path:
            return httpx.Response(200, json=_fixture("client_type_live_ahrom.json"))
        if "GetStaticThreshold" in path:
            return httpx.Response(200, json={"staticThreshold": [{"psGelStaMax": 1.0}]})  # one field missing
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(probe.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    code = probe.main(["--out", str(tmp_path), "--date", "20261109"])
    out = capsys.readouterr().out
    report = {r["key"]: r for r in json.loads((tmp_path / "probe_report.json").read_text(encoding="utf-8"))}
    assert code == 0
    assert report["client_type_live"]["verdict"] == "VERIFIED"
    assert report["static_threshold"]["verdict"] == "NOT VERIFIED"
    assert report["static_threshold"]["missing"] == ["psGelStaMin"]
    assert report["trades"]["status"] == 404
    assert (tmp_path / "probe_client_type_live_ahrom.json").exists()
    assert 'client_type_live: "ClientType/GetClientType/{ins_code}/1/0"' in out
    assert "static_threshold:" not in out.split("Add these lines")[-1]


def test_probe_reports_unreachable_network(tmp_path, monkeypatch):
    probe = _load_probe()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("blocked")

    real_client = httpx.Client
    monkeypatch.setattr(probe.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(probe.time, "sleep", lambda s: None)
    assert probe.main(["--out", str(tmp_path)]) == 2


@pytest.mark.live
def test_probe_live(tmp_path):
    assert _load_probe().main(["--out", str(tmp_path)]) == 0
