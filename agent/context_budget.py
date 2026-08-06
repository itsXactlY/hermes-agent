"""Context Budget Manager — intelligent system prompt assembly.

The core problem this solves: the harness blindly concatenates every component
into the system prompt without measuring, prioritizing, or budgeting. The result
is 130+ KB of tokens sent on every API call before the user even speaks — burning
25-100% of the context window on scaffolding.

This module provides a budget-aware assembly layer that:
1. Measures every component's token cost before injection
2. Prioritizes by importance (identity > project > active guidance > ...)
3. Enforces a total system prompt budget derived from the model's context window
4. Defers or truncates components that don't fit
5. Reports what was deferred so bridge tools can serve them on demand

Design principles:
- NEVER block identity or project context (tiers 0-1)
- ALWAYS measure before injecting (no blind appends)
- Deferral is better than truncation (preserve full content, serve on demand)
- The budget is a soft limit with a hard ceiling (graceful degradation)
- Every decision is logged so the operator can audit what happened
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────

CHARS_PER_TOKEN = 4.0

# What fraction of the context window the system prompt may consume.
# 15% is aggressive but necessary for small-context models (32K-128K).
# For large-context models (200K+) this still allows 30-40K tokens.
SYSTEM_PROMPT_FRACTION = 0.15

# Hard ceiling: never exceed this many tokens for the system prompt,
# regardless of context window size. Prevents waste on 1M+ models.
SYSTEM_PROMPT_MAX_TOKENS = 20_000

# Minimum budget: even if the model reports a tiny context window,
# we need at least this much for identity + project context.
SYSTEM_PROMPT_MIN_TOKENS = 4_000


class Priority(IntEnum):
    """Component priority tiers. Lower number = higher priority.

    Tier 0-1 are NEVER deferred — they define who the agent is and what
    it's working on. Everything else can be deferred or trimmed.
    """
    IDENTITY = 0        # SOUL.md (trimmed), default identity
    PROJECT = 1         # AGENTS.md, .cursorrules, workspace context
    ACTIVE_GUIDANCE = 2 # Tool-specific guidance for tools IN USE
    TOOL_SCHEMAS = 3    # Core tool definitions (full JSON schemas)
    SKILLS_INDEX = 4    # Skills catalog (descriptions)
    DEFERRED_TOOLS = 5  # MCP/plugin tools behind bridge
    BACKGROUND = 6      # MEMORY.md, USER.md, timestamp
    DEFERRED = 7        # Everything else (served on demand)


@dataclass
class Component:
    """A measured system prompt component."""
    name: str
    content: str
    tokens: int
    priority: Priority
    deferred: bool = False
    truncatable: bool = False
    original_tokens: int = 0  # Before truncation

    @classmethod
    def measure(cls, name: str, content: str, priority: Priority,
                truncatable: bool = False) -> "Component":
        """Create a component with automatic token measurement."""
        if not content or not content.strip():
            return cls(name=name, content="", tokens=0, priority=priority)
        tokens = int(math.ceil(len(content) / CHARS_PER_TOKEN))
        return cls(
            name=name,
            content=content,
            tokens=tokens,
            priority=priority,
            truncatable=truncatable,
            original_tokens=tokens,
        )


@dataclass
class BudgetReport:
    """Audit trail of what the budget manager decided."""
    context_window: int
    system_budget: int
    total_injected: int
    total_deferred: int
    components: List[Dict[str, Any]] = field(default_factory=list)
    deferred_components: List[str] = field(default_factory=list)
    trimmed_components: List[str] = field(default_factory=list)
    over_budget: bool = False

    def summary(self) -> str:
        """Human-readable budget report."""
        lines = [
            f"Context Budget Report:",
            f"  Context window:  {self.context_window:,} tokens",
            f"  System budget:   {self.system_budget:,} tokens",
            f"  Injected:        {self.total_injected:,} tokens",
            f"  Deferred:        {self.total_deferred:,} tokens",
            f"  Remaining:       {self.system_budget - self.total_injected:,} tokens",
        ]
        if self.deferred_components:
            lines.append(f"  Deferred items:  {', '.join(self.deferred_components)}")
        if self.trimmed_components:
            lines.append(f"  Trimmed items:   {', '.join(self.trimmed_components)}")
        if self.over_budget:
            lines.append(f"  ⚠ OVER BUDGET — some components were forced")
        return "\n".join(lines)


class ContextBudgetManager:
    """Measures, prioritizes, and enforces the system prompt budget.

    Usage:
        budget = ContextBudgetManager.from_context_length(128_000)

        # Measure components
        soul = budget.measure("SOUL.md", soul_content, Priority.IDENTITY)
        skills = budget.measure("skills_index", skills_prompt, Priority.SKILLS_INDEX)

        # Check if they fit
        if budget.can_include(soul):
            budget.include(soul)
        if budget.can_include(skills):
            budget.include(skills)
        else:
            budget.defer(skills)

        # Get the report
        report = budget.report()
    """

    def __init__(self, context_window: int, system_budget: Optional[int] = None):
        self.context_window = context_window
        self.system_budget = system_budget or self._compute_budget(context_window)
        self._included: List[Component] = []
        self._deferred: List[Component] = []
        self._total_tokens = 0

    @classmethod
    def from_context_length(cls, context_length: Optional[int]) -> "ContextBudgetManager":
        """Create from the model's context window size."""
        if not context_length or context_length <= 0:
            # Unknown context — use a conservative default
            logger.warning("Unknown context window, using 128K default")
            context_length = 128_000
        return cls(context_window=context_length)

    @classmethod
    def from_agent(cls, agent: Any) -> "ContextBudgetManager":
        """Create from an AIAgent instance, reading its context length."""
        ctx_len = None
        cc = getattr(agent, "context_compressor", None)
        if cc is not None:
            ctx_len = getattr(cc, "context_length", None)
        return cls.from_context_length(ctx_len)

    def _compute_budget(self, context_window: int) -> int:
        """Compute the system prompt budget from context window size."""
        budget = int(context_window * SYSTEM_PROMPT_FRACTION)
        budget = max(budget, SYSTEM_PROMPT_MIN_TOKENS)
        budget = min(budget, SYSTEM_PROMPT_MAX_TOKENS)
        return budget

    @property
    def remaining(self) -> int:
        """Tokens remaining in the budget."""
        return max(0, self.system_budget - self._total_tokens)

    def can_include(self, component: Component) -> bool:
        """Check if a component fits in the remaining budget.

        Tier 0-1 components ALWAYS return True — they're never deferred.
        """
        if component.priority <= Priority.PROJECT:
            return True
        return component.tokens <= self.remaining

    def include(self, component: Component) -> bool:
        """Include a component in the system prompt. Returns True if included.

        Tier 0-1 components are always included regardless of budget.
        For tier 2+, if the component doesn't fit, it's deferred automatically.
        """
        if component.tokens == 0:
            return False

        if component.priority <= Priority.PROJECT:
            # Always include identity and project context
            self._included.append(component)
            self._total_tokens += component.tokens
            logger.debug("Budget: included %s (%d tokens, tier %d, FORCED)",
                        component.name, component.tokens, component.priority)
            return True

        if component.tokens <= self.remaining:
            self._included.append(component)
            self._total_tokens += component.tokens
            logger.debug("Budget: included %s (%d tokens, tier %d, %d remaining)",
                        component.name, component.tokens, component.priority,
                        self.remaining)
            return True

        # Doesn't fit — try truncation first, then defer
        if component.truncatable and component.original_tokens > 0:
            # Truncate to fit remaining budget (leave 10% headroom)
            target_tokens = int(self.remaining * 0.9)
            if target_tokens > 100:  # Only truncate if we can keep something meaningful
                target_chars = int(target_tokens * CHARS_PER_TOKEN)
                truncated_content = component.content[:target_chars]
                # Try to break at a word boundary
                last_space = truncated_content.rfind(" ")
                if last_space > target_chars * 0.8:
                    truncated_content = truncated_content[:last_space]
                truncated_content += "\n[truncated by context budget]"

                truncated = Component(
                    name=component.name,
                    content=truncated_content,
                    tokens=int(math.ceil(len(truncated_content) / CHARS_PER_TOKEN)),
                    priority=component.priority,
                    truncatable=True,
                    original_tokens=component.original_tokens,
                )
                self._included.append(truncated)
                self._total_tokens += truncated.tokens
                logger.info("Budget: truncated %s (%d → %d tokens)",
                           component.name, component.original_tokens, truncated.tokens)
                return True

        # Can't fit even truncated — defer
        self.defer(component)
        return False

    def defer(self, component: Component) -> None:
        """Defer a component — it won't be in the system prompt.

        Deferred components can still be served on demand via bridge tools.
        """
        component.deferred = True
        self._deferred.append(component)
        logger.debug("Budget: deferred %s (%d tokens, tier %d)",
                    component.name, component.tokens, component.priority)

    def get_included_content(self, separator: str = "\n\n") -> str:
        """Build the final system prompt from included components."""
        return separator.join(
            c.content for c in self._included if c.content and c.content.strip()
        )

    def get_included_parts(self) -> List[str]:
        """Return included component contents as a list."""
        return [c.content for c in self._included if c.content and c.content.strip()]

    def get_deferred_names(self) -> Set[str]:
        """Names of deferred components — for bridge tool catalogs."""
        return {c.name for c in self._deferred}

    def get_deferred_content(self) -> Dict[str, str]:
        """Deferred component contents — for on-demand serving."""
        return {c.name: c.content for c in self._deferred if c.content}

    def report(self) -> BudgetReport:
        """Generate an audit report of all budget decisions."""
        total_included = sum(c.tokens for c in self._included)
        total_deferred = sum(c.tokens for c in self._deferred)

        report = BudgetReport(
            context_window=self.context_window,
            system_budget=self.system_budget,
            total_injected=total_included,
            total_deferred=total_deferred,
            over_budget=total_included > self.system_budget,
        )

        for c in self._included:
            entry = {
                "name": c.name,
                "tokens": c.tokens,
                "priority": c.priority.name,
                "included": True,
            }
            if c.original_tokens > c.tokens:
                entry["original_tokens"] = c.original_tokens
                entry["truncated"] = True
                report.trimmed_components.append(c.name)
            report.components.append(entry)

        for c in self._deferred:
            report.components.append({
                "name": c.name,
                "tokens": c.tokens,
                "priority": c.priority.name,
                "deferred": True,
            })
            report.deferred_components.append(c.name)

        return report


# ── Singleton budget for the current session ─────────────────────────────────

_current_budget: Optional[ContextBudgetManager] = None


def get_current_budget() -> Optional[ContextBudgetManager]:
    """Get the current session's budget manager, if initialized."""
    return _current_budget


def init_budget(context_length: Optional[int]) -> ContextBudgetManager:
    """Initialize the global budget manager for this session."""
    global _current_budget
    _current_budget = ContextBudgetManager.from_context_length(context_length)
    logger.info("Context budget initialized: %d token budget (context: %d)",
               _current_budget.system_budget, _current_budget.context_window)
    return _current_budget


def reset_budget() -> None:
    """Reset the global budget manager (e.g., after context compression)."""
    global _current_budget
    _current_budget = None
