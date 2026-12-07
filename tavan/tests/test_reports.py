"""Persian report-building tests."""
from __future__ import annotations

from fund_monitor.analysis.signals import AnalysisResult
from fund_monitor.config import FundConfig
from fund_monitor.reports import (
    DISCLAIMER,
    build_combined_report,
    build_decision_card,
    build_fund_report,
    build_fund_report_data,
    decision_card_to_dict,
    report_to_dict,
)
from fund_monitor.risk.stoploss import StopLevel, StopLossReport
from fund_monitor.tracking.pct_alerts import PctSnapshot


def _data():
    fund = FundConfig(symbol="اهرم", display_name="اهرم", start_date="2025-01-01")
    snapshot = PctSnapshot(
        ins_code="X",
        start_date=20250823,
        base_date=20250823,
        base_price=10000,
        latest_date=20261109,
        latest_price=15000,
        pct_change=50.0,
        base_source="exact",
    )
    analysis = AnalysisResult(
        score=42.0,
        verdict="خرید",
        reasons=["قیمت بالای میانگین ۵۰ روزه است."],
    )
    stops = StopLossReport(
        current_price=15000,
        manual=StopLevel("manual", 14000, 6.67, "قیمت دستی"),
        suggested=[StopLevel("atr", 13500, 10.0, "2×ATR")],
        trailing_stop=13000,
        active_stop=14000,
        triggered=False,
    )
    return build_fund_report_data(
        fund,
        last_price=15000,
        last_date=20261109,
        daily_change_pct=1.5,
        nav=12000,
        pct_snapshot=snapshot,
        analysis=analysis,
        stops=stops,
        active_alerts=["افزایش فراتر از +۲۰.۰۰%"],
    )


def test_fund_report_contains_key_fields():
    text = build_fund_report(_data())
    assert "اهرم" in text
    assert "1405-08-18" in text  # Jalali date of 20261109
    assert "خرید" in text
    assert "حباب" in text
    assert "حدود ضرر" in text
    assert DISCLAIMER in text


def test_bubble_computed():
    data = _data()
    assert data.bubble_pct == 25.0  # 15000/12000 - 1


def test_combined_report():
    text = build_combined_report([_data()], "گزارش آزمایشی")
    assert "گزارش آزمایشی" in text
    assert "جزئیات" in text
    assert "اهرم" in text


def test_report_to_dict():
    d = report_to_dict(_data())
    assert d["symbol"] == "اهرم"
    assert d["last_date_jalali"] == "1405-08-18"
    assert d["verdict"] == "خرید"
    assert d["stops"]["active"] == 14000
    assert d["active_alerts"]


def test_decision_card():
    data = _data()
    card = build_decision_card(data)
    assert "کارت تصمیم" in card
    assert "افزایش" in card  # buy verdict -> increase stance
    d = decision_card_to_dict(data)
    assert d["stance"] == "افزایش"
    assert d["active_stop"] == 14000
    assert d["stop_distance_pct"] is not None


def test_report_without_nav():
    fund = FundConfig(symbol="X", start_date="2025-01-01")
    data = build_fund_report_data(
        fund,
        last_price=100,
        last_date=20261109,
        daily_change_pct=None,
        nav=None,
        pct_snapshot=None,
        analysis=None,
        stops=None,
    )
    text = build_fund_report(data)
    assert "NAV: نامشخص" in text
    assert "سیگنال: نامشخص" in text
