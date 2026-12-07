"""Shared pytest fixtures. No test depends on the live network unless marked ``live``."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-live",
        action="store_true",
        default=False,
        help="Run tests marked 'live' that hit the real TSETMC network.",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--run-live"):
        return
    skip_live = pytest.mark.skip(reason="live network test; pass --run-live to enable")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture(autouse=True)
def _no_agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests offline: never pick up a real LLM key from env or secrets file."""
    for key in ("AGENT_API_KEY", "AGENT_BASE_URL", "AGENT_MODEL", "AGENT_PROXY"):
        monkeypatch.delenv(key, raising=False)
    from fund_monitor.agent import config as agent_config

    monkeypatch.setattr(
        agent_config, "SECRETS_FILE", FIXTURES / "__no_secrets__.json"
    )


def load_fixture(name: str) -> dict:
    """Load a JSON fixture from tests/fixtures."""
    path = FIXTURES / name
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def daily_payload() -> dict:
    return load_fixture("daily_ahrom.json")


@pytest.fixture
def search_payload() -> dict:
    return load_fixture("search_all_symbols.json")


@pytest.fixture
def info_payload() -> dict:
    return load_fixture("info_ahrom.json")


@pytest.fixture
def etf_payload() -> dict:
    return load_fixture("etf_ahrom.json")


@pytest.fixture
def adjust_payload() -> dict:
    return load_fixture("adjust_ahrom.json")


@pytest.fixture
def foolad_daily_payload() -> dict:
    return load_fixture("daily_foolad.json")


@pytest.fixture
def foolad_adjust_payload() -> dict:
    return load_fixture("adjust_foolad.json")


@pytest.fixture
def foolad_sharechange_payload() -> dict:
    return load_fixture("sharechange_foolad.json")


@pytest.fixture
def storage(tmp_path):
    from fund_monitor.data.storage import Storage

    db = Storage(tmp_path / "test.db")
    yield db
    db.close()
