"""
Prompt Builder — assembles a ``PromptPackage`` from a ``ConversationContext``.

The Prompt Builder is the SOLE consumer of ``ConversationContext`` and
the SOLE producer of ``PromptPackage``. It receives exactly ONE object
(the context) and produces exactly ONE object (the package).

The prompt is assembled in a FIXED, deterministic order (from
AI_MASTER_DESIGN.md §7.1):

    1. System Rules
    2. Platform Constraints
    3. Runtime Rules
    4. Current Context
    5. Conversation State
    6. Current Tool Metadata
    7. Tool Results (future placeholder)
    8. User Message
    9. Output Instructions

This order NEVER changes.

The builder does NOT:
  - Call any model or provider
  - Execute tools
  - Access Telegram, Supabase, or any external service
  - Modify any existing feature
  - Use globals or singletons

Everything is dependency-injected. The builder is stateless.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from backend.ai.conversation.context_builder import ConversationContext
from backend.ai.prompt.budget import TokenBudget, compute_budget
from backend.ai.prompt.template import (
    OUTPUT_INSTRUCTIONS_TEMPLATE,
    PLATFORM_CONSTRAINTS_TEMPLATE,
    RUNTIME_RULES_TEMPLATE,
    SYSTEM_RULES_TEMPLATE,
    PromptSection,
)
from backend.ai.prompt.validator import validate_prompt_package


@dataclass(frozen=True)
class PromptPackage:
    """The immutable output of the Prompt Builder.

    This is the ONLY object a future provider will receive. It contains
    everything needed to construct a model request, with no AI-specific
    logic inside it.

    Attributes:
        system_prompt:          Merged system rules + platform constraints + runtime rules.
        runtime_context:         Text block of runtime context (time, settings, AI state).
        conversation_context:    Text block of conversation state (panel, flow, reply, history).
        tool_context:            Text block of current/last tool metadata.
        user_input:             The owner's raw text message.
        metadata:               Dict with builder metadata (section count, format, timestamps).
        estimated_tokens:       TokenBudget with all token estimates.
        sections:               Dict mapping each ``PromptSection`` to its rendered text.
                                 This is the raw material formatters consume.
    """

    system_prompt: str
    runtime_context: str
    conversation_context: str
    tool_context: str
    user_input: str
    metadata: dict[str, Any]
    estimated_tokens: TokenBudget
    sections: dict[PromptSection, str] = field(default_factory=dict)


class PromptBuilder:
    """Assembles ``PromptPackage`` objects from ``ConversationContext``.

    Stateless. No globals. No I/O. Receives a context, produces a
    package. If the context changes, the caller builds a new context
    and calls ``build()`` again — the package is immutable.

    Usage::

        builder = PromptBuilder()
        package = builder.build(context)
        # package is frozen — pass to a future provider
    """

    __slots__ = ()

    def build(
        self, context: ConversationContext, tool_block: str = ""
    ) -> PromptPackage:
        """Assemble an immutable ``PromptPackage`` from a conversation context.

        Budget policy: conversation history has its OWN bounded budget
        (``DEFAULT_MAX_HISTORY_TOKENS``); the oldest entries are trimmed until
        the remaining history fits it. The whole-prompt estimate is still
        computed and reported, but it never evicts history: system
        instructions, the tool contract and the current request are
        never-evictable categories (§26.2), and the 55-tool contract alone can
        exceed the whole-prompt ceiling — treating that as "trim history"
        erased every prior turn on every request and made multi-turn
        references and corrections unanswerable.

        The system rules, the current user message, the tool contract, reply
        context and the Telegram surrounding window are always preserved.

        Args:
            context: The ``ConversationContext`` produced by the Conversation Layer.
            tool_block: Already-rendered available-tool schema text for this
                request (empty when tools are disabled or the registry is
                empty). It is rendered INTO the tool section BEFORE the budget
                is computed, so the schemas are counted in the reported
                estimate.

        Returns:
            A frozen ``PromptPackage`` with all sections in fixed order.
        """
        sections = self._render_sections(context, tool_block)
        sections, history_meta = self._trim_history_to_budget(context, sections)
        budget = compute_budget(sections, language=context.language)

        package = PromptPackage(
            system_prompt=self._merge_system(sections),
            runtime_context=sections.get(PromptSection.CURRENT_CONTEXT, ""),
            conversation_context=sections.get(PromptSection.CONVERSATION_STATE, ""),
            tool_context=sections.get(PromptSection.TOOL_METADATA, ""),
            user_input=sections.get(PromptSection.USER_MESSAGE, ""),
            metadata={
                "section_count": len(sections),
                "language": context.language,
                "timezone": context.timezone,
                "session_id": context.session_id,
                "state": context.state.value,
                "built_at": datetime.now(timezone.utc).isoformat(),
                **history_meta,
            },
            estimated_tokens=budget,
            sections=sections,
        )

        validate_prompt_package(package)
        return package

    def _render_sections(
        self, ctx: ConversationContext, tool_block: str = ""
    ) -> dict[PromptSection, str]:
        """Render all 9 sections from the context, in fixed order."""
        sections: dict[PromptSection, str] = {}

        sections[PromptSection.SYSTEM_RULES] = SYSTEM_RULES_TEMPLATE
        sections[PromptSection.PLATFORM_CONSTRAINTS] = PLATFORM_CONSTRAINTS_TEMPLATE
        sections[PromptSection.RUNTIME_RULES] = RUNTIME_RULES_TEMPLATE
        sections[PromptSection.MEMORY] = self._render_memory(ctx)
        sections[PromptSection.PREFERENCES] = self._render_preferences(ctx)
        sections[PromptSection.CURRENT_CONTEXT] = self._render_current_context(ctx)
        sections[PromptSection.CONVERSATION_STATE] = self._render_conversation_state(ctx)
        sections[PromptSection.TOOL_METADATA] = self._render_tool_metadata(ctx, tool_block)
        sections[PromptSection.TOOL_RESULTS] = self._render_tool_results(ctx)
        sections[PromptSection.USER_MESSAGE] = self._render_user_message(ctx)
        sections[PromptSection.OUTPUT_INSTRUCTIONS] = OUTPUT_INSTRUCTIONS_TEMPLATE

        return sections

    def _merge_system(self, sections: dict[PromptSection, str]) -> str:
        """Merge system-level sections into one string.

        Includes EVERY section that shapes the assistant's behavior — system
        rules, platform constraints, runtime rules, memory, preferences, and
        output instructions — in ``SECTION_ORDER`` order. The remaining
        sections (current context, conversation state, tool metadata, user
        message) travel as their own messages; see the dispatcher's message
        assembly.

        Memory and the output instructions used to be rendered into
        ``sections`` and then dropped here, so the retrieved memory never
        reached the model and the JSON action contract was never sent.
        """
        parts = [
            sections.get(PromptSection.SYSTEM_RULES, ""),
            sections.get(PromptSection.PLATFORM_CONSTRAINTS, ""),
            sections.get(PromptSection.RUNTIME_RULES, ""),
            sections.get(PromptSection.MEMORY, ""),
            sections.get(PromptSection.PREFERENCES, ""),
            sections.get(PromptSection.OUTPUT_INSTRUCTIONS, ""),
        ]
        return "\n\n".join(p for p in parts if p)

    def _render_preferences(self, ctx: ConversationContext) -> str:
        """Render the preferences block from PreferencesContext."""
        p = ctx.preferences
        lines: list[str] = ["[Preferences]"]
        # This is the owner's GLOBAL default, not this request's effective
        # language. The authoritative instruction is rendered in the runtime
        # context block; labelling both prevents competing instructions.
        lines.append(f"Global default language: {p.language}")
        lines.append(f"Personality: {p.personality}")
        lines.append(f"Response Style: {p.response_style}")
        lines.append(f"Auto-memory: {'enabled' if p.auto_memory else 'disabled'}")
        lines.append(f"Auto-tools: {'enabled' if p.auto_tools else 'disabled'}")
        if p.custom_instructions:
            lines.append(f"Custom Instructions: {p.custom_instructions}")
        return "\n".join(lines)

    def _render_memory(self, ctx: ConversationContext) -> str:
        """Render the memory block from MemoryManager output.

        The memory dict contains up to three keys: ``permanent``,
        ``long``, and ``short``. Each is a pre-formatted text block
        (or empty string). We merge them into a single ``[Memory]``
        section with sub-headers.
        """
        mem = ctx.memory
        if not mem:
            return ""
        lines: list[str] = ["[Memory]"]
        permanent = mem.get("permanent", "")
        long_term = mem.get("long", "")
        short = mem.get("short", "")
        if permanent:
            lines.append("[Permanent Facts]")
            lines.append(permanent)
        if long_term:
            if lines[-1] != "[Memory]":
                lines.append("")
            lines.append("[Long-term Memory]")
            lines.append(long_term)
        if short:
            if lines[-1] != "[Memory]":
                lines.append("")
            lines.append("[Short-term Memory]")
            lines.append(short)
        if len(lines) == 1:
            return ""
        return "\n".join(lines)

    def _render_current_context(self, ctx: ConversationContext) -> str:
        """Render the runtime/context block (§25.1 fields)."""
        lines: list[str] = ["[Runtime Context]"]
        lines.append(f"Menu: {ctx.current_menu}")
        lines.append(f"Panel: {ctx.current_panel}")
        lines.append(f"Category: {ctx.current_category}")
        lines.append(f"Pending Action: {ctx.pending_action or 'None'}")
        lines.append(f"Timezone: {ctx.timezone}")
        lines.append(f"Language: {ctx.language} (effective for this response)")
        lines.append(f"Current Time: {ctx.current_time}")

        if ctx.settings.settings:
            settings_str = ", ".join(
                f"{k}={v}" for k, v in sorted(ctx.settings.settings.items())
            )
            lines.append(f"Settings: {settings_str}")
        else:
            lines.append("Settings: None")

        if ctx.runtime.ai_enabled:
            lines.append(
                f"AI: enabled (provider={ctx.runtime.active_provider or 'none'}, "
                f"model={ctx.runtime.active_model or 'unknown'}, "
                f"requests={ctx.runtime.total_requests}, "
                f"responses={ctx.runtime.total_responses}, "
                f"turn={ctx.runtime.turn_count})"
            )
        else:
            lines.append("AI: disabled")

        return "\n".join(lines)

    @staticmethod
    def _render_user_message(ctx: ConversationContext) -> str:
        """Render the owner's request as the authoritative current request.

        When a Telegram surrounding block is present the request is explicitly
        labeled, so the model can never mistake one of the nearby Telegram
        lines for the instruction it must act on. Without surrounding context
        the request text travels byte-identical to before.
        """
        if ctx.telegram_chat.is_empty:
            return ctx.user_text
        return f"[Current Request]\n{ctx.user_text}"

    def _render_conversation_state(self, ctx: ConversationContext) -> str:
        """Render the conversation state block."""
        lines: list[str] = ["[Conversation State]"]
        lines.append(f"State: {ctx.state.value}")
        lines.append(f"Flow: {ctx.current_flow or 'None'}")

        # The REAL surrounding Telegram messages of this chat travel here as
        # context DATA. They are rendered before the reply/history blocks and
        # never merged into the runtime AI history.
        telegram_block = ctx.telegram_chat.render()
        if telegram_block:
            lines.append(telegram_block)

        if ctx.reply.exists:
            if ctx.reply.is_ai_message:
                lines.append("[Reply to AI Message]")
                lines.append(f"Message ID: {ctx.reply.message_id}")
                lines.append(f"AI Session: {ctx.reply.ai_session_id or 'Unknown'}")
                lines.append(f"AI Role: {ctx.reply.ai_role or 'assistant'}")
                # Labels use the canonical setting key names (provider /
                # model), matching the [Runtime Context] block — a label
                # like "AI Model:" taught the model a non-existent key
                # ('ai_model') for settings_set.
                if ctx.reply.ai_provider:
                    lines.append(f"Provider: {ctx.reply.ai_provider}")
                if ctx.reply.ai_model:
                    lines.append(f"Model: {ctx.reply.ai_model}")
                if ctx.reply.ai_timestamp:
                    lines.append(f"AI Timestamp: {ctx.reply.ai_timestamp}")
                if ctx.reply.chat_title:
                    lines.append(f"Chat: {ctx.reply.chat_title} ({ctx.reply.chat_id})")
                lines.append("[AI Message Content]")
                lines.append(ctx.reply.ai_content or "(empty)")
            else:
                # The replied-to message's own reply_to chain, oldest first,
                # before the replied-to message itself, so the whole sequence
                # reads chronologically.
                if ctx.reply.reply_chain:
                    lines.append("[Reply Chain]")
                    lines.append(
                        "Earlier messages in this reply chain, oldest first. "
                        "The replied-to message below is the newest."
                    )
                    for index, ancestor in enumerate(ctx.reply.reply_chain, 1):
                        body = ancestor.text or (
                            f"[{ancestor.media_type}]" if ancestor.media_type else ""
                        )
                        if ancestor.media_type and ancestor.text:
                            body = f"[{ancestor.media_type}] {ancestor.text}"
                        who = f"{ancestor.sender_name}: " if ancestor.sender_name else ""
                        stamp = (
                            f" ({ancestor.timestamp})" if ancestor.timestamp else ""
                        )
                        lines.append(
                            f"  {index}. [{ancestor.message_id}] {who}{body}{stamp}"
                        )
                lines.append("[Reply Context]")
                lines.append(f"Message ID: {ctx.reply.message_id}")
                lines.append(f"Sender: {ctx.reply.sender_name or 'Unknown'}")
                lines.append(f"Chat: {ctx.reply.chat_title or 'Unknown'} ({ctx.reply.chat_id})")
                if ctx.reply.media_type:
                    lines.append(f"Media: {ctx.reply.media_type}")
                if ctx.reply.text_preview:
                    lines.append(f"Text: {ctx.reply.text_preview}")
                if ctx.reply.timestamp:
                    lines.append(f"Timestamp: {ctx.reply.timestamp}")
                # Backward-compatible single parent block for callers that
                # supply only the nearest parent and no chain.
                if not ctx.reply.reply_chain and ctx.reply.parent_message_id:
                    lines.append("[Parent Message]")
                    lines.append(f"Message ID: {ctx.reply.parent_message_id}")
                    if ctx.reply.parent_media_type:
                        lines.append(f"Media: {ctx.reply.parent_media_type}")
                    if ctx.reply.parent_text_preview:
                        lines.append(f"Text: {ctx.reply.parent_text_preview}")
                    if ctx.reply.parent_timestamp:
                        lines.append(f"Timestamp: {ctx.reply.parent_timestamp}")
        else:
            lines.append("Reply: None")

        history_block = self._render_history_block(ctx.history)
        if history_block:
            lines.append(history_block)
        else:
            lines.append("History: None")

        return "\n".join(lines)

    @staticmethod
    def _render_history_block(history: list[Any]) -> str:
        """Render the ``[History]`` block (empty string when there is none).

        Kept as its own renderer so the history budget is computed over
        exactly the content that will be delivered.
        """
        if not history:
            return ""
        lines = [f"[History] ({len(history)} entries)"]
        for i, entry in enumerate(history):
            label = entry.role
            if entry.tool_name:
                label += f" ({entry.tool_name})"
            lines.append(f"  {i + 1}. [{label}] {entry.content}")
        return "\n".join(lines)

    def _render_tool_metadata(self, ctx: ConversationContext, tool_block: str = "") -> str:
        """Render the current tool metadata block.

        ``tool_block`` (the available-tool schemas) is part of this section
        and is always preserved by trimming: it is the tool contract the
        provider relies on.
        """
        lines: list[str] = ["[Tool Context]"]
        if ctx.tool.current_tool:
            lines.append(f"Current Tool: {ctx.tool.current_tool}")
        else:
            lines.append("Current Tool: None")
        if ctx.tool.last_tool:
            lines.append(f"Last Tool: {ctx.tool.last_tool}")
        else:
            lines.append("Last Tool: None")
        if tool_block:
            lines.append("")
            lines.append(tool_block)
        return "\n".join(lines)

    def _render_tool_results(self, ctx: ConversationContext) -> str:
        """Render the tool results block (future placeholder).

        Currently returns empty string — tool results will be injected
        here when the tool execution layer is built. The section exists
        to maintain the fixed section order.
        """
        if ctx.tool.last_tool_result:
            return f"[Tool Results]\n{ctx.tool.last_tool_result}"
        return ""

    def _trim_history_to_budget(
        self,
        ctx: ConversationContext,
        sections: dict[PromptSection, str],
    ) -> tuple[dict[PromptSection, str], dict[str, Any]]:
        """Trim oldest history entries until the history block fits ITS budget.

        Only the conversation-state HISTORY block is capped. Reply context,
        the Telegram surrounding window, the current request, memory and the
        tool contract are never touched. Oldest-first preserves the most
        recent turns, which is what corrections and follow-ups ("do that
        again", "I meant the other one") depend on.

        Returns the sections plus the history budget facts for metadata.
        """
        from dataclasses import replace as _replace

        from backend.ai.prompt.budget import DEFAULT_MAX_HISTORY_TOKENS, estimate_tokens

        history = list(ctx.history)
        trimmed = 0
        while history and (
            estimate_tokens(
                self._render_history_block(history), ctx.language
            )
            > DEFAULT_MAX_HISTORY_TOKENS
        ):
            history.pop(0)
            trimmed += 1
        if trimmed:
            sections[PromptSection.CONVERSATION_STATE] = self._render_conversation_state(
                _replace(ctx, history=history)
            )
        return sections, {
            "history_entries": len(history),
            "history_trimmed": trimmed,
            "history_tokens": estimate_tokens(
                self._render_history_block(history), ctx.language
            ),
            "history_budget_tokens": DEFAULT_MAX_HISTORY_TOKENS,
        }
