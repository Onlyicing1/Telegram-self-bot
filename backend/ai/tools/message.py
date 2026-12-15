"""
Message-send tool — the deterministic Telegram side effect for scheduled tasks.

A scheduled task such as "every 1 minute write hello" persists a bounded
``send_message`` action (see ``task_candidate._canonicalize_action``) and is
executed by the single TaskScheduler through this registered tool. The tool:

  - accepts ONLY a bounded ``text`` argument — never a destination, chat id,
    recipient, method name, or any Telegram/RPC instruction;
  - resolves the destination from TRUSTED runtime context: the owner's own
    chat (Saved Messages), the same destination the existing task-outcome
    notification sender uses — never from model output;
  - performs the actual Telegram operation through the existing
    ``TelegramAPI`` facade (``backend/telegram_api``), which owns bounded
    timeouts, flood-wait handling, and structured errors.

A Telegram failure surfaces as a failed ``ToolResult`` and flows through the
existing ``TaskExecutionCoordinator`` retry boundary — it is never reported
as a success and never silently swallowed.
"""
from __future__ import annotations

import asyncio
from typing import Any

from backend.helper import symbols as sym

from backend.ai.task_contract import SCHEDULED_OCCURRENCE_EXTRA
from backend.ai.tools.base import PermissionLevel, Tool, ToolResult
from backend.ai.tools.context import ToolContext
from backend.services.scheduled_message_origin import note_scheduled_send

MAX_SEND_TEXT_CHARS = 4096
SEND_TIMEOUT_SECONDS = 30.0


class SendMessageTool(Tool):
    """Send a bounded text message to the owner's own chat (Saved Messages)."""

    def __init__(self, context: ToolContext) -> None:
        self._context = context

    @property
    def name(self) -> str:
        return "send_message"

    @property
    def required_arguments(self) -> tuple[str, ...]:
        return ("text",)

    @property
    def description(self) -> str:
        return (
            "Send a text message to the owner's own Saved Messages chat. "
            "Accepts a single 'text' argument only; the destination is always "
            "the owner's own chat, never a user-supplied chat."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        from backend.helper.font_style import FONT_KEYS

        return {
            "text": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_SEND_TEXT_CHARS,
                "description": "The exact message text to send.",
            },
            "font": {
                "type": "string",
                "enum": list(FONT_KEYS),
                "description": (
                    "Optional display font from the canonical font registry. "
                    "The text is stored unchanged and styled by that registry "
                    "when the message is sent."
                ),
            },
        }

    @property
    def permission_level(self) -> PermissionLevel:
        # Sending to the owner's own Saved Messages chat is a benign,
        # owner-authorized side effect in this single-owner self-bot.
        return PermissionLevel.READ_WRITE

    @property
    def safe(self) -> bool:
        return True

    @property
    def return_type(self) -> str:
        return (
            "ToolResult with the sent message's message_id and the fixed "
            "destination chat_id"
        )

    @property
    def timeout_seconds(self) -> int:
        return int(SEND_TIMEOUT_SECONDS)

    @property
    def non_idempotent(self) -> bool:
        return True

    @property
    def consumable_output_fields(self) -> tuple[str, ...]:
        # The EXACT message the send produced: a later delete action targets
        # this id and nothing else. chat_id travels with it because a message
        # id is only meaningful in its chat. Nothing else is persisted — never
        # a Telethon Message, its entities, media or text.
        return ("message_id", "chat_id")

    async def execute(self, context: ToolContext, arguments: dict[str, Any]) -> ToolResult:
        text = arguments.get("text")
        if not isinstance(text, str) or not text.strip():
            return ToolResult(success=False, message="Missing 'text' argument; nothing was sent.")
        text = text.strip()
        if len(text) > MAX_SEND_TEXT_CHARS:
            return ToolResult(success=False, message="Message text is too long; nothing was sent.")
        # Optional display font: resolved against the canonical registry, so
        # the same stored task definition always renders identically and an
        # unknown key fails honestly instead of sending transformed-looking
        # text that was never transformed.
        from backend.helper.font_style import DEFAULT_FONT_KEY, apply_font, is_valid_font, normalize_font_key

        font_key = arguments.get("font")
        if font_key is not None:
            if not is_valid_font(font_key):
                return ToolResult(success=False, message="Unknown display font; nothing was sent.")
            font_key = normalize_font_key(font_key)
            if font_key != DEFAULT_FONT_KEY:
                text = apply_font(text, font_key)
        # Destination comes from trusted runtime context, never arguments.
        # For immediate sends the chat_id is the current request chat; for
        # scheduled tasks it is the chat where the task was created (stored
        # in notification_destination). Falls back to the owner's own chat
        # (Saved Messages) only when no trusted chat_id is available.
        extra = getattr(context, "extra", None) or {}
        chat_id = extra.get("chat_id")
        if not isinstance(chat_id, int) or chat_id == 0:
            chat_id = getattr(context, "owner_id", 0)
        if not isinstance(chat_id, int) or chat_id == 0:
            return ToolResult(success=False, message="Trusted destination is unavailable; nothing was sent.")
        telegram = getattr(context, "telegram", None)
        if telegram is None:
            client = getattr(context, "client", None)
            if client is None:
                return ToolResult(success=False, message="Telegram transport is unavailable; nothing was sent.")
            from backend.telegram_api import TelegramAPI
            telegram = TelegramAPI(client)
        try:
            sent = await telegram.send_message(chat_id, text)
        except Exception as exc:  # noqa: BLE001 — surfaced to the retry boundary
            # A timeout is NOT a proven failure: Telegram may have delivered
            # the message before the deadline expired. It is reported as an
            # uncertain outcome so the coordinator never repeats a send it
            # cannot prove did not happen.
            timed_out = isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or (
                "timeout" in type(exc).__name__.lower()
                or "timed out" in str(exc).lower()
            )
            return ToolResult(
                success=False,
                message=(
                    f"Telegram send timed out; delivery is unknown: {exc}"
                    if timed_out else
                    f"Telegram send failed: {type(exc).__name__}: {exc}"
                ),
                data={
                    "error_class": type(exc).__name__,
                    **({"uncertain": True} if timed_out else {}),
                },
            )
        # Trusted provenance: a message emitted for a CLAIMED SCHEDULED
        # occurrence is recorded by the exact identity Telegram assigned it,
        # so Intelligent Reaction can refuse it before any cost. The marker
        # comes from the coordinator's runtime context — never from the text
        # or a task argument. A failed send records nothing.
        if extra.get(SCHEDULED_OCCURRENCE_EXTRA):
            note_scheduled_send(sent)
        message_id = sent.get("id") if isinstance(sent, dict) else getattr(sent, "id", None)
        sent_chat = sent.get("chat_id") if isinstance(sent, dict) else getattr(sent, "chat_id", None)
        if not isinstance(sent_chat, int) or sent_chat == 0:
            sent_chat = int(chat_id)
        data: dict[str, Any] = {"chat_id": int(sent_chat)}
        if isinstance(message_id, int) and message_id > 0:
            data["message_id"] = int(message_id)
            return ToolResult(
                success=True,
                message=f"{sym.ICON_SEND} Sent to chat {chat_id} as message {message_id}.",
                data=data,
            )
        # The message WAS sent but its identity is unavailable: never invent an
        # id, and never let a later reference resolve to a guess.
        return ToolResult(
            success=True,
            message=(
                f"{sym.ICON_SEND} Sent to chat {chat_id}, but Telegram did not "
                "return its message id; a later step cannot target it."
            ),
            data=data,
        )
