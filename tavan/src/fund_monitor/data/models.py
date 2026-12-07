"""Plain data models shared by the provider, storage and analysis layers."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SearchResult:
    """One instrument returned by the TSETMC search endpoint."""

    ins_code: str
    ticker: str
    name: str
    flow: int


@dataclass(frozen=True)
class DailyBar:
    """A single daily OHLCV record.

    ``date`` is the TSETMC Gregorian date as an ``YYYYMMDD`` integer.
    Prices are in Rial; volume is in shares; value is in Rial.
    """

    date: int
    open: float
    high: float
    low: float
    close: float
    last: float
    prev_close: float
    volume: float
    value: float
    trades: float


@dataclass(frozen=True)
class Quote:
    """Latest / last-trade snapshot for an instrument."""

    ins_code: str
    date: int
    last: float
    close: float
    prev_close: float
    change: float
    open: float
    high: float
    low: float
    volume: float
    value: float
    trades: float
    # instrumentState: cEtaval "A " (title "مجاز") = tradable; anything else = halted/restricted.
    state_code: str = ""
    state_title: str = ""
    h_even: int = 0          # Tehran local time HHMMSS of the last update (not UTC)
    final_last_date: int = 0

    @property
    def tradable(self) -> bool | None:
        """True/False from instrumentState; None when the response carried no state."""
        if not self.state_code:
            return None
        return self.state_code.strip() == "A"


@dataclass(frozen=True)
class ClientTypeLive:
    """Today's (intraday) real (I) / legal (N) breakdown: volumes and counts only.

    The live endpoint carries no value fields (verified on client_type_live_ahrom.json).
    """

    ins_code: str
    buy_i_volume: float
    buy_n_volume: float
    sell_i_volume: float
    sell_n_volume: float
    buy_i_count: float
    buy_n_count: float
    sell_i_count: float
    sell_n_count: float


@dataclass(frozen=True)
class Adjustment:
    """A price-adjustment event (dividend, capital increase, ...)."""

    date: int
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ShareChange:
    """A capital-increase / share-count change event."""

    date: int
    old_shares: float
    new_shares: float
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ClientType:
    """Per-day real (حقیقی, I) vs legal (حقوقی, N) trade breakdown."""

    ins_code: str
    date: int
    buy_i_volume: float
    buy_n_volume: float
    buy_i_value: float
    buy_n_value: float
    sell_i_volume: float
    sell_n_volume: float
    sell_i_value: float
    sell_n_value: float
    buy_i_count: float
    buy_n_count: float
    sell_i_count: float
    sell_n_count: float


@dataclass(frozen=True)
class NavInfo:
    """Fund NAV proxy derived from the ETF endpoint.

    ``redeem`` (pRedTran) is the redemption price, the closest public proxy
    for NAV for leveraged funds. ``subscribe`` (pSubTran) is the issuance price.
    """

    ins_code: str
    date: int
    redeem: float
    subscribe: float


@dataclass
class ResolutionResult:
    """Outcome of resolving a ticker/term to a TSETMC insCode."""

    term: str
    ins_code: str | None
    ticker: str | None
    name: str | None
    ambiguous: bool = False
    found: bool = True
    candidates: list[SearchResult] = field(default_factory=list)
