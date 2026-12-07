"""SQLite storage tests: schema, upsert/no-duplicate, incremental, nav, alerts."""
from __future__ import annotations

from fund_monitor.data.models import Adjustment, DailyBar, NavInfo, SearchResult
from fund_monitor.data.storage import Storage


def _bar(date: int, close: float) -> DailyBar:
    return DailyBar(
        date=date,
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


def test_schema_tables_created(storage: Storage):
    cur = storage._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    )
    names = {row["name"] for row in cur.fetchall()}
    for expected in {
        "prices",
        "nav",
        "adjustments",
        "alert_state",
        "analysis_results",
        "instruments",
        "symbol_cache",
        "meta",
    }:
        assert expected in names


def test_upsert_prices_no_duplicates(storage: Storage):
    bars = [_bar(20260101, 10), _bar(20260102, 11), _bar(20260103, 12)]
    assert storage.upsert_prices("X", bars) == 3
    assert storage.count_prices("X") == 3
    # Re-inserting the same days adds nothing.
    assert storage.upsert_prices("X", bars) == 0
    assert storage.count_prices("X") == 3


def test_upsert_prices_updates_existing(storage: Storage):
    storage.upsert_prices("X", [_bar(20260101, 10)])
    storage.upsert_prices("X", [_bar(20260101, 99)])
    df = storage.get_prices_df("X")
    assert len(df) == 1
    assert df.iloc[0]["close"] == 99


def test_incremental_new_rows(storage: Storage):
    storage.upsert_prices("X", [_bar(20260101, 10), _bar(20260102, 11)])
    assert storage.get_max_price_date("X") == 20260102
    new = storage.upsert_prices(
        "X", [_bar(20260101, 10), _bar(20260102, 11), _bar(20260103, 12)]
    )
    assert new == 1
    assert storage.count_prices("X") == 3


def test_prices_df_sorted_ascending(storage: Storage):
    storage.upsert_prices("X", [_bar(20260103, 12), _bar(20260101, 10), _bar(20260102, 11)])
    df = storage.get_prices_df("X")
    assert list(df["date"]) == [20260101, 20260102, 20260103]


def test_nav_roundtrip(storage: Storage):
    storage.upsert_nav("X", NavInfo(ins_code="X", date=20260101, redeem=100.0, subscribe=101.0))
    storage.upsert_nav("X", NavInfo(ins_code="X", date=20260102, redeem=105.0, subscribe=106.0))
    latest = storage.get_latest_nav("X")
    assert latest is not None
    assert latest.date == 20260102
    assert latest.redeem == 105.0
    assert len(storage.get_nav_df("X")) == 2


def test_adjustments_roundtrip(storage: Storage):
    adj = [Adjustment(date=20260101, raw={"dEven": 20260101, "x": 1})]
    assert storage.upsert_adjustments("X", adj) == 1
    assert storage.upsert_adjustments("X", adj) == 0
    got = storage.get_adjustments("X")
    assert len(got) == 1
    assert got[0].raw["x"] == 1


def test_alert_state(storage: Storage):
    assert storage.get_alert_state("X", 20.0) is None
    storage.set_alert_state("X", 20.0, armed=False, last_fired_date=20260101, last_value=25.0)
    state = storage.get_alert_state("X", 20.0)
    assert state is not None
    assert state["armed"] == 0
    assert state["last_fired_date"] == 20260101
    # Re-arm preserves the last fired date.
    storage.set_alert_state("X", 20.0, armed=True, last_value=5.0)
    state = storage.get_alert_state("X", 20.0)
    assert state["armed"] == 1
    assert state["last_fired_date"] == 20260101


def test_analysis_roundtrip(storage: Storage):
    storage.save_analysis("X", 20260101, "buy", 42.0, {"reasons": ["rsi"]})
    got = storage.get_analysis("X", 20260101)
    assert got is not None
    assert got["verdict"] == "buy"
    assert got["score"] == 42.0
    assert got["payload"]["reasons"] == ["rsi"]


def test_instrument_and_symbol_cache(storage: Storage):
    storage.upsert_instrument(SearchResult("123", "اهرم", "صندوق اهرم", 1), "now")
    inst = storage.get_instrument("123")
    assert inst["ticker"] == "اهرم"

    from fund_monitor.data.models import ResolutionResult

    res = ResolutionResult(term="اهرم", ins_code="123", ticker="اهرم", name="صندوق اهرم")
    storage.cache_symbol("اهرم", res, "now")
    cached = storage.get_cached_symbol("اهرم")
    assert cached is not None
    assert cached.ins_code == "123"
