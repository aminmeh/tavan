"""verify_indicators.py stays green: app == independent reference on a fixture DB.

The fixture is built through the real update_all path (fake TSETMC provider) and
contains the cases that broke before: days locked at the limit (high == low, which
made CMF fall back to an older day), no-trade days stored with open/high/low = 0,
an anchored start date, 40 NAV days and money-flow rows.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from fund_monitor.config import load_config
from fund_monitor.data.models import ClientType, DailyBar, NavInfo, Quote
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.data.storage import Storage
from fund_monitor.data.update import update_all
from fund_monitor.market_rules import MarketRules, band

ROOT = Path(__file__).resolve().parents[1]
TEHRAN = ZoneInfo("Asia/Tehran")
LAST_DAY = dt.date(2026, 11, 11)  # Wednesday
RULES = MarketRules()


def _trading_days(n: int) -> list[int]:
    out, day = [], LAST_DAY
    while len(out) < n:
        if day.weekday() not in (3, 4):
            out.append(day.year * 10000 + day.month * 100 + day.day)
        day -= dt.timedelta(days=1)
    return sorted(out)


def _bars(start_price: float, n: int = 260) -> list[DailyBar]:
    bars, prev = [], start_price
    for i, d in enumerate(_trading_days(n)):
        if i % 37 == 20:  # market closure: TSETMC stores volume 0 and open/high/low 0
            bars.append(DailyBar(d, 0.0, 0.0, 0.0, prev, prev, prev, 0.0, 0.0, 0.0))
            continue
        lo, hi = band(prev, RULES, date=d)  # the band in force on that day (3/4/6 %)
        if i in (n - 7, n - 30):  # locked at limit-up all day: high == low
            close = hi
            bars.append(DailyBar(d, hi, hi, hi, hi, hi, prev, 2e5, hi * 2e5, 40))
        else:
            close = float(min(max(round(prev * (1.011 if i % 4 else 0.988)), lo + 1), hi - 1))
            op = float(min(max(round(prev * 1.002), lo), hi))
            high = float(min(max(op, close) + 25, hi))
            low = float(max(min(op, close) - 25, lo))
            vol = 1e6 + 1000 * (i % 13)
            # Traded value: a VWAP inside the day's range (not the typical price).
            vwap_day = low + (high - low) * (0.35 + 0.3 * ((i % 5) / 4))
            bars.append(DailyBar(d, op, high, low, close, close + 3, prev, vol, vol * vwap_day, 300))
        prev = close
    return bars


class FixtureProvider(MarketDataProvider):
    def __init__(self, starts: dict[str, float]):
        self.data = {code: _bars(p) for code, p in starts.items()}
        self.request_count = 0

    def search_instruments(self, term):
        return []

    def get_daily_history(self, ins_code):
        self.request_count += 1
        return list(self.data[ins_code])

    def get_last_price(self, ins_code):
        self.request_count += 1
        b = self.data[ins_code][-1]
        return Quote(ins_code, b.date, b.last, b.close, b.prev_close, b.close - b.prev_close, b.open,
                     b.high, b.low, b.volume, b.value, b.trades, state_code="A ", state_title="مجاز",
                     h_even=150500)

    def get_adjustments(self, ins_code):
        return []

    def get_share_changes(self, ins_code):
        return []

    def get_nav(self, ins_code):
        self.request_count += 1
        b = self.data[ins_code][-1]
        return NavInfo(ins_code, b.date, b.close * 1.07, b.close * 1.08)

    def get_client_type_history(self, ins_code, date):
        return ClientType(ins_code, date, 7e5, 3e5, 7e9, 3e9, 5e5, 5e5, 5e9, 5e9, 400, 5, 300, 8)

    def get_order_book(self, ins_code):
        return None


def _load_verify():
    spec = importlib.util.spec_from_file_location("verify_indicators", ROOT / "scripts" / "verify_indicators.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_verify_indicators_all_pass_on_fixture_db(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(ROOT)  # skills/ are seeded from the repo
    db = tmp_path / "fixture.db"
    cfg_path = tmp_path / "config.yaml"
    funds = [{"symbol": "صندوق‌الف", "ins_code": "ICA", "start_date": "1405-01-15"},
             {"symbol": "صندوق‌ب", "ins_code": "ICB", "start_date": "1404-12-01"}]
    cfg_path.write_text(yaml.safe_dump({"app": {"database_path": str(db)}, "funds": funds},
                                       allow_unicode=True), encoding="utf-8")
    config = load_config(str(cfg_path), load_env=False)
    provider = FixtureProvider({"ICA": 40000.0, "ICB": 21000.0})
    with Storage(config.app.database_path) as storage:
        # 40 NAV days and money flow for every traded day, like a fund with history.
        for code, bars in provider.data.items():
            traded = [b for b in bars if b.volume > 0]
            for b in traded[-40:]:
                storage.upsert_nav(code, NavInfo(code, b.date, b.close * 1.07, b.close * 1.08))
            storage.upsert_client_type(code, [provider.get_client_type_history(code, b.date) for b in traded])
        summary = update_all(config, provider, storage, now=dt.datetime(2026, 11, 11, 15, 0, tzinfo=TEHRAN))
    assert all(not f["errors"] for f in summary["funds"]), summary

    out = tmp_path / "report.txt"
    code = _load_verify().main(["--config", str(cfg_path), "--db", str(db), "--out", str(out)])
    report = out.read_text(encoding="utf-8")
    total = [line for line in report.splitlines() if line.startswith("TOTAL")][0]
    assert code == 0, report
    assert "| FAIL 0 |" in total and total.endswith("NOT SHOWN 0"), total
    assert "OLDER day" not in report and "/#live snapshot" not in report
