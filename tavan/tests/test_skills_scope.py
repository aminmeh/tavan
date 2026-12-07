"""Skills are keyed by (name, scope); the market-rules skill is always in every prompt."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from fund_monitor.agent.config import AgentConfig
from fund_monitor.agent.decision import build_prompt
from fund_monitor.agent.reports import generate_report
from fund_monitor.agent.skills import (
    ANALYSIS_SKILLS_DIR,
    SKILLS_DIR,
    get_enabled_skills,
    market_rules_prompt,
    seed_skills,
)
from fund_monitor.agent.store import AgentStore
from fund_monitor.config import Config
from fund_monitor.live.ai import generate_live_ai
from fund_monitor.live.store import LiveStore

ROOT = Path(__file__).resolve().parents[1]
MARKER = "دامنهٔ نوسان"  # a phrase from skills/common/tse-market-rules.md


def _names(store: AgentStore, scope: str) -> set[str]:
    return {s.name for s in get_enabled_skills(store, scope=scope)}


def test_same_name_in_both_scopes_does_not_collide(tmp_path):
    with AgentStore(tmp_path / "a.db") as store:
        seed_skills(store, ROOT / SKILLS_DIR, "agent")
        seed_skills(store, ROOT / ANALYSIS_SKILLS_DIR, "analysis")
        assert "order-book-reading" in _names(store, "agent")
        assert "order-book-reading" in _names(store, "analysis")
        # Disabling the analysis copy leaves the agent copy alone.
        row = store.get_skill("order-book-reading", scope="analysis")
        assert row is not None
        store.save_skill(row["name"], row["description"], False, row["body"], {}, scope="analysis")
        assert "order-book-reading" not in _names(store, "analysis")
        assert "order-book-reading" in _names(store, "agent")
        assert store.get_skill("order-book-reading", scope="agent")["scope"] == "agent"


def test_old_name_keyed_table_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE agent_skills (name TEXT PRIMARY KEY, description TEXT, enabled INTEGER "
        "DEFAULT 1, body TEXT, rules_json TEXT, updated_at TEXT, scope TEXT DEFAULT 'agent')"
    )
    conn.execute("INSERT INTO agent_skills (name, body, scope) VALUES ('s1', 'b', 'analysis')")
    conn.execute("INSERT INTO agent_skills (name, body, scope) VALUES ('s2', 'b', NULL)")
    conn.commit()
    conn.close()
    with AgentStore(db) as store:
        assert store.get_skill("s1", scope="analysis") is not None
        assert store.get_skill("s2", scope="agent") is not None
        store.save_skill("s1", "", True, "agent copy", {}, scope="agent")
        assert store.get_skill("s1", scope="analysis")["body"] == "b"
        assert not store._conn.in_transaction
    with AgentStore(db) as store:  # second open: no re-migration, data intact
        assert len(store.list_skills()) == 3


class CaptureLLM:
    def __init__(self, text: str = "تحلیل") -> None:
        self.text = text
        self.prompts: list[str] = []
        self.config = type("C", (), {"model": "fake-model"})()

    def complete(self, system, user, *, json_mode=True):
        self.prompts.append(system + "\n" + user)
        return self.text


def test_market_rules_in_all_three_prompts_even_if_disabled(tmp_path):
    assert MARKER in market_rules_prompt()
    with AgentStore(tmp_path / "p.db") as store, LiveStore(tmp_path / "p.db") as live:
        # A user "disabling" a skill with the same name must not remove the rules.
        store.save_skill("tse-market-rules", "", False, "", {}, scope="agent")
        store.save_skill("tse-market-rules", "", False, "", {}, scope="analysis")

        system, _ = build_prompt({"symbol": "X"}, None, {"cash": 1}, [], "")
        assert MARKER in system

        sid = store.default_session_id
        store.add_transaction(sid, "initial", 1_000_000)
        llm = CaptureLLM("گزارش")
        cfg = AgentConfig.model_validate({"api_key": "k", "mode": "llm"})
        generate_report(store, sid, cfg, llm, skills_prompt="")
        assert llm.prompts and MARKER in llm.prompts[-1]

        llm2 = CaptureLLM("تحلیل")
        payload = {"combined": {"verdict": "خرید", "score": 10}}
        generate_live_ai(live, store, Config.model_validate({}), "X", payload, llm2, skills=[])
        assert llm2.prompts and MARKER in llm2.prompts[-1]
