"""Symbol normalization and resolution tests using fixture-backed fake provider."""
from __future__ import annotations

from fund_monitor.data.models import DailyBar, NavInfo, Quote, SearchResult
from fund_monitor.data.provider import MarketDataProvider, parse_search
from fund_monitor.data.symbols import normalize, resolve_symbol


class FakeSearchProvider(MarketDataProvider):
    def __init__(self, search_map: dict[str, list[dict]]):
        self.search_map = search_map

    def search_instruments(self, term: str) -> list[SearchResult]:
        return parse_search({"instrumentSearch": self.search_map.get(term, [])})

    def get_daily_history(self, ins_code: str) -> list[DailyBar]:
        return []

    def get_last_price(self, ins_code: str) -> Quote | None:
        return None

    def get_adjustments(self, ins_code: str):
        return []

    def get_nav(self, ins_code: str) -> NavInfo | None:
        return None


def test_normalize_arabic_to_persian():
    assert normalize("بيدار") == normalize("بیدار")
    assert normalize("دوايكس") == normalize("دوایکس")
    assert normalize("پيشران") == normalize("پیشران")
    assert normalize("نارنج اهرم") == "نارنجاهرم"
    assert normalize("  اهرم  ") == "اهرم"


def test_resolve_exact_ticker(search_payload, storage):
    provider = FakeSearchProvider(search_payload)
    res = resolve_symbol(provider, storage, "اهرم")
    assert res.found
    assert res.ins_code == "17914401175772326"
    assert res.ticker == "اهرم"
    assert not res.ambiguous


def test_resolve_arabic_variant(search_payload, storage):
    provider = FakeSearchProvider(search_payload)
    res = resolve_symbol(provider, storage, "پیشران")
    assert res.found
    assert res.ins_code == "28280189352163772"


def test_resolve_narenj_ahrom(search_payload, storage):
    # Searching "نارنج اهرم" returns the same family as "نارنج".
    provider = FakeSearchProvider({"نارنج اهرم": search_payload["نارنج"]})
    res = resolve_symbol(provider, storage, "نارنج اهرم")
    assert res.found
    assert res.ins_code == "35831329532779850"


def test_resolve_doaix(search_payload, storage):
    provider = FakeSearchProvider(search_payload)
    res = resolve_symbol(provider, storage, "دوایکس")
    assert res.found
    assert res.ins_code == "58108537439201620"


def test_resolve_not_found(storage):
    provider = FakeSearchProvider({})
    res = resolve_symbol(provider, storage, "ناموجود")
    assert not res.found
    assert res.ins_code is None


def test_resolve_ambiguous(storage):
    payload = [
        {
            "insCode": "111",
            "lVal18AFC": "تست",
            "lVal30": "صندوق تست یک",
            "flow": 1,
        },
        {
            "insCode": "222",
            "lVal18AFC": "تست",
            "lVal30": "صندوق تست دو",
            "flow": 2,
        },
    ]
    provider = FakeSearchProvider({"تست": payload})
    res = resolve_symbol(provider, storage, "تست")
    assert res.found
    assert res.ambiguous
    assert res.ins_code in {"111", "222"}


def test_cache_hit_skips_provider(search_payload, storage):
    provider = FakeSearchProvider(search_payload)
    resolve_symbol(provider, storage, "شتاب")
    # Second call with an empty provider must still resolve from the cache.
    empty = FakeSearchProvider({})
    res = resolve_symbol(empty, storage, "شتاب")
    assert res.found
    assert res.ins_code == "64216772923447100"
