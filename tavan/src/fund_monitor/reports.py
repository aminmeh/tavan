"""Build Persian text reports (per fund and combined).

Reports combine: last price, NAV and bubble, percent change from the start date,
the technical verdict and top reasons, stop-loss levels, and active alerts.
All user-facing text is Persian with Jalali dates.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fund_monitor.analysis.signals import AnalysisResult
from fund_monitor.config import FundConfig
from fund_monitor.dates import gregorian_int_to_jalali
from fund_monitor.risk.stoploss import StopLossReport
from fund_monitor.text import format_number, format_pct, format_price
from fund_monitor.tracking.pct_alerts import PctSnapshot

DISCLAIMER = (
    "⚠️ این گزارش صرفاً اطلاع‌رسانی است و توصیه مالی نیست. "
    "صندوق‌های اهرمی پرریسک‌اند و ممکن است به‌سرعت افت کنند."
)


@dataclass
class FundReportData:
    """All inputs needed to render one fund's report."""

    fund: FundConfig
    last_price: float
    last_date: int
    daily_change_pct: float | None = None
    nav: float | None = None
    bubble_pct: float | None = None
    pct_snapshot: PctSnapshot | None = None
    analysis: AnalysisResult | None = None
    stops: StopLossReport | None = None
    flow: Any | None = None
    previous: dict[str, Any] | None = None
    stale: bool = False
    active_alerts: list[str] = field(default_factory=list)


def _bubble_line(data: FundReportData) -> str:
    if data.nav is None or data.bubble_pct is None:
        return "NAV: نامشخص"
    return f"NAV: {format_price(data.nav)} | حباب: {format_pct(data.bubble_pct)}"


def build_fund_report(data: FundReportData) -> str:
    """Render a detailed Persian report for a single fund."""
    fund = data.fund
    lines: list[str] = []
    lines.append(f"📊 {fund.label} ({fund.symbol})")
    if data.stale:
        lines.append("⚠️ داده قدیمی است؛ نتایج ممکن است به‌روز نباشند.")
    lines.append(f"تصمیم امروز: {_stance(data)}")
    lines.append(f"قیمت آخرین معامله: {format_price(data.last_price)} — {gregorian_int_to_jalali(data.last_date)}")
    if data.daily_change_pct is not None:
        lines.append(f"تغییر روزانه: {format_pct(data.daily_change_pct)}")
    lines.append(_bubble_line(data))

    if data.pct_snapshot is not None:
        snap = data.pct_snapshot
        lines.append(
            f"تغییر از تاریخ شروع ({gregorian_int_to_jalali(snap.base_date)}): "
            f"{format_pct(snap.pct_change)} (قیمت پایه {format_price(snap.base_price)})"
        )
    else:
        lines.append("تغییر از تاریخ شروع: نامشخص")

    if data.analysis is not None:
        lines.append(f"سیگنال: {data.analysis.verdict} (امتیاز {format_number(data.analysis.score, 1)})")
        lines.append(f"اطمینان تحلیل: {format_pct(data.analysis.confidence * 100)}")
        if data.analysis.reasons:
            lines.append("دلایل:")
            for reason in data.analysis.reasons[:5]:
                lines.append(f"  • {reason}")
        if data.analysis.skipped:
            skipped_txt = "، ".join(
                f"{name} ({data.analysis.skipped_reasons.get(name, 'نامشخص')})"
                for name in data.analysis.skipped
            )
            lines.append(f"دسته‌های محاسبه‌نشده: {skipped_txt}")
    else:
        lines.append("سیگنال: نامشخص")

    if data.flow is not None:
        if getattr(data.flow, "available", False):
            lines.append(
                f"جریان پول حقیقی: {data.flow.verdict} "
                f"(امتیاز {format_number(data.flow.score, 1)})"
            )
            for reason in data.flow.reasons[:3]:
                lines.append(f"  • {reason}")
        else:
            lines.append("جریان پول حقیقی: داده حقیقی/حقوقی موجود نیست.")

    if data.analysis is not None:
        regime = data.analysis.indicators.get("regime") or {}
        drawdown = regime.get("drawdown") or {}
        if regime:
            lines.append(
                f"رژیم بازار: {regime.get('regime', '-')} | "
                f"افت فعلی: {format_pct(drawdown.get('current_drawdown_pct'))} | "
                f"روز از آخرین سقف: {format_number(drawdown.get('days_since_high'))}"
            )
        avwap = (data.analysis.indicators.get("levels") or {}).get("anchored_vwap")
        if avwap:
            lines.append(f"VWAP لنگرشده (میانگین بهای بازار): {format_price(avwap)}")

    if data.stops is not None:
        stops = data.stops
        lines.append("حدود ضرر (Stop-Loss):")
        if stops.manual is not None:
            lines.append(
                f"  • دستی: {format_price(stops.manual.price)} "
                f"(فاصله {format_pct(stops.manual.distance_pct)})"
            )
        for level in stops.suggested:
            lines.append(
                f"  • {_method_label(level.method)}: {format_price(level.price)} "
                f"(فاصله {format_pct(level.distance_pct)})"
            )
        if stops.trailing_stop is not None:
            lines.append(f"  • حد ضرر متحرک: {format_price(stops.trailing_stop)}")
        if stops.triggered:
            lines.append("  ⛔ قیمت به حد ضرر رسیده یا از آن پایین‌تر است!")

    if data.active_alerts:
        lines.append("هشدارهای فعال:")
        for alert in data.active_alerts:
            lines.append(f"  • {alert}")

    lines.append(DISCLAIMER)
    return "\n".join(lines)


