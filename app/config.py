"""Application configuration and project paths."""

import os
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path

from dotenv import load_dotenv

from app.providers import llm_model

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def flag(name, default="1"):
    value = os.getenv(name, default)
    if value not in {"0", "1"}:
        raise ValueError(f"{name} must be 0 or 1")
    return value == "1"


@dataclass(frozen=True)
class Settings:
    commerce_only: bool = field(default_factory=lambda: flag("COMMERCE_ONLY"))
    commerce_summary: bool = field(default_factory=lambda: flag("COMMERCE_SUMMARY_ENABLED"))
    commerce_natural: bool = field(default_factory=lambda: flag("COMMERCE_NATURAL_REPLIES"))
    commerce_fast_path: bool = field(default_factory=lambda: flag("COMMERCE_FAST_PATH"))
    commerce_listing_highlights: bool = field(
        default_factory=lambda: flag("COMMERCE_LISTING_HIGHLIGHTS", "0")
    )
    commerce_decision_highlights: bool = field(
        default_factory=lambda: flag("COMMERCE_DECISION_HIGHLIGHTS", "0")
    )
    commerce_decision_review: bool = field(
        default_factory=lambda: flag("COMMERCE_DECISION_REVIEW", "0")
    )
    commerce_decision_routing: bool = field(
        default_factory=lambda: flag("COMMERCE_DECISION_ROUTING", "0")
    )
    commerce_decision_memory: bool = field(
        default_factory=lambda: flag("COMMERCE_DECISION_MEMORY", "0")
    )
    commerce_concise_disclaimers: bool = field(
        default_factory=lambda: flag("COMMERCE_CONCISE_DISCLAIMERS", "0")
    )
    commerce_flash_lite_backup: bool = field(
        default_factory=lambda: flag("COMMERCE_FLASH_LITE_BACKUP", "0")
    )
    commerce_google_daily_calls: int = field(
        default_factory=lambda: int(os.getenv("COMMERCE_GOOGLE_DAILY_CALLS", "60"))
    )
    commerce_sales_shortlists: bool = field(
        default_factory=lambda: flag("COMMERCE_SALES_SHORTLISTS", "0")
    )
    commerce_compact_planner: bool = field(
        default_factory=lambda: flag("COMMERCE_COMPACT_PLANNER", "0")
    )
    commerce_focused_planner_examples: bool = field(
        default_factory=lambda: flag("COMMERCE_FOCUSED_PLANNER_EXAMPLES", "0")
    )
    commerce_planner_model: str = field(
        default_factory=lambda: os.getenv("COMMERCE_PLANNER_MODEL", "").strip()
    )
    commerce_planner_budget: float = field(
        default_factory=lambda: float(os.getenv("COMMERCE_PLANNER_BUDGET_SECONDS", "0"))
    )
    commerce_answer_timeout: float = field(
        default_factory=lambda: float(os.getenv("COMMERCE_ANSWER_TIMEOUT_SECONDS", "8"))
    )
    ollama_url: str = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    model: str = field(default_factory=llm_model)
    provider: str = field(default_factory=lambda: os.getenv("LLM_PROVIDER", "ollama"))
    database: str = os.getenv("DATABASE_PATH", "data/conversations.sqlite3")
    timeout: float = field(
        default_factory=lambda: float(
            os.getenv("LLM_TIMEOUT_SECONDS") or os.getenv("OLLAMA_TIMEOUT_SECONDS", "300")
        )
    )
    context_size: int = field(
        default_factory=lambda: int(
            os.getenv("LLM_CONTEXT_SIZE") or os.getenv("OLLAMA_CONTEXT_SIZE", "16384")
        )
    )
    max_tokens: int = field(
        default_factory=lambda: int(
            os.getenv("LLM_MAX_TOKENS") or os.getenv("OLLAMA_MAX_TOKENS", "1024")
        )
    )
    keep_alive: str = os.getenv("OLLAMA_KEEP_ALIVE", "10m")
    system_prompt: str = os.getenv(
        "SYSTEM_PROMPT",
        "You are a helpful conversational assistant. Use the conversation history "
        "to maintain continuity. Be clear and practical. Ask for clarification "
        "when needed. Do not invent facts about the user.",
    )

    def __post_init__(self):
        if self.commerce_google_daily_calls < 1:
            raise ValueError("COMMERCE_GOOGLE_DAILY_CALLS must be positive")
        if (
            not isfinite(self.commerce_planner_budget)
            or not 0 <= self.commerce_planner_budget <= 60
        ):
            raise ValueError("COMMERCE_PLANNER_BUDGET_SECONDS must be between 0 and 60")

    @property
    def commerce_google_enabled(self):
        return (
            self.commerce_decision_highlights
            or self.commerce_decision_review
            or self.commerce_decision_routing
            or self.commerce_decision_memory
            or self.commerce_flash_lite_backup
        )

    @property
    def prompt_budget(self):
        # UTF-8 bytes are a conservative token estimate; reserve template/output space.
        return self.context_size - self.max_tokens - 1024
