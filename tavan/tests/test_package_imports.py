"""Phase 14: the data subpackage must be importable and tracked (not gitignored)."""
from __future__ import annotations


def test_data_storage_importable():
    from fund_monitor.data import storage

    assert hasattr(storage, "Storage")


def test_data_provider_importable():
    from fund_monitor.data import provider

    assert hasattr(provider, "TSETMCProvider")
    assert hasattr(provider, "MarketDataProvider")


def test_data_package_modules_present():
    import fund_monitor.data as data_pkg

    for name in ("storage", "provider", "models", "symbols", "fetcher", "quality", "funds"):
        assert hasattr(data_pkg, "__path__")
        __import__(f"fund_monitor.data.{name}")
