"""
PanelLifecycleManager — the single owner of the entire panel lifecycle.

State machine:

    IDLE → CREATING → ACTIVE → CLOSING → IDLE
                       ↑   |
                       └───┘ (callback edits / input)

Every exit path (close button, auto-close timeout, edit failure,
replacement, error, shutdown) goes through exactly ONE cleanup
function: lifecycle_cleanup().

No other module may:
  - manipulate sessions directly
  - cancel timers directly
  - clear pending input directly
  - pop render caches directly

All resource management goes through this manager.
"""
import asyncio
import logging
from enum import Enum, auto
from backend.helper import symbols as sym
from typing import Any

from backend.helper.input_state import clear_pending, clear_all as clear_all_pending
from backend.helper.session_manager import (
    SessionManager,
    Session,
)
from backend.helper.panel_timer import PanelTimerManager
from backend.runtime.operation_watchdog import guarded_await
from backend.runtime.task_guard import guarded_create_task

logger = logging.getLogger(__name__)

#: How long panel creation waits for Telegram's updateBotInlineSend identity
#: before the background capture updates the session.
INLINE_ID_WAIT_S = 8.0


async def _delayed_delete(client, chat_id: int, msg_id: int, delay: float = 2.5) -> None:
    try:
        await asyncio.sleep(delay)
        await guarded_await(
            client.delete_messages(chat_id, [msg_id]),
            name="panel:delayed-delete",
            timeout=15.0,
        )
    except Exception:
        pass


class PanelState(Enum):
    IDLE = auto()
    CREATING = auto()
    ACTIVE = auto()
    CLOSING = auto()


