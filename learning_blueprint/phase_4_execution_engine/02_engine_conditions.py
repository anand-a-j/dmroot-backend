"""
===============================================================================
LEARNING BLUEPRINT — PHASE 4, STEP 2
===============================================================================
WHERE TO ADD:
    app/modules/automations/engine/conditions.py

WHAT THIS CODE DOES:
    Provides reusable, platform-agnostic Condition evaluators and a
    `ConditionRegistry`:
      1. `media_scope`: checks if the incoming comment/event belongs to one of
         the automation's selected `media_ids`.
      2. `exclude_comment_replies`: skips nested comment replies (`parent_id != None`).
      3. `keyword_match`: matches text using `exact`, `contains`, or `whole_word`,
         with safe Unicode normalization, optional punctuation cleanup, case
         sensitivity toggle, and emoji support!
      4. `condition_group`: reusable `AND` / `OR` combinator for future multi-condition
         workflows (Story Reply, WhatsApp, Telegram).

WHY IT EXISTS:
    Section 13: "Do not make every template implement its own keyword matching."
    Every future template (Instagram Story Reply, DM Keyword, WhatsApp Keyword,
    Telegram Keyword) reuses `keyword_match` and `condition_group` directly!
===============================================================================
"""

from __future__ import annotations

import re
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from app.modules.automations.engine.triggers import TriggerContext
from app.modules.automations.enums import KeywordMatchMode

# Collapses repeated whitespace into a single space.
_MULTI_SPACE_RE = re.compile(r"\s+")
# Strips common leading/trailing punctuation while keeping emojis & Unicode letters intact!
_EDGE_PUNCT_RE = re.compile(r"^[\s.,!?;:\"'`()\[\]{}<>~|\\/]+|[\s.,!?;:\"'`()\[\]{}<>~|\\/]+$")


def normalize_match_text(
    text: str,
    *,
    case_sensitive: bool,
    normalize_text: bool,
) -> str:
    """
    Safely normalize user text (comments or DMs) before keyword comparison.
    Preserves emojis and non-English Unicode scripts cleanly.
    """
    value = unicodedata.normalize("NFKC", text)
    if normalize_text:
        value = _MULTI_SPACE_RE.sub(" ", value).strip()
    if not case_sensitive:
        value = value.casefold()
    return value


def match_keyword(
    *,
    raw_text: str | None,
    keywords: list[str],
    match_mode: KeywordMatchMode,
    case_sensitive: bool = False,
    normalize_text: bool = True,
) -> str | None:
    """
    Return the first matching keyword from `keywords`, or None if no keyword matches.

    Handles edge cases cleanly:
      - Empty or whitespace-only comment -> returns None
      - Emoji-only comments (e.g. "🔥") -> matches keyword "🔥"
      - Punctuation around words (e.g. "PRICE!!!" or "price?") -> matches whole_word "price"
      - Multiple keywords in one comment -> deterministic first-keyword match
    """
    if not raw_text or not raw_text.strip() or not keywords:
        return None

    haystack = normalize_match_text(
        raw_text,
        case_sensitive=case_sensitive,
        normalize_text=normalize_text,
    )
    if not haystack:
        return None

    # For exact match when normalize_text=True, ignore trailing exclamation/question marks.
    haystack_clean_edges = _EDGE_PUNCT_RE.sub("", haystack) if normalize_text else haystack

    for original_kw in keywords:
        needle = normalize_match_text(
            original_kw,
            case_sensitive=case_sensitive,
            normalize_text=normalize_text,
        )
        if not needle:
            continue

        if match_mode is KeywordMatchMode.EXACT:
            if haystack == needle or haystack_clean_edges == needle:
                return original_kw

        elif match_mode is KeywordMatchMode.CONTAINS:
            if needle in haystack:
                return original_kw

        elif match_mode is KeywordMatchMode.WHOLE_WORD:
            # Unicode-safe whole-word boundary: cannot be immediately preceded or
            # followed by an alphanumeric character (`\w`), so "price!" and "🔥" both match,
            # while "priceless" does NOT match "price"!
            escaped = re.escape(needle)
            is_word_like = any(ch.isalnum() for ch in needle)
            if is_word_like:
                pattern = rf"(?<!\w){escaped}(?!\w)"
                if re.search(pattern, haystack):
                    return original_kw
            else:
                # Symbol/emoji-only keyword (e.g. "🔥"): match standalone or token-separated.
                if needle in haystack:
                    return original_kw

    return None


