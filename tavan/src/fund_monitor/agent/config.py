"""Agent settings: non-secret fields persist in SQLite, the API key stays in env."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from fund_monitor.agent.store import AgentStore

# In Docker set AGENT_SECRETS_FILE inside the data volume so a key saved from the
# UI survives container rebuilds. AGENT_API_KEY in .env always wins.
SECRETS_FILE = Path(os.environ.get("AGENT_SECRETS_FILE", ".agent_secrets.json"))

SECRET_FIELDS = {"api_key"}


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    mode: str = "rule_based"  # "rule_based" | "llm"
    provider: str = "openai_compatible"  # "openai_compatible" | "anthropic"
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4o-mini"
    temperature: float = 0.2
    max_tokens: int = 2000
    timeout_seconds: float = 90.0
    max_concurrent_calls: int = 1
    retries: int = 2
    ai_interval_minutes: int = 15
    http_proxy: str | None = None
    interval_minutes: int = 5
    funds: list[str] = Field(default_factory=list)

    # risk / execution
    require_ta_agreement: bool = True
    max_position_pct: float = 20.0
    max_order_value_pct: float = 15.0
    # Trend-regime sizing: equal weight across eligible funds, total exposure capped.
    max_total_exposure_pct: float = 90.0
    # No new BUY above this raw bubble (price / NAV - 1, in %); holding stays allowed.
    bubble_buy_max_pct: float = 5.0
    # Trailing stop: max(entry, highest close since entry) - N x ATR14, never lowered.
    trailing_atr_mult: float = 3.0
    # "close": the trailing stop is checked on the daily CLOSE; a close below it sells
    # at the next open (gap rule unchanged). "touch": any trade at/below the stop exits.
    stop_basis: Literal["close", "touch"] = "close"
    # "trend": BUY entries are gated by the trend conditions (close > EMA50, ADX > 25,
    # close > EMA20, bubble, not locked); the composite signal_confidence veto is not
    # applied. "composite": the old min_confidence gate.
    entry_mode: Literal["trend", "composite"] = "trend"
    # Strategy run by the rule-based agent. V0-V5: simple variants (backtest/variants.py),
    # V6: the trend-regime strategy with ATR trailing stops. Set by `backtest-variants`
    # with the mechanical rule; any variant stays selectable in the settings.
    strategy_mode: Literal["V0", "V1", "V2", "V3", "V4", "V5", "V6"] = "V6"
    v5_base: Literal["V2", "V3", "V4"] = "V3"
    # Which backtest window chose the mode and why (shown on the paper tab).
    strategy_note: dict[str, Any] | None = None
    min_confidence: float = 55.0
    min_data_coverage: float = 0.5
    daily_loss_limit_pct: float = 5.0
    # No new BUY in the same fund for this many trading days after a stop.
    stop_cooldown_cycles: int = 2
    max_trades_per_day: int = 20

    # fees (verify against your broker; ETF rates differ). Market rules are the
    # source of truth; these are kept for backward compatibility.
    fee_buy_pct: float = 0.00232
    fee_sell_pct: float = 0.002375
    sell_tax_pct: float = 0.0
    fallback_slippage_pct: float = 0.5
    lot_size: int = 1

    # market hours (Asia/Tehran)
    market_open: str = "09:00"
    market_close: str = "12:30"
    pre_open_start: str = "08:45"

    # secrets (never persisted to SQLite)
    api_key: str | None = None

    def public_dict(self) -> dict[str, Any]:
        data = self.model_dump()
        data["api_key_masked"] = mask_key(self.api_key)
        data.pop("api_key", None)
        return data


def mask_key(key: str | None) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "*" * len(key)
    return key[:4] + "*" * (len(key) - 8) + key[-4:]


def _read_secrets_file() -> dict[str, Any]:
    try:
        if SECRETS_FILE.exists():
            data = json.loads(SECRETS_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}
    return {}


def save_agent_secret(api_key: str) -> None:
    """Persist the API key to a 0600 secrets file (never the DB, never logged)."""
    SECRETS_FILE.write_text(json.dumps({"api_key": api_key}), encoding="utf-8")
    try:
        os.chmod(SECRETS_FILE, 0o600)
    except OSError:
        pass


def load_agent_config(store: AgentStore) -> AgentConfig:
    stored = store.get_settings()
    # One-time move to the trend-strategy defaults: the old 10 % order cap seeded on
    # first run becomes 15 % (the skills' cap). A value changed later is kept.
    if stored and not stored.get("strategy_v2"):
        updates: dict[str, Any] = {"strategy_v2": True}
        if float(stored.get("max_order_value_pct", 10) or 10) == 10.0:
            updates["max_order_value_pct"] = 15.0
        store.set_settings(updates)
        stored.update(updates)
    # One-time move to close-basis stops / trend entries / 2-day cooldown (Round 10).
    if stored and not stored.get("strategy_v3"):
        updates = {"strategy_v3": True, "stop_basis": "close", "entry_mode": "trend"}
        if int(stored.get("stop_cooldown_cycles", 3) or 3) == 3:
            updates["stop_cooldown_cycles"] = 2
        store.set_settings(updates)
        stored.update(updates)
    stored.pop("api_key", None)  # never trust a persisted key
    cfg = AgentConfig.model_validate(stored)
    api_key = os.environ.get("AGENT_API_KEY") or _read_secrets_file().get("api_key")
    if api_key:
        cfg.api_key = api_key
    if os.environ.get("AGENT_BASE_URL"):
        cfg.base_url = os.environ["AGENT_BASE_URL"]
    if os.environ.get("AGENT_MODEL"):
        cfg.model = os.environ["AGENT_MODEL"]
    if os.environ.get("AGENT_PROXY"):
        cfg.http_proxy = os.environ["AGENT_PROXY"]
    return cfg


def save_agent_config(store: AgentStore, cfg: AgentConfig) -> None:
    data = cfg.model_dump()
    for field in SECRET_FIELDS:
        data.pop(field, None)
    store.set_settings(data)


def seed_agent_settings_from_config(store: AgentStore, config: Any) -> None:
    """Seed agent settings from ``config.yaml`` on first run only."""
    if store.get_settings():
        return
    data = getattr(config, "agent", None) or {}
    if isinstance(data, dict) and data:
        cfg = AgentConfig.model_validate(data)
        save_agent_config(store, cfg)
