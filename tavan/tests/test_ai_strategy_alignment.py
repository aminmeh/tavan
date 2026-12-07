"""AI analysis aligned with the active strategy: code-computed exit level / state, explicit
secondary stops, close + date, no «دیروز» when closed, peer-relative bubble, model diagnosis."""
from __future__ import annotations

import json

import httpx
import numpy as np
import pandas as pd

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.llm import build_llm, diagnosis_line
from fund_monitor.agent.store import AgentStore
from fund_monitor.analysis.signals import _bubble_from_series
from fund_monitor.config import Config
from fund_monitor.live.ai import generate_live_ai, rule_violations
from fund_monitor.live.store import LiveStore
from fund_monitor.live.strategy_view import (
    EXIT,
    HOLD,
    NEAR,
    NO_POSITION,
    peer_bubble,
    secondary_stops,
    strategy_exit,
)


def _df(closes: list[float], start: int = 20260101) -> pd.DataFrame:
    import datetime as dt

    d0 = dt.date(start // 10000, start // 100 % 100, start % 100)
    dates = [int((d0 + dt.timedelta(days=i)).strftime("%Y%m%d")) for i in range(len(closes))]
    return pd.DataFrame({"date": dates, "adj_close": closes})


def test_v1_exit_level_is_ema50_and_state_follows_it():
    up = list(np.linspace(100, 160, 80))
    out = strategy_exit(_df(up), "V1", atr=2.0)
    ema50 = pd.Series(up).ewm(span=50, adjust=False, min_periods=50).mean().iloc[-1]
    assert out["exit_level"] == round(ema50) and out["exit_level_name"] == "EMA50"
    assert out["state"] == HOLD and out["distance_pct"] > 0
    near = strategy_exit(_df(up), "V1", atr=(160 - ema50) + 0.5)       # within one ATR
    assert near["state"] == NEAR
    down = up[:-1] + [ema50 - 5]
    assert strategy_exit(_df(down), "V1", atr=2.0)["state"] == EXIT


def test_v7_exit_is_75pct_of_highest_close_since_entry():
    closes = [100.0] * 10 + [200.0, 180.0, 160.0]
    df = _df(closes)
    entry = {"entry_date": int(df["date"].iloc[5]), "entry_price": 100.0, "status": "open"}
    out = strategy_exit(df, "V7", atr=5.0, user_position=entry)
    assert out["highest_close_since_entry"] == 200 and out["exit_level"] == 150
    assert out["state"] == HOLD                                   # 160 - 150 > 1 ATR (5)
    assert strategy_exit(df, "V7", atr=12.0, user_position=entry)["state"] == NEAR
    assert strategy_exit(df, "V7", atr=5.0)["state"] == NO_POSITION and \
        strategy_exit(df, "V7", atr=5.0)["exit_level"] is None


def test_secondary_stops_are_explicit_and_computed():
    rows = {r["name"]: r for r in secondary_stops(93_736.0, 2_000.0, highest_since_entry=None, percent_stop=10.0)}
    assert rows["قیمت پایانی − ۲×ATR14"]["price"] == 89_736
    assert rows["قیمت پایانی − ۳×ATR14"]["price"] == 87_736
    assert rows["قیمت پایانی − 10٪"]["price"] == round(93_736 * 0.9)


def test_peer_relative_bubble_labels_and_positive_veto():
    peers = {"a": -10.0, "b": -12.0, "c": -8.0}
    assert peer_bubble(-9.6, peers)["label"] == "هم‌سطح"
    assert peer_bubble(-4.0, peers)["label"] == "گران‌تر از هم‌گروه‌ها"        # +6 points
    assert peer_bubble(-16.0, peers)["label"] == "ارزان‌تر از هم‌گروه‌ها"      # -6 points
    assert peer_bubble(6.0, peers)["positive_veto"] is True
    assert peer_bubble(-30.0, peers)["positive_veto"] is False              # no absolute "cheap"


def test_negative_bubble_is_not_cheap_with_little_nav_history():
    close = pd.Series([90.0] * 5, index=[20261101, 20261102, 20261103, 20261104, 20261105])
    nav = pd.DataFrame({"date": [20261101, 20261105], "redeem": [100.0, 100.0]})
    score, reasons, metrics = _bubble_from_series(close, nav, {})
    assert score == 0.0 and "ارزان" not in metrics["bubble_label"]
    score, _, _ = _bubble_from_series(close * 1.2, nav, {})                  # +8 %: penalty kept
    assert score < 0


PAYLOAD = {
    "current": {"close": 93736, "date": "1405-08-20", "market_open": False, "previous_close_date": "1405-08-19"},
    "strategy": {"mode": "V1", "exit_level": 88123, "exit_level_name": "EMA50", "state": HOLD},
}
GOOD = """## وضعیت فعلی
قیمت پایانی ۱۴۰۵-۰۸-۲۰: ۹۳٬۷۳۶. روند صعودی است.
## سناریوی صعودی
...
## سناریوی نزولی
...
## سطوح کلیدی
سطح خروج V1 (EMA50): 88,123 — وضعیت نگه‌دار. حد ضرر ۳×ATR: 87,000.
## ریسک‌ها
...
## جمع‌بندی
دارنده تا وقتی پایانی بالای 88123 است نگه دارد.
"""


def test_rule_checks_accept_a_compliant_text_with_persian_digits():
    assert rule_violations(GOOD, PAYLOAD) == []


def test_rule_checks_flag_each_violation():
    bad = GOOD.replace("قیمت پایانی ۱۴۰۵-۰۸-۲۰: ۹۳٬۷۳۶.", "قیمت پایانی دیروز بالا رفت.")
    v = rule_violations(bad, PAYLOAD)
    assert any("وضعیت فعلی" in x for x in v) and any("دیروز" in x for x in v)
    swapped = GOOD.replace("سطح خروج V1 (EMA50): 88,123 — وضعیت نگه‌دار. حد ضرر ۳×ATR: 87,000.",
                           "حد ضرر ۳×ATR: 87,000. سطح خروج V1: 88,123.")
    assert any("شروع نشده" in x for x in rule_violations(swapped, PAYLOAD))
    no_summary = GOOD.replace("دارنده تا وقتی پایانی بالای 88123 است نگه دارد.", "متوازن.")
    assert any("جمع‌بندی" in x for x in rule_violations(no_summary, PAYLOAD))


def _mock_llm(provider: str, body: dict):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    cfg = AgentConfig(provider=provider, model="m-requested", api_key="k", max_tokens=1500)
    return build_llm(cfg, client=httpx.Client(transport=transport))


def test_llm_diagnosis_openai_and_anthropic():
    oa = _mock_llm("openai_compatible", {"model": "gpt-served", "choices": [
        {"message": {"content": "hi"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 1200, "completion_tokens": 1500}})
    assert oa.complete("s", "u", json_mode=False) == "hi"
    assert oa.last_meta["model"] == "gpt-served" and oa.last_meta["finish_reason"] == "length"
    line = diagnosis_line(oa.last_meta)
    assert "provider=openai_compatible" in line and "finish_reason=length" in line and "output=1500" in line
    an = _mock_llm("anthropic", {"model": "claude-served", "stop_reason": "end_turn",
                                 "content": [{"type": "text", "text": "ok"}],
                                 "usage": {"input_tokens": 900, "output_tokens": 400}})
    an.complete("s", "u", json_mode=False)
    assert an.last_meta == {"provider": "anthropic", "model": "claude-served", "requested_model": "m-requested",
                            "finish_reason": "end_turn", "input_tokens": 900, "output_tokens": 400,
                            "max_tokens": 1500}


def test_generate_returns_model_and_stores_diagnosis(tmp_path):
    cfg = Config.model_validate({"app": {"database_path": str(tmp_path / "a.db")}, "funds": []})
    text = GOOD.replace("...", "متن")
    llm = _mock_llm("openai_compatible", {"model": "gpt-served", "choices": [
        {"message": {"content": text}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 20}})
    with LiveStore(cfg.app.database_path) as live, AgentStore(cfg.app.database_path) as agent:
        res = generate_live_ai(live, agent, cfg, "اهرم", dict(PAYLOAD), llm, skills=[])
        assert res["model"] == "gpt-served" and res["meta"]["finish_reason"] == "stop"
        assert "model=gpt-served" in res["diagnosis"]
        stored = live.get_ai("اهرم")
        assert stored["model"] == "gpt-served" and stored["meta"]["output_tokens"] == 20
    assert json.dumps(res["meta"])  # serializable


def test_model_payload_drops_the_unnamed_stop_list_only():
    from fund_monitor.live.ai import model_payload

    p = {"volatility": {"atr": 2.0, "stops": [{"method": "atr", "price": 1}]}, "stop_levels_secondary": [1]}
    m = model_payload(p)
    assert "stops" not in m["volatility"] and m["volatility"]["atr"] == 2.0
    assert "stops" in p["volatility"] and m["stop_levels_secondary"] == [1]   # the page keeps its list
