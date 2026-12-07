"""Skills: Markdown files with YAML front-matter, loaded into the agent prompt.

Skills are binding: their machine-readable ``rules`` are enforced by the risk
guard (they can only make it stricter, never looser).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from fund_monitor.agent.store import AgentStore
from fund_monitor.logging_setup import get_logger

logger = get_logger(__name__)

SKILLS_DIR = Path("skills/agent")
ANALYSIS_SKILLS_DIR = Path("skills/analysis")
COMMON_SKILLS_DIR = Path("skills/common")
MARKET_RULES_FILE = "tse-market-rules.md"
# Used only if the skill file cannot be found, so the rules are never missing.
_MARKET_RULES_FALLBACK = (
    "## قواعد بازار (بورس تهران — صندوق‌های اهرمی)\n"
    "- ساعت معامله ۰۹:۰۰ تا ۱۲:۳۰ تهران؛ پیش‌گشایش ۰۸:۴۵ تا ۰۹:۰۰ بدون معامله.\n"
    "- دامنهٔ نوسان ±۶٪ قیمت پایانی دیروز.\n"
    "- واحدهای ETF از مالیات معاف‌اند.\n"
    "- صف خرید در سقف: خرید معمولاً ممکن نیست. صف فروش در کف: خروج ممکن نیست و حد ضرر اجرا نمی‌شود.\n"
    "- NAV می‌تواند بیش از ۶٪ در روز تغییر کند ولی قیمت نه؛ حباب در روزهای قوی بزرگ‌تر می‌شود.\n"
    "- تعطیلی پیش‌بینی‌نشدهٔ بازار رخ می‌دهد."
)


MARKET_RULES_NAME = "tse-market-rules"
SCOPES = ("agent", "analysis", "all")


def market_rules_prompt(store: AgentStore | None = None) -> str:
    """The always-on market-rules skill.

    Source: the user's edited copy in the skills table (name ``tse-market-rules``,
    scope ``all``, editable on the web page) when a store is given, otherwise
    ``skills/common/tse-market-rules.md``. Its ``enabled`` flag is ignored: it is
    always included in every LLM prompt (agent decision, live analysis, report).
    """
    if store is not None:
        row = store.get_skill(MARKET_RULES_NAME, scope="all")
        if row and (row.get("body") or "").strip():
            return "### MARKET RULES (always on)\n" + str(row["body"]).strip()
    candidates = [
        COMMON_SKILLS_DIR / MARKET_RULES_FILE,
        Path(__file__).resolve().parents[3] / "skills" / "common" / MARKET_RULES_FILE,
    ]
    for path in candidates:
        if path.exists():
            try:
                body = parse_skill(path.read_text(encoding="utf-8")).body
            except (OSError, ValueError, yaml.YAMLError) as exc:
                logger.warning("Market-rules skill unreadable (%s); using fallback", exc)
                break
            if body.strip():
                return "### MARKET RULES (always on)\n" + body.strip()
    return "### MARKET RULES (always on)\n" + _MARKET_RULES_FALLBACK


@dataclass
class Skill:
    name: str
    description: str = ""
    enabled: bool = True
    body: str = ""
    rules: dict = field(default_factory=dict)
    scope: str = "agent"


def parse_skill(text: str) -> Skill:
    """Parse ``---`` YAML front-matter followed by the Markdown body."""
    text = text.lstrip("\ufeff")
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            meta = yaml.safe_load(parts[1]) or {}
            body = parts[2].strip()
        else:
            meta, body = {}, text
    else:
        meta, body = {}, text
    if not isinstance(meta, dict):
        meta = {}
    name = str(meta.get("name") or "").strip()
    if not name:
        raise ValueError("skill front-matter must include 'name'")
    rules = meta.get("rules") or {}
    if not isinstance(rules, dict):
        rules = {}
    return Skill(
        name=name,
        description=str(meta.get("description") or ""),
        enabled=bool(meta.get("enabled", True)),
        body=body,
        rules=rules,
    )


def load_skills_dir(path: str | Path = SKILLS_DIR) -> list[Skill]:
    directory = Path(path)
    if not directory.exists():
        return []
    skills: list[Skill] = []
    for file in sorted(directory.glob("*.md")):
        try:
            skills.append(parse_skill(file.read_text(encoding="utf-8")))
        except (ValueError, yaml.YAMLError) as exc:
            logger.warning("Skipping invalid skill %s: %s", file.name, exc)
    return skills


def seed_skills(
    store: AgentStore, path: str | Path = SKILLS_DIR, scope: str = "agent"
) -> int:
    """Load skill files into SQLite.

    New skills are inserted. A skill whose FILE changed since it was last imported
    (sha256 kept in ``skill_files``) is updated from the file, keeping the user's
    on/off switch. Edits made on the web page are left alone until the file changes.
    Returns the number of inserted or updated skills.
    """
    directory = Path(path)
    if not directory.exists():
        directory = Path(__file__).resolve().parents[3] / directory
    changed = 0
    for file in sorted(directory.glob("*.md")) if directory.exists() else []:
        text = file.read_text(encoding="utf-8")
        try:
            skill = parse_skill(text)
        except (ValueError, yaml.YAMLError) as exc:
            logger.warning("Skipping invalid skill %s: %s", file.name, exc)
            continue
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        existing = store.get_skill(skill.name, scope=scope)
        if existing is not None and store.get_skill_file_hash(skill.name, scope) == digest:
            continue
        enabled = bool(existing["enabled"]) if existing is not None else skill.enabled
        store.save_skill(skill.name, skill.description, enabled, skill.body, skill.rules, scope=scope)
        store.set_skill_file_hash(skill.name, scope, digest)
        logger.info("Skill %s [%s] %s from %s", skill.name, scope,
                    "updated" if existing is not None else "added", file.name)
        changed += 1
    return changed


def get_enabled_skills(store: AgentStore, scope: str = "agent") -> list[Skill]:
    """Enabled skills for ``scope`` plus the shared ``all`` skills.

    The market-rules skill is excluded here because every prompt adds it
    separately via :func:`market_rules_prompt` (it cannot be switched off).
    """
    skills: list[Skill] = []
    rows = [r for r in store.list_skills() if r["scope"] in (scope, "all")]
    for row in rows:
        if not row["enabled"] or row["name"] == MARKET_RULES_NAME:
            continue
        try:
            rules = json.loads(row["rules_json"]) if row["rules_json"] else {}
        except json.JSONDecodeError:
            rules = {}
        skills.append(
            Skill(
                name=row["name"],
                description=row["description"] or "",
                enabled=True,
                body=row["body"] or "",
                rules=rules if isinstance(rules, dict) else {},
                scope=row["scope"],
            )
        )
    return skills


def skills_hash(skills: list[Skill]) -> str:
    payload = json.dumps(
        [{"name": s.name, "body": s.body, "rules": s.rules} for s in skills],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_skills_prompt(skills: list[Skill], budget_chars: int = 12000) -> str:
    if not skills:
        return ""
    chunks: list[str] = [
        "### MANDATORY SKILLS",
        "These skills are mandatory rules. If a skill conflicts with your own "
        "judgment, follow the skill and mention the conflict in `risks`.",
    ]
    used = 0
    for skill in skills:
        block = f"\n#### {skill.name}\n{skill.description}\n{skill.body}\n"
        if used + len(block) > budget_chars:
            break
        chunks.append(block)
        used += len(block)
    return "\n".join(chunks)


def sync_skill_files(store: AgentStore) -> int:
    """Bring every skill folder into the DB (agent, analysis, shared). Called by the web
    server, the agent cycle and the simulation, so a changed skill FILE is always the one
    in use (web edits stay until the file changes again)."""
    return (seed_skills(store, SKILLS_DIR, "agent")
            + seed_skills(store, ANALYSIS_SKILLS_DIR, "analysis")
            + seed_skills(store, COMMON_SKILLS_DIR, "all"))
