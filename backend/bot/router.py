"""
Handler registration — wires all command handlers onto the Telethon client.

Each handler module is registered in isolation. If one crashes during
registration, the error is logged and the remaining handlers still register.

Runtime hooks are registered before command handlers so the supervisor can
track last_update timestamps from incoming Telegram events.
"""
import logging
import sys
import traceback

from telethon import events

from backend.bot.handlers import misc, save, retrieve, delete, bio, discover, database, username, ai, ghost_seen_v2, history, evidence
from backend.bot.handlers import (
    ai_chat_mode,
    ai_unified,
    appearance,
    ai_credentials,
    anti_edit_delete,
    ai_stt_settings,
    ai_tts_settings,
    auto_reaction,
    intelligent_reaction,
    emoji,
    emoji_replacement,
    private_message,
    tasks,
    taskloom,
    task_events,
    todo,
)

logger = logging.getLogger(__name__)

_HANDLER_TIMEOUT = 30.0


def register_runtime_hooks(client) -> None:
    """Register runtime event hooks before command handlers.

    These hooks track last_update timestamps for health telemetry.
    They must be registered first so they fire before any command handler.
    """
    @client.on(events.NewMessage(outgoing=True))
    async def _runtime_command_trace(event):
        from backend.health import set_last_update, set_last_telethon_event, set_last_event_dispatch
        raw = event.raw_text or ""
        if not raw.startswith("."):
            return
        try:
            set_last_update()
            set_last_telethon_event()
            set_last_event_dispatch()
        except Exception:
            pass
        logger.info("COMMAND_RECEIVED '%s' chat=%s msg=%s", raw[:80], event.chat_id, event.message.id)

    @client.on(events.NewMessage())
    async def _runtime_update_hook(event):
        from backend.health import set_last_update, set_last_telethon_event, set_last_event_dispatch
        try:
            set_last_update()
            set_last_telethon_event()
            set_last_event_dispatch()
        except Exception:
            pass

    @client.on(events.NewMessage())
    async def _runtime_message_count(event):
        """Bounded direction/chat-class count for one new message (no ids)."""
        try:
            from backend.observability import egress_attribution as egress

            egress.record_telegram_message(
                out=getattr(event, "out", None) is True,
                is_private=getattr(event, "is_private", None) is True,
                is_group=getattr(event, "is_group", None) is True,
                is_channel=getattr(event, "is_channel", None) is True,
            )
        except Exception:
            pass

    @client.on(events.MessageEdited())
    async def _runtime_edit_hook(event):
        from backend.health import set_last_telethon_event, set_last_event_dispatch
        try:
            set_last_telethon_event()
            set_last_event_dispatch()
        except Exception:
            pass

    @client.on(events.Raw)
    async def _raw_hook(event):
        from backend.health import set_last_telethon_event
        try:
            set_last_telethon_event()
        except Exception:
            pass
        try:
            from backend.observability import egress_attribution as egress

            egress.record_telegram_update(type(event).__name__)
        except Exception:
            pass


def register_all(client, owner_id: int, tz_str: str):
    logger.info("REGISTER_ALL: client id=%s, owner_id=%s, tz=%s", id(client), owner_id, tz_str)

    register_runtime_hooks(client)

    handlers = [
        ("misc", lambda: misc.register(client, owner_id)),
        # Appearance registers panels/actions/inputs only — no listener, no
        # client, no update loop; the main menu links its one new category.
        ("appearance", lambda: appearance.register(client, owner_id)),
        ("save", lambda: save.register(client, owner_id, tz_str)),
        ("retrieve", lambda: retrieve.register(client, owner_id)),
        ("delete", lambda: delete.register(client, owner_id)),
        ("bio", lambda: bio.register(client, owner_id, tz_str)),
        ("discover", lambda: discover.register(client, owner_id, tz_str)),
        ("database", lambda: database.register(client, owner_id, tz_str)),
        ("username", lambda: username.register(client, owner_id, tz_str)),
        ("ai", lambda: ai.register(client, owner_id)),
        ("ai_chat_mode", lambda: ai_chat_mode.register(client, owner_id)),
        ("history", lambda: history.register(client, owner_id, tz_str)),
        ("evidence", lambda: evidence.register(client, owner_id)),
        ("ai_stt_settings", lambda: ai_stt_settings.register(client, owner_id)),
        ("ai_tts_settings", lambda: ai_tts_settings.register(client, owner_id)),
        ("emoji", lambda: emoji.register(client, owner_id)),
        ("ai_credentials", lambda: ai_credentials.register(client, owner_id)),
        ("ghost_seen_v2", lambda: ghost_seen_v2.register(client, owner_id, tz_str)),
        ("ai_unified", lambda: ai_unified.register(client, owner_id, tz_str)),
        ("tasks", lambda: tasks.register(client, owner_id, tz_str)),
        ("taskloom", lambda: taskloom.register(client, owner_id, tz_str)),
        # The private-message policy panel registers BEFORE the all-messages
        # handler that consults it, so the state preload is already in flight
        # when the first incoming message is evaluated.
        ("private_message", lambda: private_message.register(client, owner_id, tz_str)),
        ("task_events", lambda: task_events.register(client, owner_id, tz_str)),
        ("todo", lambda: todo.register(client, owner_id, tz_str)),
        # The two mutually exclusive reaction modes run before the replacement
        # pipeline: a reaction is applied to the ORIGINAL message id, and the
        # replacement pipeline (which deletes the original) runs LAST so every
        # other handler keeps its first claim on the owner's message.
        (
            "intelligent_reaction",
            lambda: intelligent_reaction.register(client, owner_id),
        ),
        ("auto_reaction", lambda: auto_reaction.register(client, owner_id)),
        # The replacement pipeline runs LAST: every existing handler keeps its
        # first claim on the owner's message, and only then is the message
        # reconstructed (delivered + deleted) as the documented Phase 4 step.
        ("emoji_replacement", lambda: emoji_replacement.register(client, owner_id)),
        # Anti-Edit / Anti-Delete registers its own NewMessage, MessageEdited
        # and MessageDeleted handlers on this SAME client. It is last so the
        # snapshot/capture read never delays the existing handlers' first claim
        # on an update; a capture that cannot finish is an honest miss, never a
        # block on unrelated behaviour.
        ("anti_edit_delete", lambda: anti_edit_delete.register(client, owner_id, tz_str)),
    ]

    for name, fn in handlers:
        try:
            fn()
            logger.info("REGISTER_ALL: handler '%s' registered OK on client id(%s)", name, id(client))
        except Exception as exc:
            traceback.print_exc(file=sys.stdout)
            logger.error("REGISTER_ALL: handler '%s' registration FAILED on client id(%s): %s", name, id(client), exc)
