"""Configuration loading and validation using pydantic.

Config lives in ``config.yaml``; secrets are read from ``.env`` (via python-dotenv)
and injected into the Telegram settings. No secrets are ever stored in the YAML.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, field_validator

from fund_monitor.dates import (
    date_to_gregorian_int,
    parse_date_to_gregorian_int,
    tehran_today,
)

DEFAULT_CONFIG_PATH = "config.yaml"


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    timezone: str = "Asia/Tehran"
    database_path: str = "data/fund_monitor.db"
    log_level: str = "INFO"
    log_file: str | None = None


class ApiEndpoints(BaseModel):
    model_config = ConfigDict(extra="ignore")

    search: str = "Instrument/GetInstrumentSearch/{term}"
    daily: str = "ClosingPrice/GetClosingPriceDailyList/{ins_code}/0"
    info: str = "ClosingPrice/GetClosingPriceInfo/{ins_code}"
    adjustments: str = "ClosingPrice/GetPriceAdjustList/{ins_code}"
    share_change: str = "Instrument/GetInstrumentShareChange/{ins_code}"
    etf: str = "Fund/GetETFByInsCode/{ins_code}"
    client_type_history: str = "ClientType/GetClientTypeHistory/{ins_code}/{date}"
    best_limits: str = "BestLimits/{ins_code}"
    # Not verified from this code base yet: empty = disabled (no request is made).
    # Run `python scripts/probe_tsetmc.py` on a machine with an Iranian IP and copy the
    # paths it reports as VERIFIED into config.yaml.
    client_type_live: str = ""       # intraday real/legal flow (fixture: client_type_live_ahrom.json)
    best_limits_history: str = ""    # a past day's order-book change log (bestLimitsHistory)
    instrument_info: str = ""        # static info incl. allowed price band
    static_threshold: str = ""       # allowed price band only
    trades: str = ""                 # today's tick-by-tick trades
    trades_history: str = ""         # a past day's trades
    closing_price_daily: str = ""    # one day's closing row (repair a missing day)
    index_history: str = ""          # total market index history
    index_last_all: str = ""         # all indices, latest


class ApiConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    base_url: str = "https://cdn.tsetmc.com/api"
    user_agent: str = "Mozilla/5.0"
    timeout_seconds: float = 30.0
    retries: int = 3
    backoff_base_seconds: float = 1.0
    rate_limit_delay_seconds: float = 0.5
    endpoints: ApiEndpoints = Field(default_factory=ApiEndpoints)


class FundConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    symbol: str
    display_name: str | None = None
    ins_code: str | None = None
    start_date: str
    thresholds: list[float] = Field(default_factory=lambda: [-10.0, -20.0, 20.0, 40.0])
    up_threshold_pct: float = 20.0
    down_threshold_pct: float = -20.0
    manual_stop: float | None = None
    manual_stop_pct: float | None = None
    entry_price: float | None = None
    active: bool = True

    @field_validator("start_date")
    @classmethod
    def _validate_start_date(cls, value: str) -> str:
        gregorian = parse_date_to_gregorian_int(value)
        if gregorian > date_to_gregorian_int(tehran_today()):
            raise ValueError("start_date cannot be in the future")
        return value

    @property
    def label(self) -> str:
        """Human-facing Persian label (falls back to the ticker symbol)."""
        return self.display_name or self.symbol


class BaleConfig(BaseModel):
    """Bale (بله) bot settings.

    The API is Telegram-like at ``https://tapi.bale.ai/bot<token>/<method>``.
    Secrets (token, chat ids) come from ``.env``: ``BALE_BOT_TOKEN`` and
    ``BALE_CHAT_IDS`` (comma-separated).
    """

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    bot_token: str | None = None
    chat_ids: list[str] = Field(default_factory=list)
    base_url: str = "https://tapi.bale.ai"
    timeout_seconds: float = 20.0
    retries: int = 3


class AlertsConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rearm_margin_pct: float = 2.0
    notifiers: list[str] = Field(default_factory=lambda: ["console", "bale"])
    bale: BaleConfig = Field(default_factory=BaleConfig)


class TelegramConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    bot_token: str | None = None
    chat_id: str | None = None
    # Optional proxy for blocked regions, e.g. "http://127.0.0.1:8080" or
    # "socks5://127.0.0.1:1080" (socks needs httpx[socks]/socksio installed).
    proxy: str | None = None


class SchedulerConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    morning_time: str = "09:00"
    close_time: str = "12:45"
    weekly_time: str = "13:00"
    holidays: list[str] = Field(default_factory=list)


class AnalysisConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    limit_pct: float = 4.0
    weights: dict[str, float] = Field(
        default_factory=lambda: {
            "trend": 20.0,
            "flow": 20.0,
            "bubble": 15.0,
            "momentum": 10.0,
            "volume": 10.0,
            "relative_strength": 10.0,
            "volatility": 5.0,
            "levels": 5.0,
            "price_limit": 5.0,
            "patterns": 5.0,
        }
    )


class RiskConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    atr_multiplier: float = 2.0
    swing_lookback: int = 20
    percent_stop: float = 10.0
    capital: float | None = None
    risk_per_trade_pct: float | None = None
    stop_alert_pct: float = 2.0  # alert when price is within this % of the stop
    trigger_on: str = "close"  # "close" or "low"
    stop_method: str = "atr"  # initial stop method: atr | swing | percent
    alert_cooldown_days: int = 3  # separate from the flow alert cooldown


class FlowConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    backfill_days: int = 120
    window: int = 10
    zscore_window: int = 60
    divergence_window: int = 10
    alert_cooldown_days: int = 3
    market_maker_discount: float = 0.3  # legal-side flow weight (market makers)


class WebConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    host: str = "127.0.0.1"
    port: int = 8000
    token: str | None = None  # from .env WEB_TOKEN; required header/cookie when set


class BacktestConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    round_trip_cost_pct: float = 0.5
    slippage_pct: float = 0.1
    train_ratio: float = 0.7
    buy_threshold: float = 15.0
    sell_threshold: float = -15.0


class Config(BaseModel):
    model_config = ConfigDict(extra="ignore")

    app: AppConfig = Field(default_factory=AppConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    funds: list[FundConfig] = Field(default_factory=list)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    analysis: AnalysisConfig = Field(default_factory=AnalysisConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    flow: FlowConfig = Field(default_factory=FlowConfig)
    web: WebConfig = Field(default_factory=WebConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    agent: dict[str, Any] = Field(default_factory=dict)
    market: dict[str, Any] = Field(default_factory=dict)

    @field_validator("funds")
    @classmethod
    def _unique_symbols(cls, funds: list[FundConfig]) -> list[FundConfig]:
        seen: set[str] = set()
        for fund in funds:
            key = fund.ins_code or fund.symbol
            if key in seen:
                raise ValueError(f"Duplicate fund entry: {key!r}")
            seen.add(key)
        return funds

    def fund(self, symbol: str) -> FundConfig:
        """Return the fund config for a ticker/display name, raising KeyError if absent."""
        for fund in self.funds:
            if symbol in {fund.symbol, fund.display_name, fund.ins_code}:
                return fund
        raise KeyError(symbol)


FUND_OVERRIDE_FIELDS = {
    "start_date",
    "thresholds",
    "up_threshold_pct",
    "down_threshold_pct",
    "manual_stop",
    "manual_stop_pct",
    "entry_price",
}


def apply_fund_overrides(config: Config, overrides: dict[str, dict[str, Any]]) -> Config:
    """Apply SQLite-stored per-fund overrides (e.g. edited via the web UI)."""
    for fund in config.funds:
        data = overrides.get(fund.symbol) or overrides.get(fund.display_name or "")
        if not data:
            continue
        for key, value in data.items():
            if key in FUND_OVERRIDE_FIELDS and hasattr(fund, key):
                setattr(fund, key, value)
    return config


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config root must be a mapping, got {type(data).__name__}")
    return data


def load_config(path: str | Path | None = None, load_env: bool = True) -> Config:
    """Load and validate configuration.

    Resolution order for the path: explicit ``path`` argument, then the
    ``FUND_MONITOR_CONFIG`` env var, then ``config.yaml`` in the CWD.
    """
    if load_env:
        load_dotenv()
    if path is None:
        path = os.environ.get("FUND_MONITOR_CONFIG", DEFAULT_CONFIG_PATH)
    cfg_path = Path(path)
    data = _load_yaml(cfg_path)
    config = Config.model_validate(data)

    # Inject Telegram secrets from the environment (never from YAML).
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if token:
        config.telegram.bot_token = token
    if chat_id:
        config.telegram.chat_id = chat_id
    proxy = os.environ.get("TELEGRAM_PROXY")
    if proxy:
        config.telegram.proxy = proxy

    # Bale secrets from the environment.
    bale_token = os.environ.get("BALE_BOT_TOKEN")
    if bale_token:
        config.alerts.bale.bot_token = bale_token
    bale_chat_ids = os.environ.get("BALE_CHAT_IDS")
    if bale_chat_ids:
        config.alerts.bale.chat_ids = [
            c.strip() for c in bale_chat_ids.split(",") if c.strip()
        ]
    bale_base_url = os.environ.get("BALE_BASE_URL")
    if bale_base_url:
        config.alerts.bale.base_url = bale_base_url

    web_token = os.environ.get("WEB_TOKEN")
    if web_token:
        config.web.token = web_token

    # Allow a DB path override for tests / deployments.
    db_override = os.environ.get("FUND_MONITOR_DB")
    if db_override:
        config.app.database_path = db_override

    # Deployment settings from the environment (Docker: everything via .env).
    if os.environ.get("LOG_LEVEL"):
        config.app.log_level = os.environ["LOG_LEVEL"]
    if os.environ.get("LOG_FILE"):
        config.app.log_file = os.environ["LOG_FILE"]
    if os.environ.get("WEB_HOST"):
        config.web.host = os.environ["WEB_HOST"]
    if os.environ.get("WEB_PORT"):
        config.web.port = int(os.environ["WEB_PORT"])
    if os.environ.get("TSETMC_BASE_URL"):
        config.api.base_url = os.environ["TSETMC_BASE_URL"]
    if os.environ.get("APP_TIMEZONE"):
        config.app.timezone = os.environ["APP_TIMEZONE"]

    return config