def _method_label(method: str) -> str:
    return {
        "atr": "بر پایه ATR",
        "swing_low": "کف اخیر",
        "percent": "درصدی",
        "manual": "دستی",
        "manual_pct": "دستی (درصدی)",
    }.get(method, method)


def build_combined_report(reports: list[FundReportData], title: str) -> str:
    """Render a compact combined message followed by per-fund detail."""
    lines: list[str] = [f"📈 {title}", ""]
    for data in reports:
        verdict = data.analysis.verdict if data.analysis else "نامشخص"
        pct = format_pct(data.pct_snapshot.pct_change) if data.pct_snapshot else "-"
        lines.append(
            f"• {data.fund.label}: {format_price(data.last_price)} | "
            f"تغییر از شروع {pct} | {verdict}"
        )
    lines.append("")
    lines.append("— جزئیات —")
    for data in reports:
        lines.append("")
        lines.append(build_fund_report(data))
    lines.append("")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def _stance(data: FundReportData) -> str:
    verdict = data.analysis.verdict if data.analysis else ""
    flow_label = data.flow.label if (data.flow is not None and getattr(data.flow, "available", False)) else ""
    if verdict == "فروش قوی" or (verdict == "فروش" and flow_label == "خروج"):
        return "خروج"
    if verdict == "فروش":
        return "کاهش"
    if verdict in {"خرید قوی", "خرید"} and flow_label != "خروج":
        return "افزایش"
    return "نگهداری"


def _nearest_threshold(data: FundReportData) -> tuple[float, float] | None:
    if data.pct_snapshot is None or not data.fund.thresholds:
        return None
    pct = data.pct_snapshot.pct_change
    nearest = min(data.fund.thresholds, key=lambda t: abs(t - pct))
    return nearest, nearest - pct


