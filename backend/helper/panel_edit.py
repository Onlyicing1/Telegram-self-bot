"""Editing ONE existing panel message from a background flow.

Deep Save runs after the CallbackQuery that armed it has been answered and
returned, so the flow has no event left to edit: it must address the panel
message the owner is already looking at. Two principals can do that, and
neither of them sends a message:

* the **Helper Bot**, through the inline-message identifier Telegram handed it
  when the owner clicked the panel's button (``messages.editInlineBotMessage``,
  ``Telethon.edit_message(entity=InputBotInlineMessageID…)``). This is the only
  way a bot may edit a message that was sent after a user picked its inline
  result.
* the **owner's own account**, through the panel's chat + message id
  (``messages.editMessage``), which is who sent the inline result in the first
  place.

A progress edit passes no ``buttons``, so MTProto leaves the keyboard it found
untouched: the keyboard belongs to the panel's own design and a status line must
not remove it (nor replace it with the wrong markup type, which is what
``buttons=[]`` does). A FINISHED panel may pass its next actions once — the
Helper Bot's inline edit accepts a new ``ReplyInlineMarkup``, while a user-account
edit cannot attach a bot keyboard and therefore renders the text only.

The path is chosen from the identifiers that actually reached the handler,
never from guesswork. If the inline edit is refused, the SAME message is still
updated through its chat/message id instead of creating a second one; if no
identifier is usable at all, the caller runs without UI.

A generation token makes the newest Save operation on a panel its only writer,
so a stale or superseded save can never overwrite a newer panel state.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "ExistingPanelEditor",
    "edit_helper_inline_panel",
    "begin_panel_operation",
    "finish_panel_operation",
    "inline_message_id_from_event",
    "panel_operation_is_current",
    "reset_panel_operations",
    "supersede_panel_operation",
]

#: The current writer token per panel, keyed by (chat id, message id). Bounded
#: by the number of panels an operation claims, and released by
#: :func:`finish_panel_operation` when the terminal edit is done.
_generations: dict[tuple[int, int], int] = {}
_counter = 0


def _key(chat_id: int | None, msg_id: int | None) -> tuple[int, int]:
    return (int(chat_id or 0), int(msg_id or 0))


def _markup_signature(rows: list) -> tuple:
    """A hashable identity for one keyboard.

    Dedupe compares text AND markup, so an edit that only changes the buttons
    is never mistaken for an unchanged render.
    """
    return tuple(
        tuple(getattr(button, "data", None) for button in row)
        for row in rows or ()
    )


def inline_message_id_from_event(event: Any) -> Any | None:
    """The editable inline handle Telegram gave the Helper Bot for one click.

    Only an inline-flavoured callback query carries it: there ``query.msg_id``
    is an ``InputBotInlineMessageID``/``InputBotInlineMessageID64``. For an
    ordinary message click it is a plain ``int`` and no inline identifier
    exists at all — it is never derived from chat/message ids, because Telegram
    offers no lookup that could produce it.
    """
    try:
        from telethon.tl import types

        candidate = getattr(getattr(event, "query", None), "msg_id", None)
    except Exception:
        return None
    if isinstance(
        candidate, (types.InputBotInlineMessageID, types.InputBotInlineMessageID64)
    ):
        return candidate
    return None


def _inline_id_object(value: Any):
    try:
        from telethon.tl import types

        if isinstance(
            value, (types.InputBotInlineMessageID, types.InputBotInlineMessageID64)
        ):
            return value
    except Exception:
        pass
    if not isinstance(value, str) or not value:
        return None
    from backend.helper.inline_engine import unpack_inline_message_id

    return unpack_inline_message_id(value)


async def edit_helper_inline_panel(
    helper: Any,
    inline_id: Any,
    text: str,
    buttons: list | None = None,
) -> bool:
    """Edit a Helper-owned via-bot panel through ``editInlineBotMessage`` ONLY.

    Never falls back to the Self-Bot: the via-bot inline message belongs to the
    Helper Bot and the owner's account cannot edit it (Telegram answers
    ``INLINE_BOT_REQUIRED``). ``buttons=None`` omits the reply_markup flag;
    callers that need to preserve or replace a keyboard pass explicit rows.
    """
    if helper is None:
        return False
    target = _inline_id_object(inline_id)
    if target is None:
        return False
    try:
        await helper.edit_message(target, text=text, buttons=buttons)
        return True
    except Exception as exc:  # noqa: BLE001 — caller decides whether to replace
        if "not modified" in str(exc).lower():
            return True
        logger.warning(
            "[PANEL_EDIT] Helper inline edit failed (%s): %s",
            type(exc).__name__, exc,
        )
        return False


def begin_panel_operation(chat_id: int, msg_id: int) -> int:
    """Promote THIS operation to the panel's only writer; return its token."""
    global _counter
    _counter += 1
    _generations[_key(chat_id, msg_id)] = _counter
    return _counter


def panel_operation_is_current(
    chat_id: int, msg_id: int, generation: int
) -> bool:
    """Whether ``generation`` still owns this panel."""
    return _generations.get(_key(chat_id, msg_id)) == generation


def supersede_panel_operation(chat_id: int, msg_id: int) -> bool:
    """A newer interaction with the panel supersedes any background writer.

    Called for a click on a panel that a background flow (Deep Save) is still
    editing: the panel's new state belongs to that click, so the older flow
    must stop writing rather than overwrite it. A no-op unless an operation
    currently owns the panel, so ordinary navigation costs nothing and no
    state accumulates for panels that never run a background flow.
    """
    global _counter
    key = _key(chat_id, msg_id)
    if key not in _generations:
        return False
    _counter += 1
    _generations[key] = _counter
    return True


