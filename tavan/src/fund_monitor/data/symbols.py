"""Resolve Persian ticker symbols to TSETMC insCodes, with a SQLite cache.

TSETMC search does substring matching, so a term like ``اهرم`` returns dozens of
instruments whose *names* mention "اهرمی". We therefore prefer an exact match on
the ticker (``lVal18AFC``), then an exact match on the full name, and only then
fall back to substring matching (flagged as ambiguous).
"""
from __future__ import annotations

import datetime as dt
import re

from fund_monitor.config import Config, FundConfig
from fund_monitor.data.models import ResolutionResult, SearchResult
from fund_monitor.data.provider import MarketDataProvider
from fund_monitor.data.storage import Storage
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

# Arabic -> Persian letter normalisation and common noise removal.
_CHAR_MAP = {
    "\u064a": "\u06cc",  # ي -> ی
    "\u0643": "\u06a9",  # ك -> ک
    "\u0629": "\u0647",  # ة -> ه
    "\u0623": "\u0627",  # أ -> ا
    "\u0625": "\u0627",  # إ -> ا
    "\u0622": "\u0627",  # آ -> ا
    "\u0624": "\u0648",  # ؤ -> و
}
_ARABIC_INDIC = {ord(c): str(i) for i, c in enumerate("٠١٢٣٤٥٦٧٨٩")}
_PERSIAN_INDIC = {ord(c): str(i) for i, c in enumerate("۰۱۲۳۴۵۶۷۸۹")}
_NOISE = re.compile(r"[\s\u200c\u200f\u200e\u0640\-_]+")
_FUND_FLOWS = {1, 2, 7}


def normalize(text: str) -> str:
    """Normalise Persian/Arabic text for robust ticker comparison."""
    if not text:
        return ""
    text = text.translate(_ARABIC_INDIC).translate(_PERSIAN_INDIC)
    text = "".join(_CHAR_MAP.get(ch, ch) for ch in text)
    text = _NOISE.sub("", text)
    return text.strip().lower()


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _pick(candidates: list[SearchResult]) -> SearchResult:
    """Prefer fund-like flows, then a stable ordering by insCode."""
    fund_like = [c for c in candidates if c.flow in _FUND_FLOWS]
    pool = fund_like or candidates
    return sorted(pool, key=lambda c: (c.flow not in _FUND_FLOWS, c.ins_code))[0]


def resolve_symbol(
    provider: MarketDataProvider,
    storage: Storage,
    term: str,
    *,
    use_cache: bool = True,
) -> ResolutionResult:
    """Resolve a ticker/term to an insCode, caching the outcome in SQLite."""
    key = normalize(term)
    if use_cache:
        cached = storage.get_cached_symbol(key)
        if cached is not None:
            return cached

    results = provider.search_instruments(term)
    resolution = _resolve_from_results(term, key, results)

    if resolution.found and resolution.ins_code:
        storage.upsert_instrument(
            SearchResult(
                ins_code=resolution.ins_code,
                ticker=resolution.ticker or "",
                name=resolution.name or "",
                flow=_pick(resolution.candidates).flow if resolution.candidates else 0,
            ),
            _now_iso(),
        )
    storage.cache_symbol(key, resolution, _now_iso())

    if not resolution.found:
        logger.warning("Symbol %r not found on TSETMC.", term)
    elif resolution.ambiguous:
        logger.warning(
            "Symbol %r is ambiguous; chose %s (%s). Candidates: %s",
            term,
            resolution.ins_code,
            resolution.ticker,
            ", ".join(f"{c.ticker}/{c.ins_code}" for c in resolution.candidates[:5]),
        )
    return resolution


def _resolve_from_results(
    term: str, key: str, results: list[SearchResult]
) -> ResolutionResult:
    if not results:
        return ResolutionResult(term=term, ins_code=None, ticker=None, name=None, found=False)

    exact_ticker = [r for r in results if normalize(r.ticker) == key]
    if exact_ticker:
        chosen = _pick(exact_ticker)
        return ResolutionResult(
            term=term,
            ins_code=chosen.ins_code,
            ticker=chosen.ticker,
            name=chosen.name,
            ambiguous=len(exact_ticker) > 1,
            found=True,
            candidates=exact_ticker,
        )

    exact_name = [r for r in results if normalize(r.name) == key]
    if exact_name:
        chosen = _pick(exact_name)
        return ResolutionResult(
            term=term,
            ins_code=chosen.ins_code,
            ticker=chosen.ticker,
            name=chosen.name,
            ambiguous=len(exact_name) > 1,
            found=True,
            candidates=exact_name,
        )

    contains = [
        r for r in results if key and (key in normalize(r.ticker) or key in normalize(r.name))
    ]
    if contains:
        chosen = _pick(contains)
        return ResolutionResult(
            term=term,
            ins_code=chosen.ins_code,
            ticker=chosen.ticker,
            name=chosen.name,
            ambiguous=True,
            found=True,
            candidates=contains,
        )

    return ResolutionResult(term=term, ins_code=None, ticker=None, name=None, found=False)


def resolve_fund(
    provider: MarketDataProvider,
    storage: Storage,
    fund: FundConfig,
    *,
    use_cache: bool = True,
) -> ResolutionResult:
    """Resolve a single fund config, honouring an explicit ``ins_code`` override."""
    if fund.ins_code:
        return ResolutionResult(
            term=fund.symbol,
            ins_code=fund.ins_code,
            ticker=fund.symbol,
            name=fund.label,
            found=True,
        )
    return resolve_symbol(provider, storage, fund.symbol, use_cache=use_cache)


def cached_ins_codes(config: Config, storage: Storage) -> dict[str, str]:
    """Return ``{symbol: ins_code}`` from the symbol cache (no network)."""
    out: dict[str, str] = {}
    for fund in config.funds:
        if fund.ins_code:
            out[fund.symbol] = fund.ins_code
            continue
        cached = storage.get_cached_symbol(normalize(fund.symbol))
        if cached is not None and cached.ins_code:
            out[fund.symbol] = cached.ins_code
    return out


def resolve_all(
    config: Config,
    provider: MarketDataProvider,
    storage: Storage,
    *,
    use_cache: bool = True,
) -> dict[str, ResolutionResult]:
    """Resolve every configured fund. Returns ``{symbol: ResolutionResult}``."""
    out: dict[str, ResolutionResult] = {}
    for fund in config.funds:
        out[fund.symbol] = resolve_fund(provider, storage, fund, use_cache=use_cache)
    return out