def build_decision_card(data: FundReportData) -> str:
    """One-screen Persian decision card for a fund."""
    stance = _stance(data)
    lines = [f"🧭 کارت تصمیم — {data.fund.label}", f"امروز: {stance}"]

    reasons: list[str] = []
    if data.analysis:
        reasons.extend(data.analysis.reasons[:3])
    if data.flow is not None and getattr(data.flow, "available", False):
        reasons.extend(data.flow.reasons[:2])
    seen: list[str] = []
    for reason in reasons:
        if reason not in seen:
            seen.append(reason)
    if seen:
        lines.append("دلایل کلیدی:")
        for reason in seen[:3]:
            lines.append(f"  • {reason}")

    lines.append("سطوح کلیدی:")
    levels = (data.analysis.indicators.get("levels") if data.analysis else {}) or {}
    support = (levels.get("support") or [None])[0]
    resistance = (levels.get("resistance") or [None])[0]
    if support:
        lines.append(f"  • نزدیک‌ترین حمایت: {format_price(support)}")
    if resistance:
        lines.append(f"  • نزدیک‌ترین مقاومت: {format_price(resistance)}")
    avwap = levels.get("anchored_vwap")
    if avwap:
        lines.append(f"  • VWAP لنگرشده: {format_price(avwap)}")
    if data.stops is not None and data.stops.active_stop is not None:
        dist = (data.last_price - data.stops.active_stop) / data.last_price * 100
        lines.append(
            f"  • حد ضرر فعال: {format_price(data.stops.active_stop)} "
            f"(فاصله {format_pct(dist)})"
        )

    if data.flow is not None and getattr(data.flow, "available", False):
        metrics = data.flow.metrics
        lines.append(
            f"جریان پول: {data.flow.verdict} | تداوم {format_number(metrics.get('persistence_days'))} روز"
        )
    else:
        lines.append("جریان پول: داده حقیقی/حقوقی موجود نیست.")

    if data.analysis:
        bubble = data.analysis.indicators.get("bubble") or {}
        if bubble.get("bubble_label"):
            pct = bubble.get("bubble_percentile")
            pct_txt = f"صدک {format_number(pct * 100)}٪؛ " if pct is not None else ""
            lines.append(f"حباب: {bubble['bubble_label']} ({pct_txt}NAV تقریبی: pRedTran)")
        regime = (data.analysis.indicators.get("regime") or {}).get("regime")
        if regime:
            lines.append(f"رژیم بازار: {regime}")

    if data.pct_snapshot is not None:
        lines.append(f"تغییر از شروع: {format_pct(data.pct_snapshot.pct_change)}")
        nearest = _nearest_threshold(data)
        if nearest is not None:
            threshold, distance = nearest
            lines.append(
                f"نزدیک‌ترین آستانه: {format_pct(threshold)} "
                f"(فاصله {format_pct(distance)} واحد درصد)"
            )

    if data.previous:
        changes: list[str] = []
        if data.previous.get("verdict") and data.analysis and data.previous["verdict"] != data.analysis.verdict:
            changes.append(f"سیگنال از «{data.previous['verdict']}» به «{data.analysis.verdict}»")
        cur_flow = data.flow.label if (data.flow is not None and getattr(data.flow, "available", False)) else None
        if data.previous.get("flow_label") and cur_flow and data.previous["flow_label"] != cur_flow:
            changes.append(f"جریان پول از «{data.previous['flow_label']}» به «{cur_flow}»")
        if changes:
            lines.append("تغییر نسبت به دیروز: " + "؛ ".join(changes))

    lines.append(DISCLAIMER)
    return "\n".join(lines)


def decision_card_to_dict(data: FundReportData) -> dict[str, Any]:
    levels = (data.analysis.indicators.get("levels") if data.analysis else {}) or {}
    bubble = (data.analysis.indicators.get("bubble") if data.analysis else {}) or {}
    regime = (data.analysis.indicators.get("regime") if data.analysis else {}) or {}
    nearest = _nearest_threshold(data)
    return {
        "stance": _stance(data),
        "reasons": (data.analysis.reasons[:3] if data.analysis else []),
        "support": (levels.get("support") or [None])[0],
        "resistance": (levels.get("resistance") or [None])[0],
        "anchored_vwap": levels.get("anchored_vwap"),
        "active_stop": data.stops.active_stop if data.stops else None,
        "stop_distance_pct": (
            (data.last_price - data.stops.active_stop) / data.last_price * 100
            if data.stops and data.stops.active_stop
            else None
        ),
        "flow_verdict": data.flow.verdict if data.flow is not None else None,
        "bubble_label": bubble.get("bubble_label"),
        "regime": regime.get("regime"),
        "pct_change": data.pct_snapshot.pct_change if data.pct_snapshot else None,
        "nearest_threshold": nearest[0] if nearest else None,
        "threshold_distance": nearest[1] if nearest else None,
        "previous": data.previous,
    }


