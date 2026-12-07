"""Phase 37: AI analysis sections, prediction toggle, mismatch, fallback."""
from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from fund_monitor.agent.skills import Skill, skills_hash
from fund_monitor.agent.store import AgentStore
from fund_monitor.config import Config
from fund_monitor.live.ai import (
    check_sections,
    generate_live_ai,
    required_sections,
    run_live_ai_refresh,
)
from fund_monitor.live.store import LiveStore

TEHRAN = ZoneInfo("Asia/Tehran")


def _payload():
    return {
        "fund": "X", "label": "X", "price": 100.0, "change_pct": 1.0,
        "pct_since_start": 5.0, "stale": False, "available": True,
        "trend": {"ema20": 100.0, "ema50": 99.0, "adx": 30.0, "adx_strength": "قوی", "status": "صعودی"},
        "momentum": {"rsi": 55.0, "macd": 1.0, "hist": 0.5, "status": "صعودی"},
        "volatility": {"atr": 2.0, "atr_pct": 2.0, "active_stop": None},
        "volume_flow": {"flow_label": "ورود", "anchored_vwap": 98.0},
        "market_specific": {"bubble": -0.1, "bubble_label": "ارزان", "imbalance_1": 0.2},
        "combined": {"score": 40.0, "verdict": "خرید", "confidence": 0.9},
    }


FULL_TEXT = """## وضعیت فعلی
قیمت 100 است.
## سناریوی صعودی
بالای 100.
## سناریوی نزولی
زیر 98.
## سطوح کلیدی
حمایت 98.
## ریسک‌ها
حباب.
## جمع‌بندی
متوازن.
"""


class FakeLLM:
    def __init__(self, text):
        self.text = text
        self.config = type("C", (), {"model": "fake-model"})()

    def complete(self, system, user, *, json_mode=True):
        return self.text


def test_required_sections_prediction():
    base = required_sections([])
    assert "وضعیت فعلی" in base
    with_pred = required_sections([Skill(name="prediction")])
    assert "پیش‌بینی کوتاه‌مدت" in with_pred


def test_check_sections():
    assert check_sections(FULL_TEXT, required_sections([])) == []
    assert "پیش‌بینی کوتاه‌مدت" in check_sections(FULL_TEXT, required_sections([Skill(name="prediction")]))


def test_generate_ok(tmp_path):
    with LiveStore(tmp_path / "l.db") as live_store, AgentStore(tmp_path / "l.db") as agent_store:
        live_store.save_analysis("X", _payload())
        cfg = Config.model_validate({})
        result = generate_live_ai(live_store, agent_store, cfg, "X", _payload(), FakeLLM(FULL_TEXT))
        assert result["status"] == "ok"
        assert live_store.get_ai("X") is not None


def test_prediction_missing_is_partial(tmp_path):
    with LiveStore(tmp_path / "l.db") as live_store, AgentStore(tmp_path / "l.db") as agent_store:
        live_store.save_analysis("X", _payload())
        cfg = Config.model_validate({})
        skills = [Skill(name="prediction", enabled=True, body="x")]
        result = generate_live_ai(
            live_store, agent_store, cfg, "X", _payload(), FakeLLM(FULL_TEXT), skills=skills
        )
        assert result["status"] == "partial"
        assert "پیش‌بینی کوتاه‌مدت" in result["missing_sections"]


def test_mismatch_flagged(tmp_path):
    with LiveStore(tmp_path / "l.db") as live_store, AgentStore(tmp_path / "l.db") as agent_store:
        live_store.save_analysis("X", _payload())
        cfg = Config.model_validate({})
        text = FULL_TEXT + "\nبازده 250% بود."
        result = generate_live_ai(live_store, agent_store, cfg, "X", _payload(), FakeLLM(text))
        assert result["mismatches"]
        assert "هم‌خوان نیستند" in result["text"]


def test_no_llm_fallback(tmp_path):
    with LiveStore(tmp_path / "l.db") as live_store, AgentStore(tmp_path / "l.db") as agent_store:
        live_store.save_analysis("X", _payload())
        cfg = Config.model_validate({})
        result = generate_live_ai(live_store, agent_store, cfg, "X", _payload(), None)
        assert result["status"] == "numeric_only"


def test_skills_hash_changes():
    a = [Skill(name="s", body="one")]
    b = [Skill(name="s", body="two")]
    assert skills_hash(a) != skills_hash(b)


def test_ai_refresh_market_closed(tmp_path):
    cfg = Config.model_validate({"app": {"database_path": str(tmp_path / "m.db").replace("\\", "/")}})
    thursday = dt.datetime(2026, 11, 12, 10, 0, tzinfo=TEHRAN)
    result = run_live_ai_refresh(cfg, now=thursday)
    assert result["skipped"] == "market_closed"