def finish_panel_operation(chat_id: int, msg_id: int, generation: int) -> None:
    """Release the token once the terminal edit has been rendered."""
    key = _key(chat_id, msg_id)
    if _generations.get(key) == generation:
        _generations.pop(key, None)


def reset_panel_operations() -> None:
    """Drop every token (process shutdown, and isolated tests)."""
    _generations.clear()


class ExistingPanelEditor:
    """Edit ONE existing panel message; never send a message.

    ``inline_id`` + ``helper`` select the Helper Bot's inline path;
    ``self_client`` + ``(chat_id, msg_id)`` select the owner's own edit path.
    Both may be supplied: the inline path is tried first and a refusal (an
    invalid identifier, a deleted panel, a permission error) degrades to the
    chat/message path on the same message.
    """

    def __init__(
        self,
        *,
        chat_id: int = 0,
        msg_id: int = 0,
        inline_id: Any = None,
        helper: Any = None,
        self_client: Any = None,
        generation: int = 0,
    ) -> None:
        self._chat_id = int(chat_id or 0)
        self._msg_id = int(msg_id or 0)
        self._inline_id = inline_id
        self._helper = helper
        self._self_client = self_client
        self._generation = int(generation or 0)
        self._applied: tuple[str, tuple] | None = None
        self._inline_failed = False
        #: The exception TYPE of the last refused attempt, for honest reporting.
        #: Empty when the last edit succeeded or nothing was attempted.
        self.last_error = ""

    @property
    def path(self) -> str:
        """Which edit path the NEXT update would take."""
        if self._inline_id is not None and self._helper is not None and not self._inline_failed:
            return "helper-inline"
        if self._self_client is not None and self._chat_id and self._msg_id:
            return "self-chat"
        return "unavailable"

    @property
    def available(self) -> bool:
        return self.path != "unavailable"

    async def __call__(self, text: str, buttons: list | None = None) -> bool:
        return await self.edit(text, buttons=buttons)

    async def edit(self, text: str, buttons: list | None = None) -> bool:
        """Render ``text`` onto the panel in place. Errors never escape.

        ``buttons`` is optional and replaces the panel's keyboard where the
        path genuinely supports it (the Helper Bot's inline edit). Progress
        updates pass none, so the keyboard they found is preserved; a finished
        panel passes its next actions once. Passing an empty list is never
        forwarded as-is — Telethon would build a REPLY keyboard out of it.
        """
        from backend.helper.panel_render import render_edit

        rendered, built = render_edit("", text, buttons or [])
        markup = _markup_signature(built)
        if self._generation and not panel_operation_is_current(
            self._chat_id, self._msg_id, self._generation
        ):
            self.last_error = "StalePanelOperation"
            logger.info(
                "[PANEL_EDIT] stale operation dropped (chat=%s msg=%s gen=%s)",
                self._chat_id, self._msg_id, self._generation,
            )
            return False
        if (rendered, markup) == self._applied:
            return True

        if self.path == "helper-inline":
            if await self._edit_inline(rendered, built):
                self._applied = (rendered, markup)
                self.last_error = ""
                return True
            logger.warning(
                "[PANEL_EDIT] inline edit refused for chat=%s msg=%s — "
                "retrying the same message through its chat/message id",
                self._chat_id, self._msg_id,
            )

        if self._self_client is not None and self._chat_id and self._msg_id:
            if await self._edit_chat(rendered, built):
                self._applied = (rendered, markup)
                self.last_error = ""
                return True

        if not self.last_error:
            self.last_error = "NoEditablePanel"
        return False

    async def _edit_inline(self, rendered: str, built: list) -> bool:
        try:
            # ``buttons=None`` (never ``[]``) leaves the keyboard untouched
            # when this update carries no new markup of its own.
            await self._helper.edit_message(
                self._inline_id, text=rendered, buttons=built or None
            )
            return True
        except Exception as exc:  # noqa: BLE001 — progress never aborts a save
            if "not modified" in str(exc).lower():
                return True
            # One refusal is enough: stop paying for a failing RPC on every
            # later milestone and use the panel's own coordinates instead.
            self._inline_failed = True
            self.last_error = type(exc).__name__
            logger.warning("[PANEL_EDIT] inline panel edit failed: %s", exc)
            return False

    async def _edit_chat(self, rendered: str, built: list) -> bool:
        if built:
            # A user account cannot attach a bot keyboard: the same message is
            # still updated, but its keyboard stays what the panel already had.
            logger.info(
                "[PANEL_EDIT] keyboard replacement needs the Helper Bot's inline "
                "edit; rendering text only (chat=%s msg=%s)",
                self._chat_id, self._msg_id,
            )
        try:
            # No ``buttons``: an omitted reply_markup keeps the existing one.
            await self._self_client.edit_message(self._chat_id, self._msg_id, rendered)
            return True
        except Exception as exc:  # noqa: BLE001 — progress never aborts a save
            if "not modified" in str(exc).lower():
                return True
            self.last_error = type(exc).__name__
            logger.warning(
                "[PANEL_EDIT] panel edit failed chat=%s msg=%s: %s",
                self._chat_id, self._msg_id, exc,
            )
            return False
