# WHAT THIS CODE DOES:
#     Provides reusable, platform-agnostic Condition evaluators and a
#     `ConditionRegistry`:
#       1. `media_scope`: checks if the incoming comment/event belongs to one of
#          the automation's selected `media_ids`.
#       2. `exclude_comment_replies`: skips nested comment replies (`parent_id != None`).
#       3. `keyword_match`: matches text using `exact`, `contains`, or `whole_word`,
#          with safe Unicode normalization, optional punctuation cleanup, case
#          sensitivity toggle, and emoji support!
#       4. `condition_group`: reusable `AND` / `OR` combinator for future multi-condition
#          workflows (Story Reply, WhatsApp, Telegram).

# WHY IT EXISTS:
#     Section 13: "Do not make every template implement its own keyword matching."
#     Every future template (Instagram Story Reply, DM Keyword, WhatsApp Keyword,
#     Telegram Keyword) reuses `keyword_match` and `condition_group` directly!

from __future__ import annotations

import inspect
import re
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from email_validator import EmailNotValidError, validate_email

from app.core.database import get_pool
from app.integrations.events import InboundEvent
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
)-> str:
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
    state_updates: dict[str, Any] = field(default_factory=dict)


class ConditionHandler(ABC):
    condition_type: str

    @abstractmethod
    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        """Evaluate condition purely against TriggerContext + step config."""

    async def evaluate_async(
        self,
        context: TriggerContext,
        config: dict[str, Any],
        *,
        state_data: dict[str, Any] | None = None,
        incoming_event: InboundEvent | None = None,
    ) -> ConditionOutcome:
        """Async-capable evaluation hook used by AutomationExecutor for I/O conditions."""
        res = self.evaluate(context, config)
        if inspect.isawaitable(res):
            return await res
        return res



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

    def __init__(self, registry: ConditionRegistry) -> None:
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


_EMAIL_CANDIDATE_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
)
_OPT_OUT_WORDS = frozenset(
    {"stop", "cancel", "skip", "no", "no thanks", "unsubscribe"}
)


def extract_valid_email(text: str | None) -> str | None:
    """
    Extract and strictly syntax-validate the first email address inside a user DM.
    Returns normalized lowercase email or None if invalid.
    """
    if not text or not text.strip():
        return None
    for match in _EMAIL_CANDIDATE_RE.finditer(text):
        candidate = match.group(0).strip(".,;:!?()[]<>\"'")
        try:
            validated = validate_email(candidate, check_deliverability=False)
            return validated.normalized.lower()
        except EmailNotValidError:
            continue
    return None


def is_opt_out_reply(text: str | None) -> bool:
    if not text:
        return False
    cleaned = text.strip().lower().strip(".!?")
    return cleaned in _OPT_OUT_WORDS


class LinkClickedCondition(ConditionHandler):
    """Checks PostgreSQL `automation_tracked_links.first_clicked_at IS NOT NULL`."""

    condition_type = "tracking.link_clicked"

    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        raise NotImplementedError("Use evaluate_async for LinkClickedCondition")

    async def evaluate_async(
        self,
        context: TriggerContext,
        config: dict[str, Any],
        *,
        state_data: dict[str, Any] | None = None,
        incoming_event: InboundEvent | None = None,
    ) -> ConditionOutcome:
        from app.modules.automations import tracked_link_repository as link_repo

        state = state_data or {}
        raw_link_id = state.get("tracked_link_id")
        if not raw_link_id:
            return ConditionOutcome(
                matched=False,
                reason="NO_TRACKED_LINK_RECORDED",
            )

        clicked = await link_repo.was_link_clicked(
            get_pool(),
            tracked_link_id=UUID(str(raw_link_id)),
            org_id=context.event.org_id,
        )
        return ConditionOutcome(
            matched=clicked,
            reason="LINK_CLICKED" if clicked else "LINK_NOT_CLICKED",
            metadata={"tracked_link_id": str(raw_link_id), "clicked": clicked},
        )


class EmailReplyCondition(ConditionHandler):
    """
    Extracts and validates an email address from an inbound DM reply, respects
    polite opt-out phrases, and saves valid emails idempotently to `contacts`
    and `contact_captures`.
    """

    condition_type = "input.valid_email"

    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        raise NotImplementedError("Use evaluate_async for EmailReplyCondition")

    async def evaluate_async(
        self,
        context: TriggerContext,
        config: dict[str, Any],
        *,
        state_data: dict[str, Any] | None = None,
        incoming_event: InboundEvent | None = None,
    ) -> ConditionOutcome:
        from app.modules.contacts import repository as contacts_repo

        state = state_data or {}
        reply_text = incoming_event.text if incoming_event is not None else None
        attempts = int(state.get("email_attempts", 0)) + 1
        max_attempts = int(config.get("max_attempts", 2))

        if is_opt_out_reply(reply_text):
            return ConditionOutcome(
                matched=False,
                reason="USER_OPTED_OUT_EMAIL",
                metadata={"attempts": attempts, "opted_out": True},
                state_updates={
                    "email_attempts": attempts,
                    "email_opted_out": True,
                },
            )

        valid_email = extract_valid_email(reply_text)
        if valid_email is None:
            exhausted = attempts >= max_attempts
            return ConditionOutcome(
                matched=False,
                reason=(
                    "EMAIL_MAX_ATTEMPTS_EXCEEDED"
                    if exhausted
                    else "EMAIL_FORMAT_INVALID"
                ),
                metadata={"attempts": attempts, "max_attempts": max_attempts},
                state_updates={
                    "email_attempts": attempts,
                    "email_exhausted": exhausted,
                },
            )

        recipient_igsid = state.get("recipient_igsid") or (
            incoming_event.sender_id if incoming_event else context.event.sender_id
        )
        now = datetime.now(UTC)
        contact = await contacts_repo.upsert_contact(
            get_pool(),
            org_id=context.event.org_id,
            connected_account_id=context.event.connected_account_id,
            platform=context.event.platform,
            external_user_id=str(recipient_igsid),
            username=context.event.sender_username,
            last_interacted_at=now,
        )
        capture_id = await contacts_repo.save_contact_email_capture(
            get_pool(),
            org_id=context.event.org_id,
            contact_id=contact.id,
            automation_id=UUID(str(state["automation_id"])),
            execution_id=UUID(str(state["execution_id"])),
            connected_account_id=context.event.connected_account_id,
            platform=context.event.platform,
            email=valid_email,
            captured_at=now,
        )

        return ConditionOutcome(
            matched=True,
            reason="EMAIL_CAPTURED",
            metadata={
                "contact_id": str(contact.id),
                "capture_id": str(capture_id) if capture_id else None,
                "attempts": attempts,
            },
            state_updates={
                "contact_id": str(contact.id),
                "email_captured": True,
                "email_attempts": attempts,
            },
        )


condition_registry = ConditionRegistry()
# Register built-in shared conditions automatically!
condition_registry.register(MediaScopeCondition())
condition_registry.register(ExcludeCommentRepliesCondition())
condition_registry.register(KeywordMatchCondition())
condition_registry.register(ConditionGroupCondition(condition_registry))
condition_registry.register(LinkClickedCondition())
condition_registry.register(EmailReplyCondition())