@dataclass(frozen=True, slots=True)
class ConditionOutcome:
    matched: bool
    reason: str
    metadata: dict[str, Any] = field(default_factory=dict)


class ConditionHandler(ABC):
    condition_type: str

    @abstractmethod
    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        """Evaluate condition purely against TriggerContext + step config."""


class MediaScopeCondition(ConditionHandler):
    condition_type = "media_scope"

    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        target_ids = config.get("media_ids") or []
        if not target_ids:
            return ConditionOutcome(matched=True, reason="ALL_MEDIA_ALLOWED")

        media_id = context.media_id
        if not media_id:
            return ConditionOutcome(
                matched=False,
                reason="MISSING_MEDIA_CONTEXT",
            )

        if media_id in target_ids:
            return ConditionOutcome(
                matched=True,
                reason="MEDIA_MATCHED",
                metadata={"media_id": media_id},
            )
        return ConditionOutcome(
            matched=False,
            reason="MEDIA_NOT_TARGETED",
            metadata={"media_id": media_id},
        )


class ExcludeCommentRepliesCondition(ConditionHandler):
    condition_type = "exclude_comment_replies"

    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        if context.parent_id is not None:
            return ConditionOutcome(
                matched=False,
                reason="IS_COMMENT_REPLY",
            )
        return ConditionOutcome(matched=True, reason="TOP_LEVEL_COMMENT")


class KeywordMatchCondition(ConditionHandler):
    condition_type = "keyword_match"

    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        keywords = list(config.get("keywords") or [])
        mode = KeywordMatchMode(config.get("match_mode", KeywordMatchMode.CONTAINS.value))
        case_sensitive = bool(config.get("case_sensitive", False))
        normalize_text = bool(config.get("normalize_text", True))

        matched_kw = match_keyword(
            raw_text=context.text,
            keywords=keywords,
            match_mode=mode,
            case_sensitive=case_sensitive,
            normalize_text=normalize_text,
        )
        if matched_kw is None:
            return ConditionOutcome(matched=False, reason="KEYWORD_NOT_MATCHED")

        # Note: store ONLY the matched rule keyword (customer's own config),
        # NEVER the commenter's full text (avoids PII in execution logs!).
        return ConditionOutcome(
            matched=True,
            reason="KEYWORD_MATCHED",
            metadata={"matched_keyword": matched_kw, "match_mode": mode.value},
        )


class ConditionGroupCondition(ConditionHandler):
    """
    Reusable AND / OR condition combinator for multi-condition workflows.
    Config shape: {"operator": "AND" | "OR", "conditions": [{"type": ..., "config": ...}]}
    """

    condition_type = "condition_group"

    def __init__(self, registry: "ConditionRegistry") -> None:
        self._registry = registry

    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        operator = str(config.get("operator", "AND")).upper()
        children = list(config.get("conditions") or [])
        if not children:
            return ConditionOutcome(matched=True, reason="EMPTY_CONDITION_GROUP")

        results: list[ConditionOutcome] = []
        for child in children:
            handler = self._registry.get(child["type"])
            outcome = handler.evaluate(context, child.get("config") or {})
            results.append(outcome)
            if operator == "AND" and not outcome.matched:
                return ConditionOutcome(
                    matched=False,
                    reason=outcome.reason,
                    metadata={"failed_condition": child["type"]},
                )
            if operator == "OR" and outcome.matched:
                return ConditionOutcome(
                    matched=True,
                    reason=outcome.reason,
                    metadata={"matched_condition": child["type"], **outcome.metadata},
                )

        if operator == "AND":
            return ConditionOutcome(matched=True, reason="ALL_CONDITIONS_MATCHED")
        return ConditionOutcome(matched=False, reason="NO_OR_CONDITION_MATCHED")


class ConditionRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, ConditionHandler] = {}

    def register(self, handler: ConditionHandler) -> None:
        key = handler.condition_type.strip().lower()
        self._handlers[key] = handler

    def get(self, condition_type: str) -> ConditionHandler:
        key = condition_type.strip().lower()
        handler = self._handlers.get(key)
        if handler is None:
            raise ValueError(f"Condition handler '{condition_type}' is not registered")
        return handler


condition_registry = ConditionRegistry()
# Register built-in shared conditions automatically!
condition_registry.register(MediaScopeCondition())
condition_registry.register(ExcludeCommentRepliesCondition())
condition_registry.register(KeywordMatchCondition())
condition_registry.register(ConditionGroupCondition(condition_registry))