class PanelLifecycleManager:
    """Single owner of all panel resources.

    Thread-safe via a single asyncio.Lock. Every state transition is
    atomic. Every cleanup goes through the same path.
    """

    __slots__ = (
        "_lock",
        "_chat_locks",
        "_sessions",
        "_timers",
        "_renders",
        "_states",
        "_self_client",
        "_owner_id",
        "_pending_inline_waiters",
    )

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._sessions = SessionManager()
        self._timers = PanelTimerManager(self)
        self._renders: dict[tuple[int, int], tuple[str, tuple]] = {}
        self._states: dict[tuple[int, int], PanelState] = {}
        self._self_client: Any = None
        self._owner_id: int = 0
        self._pending_inline_waiters: dict[tuple[int, int], asyncio.Future] = {}

    def configure(self, self_client: Any, owner_id: int) -> None:
        self._self_client = self_client
        self._owner_id = owner_id

    def _chat_lock(self, chat_id: int) -> asyncio.Lock:
        key = int(chat_id or 0)
        lock = self._chat_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[key] = lock
        return lock

    @property
    def sessions(self) -> SessionManager:
        return self._sessions

    @property
    def timers(self) -> PanelTimerManager:
        return self._timers

    # ── Render cache ──

    def get_render(self, chat_id: int, msg_id: int) -> tuple[str, tuple] | None:
        return self._renders.get((chat_id, msg_id))

    def set_render(self, chat_id: int, msg_id: int, text: str, buttons_repr: tuple) -> None:
        self._renders[(chat_id, msg_id)] = (text, buttons_repr)

    def clear_render(self, chat_id: int, msg_id: int) -> None:
        self._renders.pop((chat_id, msg_id), None)

    def get_state(self, chat_id: int, msg_id: int) -> PanelState:
        return self._states.get((chat_id, msg_id), PanelState.IDLE)

    def _set_state(self, chat_id: int, msg_id: int, state: PanelState) -> None:
        if state == PanelState.IDLE:
            self._states.pop((chat_id, msg_id), None)
        else:
            self._states[(chat_id, msg_id)] = state

    # ── Helper inline identity ──

    def _expect_inline_identity(self, query: str):
        if not self._owner_id:
            return None
        try:
            from backend.helper import inline_engine

            return inline_engine.expect_inline_send(query, self._owner_id)
        except Exception:
            return None

    def _consume_inline_waiter(
        self, waiter, query: str, chat_id: int, msg_id: int,
    ) -> str:
        """Return an already-delivered inline id, or schedule its capture."""
        if waiter is None:
            return ""
        from backend.helper import inline_engine

        packed = ""
        if waiter.done():
            try:
                inline_obj = waiter.result()
                candidate = inline_engine.pack_inline_message_id(inline_obj)
                actual = inline_engine.inline_message_message_id(inline_obj)
                if candidate and (not msg_id or actual == msg_id):
                    packed = candidate
            except Exception:
                packed = ""
            inline_engine.discard_inline_send_waiter(query, self._owner_id, waiter)
            return packed

        self._pending_inline_waiters[(chat_id, msg_id)] = waiter
        guarded_create_task(
            self._capture_inline_identity(waiter, query, chat_id, msg_id),
            name=f"panel-inline-identity-{msg_id}",
        )
        return ""

    async def _capture_inline_identity(
        self, waiter, query: str, chat_id: int, msg_id: int,
    ) -> None:
        from backend.helper import inline_engine

        try:
            inline_obj = await asyncio.wait_for(
                asyncio.shield(waiter), timeout=INLINE_ID_WAIT_S,
            )
            packed = inline_engine.pack_inline_message_id(inline_obj)
            actual = inline_engine.inline_message_message_id(inline_obj)
            if packed and (not msg_id or actual == msg_id):
                self._sessions.set_inline_message_id(chat_id, msg_id, packed)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            if self._pending_inline_waiters.get((chat_id, msg_id)) is waiter:
                self._pending_inline_waiters.pop((chat_id, msg_id), None)
            inline_engine.discard_inline_send_waiter(query, self._owner_id, waiter)

    # ── Create ──

    async def create_panel(
        self,
        chat_id: int,
        panel_id: str,
        extra: str = "",
        inline_message_id: str = "",
    ) -> tuple[bool, int, int]:
        """Create a new panel for one chat without holding the global lock RPC.

        Returns (success, msg_chat_id, msg_id).
        """
        from backend.helper import inline_engine
        from backend.services import settings_service

        async with self._chat_lock(chat_id):
            async with self._lock:
                await self._destroy_all_for_chat_locked(chat_id)
                self._set_state(chat_id, 0, PanelState.CREATING)

            query = f"{panel_id}:{extra}" if extra else panel_id
            waiter = self._expect_inline_identity(query)
            try:
                success, msg_chat_id, msg_id, inline_msg_id = await inline_engine.trigger(
                    self._self_client, chat_id, query
                )
            except asyncio.CancelledError:
                if waiter is not None:
                    inline_engine.discard_inline_send_waiter(query, self._owner_id, waiter)
                async with self._lock:
                    self._set_state(chat_id, 0, PanelState.IDLE)
                raise
            except Exception:
                if waiter is not None:
                    inline_engine.discard_inline_send_waiter(query, self._owner_id, waiter)
                logger.exception("[LIFECYCLE] create_panel: trigger failed")
                async with self._lock:
                    self._set_state(chat_id, 0, PanelState.IDLE)
                return False, chat_id, 0

            if not success or not msg_id:
                if waiter is not None:
                    inline_engine.discard_inline_send_waiter(query, self._owner_id, waiter)
                logger.warning(
                    "[LIFECYCLE] create_panel: trigger returned success=%s msg_id=%s",
                    success, msg_id,
                )
                async with self._lock:
                    self._set_state(chat_id, 0, PanelState.IDLE)
                return False, chat_id, 0

            resolved_inline_id = inline_msg_id or self._consume_inline_waiter(
                waiter, query, msg_chat_id, msg_id,
            )

            async with self._lock:
                self._sessions.create(
                    msg_chat_id, msg_id,
                    panel_type=panel_id,
                    extra=extra,
                    inline_message_id=resolved_inline_id,
                )

                # The inline builder knows what it actually produced (a photo or
                # video result, or a text one); record it against the message that
                # now exists so later paints know whether media is already on screen.
                try:
                    from backend.services import appearance_service

                    built = appearance_service.claim_built(panel_id)
                    if built is not None:
                        appearance_service.note_delivered(msg_chat_id, msg_id, built)
                except Exception:  # noqa: BLE001 — bookkeeping never breaks a panel
                    logger.debug("[LIFECYCLE] appearance delivery state not recorded")

                if settings_service.is_auto_close_enabled():
                    self._timers.start(
                        self._self_client, msg_chat_id, msg_id,
                        owner_id=self._owner_id,
                    )

                self._set_state(msg_chat_id, msg_id, PanelState.ACTIVE)
            logger.info(
                "[LIFECYCLE] CREATE panel='%s' chat=%s msg=%s",
                panel_id, msg_chat_id, msg_id,
            )
            return True, msg_chat_id, msg_id

    async def try_reuse_panel(
        self,
        chat_id: int,
        panel_id: str,
        extra: str = "",
    ) -> bool:
        """Try to reuse an existing panel for the same chat. Returns True if reused.

        Only reuses if:
          - reuse_existing_panel setting is True
          - exactly one session exists for the chat
          - the edit succeeds
        """
        from backend.services import settings_service

        if not settings_service.is_reuse_existing_panel():
            return False

        async with self._chat_lock(chat_id):
            async with self._lock:
                sessions = self._sessions.find_all_by_chat(chat_id)
                if len(sessions) != 1:
                    return False
                session = sessions[0]
                old_chat = session.chat_id
                old_msg = session.msg_id

            from backend.helper.panels import (
                _apply_appearance,
                _extract_render_result,
                _finalize_panel,
                get_panel,
            )
            from backend.helper.panel_render import render_edit

            handler = get_panel(panel_id)
            if handler is None:
                return False

            try:
                result = await handler(None, extra)
                result = _apply_appearance(panel_id, extra, result)
                title, body, buttons = _extract_render_result(result)
                if not title and not body and not buttons:
                    return False

                if not extra:
                    from backend.services import appearance_service

                    if appearance_service.is_eligible(panel_id):
                        caption_fits = appearance_service.fits_as_caption(title, body)
                        if appearance_service.needs_new_message(
                            old_chat, old_msg, caption_fits=caption_fits
                        ):
                            replaced = await self.replace_panel(
                                old_chat, old_msg, panel_id, extra
                            )
                            if replaced:
                                logger.info(
                                    "[LIFECYCLE] REUSE replaced panel='%s' chat=%s "
                                    "old_msg=%s", panel_id, old_chat, old_msg,
                                )
                            return replaced

                title, body, buttons = _finalize_panel(
                    title, body, buttons, panel_id, old_chat, old_msg
                )
                text, built_buttons = render_edit(title, body, buttons)
                self._timers.set_content(old_chat, old_msg, title, body, buttons)

                session = self._sessions.get(old_chat, old_msg)
                inline_packed = session.inline_message_id if session else ""
                if not inline_packed:
                    logger.info(
                        "[LIFECYCLE] reuse unavailable: no Helper inline identity "
                        "for chat=%s msg=%s", old_chat, old_msg,
                    )
                    return False
                from backend.helper.client import get_client as get_helper_client
                from backend.helper.panel_edit import edit_helper_inline_panel

                helper = get_helper_client()
                if helper is None:
                    return False
                if not await edit_helper_inline_panel(
                    helper, inline_packed, text, buttons=built_buttons or [],
                ):
                    logger.warning(
                        "[LIFECYCLE] reuse Helper inline edit failed chat=%s msg=%s",
                        old_chat, old_msg,
                    )
                    return False

                async with self._lock:
                    if self._sessions.get(old_chat, old_msg) is None:
                        return False
                    self._sessions.push_nav(old_chat, old_msg, panel_id, extra)
                    self._set_state(old_chat, old_msg, PanelState.ACTIVE)
                logger.info(
                    "[LIFECYCLE] REUSE panel='%s' chat=%s msg=%s",
                    panel_id, old_chat, old_msg,
                )
                return True
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[LIFECYCLE] reuse failed — will create new")
                return False

    async def replace_panel(
        self,
        chat_id: int,
        msg_id: int,
        panel_id: str,
        extra: str = "",
    ) -> bool:
        """Replace a panel message because its delivery state must change.

        Telegram cannot turn a photo/video message back into a text one, and
        cannot exchange the media without uploading it again, so a preview
        being enabled, disabled or switched needs a NEW inline result. This is
        still ONE persistent panel: the replacement is created FIRST, and only
        when that succeeded is the old message deleted. A failed replacement
        therefore never leaves the chat with no panel at all.

        The lifecycle lock is not held here: ``create_panel`` takes it itself,
        and deletion of the old message is a courtesy that cannot affect state.
        """
        if self._self_client is None:
            return False
        old_chat, old_msg = int(chat_id or 0), int(msg_id or 0)
        from backend.helper import inline_engine
        from backend.services import settings_service

        query = f"{panel_id}:{extra}" if extra else panel_id
        waiter = self._expect_inline_identity(query)
        # ``create_panel`` destroys every session for the chat BEFORE it sends
        # anything, so it must not be used here: a failed replacement would
        # leave the visible panel untracked while its message still exists.
        # The new message is sent first; the old one is released only after it
        # exists.
        try:
            success, new_chat, new_msg, inline_msg_id = await inline_engine.trigger(
                self._self_client, old_chat, query
            )
        except Exception:
            if waiter is not None:
                inline_engine.discard_inline_send_waiter(query, self._owner_id, waiter)
            logger.exception("[LIFECYCLE] replace_panel: trigger failed")
            return False
        if not success or not new_msg or (new_chat, new_msg) == (old_chat, old_msg):
            if waiter is not None:
                inline_engine.discard_inline_send_waiter(query, self._owner_id, waiter)
            logger.warning(
                "[LIFECYCLE] replace_panel: no replacement message "
                "(success=%s msg=%s)", success, new_msg,
            )
            return False
        resolved_inline_id = inline_msg_id or self._consume_inline_waiter(
            waiter, query, new_chat, new_msg,
        )

        async with self._lock:
            self._sessions.create(
                new_chat, new_msg,
                panel_type=panel_id,
                extra=extra,
                inline_message_id=resolved_inline_id,
            )
            if settings_service.is_auto_close_enabled():
                self._timers.start(
                    self._self_client, new_chat, new_msg,
                    owner_id=self._owner_id,
                )
            self._set_state(new_chat, new_msg, PanelState.ACTIVE)
            try:
                from backend.services import appearance_service

                built = appearance_service.claim_built(panel_id)
                if built is not None:
                    appearance_service.note_delivered(new_chat, new_msg, built)
            except Exception:  # noqa: BLE001 — bookkeeping never breaks a panel
                logger.debug("[LIFECYCLE] replacement delivery state not recorded")
            if (old_chat, old_msg) != (new_chat, new_msg):
                await self._cleanup_locked(
                    old_chat, old_msg, edit_message=False, event=None,
                )

        if old_chat and old_msg and (old_chat, old_msg) != (new_chat, new_msg):
            try:
                await self._self_client.delete_messages(old_chat, [old_msg])
            except Exception as exc:  # noqa: BLE001 — the new panel is already up
                logger.warning(
                    "[LIFECYCLE] replaced panel but could not delete the old "
                    "message chat=%s msg=%s: %s", old_chat, old_msg, exc,
                )
        logger.info(
            "[LIFECYCLE] REPLACE panel='%s' old=%s:%s new=%s:%s",
            panel_id, old_chat, old_msg, new_chat, new_msg,
        )
        return True

    # ── Close / Destroy ──

    async def close_panel(
        self,
        chat_id: int,
        msg_id: int,
        event: Any = None,
    ) -> None:
        """Close a panel: release every resource, then edit the message.

        The lock guards the STATE transition only. It used to be held across the
        closing edit — one Telegram round trip — so a Close click (or an
        auto-close timer) serialised every other panel's create/close in the
        process for the length of that RPC. The edit is a courtesy to the
        client and cannot affect the state, so it now runs after the lock is
        released.
        """
        session = self._sessions.get(chat_id, msg_id)
        inline_id = session.inline_message_id if session else ""
        async with self._lock:
            self._cleanup_state_locked(chat_id, msg_id)
        await self._close_message(chat_id, msg_id, event, inline_id=inline_id)

    async def timeout_panel(self, chat_id: int, msg_id: int) -> None:
        """Called by the timer when it expires. Delegates to cleanup."""
        session = self._sessions.get(chat_id, msg_id)
        inline_id = session.inline_message_id if session else ""
        async with self._lock:
            self._cleanup_state_locked(chat_id, msg_id)
        await self._close_message(chat_id, msg_id, None, inline_id=inline_id)

    async def destroy_panel(self, chat_id: int, msg_id: int) -> None:
        """Destroy a panel without editing the message (e.g. replacement)."""
        async with self._lock:
            await self._cleanup_locked(chat_id, msg_id, edit_message=False, event=None)

    async def destroy_all_for_chat(self, chat_id: int) -> None:
        """Destroy ALL panels for a chat."""
        async with self._lock:
            await self._destroy_all_for_chat_locked(chat_id)

    async def destroy_all_for_owner(self, owner_id: int) -> None:
        """Destroy ALL panels for an owner."""
        async with self._lock:
            for (cid, mid) in list(self._sessions.all_keys()):
                session = self._sessions.get(cid, mid)
                if session and session.owner_id == owner_id:
                    await self._cleanup_locked(cid, mid, edit_message=False, event=None)

    async def attach_external_session(
        self,
        chat_id: int,
        msg_id: int,
        *,
        panel_type: str = "ai_reply",
        extra: str = "",
        owner_id: int = 0,
    ) -> str:
        """Track one Helper-Bot message through the existing callback router.

        No timer is started and no lifecycle state is created: the session only
        lets the existing callback router resolve the Helper message's exact
        (chat_id, msg_id) coordinates. Cleanup still goes through this manager.
        """
        async with self._lock:
            return self._sessions.create(
                int(chat_id), int(msg_id), panel_type=panel_type,
                extra=extra, owner_id=int(owner_id or 0),
            )

    async def detach_session(self, chat_id: int, msg_id: int) -> None:
        """Release one externally tracked Helper-Bot message session."""
        async with self._lock:
            self._sessions.destroy(int(chat_id or 0), int(msg_id or 0))

    async def _destroy_all_for_chat_locked(self, chat_id: int) -> None:
        sessions = self._sessions.find_all_by_chat(chat_id)
        for session in sessions:
            await self._cleanup_locked(
                session.chat_id, session.msg_id,
                edit_message=False, event=None,
            )

    async def _cleanup_locked(
        self,
        chat_id: int,
        msg_id: int,
        edit_message: bool,
        event: Any = None,
    ) -> None:
        """THE ONE cleanup function. Every exit path goes through here."""
        session = self._sessions.get(chat_id, msg_id)
        inline_id = session.inline_message_id if session else ""
        self._cleanup_state_locked(chat_id, msg_id)
        if edit_message:
            await self._close_message(chat_id, msg_id, event, inline_id=inline_id)

    def _cleanup_state_locked(self, chat_id: int, msg_id: int) -> None:
        """Release every resource of a panel. Synchronous: no I/O, no awaits.

        Releases:
          - Session registry
          - Inline message registry
          - Pending inputs
          - Active timer
          - Cached render
          - Cached state
        """
        self._set_state(chat_id, msg_id, PanelState.CLOSING)

        self._timers.stop(chat_id, msg_id)
        self._sessions.destroy(chat_id, msg_id)
        self.clear_render(chat_id, msg_id)
        self._pending_inline_waiters.pop((chat_id, msg_id), None)
        try:
            from backend.services import appearance_service

            appearance_service.forget_delivered(chat_id, msg_id)
        except Exception:  # noqa: BLE001 — bookkeeping only
            pass
        if self._owner_id:
            clear_pending(self._owner_id)

        self._set_state(chat_id, msg_id, PanelState.IDLE)
        logger.info("[LIFECYCLE] CLEANUP chat=%s msg=%s", chat_id, msg_id)

    async def _close_message(
        self, chat_id: int, msg_id: int, event: Any = None, *, inline_id: str = "",
    ) -> None:
        """Show the closed state on the Helper-owned message, outside the lock.

        A via-bot message is edited ONLY by the Helper Bot (callback event or
        editInlineBotMessage); the Self-Bot never edits it through chat ids.
        """
        closed_text = f"{sym.OP_CLOSE} **Panel closed**"
        edited = False
        if event is not None:
            try:
                await event.edit(closed_text, buttons=[])
                edited = True
            except Exception as exc:
                logger.debug("[LIFECYCLE] cleanup event.edit: %s", exc)
        elif inline_id:
            try:
                from backend.helper.client import get_client as get_helper_client
                from backend.helper.panel_edit import edit_helper_inline_panel

                if await edit_helper_inline_panel(
                    get_helper_client(), inline_id, closed_text, buttons=[],
                ):
                    edited = True
            except Exception as exc:
                logger.debug("[LIFECYCLE] cleanup Helper inline edit: %s", exc)

        if edited and self._self_client is not None and chat_id and msg_id:
            guarded_create_task(
                _delayed_delete(self._self_client, chat_id, msg_id),
                name="panel:delayed-delete",
            )

    # ── Shutdown ──

    async def shutdown_all(self) -> None:
        """Destroy all panels. Called during process shutdown."""
        async with self._lock:
            for (cid, mid) in list(self._sessions.all_keys()):
                await self._cleanup_locked(cid, mid, edit_message=False, event=None)
            self._timers.stop_all()
            clear_all_pending()

    # ── Diagnostics ──

    def active_count(self) -> int:
        return sum(1 for s in self._states.values() if s == PanelState.ACTIVE)

    def session_count(self) -> int:
        return len(self._sessions.all_keys())

    def timer_count(self) -> int:
        return self._timers.active_count()


_lifecycle: PanelLifecycleManager | None = None


def get_lifecycle() -> PanelLifecycleManager:
    global _lifecycle
    if _lifecycle is None:
        _lifecycle = PanelLifecycleManager()
    return _lifecycle


def configure_lifecycle(self_client: Any, owner_id: int) -> None:
    get_lifecycle().configure(self_client, owner_id)