def build_fund_report_data(
    fund: FundConfig,
    *,
    last_price: float,
    last_date: int,
    daily_change_pct: float | None,
    nav: float | None,
    pct_snapshot: PctSnapshot | None,
    analysis: AnalysisResult | None,
    stops: StopLossReport | None,
    active_alerts: list[str] | None = None,
    flow: Any | None = None,
    previous: dict[str, Any] | None = None,
    stale: bool = False,
) -> FundReportData:
    """Assemble a ``FundReportData`` and compute the bubble percentage."""
    bubble_pct: float | None = None
    if nav and nav > 0 and last_price > 0:
        bubble_pct = (last_price / nav - 1.0) * 100.0
    return FundReportData(
        fund=fund,
        last_price=last_price,
        last_date=last_date,
        daily_change_pct=daily_change_pct,
        nav=nav,
        bubble_pct=bubble_pct,
        pct_snapshot=pct_snapshot,
        analysis=analysis,
        stops=stops,
        flow=flow,
        previous=previous,
        stale=stale,
        active_alerts=active_alerts or [],
    )


def report_to_dict(data: FundReportData) -> dict[str, Any]:
    """Serialise a fund report for the web API."""
    return {
        "symbol": data.fund.symbol,
        "label": data.fund.label,
        "last_price": data.last_price,
        "last_date": data.last_date,
        "last_date_jalali": gregorian_int_to_jalali(data.last_date),
        "as_of": gregorian_int_to_jalali(data.last_date),  # same key as the live board
        "daily_change_pct": data.daily_change_pct,
        "nav": data.nav,
        "bubble_pct": data.bubble_pct,
        "pct_change": data.pct_snapshot.pct_change if data.pct_snapshot else None,
        "base_date": data.pct_snapshot.base_date if data.pct_snapshot else None,
        "verdict": data.analysis.verdict if data.analysis else None,
        "score": data.analysis.score if data.analysis else None,
        "confidence": data.analysis.confidence if data.analysis else 0.0,
        "skipped": data.analysis.skipped if data.analysis else [],
        "skipped_reasons": data.analysis.skipped_reasons if data.analysis else {},
        "reasons": data.analysis.reasons if data.analysis else [],
        "nav_source": (
            (data.analysis.indicators.get("bubble") or {}).get("nav_source")
            if data.analysis
            else None
        ),
        "stale": data.stale,
        "stops": _stops_to_dict(data.stops),
        "flow": _flow_to_dict(data.flow),
        "regime": (data.analysis.indicators.get("regime") if data.analysis else None),
        "bubble_label": (
            (data.analysis.indicators.get("bubble") or {}).get("bubble_label")
            if data.analysis
            else None
        ),
        "anchored_vwap": (
            (data.analysis.indicators.get("levels") or {}).get("anchored_vwap")
            if data.analysis
            else None
        ),
        "active_alerts": data.active_alerts,
    }


def _flow_to_dict(flow: Any | None) -> dict[str, Any] | None:
    if flow is None:
        return None
    return {
        "available": getattr(flow, "available", False),
        "verdict": getattr(flow, "verdict", None),
        "label": getattr(flow, "label", None),
        "score": getattr(flow, "score", None),
        "reasons": getattr(flow, "reasons", []),
        "metrics": getattr(flow, "metrics", {}),
    }


def _stops_to_dict(stops: StopLossReport | None) -> dict[str, Any] | None:
    if stops is None:
        return None
    position = stops.position
    return {
        "manual": (
            {"price": stops.manual.price, "distance_pct": stops.manual.distance_pct}
            if stops.manual
            else None
        ),
        "suggested": [
            {
                "method": lv.method,
                "price": lv.price,
                "distance_pct": lv.distance_pct,
                "informational": lv.informational,
            }
            for lv in stops.suggested
        ],
        "initial": position.initial_stop if position else None,
        "trailing": stops.trailing_stop,
        "active": stops.active_stop,
        "triggered": stops.triggered,
        "trigger_on": stops.trigger_on,
        "entry_price": position.entry_price if position else None,
        "entry_date": position.entry_date if position else None,
    }
