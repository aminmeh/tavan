"""Config loading/validation tests."""
from __future__ import annotations

import pytest

from fund_monitor.config import Config, FundConfig, load_config


def _write(tmp_path, text: str):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_minimal_config(tmp_path):
    path = _write(
        tmp_path,
        """
app:
  database_path: data/x.db
funds:
  - symbol: اهرم
    display_name: اهرم
    start_date: "1404-06-01"
    thresholds: [-10, 20]
""",
    )
    cfg = load_config(path, load_env=False)
    assert cfg.app.database_path == "data/x.db"
    assert len(cfg.funds) == 1
    assert cfg.funds[0].label == "اهرم"
    assert cfg.funds[0].thresholds == [-10.0, 20.0]


def test_fund_lookup(tmp_path):
    path = _write(
        tmp_path,
        """
funds:
  - symbol: اهرم
    display_name: اهرم
    start_date: "2025-01-01"
  - symbol: توان
    display_name: توان
    start_date: "2025-01-01"
""",
    )
    cfg = load_config(path, load_env=False)
    assert cfg.fund("توان").symbol == "توان"


def test_duplicate_funds_rejected():
    with pytest.raises(ValueError):
        Config.model_validate(
            {
                "funds": [
                    {"symbol": "اهرم", "start_date": "2025-01-01"},
                    {"symbol": "اهرم", "start_date": "2025-01-01"},
                ]
            }
        )


def test_telegram_env_injection(tmp_path, monkeypatch):
    path = _write(tmp_path, "funds: []\n")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    cfg = load_config(path, load_env=False)
    assert cfg.telegram.bot_token == "secret-token"
    assert cfg.telegram.chat_id == "12345"


def test_missing_config_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.yaml", load_env=False)


def test_fund_label_fallback():
    fund = FundConfig(symbol="جهش", start_date="2025-01-01")
    assert fund.label == "جهش"
