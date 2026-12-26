"""Settings-backed names shared by Work readers and producers."""
from __future__ import annotations

import re

from lib.private_overrides import private_override


def _identifier(key: str, default: str) -> str:
    value = private_override(key, "")
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]*", value) else default


def background_agent_id() -> str:
    return _identifier("work_background_agent_id", "background_agent")


def background_agent_label() -> str:
    return background_agent_id().replace("_", " ").capitalize()


def knowledge_hub_id() -> str:
    return _identifier("work_knowledge_hub_id", "knowledge_hub")


def knowledge_hub_server() -> str:
    return _identifier("work_knowledge_hub_server", knowledge_hub_id())


def review_milestone_type() -> str:
    return _identifier("work_review_milestone_type", "review_cycle")
