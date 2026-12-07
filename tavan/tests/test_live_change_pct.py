"""Daily change % must use yesterday's close (regression: +8.84 % shown instead of +2.72 %)."""
from __future__ import annotations

import pandas as pd

from fund_monitor.live.analysis import previous_close
from fund_monitor.market_rules import MarketRules, valid_change_pct

# Real rows for اهرم (20261108..20261110); live price on 20261111 09:55 was 91691.
DF = pd.DataFrame({
    "date": [20261108, 20261109, 20261110],
    "close": [81284.0, 84243.0, 89264.0],
})


def test_uses_last_close_when_today_not_stored():
    prev = previous_close({"price": 91691.0}, DF, today=20261111)
    assert prev == 89264.0
    change = valid_change_pct(91691.0, prev, MarketRules())
    assert change is not None and round(change, 2) == 2.72


def test_live_quote_prev_close_wins():
    assert previous_close({"price": 91691.0, "prev_close": 89264.0}, DF, today=20261111) == 89264.0


def test_today_bar_already_stored():
    assert previous_close({"price": 89264.0}, DF, today=20261110) == 84243.0


def test_old_buggy_value_is_rejected_as_impossible():
    # +8.84 % is outside the ±6 % band -> treated as invalid data, not shown.
    assert valid_change_pct(91691.0, 84243.0, MarketRules()) is None
