"""History & Intelligence — P1 manual and link-based history summaries.

This is the Glass UI surface for the EXISTING history stack:

    Telegram -> history_service -> history_ai_service.summarize_history
             -> the existing ProviderManager

No second summarizer, client, listener, scheduler or provider path exists here.
The panel only chooses a chat, a bounded count and an optional focus, then calls
``summarize_history`` through deterministic application code.

Manual runs are one-time. The separate owner-only Scheduled History wizard
creates one durable checkpoint task through the existing TaskCreationService;
the model cannot create or mutate that schedule. The manual selection, count and
focus still live in this process's UI state only.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from telethon import utils

from backend.ai.database.task_repository import HistoryStorageUnavailable
from backend.ai.engine.engine import get_engine
from backend.ai.task_trace import history_creation_scope, history_creation_trace
from backend.helper import (
    InlinePanelBuilder,
    register_action,
    register_inline_builder,
    register_input,
    register_panel,
    render,
)
from backend.helper import symbols as sym
from backend.helper.client import get_client
from backend.helper.inline_engine import get_self_client
from backend.helper.panel_edit import (
    ExistingPanelEditor,
    begin_panel_operation,
    finish_panel_operation,
    inline_message_id_from_event,
)
from backend.helper.panels import _progress_buttons
from backend.helper.rpc_timeout import rpc_await
from backend.runtime.task_guard import guarded_create_task
from backend.telegram_api.peers import PeerType, classify_entity
from backend.services import (
    appearance_service,
    history_ai_service,
    history_policy,
    history_service,
    save_service,
)
from backend.evidence import constants as evidence_constants
from backend.evidence.models import EvidenceError
from backend.evidence.service import get_evidence_service

logger = logging.getLogger(__name__)

PANEL_ID = "history"
SCHEDULE_PANEL_ID = "history_schedule"
ARCHIVE_PANEL_ID = "history_archive"
ARCHIVE_ITEM_PANEL_ID = "history_archive_item"
TITLE = "History & Intelligence"
SCHEDULE_TITLE = "Scheduled History"
ARCHIVE_TITLE = "Summary Archive"

#: One bounded archive page. The list is a single Telegram screen of rows, and
#: every callback stays inside Telegram's 64-byte budget: the detail id, a
#: 19-digit peer id and a page index together are ~52 bytes.
ARCHIVE_PAGE_SIZE = 6

#: The durable summary is bounded at 32 KiB, beyond Telegram's 4096-char
#: message bound. The detail view pages the STORED text deterministically, so
#: nothing is truncated, nothing is cached, and no provider is ever called.
ARCHIVE_SUMMARY_CHARS = 2600

#: Set by ``register`` from the trusted runtime configuration. The History
#: wizard never learns an owner id from a callback or task text.
_OWNER_ID = 0
_DEFAULT_TZ = "UTC"

#: The largest set the panel can offer (a private user's choices). A selected
#: peer's OWN choices come from ``history_policy`` and may be narrower — a bot
#: chat and a broadcast channel are capped at 300, so 500/1,000 are never shown.
COUNTS: tuple[int, ...] = history_policy.choices_for(PeerType.PRIVATE_USER)
DEFAULT_COUNT = 100 if 100 in COUNTS else (COUNTS[0] if COUNTS else 0)

#: One bounded Telegram dialog page; never an unbounded account walk.
DIALOG_SCAN_LIMIT = 100
DIALOG_PAGE_SIZE = 8
DIALOGS_TIMEOUT_S = 15.0

#: The operation's own wall-clock envelope. The summarizer derives its paced
#: provider budget from the value passed here, and the outer wait_for guarantees
#: the panel operation cannot run forever even if a provider ignores its bound.
OPERATION_TIMEOUT_S = 300.0
LINK_RESOLVE_TIMEOUT_S = 60.0

#: Telegram's own bound for a text message. A panel with Appearance preview is
#: a PHOTO or VIDEO message, so its text is a CAPTION
#: (``appearance_service.MAX_CAPTION_CHARS``); a plain text panel carries this
#: larger bound. The panel's on-screen state decides only how much text the
#: SAME message can take — never its destination.
MAX_RESULT_TEXT_CHARS = 4096

#: A paginated result keeps the original inline panel and its Telegram limits.
#: Only the rendered TEXT changes per page; nothing is created anywhere.
#: A provider result is finite, but these hard caps keep retained page state
#: bounded even if a provider ignores its output budget. Exceeding them is
#: reported as an honest failure on the panel instead of silently dropping text.
MAX_RESULT_PAGES = 64
MAX_RETAINED_RESULT_CHARS = 40_000
_PAGE_STATE_TTL_S = 6 * 60 * 60.0
_PAGE_STATE_MAX = 16

#: Bounded, panel-keyed page state for the CURRENT process. One entry per
#: paginated result; replaced by the next run on the same panel, expired after
#: ``_PAGE_STATE_TTL_S``, and capped at ``_PAGE_STATE_MAX``. A restart (or an
#: expired entry) makes the old page buttons answer honestly instead of showing
#: a page that no longer matches the panel.
_PAGE_STATES: "OrderedDict[str, _PageState]" = OrderedDict()


@dataclass
class _PageState:
    token: str
    chat_id: int
    msg_id: int
    pages: tuple[str, ...]
    created: float
    touched: float
    index: int = 0


@dataclass
class _State:
    chat_id: int = 0
    chat_name: str = ""
    #: The CLASSIFIED type of the currently resolved selected entity. Bounded,
    #: ephemeral panel state only — never persisted and never authoritative:
    #: every selection and every run re-resolves the actual entity.
    peer_type: PeerType | None = None
    count: int = DEFAULT_COUNT
    focus: str = ""
    #: "" = the owner's global content language; otherwise a catalog code or
    #: ``auto``. Ephemeral panel state only.
    language: str = ""
    #: Cited Summary is opt-in and never remembered outside this panel session.
    cited: bool = False
    ttl_days: int = evidence_constants.DEFAULT_TTL_DAYS


@dataclass(frozen=True)
class _Chat:
    peer_id: int
    name: str
    kind: str


@dataclass
class _ScheduleState:
    """Ephemeral owner wizard state; never authoritative after creation."""

    peer_id: int = 0
    peer_name: str = ""
    peer_type: PeerType | None = None
    cadence: str = "hourly"
    baseline_mode: str = "new"
    notice: str = ""
    created_task_id: int = 0


_STATE = _State()
_SCHEDULE = _ScheduleState()


def _short(value: Any, limit: int = 32) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "…"


def _chat_kind(dialog: Any, entity: Any) -> str:
    """The chat picker's display category for one dialog (the SAME vocabulary).

    The shared classifier decides for a real Telegram entity, so a supergroup is
    never shown as a channel and a basic group is never shown as a supergroup.
    The legacy dialog/attribute fallbacks below are kept ONLY for the
    non-Telethon doubles this panel is tested with; they cannot upgrade an
    entity the classifier refused to identify.
    """
    peer_type = classify_entity(entity)
    if peer_type in (PeerType.PRIVATE_USER, PeerType.PRIVATE_BOT):
        return "private"
    if peer_type is PeerType.SUPERGROUP:
        return "supergroup"
    if peer_type is PeerType.BROADCAST_CHANNEL:
        return "channel"
    if peer_type is PeerType.BASIC_GROUP:
        return "group"
    if getattr(dialog, "is_user", False) or type(entity).__name__ == "User":
        return "private"
    if getattr(entity, "megagroup", False):
        return "supergroup"
    if getattr(dialog, "is_channel", False) or getattr(entity, "broadcast", False):
        return "channel"
    if getattr(dialog, "is_group", False):
        return "group"
    return "chat"


def _entity_name(entity: Any) -> str:
    title = getattr(entity, "title", None)
    if isinstance(title, str) and title.strip():
        return _short(title)
    first = getattr(entity, "first_name", None)
    last = getattr(entity, "last_name", None)
    name = " ".join(part for part in (first, last) if isinstance(part, str) and part.strip())
    if name.strip():
        return _short(name)
    username = getattr(entity, "username", None)
    if isinstance(username, str) and username.strip():
        return _short("@" + username.lstrip("@"))
    return "Unnamed chat"


async def _list_chats(client: Any) -> tuple[list[_Chat], str]:
    """The account's own dialogs, bounded, or an honest reason.

    ``get_dialogs(limit=...)`` is the ordinary authenticated listing the account
    already has access to. Nothing is fabricated when Telegram fails, and no
    peer is resolved from an unchecked id.
    """
    if client is None:
        return [], "Telegram is not connected right now."
    try:
        dialogs = await rpc_await(
            client.get_dialogs(limit=DIALOG_SCAN_LIMIT),
            timeout=DIALOGS_TIMEOUT_S,
            label="history.dialogs",
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — the panel reports the failure
        logger.warning("HISTORY_DIALOGS_FAILED error=%s", type(exc).__name__)
        return [], f"Telegram's chat list could not be read ({type(exc).__name__})."

    chats: list[_Chat] = []
    seen: set[int] = set()
    for dialog in list(dialogs or [])[:DIALOG_SCAN_LIMIT]:
        entity = getattr(dialog, "entity", None)
        if entity is None:
            continue
        try:
            peer_id = int(utils.get_peer_id(entity))
        except Exception:
            continue
        if not peer_id or peer_id in seen:
            continue
        seen.add(peer_id)
        name = getattr(dialog, "name", None)
        chats.append(
            _Chat(
                peer_id=peer_id,
                name=_short(name) if isinstance(name, str) and name.strip() else _entity_name(entity),
                kind=_chat_kind(dialog, entity),
            )
        )
    return chats, ""


def _clear_selection() -> None:
    """Forget the selected peer after a classification failure — fail closed."""
    _STATE.chat_id = 0
    _STATE.chat_name = ""
    _STATE.peer_type = None
    _STATE.count = DEFAULT_COUNT
    _STATE.language = ""


def _global_language() -> str:
    """The owner's global content language, for this panel's honest display."""
    from backend.ai import language as language_ai

    return language_ai.global_preference(_OWNER_ID)


def _language_text() -> str:
    from backend.ai import language as language_ai

    if _STATE.language == language_ai.AUTO:
        return "Auto (match the chat's dominant language)"
    if _STATE.language:
        return language_ai.label(_STATE.language)
    return f"Global default ({language_ai.label(_global_language())})"


def _next_language() -> str:
    from backend.ai import language as language_ai

    choices = ["", *language_ai.TASK_CODES, language_ai.AUTO]
    try:
        index = choices.index(_STATE.language)
    except ValueError:
        index = 0
    return choices[(index + 1) % len(choices)]


def _panel_buttons() -> list:
    builder = InlinePanelBuilder()
    builder.add_row("Select Chat", f"panel:{PANEL_ID}:chats:0")
    # Only the selected peer's permitted counts are rendered. With no peer
    # selected there is no honest count set to show, so the choice rows wait.
    choices = (
        history_policy.choices_for(_STATE.peer_type)
        if _STATE.peer_type is not None
        else ()
    )
    if choices:
        builder.add_buttons(
            *[(str(value), f"action:history_count:{value}") for value in choices[:2]]
        )
        if len(choices) > 2:
            builder.add_buttons(
                *[(str(value), f"action:history_count:{value}") for value in choices[2:]]
            )
    builder.add_row("Set Focus Instruction", f"input:{PANEL_ID}:focus")
    builder.add_row(f"Language: {_language_text()}", "action:history_language")
    builder.add_row(
        f"Cited Summary: {'On' if _STATE.cited else 'Off'}",
        "action:history_citations",
    )
    builder.add_row(
        f"Run TTL: {_STATE.ttl_days} days", "action:history_ttl",
    )
    builder.add_row("Set Run TTL", f"input:{PANEL_ID}:ttl")
    builder.add_row("Run Summary", "action:history_run")
    builder.add_row("Summary Archive", f"panel:{ARCHIVE_PANEL_ID}")
    builder.add_row("Evidence Explorer", "panel:evidence")
    builder.add_row(sym.label(sym.OP_CREATE, "Schedule History"), f"panel:{SCHEDULE_PANEL_ID}")
    builder.add_row("Summarize Message Link", f"input:{PANEL_ID}:link")
    return builder.build()


def _panel_body(notice: str = "") -> str:
    lines = [
        "Summarize a chat with the existing AI engine. Manual runs are one-time; "
        "scheduled checkpoints are separate and durable.",
        "",
        f"Chat: {_STATE.chat_name or 'not selected'}",
        f"Messages: {_STATE.count}",
        f"Language: {_language_text()}",
        f"Focus: {_STATE.focus or 'none'}",
        f"Summary mode: {'Cited Summary (opt-in)' if _STATE.cited else 'Plain summary'}",
        f"Active-run TTL: {_STATE.ttl_days} days (1–30)",
    ]
    if _STATE.cited:
        lines.append(
            f"Cited Summary uses at most {evidence_constants.MAX_CITED_COUNT} "
            "most recent references."
        )
    if _STATE.peer_type is not None:
        lines.append(
            "Limit for this chat: "
            f"{history_policy.maximum_for(_STATE.peer_type)} messages per request."
        )
    if notice:
        lines.extend(["", notice])
    return "\n".join(lines)


def _panel_view(notice: str = "") -> tuple[str, str, list]:
    return TITLE, _panel_body(notice), _panel_buttons()


def _sync_schedule_peer() -> None:
    """Snapshot the History selection into the wizard's own ephemeral state."""
    global _SCHEDULE
    if not _STATE.chat_id:
        # No current selection means no honest peer to schedule: never keep a
        # stale peer from the wizard's previous visit.
        if _SCHEDULE.peer_id or _SCHEDULE.created_task_id:
            _SCHEDULE = _ScheduleState()
        return
    if _SCHEDULE.peer_id != _STATE.chat_id:
        _SCHEDULE = _ScheduleState(
            peer_id=_STATE.chat_id,
            peer_name=_STATE.chat_name,
            peer_type=_STATE.peer_type,
        )


def _schedule_cadence() -> tuple[str, dict[str, Any], str]:
    if _SCHEDULE.cadence == "daily":
        return "daily", {"hour": 9, "minute": 0, "timezone": _DEFAULT_TZ}, "Daily at 09:00"
    if _SCHEDULE.cadence == "weekly":
        return "weekly", {
            "weekday": 0, "hour": 9, "minute": 0, "timezone": _DEFAULT_TZ,
        }, "Weekly on Monday at 09:00"
    return "interval", {"seconds": 60 * 60}, "Every hour"


def _schedule_body(notice: str = "") -> str:
    lines = [
        "Create one durable, cumulative History checkpoint for a classified chat.",
        "The model is never called to create or change this schedule.",
        "",
        f"Chat: {_SCHEDULE.peer_name or 'not selected'}",
        f"Type: {_SCHEDULE.peer_type.value if _SCHEDULE.peer_type else 'unknown'}",
    ]
    if _SCHEDULE.peer_id:
        _kind, _schedule, cadence_label = _schedule_cadence()
        lines.extend([
            f"Cadence: {cadence_label}",
            "Baseline: "
            + (
                "existing backlog (all available history)"
                if _SCHEDULE.baseline_mode == "backlog"
                else "new messages only"
            ),
            f"Focus: {_STATE.focus or 'none'}",
            f"Timezone: {_DEFAULT_TZ}",
        ])
    if _SCHEDULE.created_task_id:
        lines.extend([
            "",
            f"{sym.STATE_COMPLETED} Task #{_SCHEDULE.created_task_id} is scheduled.",
            "The checkpoint is updated by the existing scheduler.",
        ])
    if notice:
        lines.extend(["", notice])
    return "\n".join(lines)


def _schedule_buttons() -> list:
    builder = InlinePanelBuilder()
    if _SCHEDULE.peer_id and not _SCHEDULE.created_task_id:
        builder.add_row(
            sym.label(sym.SCHEDULE_INTERVAL, "Every hour"),
            "action:history_schedule:cadence:hourly",
        )
        builder.add_row(
            sym.label(sym.SCHEDULE_DAILY, "Daily at 09:00"),
            "action:history_schedule:cadence:daily",
        )
        builder.add_row(
            sym.label(sym.SCHEDULE_WEEKLY, "Weekly Monday 09:00"),
            "action:history_schedule:cadence:weekly",
        )
        builder.add_row(
            "Baseline: "
            + ("existing backlog" if _SCHEDULE.baseline_mode == "new" else "new messages only"),
            "action:history_schedule:baseline:"
            + ("backlog" if _SCHEDULE.baseline_mode == "new" else "new"),
        )
        builder.add_row(
            sym.label(sym.OP_CREATE, "Create schedule"),
            "action:history_schedule:create",
        )
    if _SCHEDULE.created_task_id:
        builder.add_row(
            sym.label(sym.OP_REFRESH, "Create another"),
            "action:history_schedule:reset",
        )
    builder.add_row(sym.label(sym.OP_BACK, "Back to History"), f"panel:{PANEL_ID}")
    return builder.build()


def _schedule_view(notice: str = "") -> tuple[str, str, list]:
    return SCHEDULE_TITLE, _schedule_body(notice), _schedule_buttons()


async def _schedule_panel(event, extra: str) -> tuple[str, str, list] | None:
    _sync_schedule_peer()
    if not _SCHEDULE.peer_id:
        return _schedule_view(f"{sym.STATE_FAILED} Select a chat in History first.")
    return _schedule_view()


async def _create_scheduled_history() -> tuple[str, str, list]:
    """Wrap the owner-only creation boundary in one trace scope.

    The scope is short-lived and reset in ``finally`` by the context manager.
    It carries no peer/chat identifier or owner-authored focus text.
    """
    with history_creation_scope():
        history_creation_trace(
            "creation_entered", cadence=_SCHEDULE.cadence,
            baseline_mode=_SCHEDULE.baseline_mode,
            focus_present=bool(_normalize_focus(_STATE.focus)),
        )
        return await _create_scheduled_history_impl()


async def _create_scheduled_history_impl() -> tuple[str, str, list]:
    """The unchanged owner-only creation path; no model is involved."""
    from backend.ai.database.manager import get_repository_manager
    from backend.ai.task_candidate import TaskCandidate
    from backend.ai.task_contract import SCHEDULED_HISTORY_ACTION
    from backend.ai.task_creation import (
        HistoryScheduleCreationError,
        TaskCreationService,
    )

    if _OWNER_ID <= 0:
        history_creation_trace(
            "eligibility_result", outcome="rejected", category="owner_missing"
        )
        return _schedule_view(f"{sym.STATE_FAILED} The owner id is unavailable.")
    if not _SCHEDULE.peer_id:
        history_creation_trace(
            "eligibility_result", outcome="rejected", category="peer_missing"
        )
        return _schedule_view(f"{sym.STATE_FAILED} Select a chat in History first.")

    manager = get_repository_manager()
    repository = getattr(manager, "task", None)
    if not (
        getattr(manager, "supabase_available", False)
        and getattr(repository, "supports_durable_history", False)
    ):
        history_creation_trace(
            "durability_result", outcome="unavailable",
            supabase_available=bool(getattr(manager, "supabase_available", False)),
            repository_durable=bool(
                getattr(repository, "supports_durable_history", False)
            ),
        )
        return _schedule_view(
            f"{sym.STATE_FAILED} Durable History storage is unavailable; nothing was created."
        )
    history_creation_trace("durability_result", outcome="available")

    client = get_self_client()
    if client is None:
        history_creation_trace(
            "telegram_result", outcome="unavailable", category="client_unavailable"
        )
        return _schedule_view(f"{sym.STATE_FAILED} Telegram is not connected right now.")
    history_creation_trace("peer_validation_started")
    try:
        peer_type = await history_service.classify_chat(client, _SCHEDULE.peer_id)
    except history_service.HistoryError as exc:
        history_creation_trace(
            "peer_validation_result", outcome="failed",
            exception=type(exc).__name__, category="peer_classification",
        )
        return _schedule_view(f"{sym.STATE_FAILED} {exc}")
    if peer_type is PeerType.UNKNOWN or history_policy.maximum_for(peer_type) <= 0:
        history_creation_trace(
            "peer_validation_result", outcome="refused", peer_type=peer_type.value,
            category="peer_policy",
        )
        return _schedule_view(f"{sym.STATE_FAILED} {history_policy.UNKNOWN_REFUSAL}")
    _SCHEDULE.peer_type = peer_type
    history_creation_trace(
        "peer_validation_result", outcome="passed", peer_type=peer_type.value,
        maximum=history_policy.maximum_for(peer_type),
    )

    try:
        baseline = (
            0
            if _SCHEDULE.baseline_mode == "backlog"
            else await history_service.latest_message_id(client, _SCHEDULE.peer_id)
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - no task may exist without a baseline
        history_creation_trace(
            "baseline_result", outcome="failed",
            exception=type(exc).__name__, category="baseline_capture",
        )
        logger.warning("HISTORY_SCHEDULE_BASELINE_FAILED error=%s", type(exc).__name__)
        return _schedule_view(
            f"{sym.STATE_FAILED} Could not capture the chat baseline ({type(exc).__name__}); "
            "nothing was created."
        )
    history_creation_trace(
        "baseline_result", outcome="captured", backlog=baseline == 0,
    )

    schedule_type, schedule, cadence_label = _schedule_cadence()
    arguments: dict[str, Any] = {}
    focus = _normalize_focus(_STATE.focus)
    if focus:
        arguments["instruction"] = focus
    candidate = {
        "label": f"History · {_SCHEDULE.peer_name or _SCHEDULE.peer_id}"[:256],
        "schedule_type": schedule_type,
        "schedule": schedule,
        "timezone": _DEFAULT_TZ,
        "actions": [{"name": SCHEDULED_HISTORY_ACTION, "arguments": arguments}],
        # Scheduled History is a durable checkpoint, never a chat message. The
        # cumulative summary is read from the Summary Archive, so opting into
        # ``deliver_result`` here would only duplicate it into the owner's own
        # chat on every occurrence. ``chat_id`` is unnecessary too: the action
        # reads its peer from the durable state row.
        "notification_destination": {},
    }
    history_creation_trace(
        "definition_validation_started", schedule_type=schedule_type,
        action_count=len(candidate.get("actions", [])),
    )
    try:
        validated = TaskCandidate.from_untrusted(candidate)
        history_creation_trace("definition_validation_result", outcome="passed")
        service = TaskCreationService(repository, _OWNER_ID)
        history_creation_trace("creation_service_call_started")
        task, _state = await service.create_history_schedule_task(
            validated,
            datetime.now(timezone.utc),
            peer_id=_SCHEDULE.peer_id,
            baseline_cursor=baseline,
        )
    except HistoryScheduleCreationError as exc:
        history_creation_trace(
            "creation_handler_result", outcome="failed",
            category="history_schedule_creation_error",
            task_id=exc.task_id, rollback_durable=exc.rollback_durable,
        )
        if exc.task_id:
            notice = (
                f"{sym.STATE_FAILED} The checkpoint could not be saved; task "
                f"#{exc.task_id} may remain and should be removed from Taskloom. "
                f"{exc}"
            )
        else:
            notice = f"{sym.STATE_FAILED} {exc} Nothing durable was created."
        return _schedule_view(notice)
    except asyncio.CancelledError:
        history_creation_trace(
            "creation_handler_result", outcome="cancelled"
        )
        raise
    except Exception as exc:  # noqa: BLE001 - honest failure, never a fake task
        history_creation_trace(
            "creation_handler_result", outcome="failed",
            category="unhandled_creation_exception",
            exception=type(exc).__name__,
        )
        logger.warning("HISTORY_SCHEDULE_CREATE_FAILED error=%s", type(exc).__name__)
        return _schedule_view(
            f"{sym.STATE_FAILED} Could not create the schedule "
            f"({type(exc).__name__}); nothing durable was reported as created."
        )

    _SCHEDULE.created_task_id = int(task.id)
    history_creation_trace(
        "creation_handler_result", outcome="succeeded", task_id=task.id
    )
    return _schedule_view(
        f"{sym.STATE_COMPLETED} Task #{task.id} created · {cadence_label} · "
        f"baseline {baseline}."
    )


async def _schedule_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    global _SCHEDULE
    _sync_schedule_peer()
    parts = str(extra or "").split(":")
    command = parts[0] if parts else ""
    value = parts[1] if len(parts) > 1 else ""
    if command == "cadence" and value in {"hourly", "daily", "weekly"}:
        _SCHEDULE.cadence = value
        _SCHEDULE.notice = ""
        return _schedule_view()
    if command == "baseline" and value in {"new", "backlog"}:
        _SCHEDULE.baseline_mode = value
        _SCHEDULE.notice = ""
        return _schedule_view()
    if command == "reset":
        _SCHEDULE = _ScheduleState(
            peer_id=_STATE.chat_id,
            peer_name=_STATE.chat_name,
            peer_type=_STATE.peer_type,
        )
        return _schedule_view()
    if command == "create":
        return await _create_scheduled_history()
    return _schedule_view()


async def _chats_view(page_text: str) -> tuple[str, str, list]:
    try:
        page = max(0, int(str(page_text).lstrip(":")))
    except (TypeError, ValueError):
        page = 0
    return await _chats_view_impl(page)


async def _chats_view_impl(page: int) -> tuple[str, str, list]:
    chats, error = await _list_chats(get_self_client())
    builder = InlinePanelBuilder()
    if error:
        body = f"{sym.STATE_FAILED} {error}"
    elif not chats:
        body = "No accessible chats were found for this account."
    else:
        pages = max(1, (len(chats) + DIALOG_PAGE_SIZE - 1) // DIALOG_PAGE_SIZE)
        page = min(page, pages - 1)
        start = page * DIALOG_PAGE_SIZE
        visible = chats[start:start + DIALOG_PAGE_SIZE]
        body = f"Choose a chat (page {page + 1} of {pages}, first {DIALOG_SCAN_LIMIT} dialogs scanned)."
        for chat in visible:
            builder.add_row(
                f"{_short(chat.name, 34)} · {chat.kind}",
                f"panel:{PANEL_ID}:pick:{chat.peer_id}",
            )
        if page > 0:
            builder.add_row("Previous", f"panel:{PANEL_ID}:chats:{page - 1}")
        if page + 1 < pages:
            builder.add_row("Next", f"panel:{PANEL_ID}:chats:{page + 1}")
    builder.add_row("Back to History", f"panel:{PANEL_ID}")
    return TITLE, body, builder.build()


async def _panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    if extra.startswith("chats:"):
        return await _chats_view(extra.split(":", 1)[1])
    if extra.startswith("pick:"):
        return await _pick_chat(extra.split(":", 1)[1])
    return _panel_view()


async def _pick_chat(raw: str) -> tuple[str, str, list]:
    try:
        peer_id = int(raw)
    except (TypeError, ValueError):
        return _panel_view(f"{sym.STATE_FAILED} That chat selection is not valid.")
    client = get_self_client()
    chats, error = await _list_chats(client)
    if error:
        return _panel_view(f"{sym.STATE_FAILED} {error}")
    chat = next((item for item in chats if item.peer_id == peer_id), None)
    if chat is None:
        return _panel_view(
            f"{sym.STATE_FAILED} That chat is no longer in the accessible list. Select it again."
        )
    # Classify the entity Telegram returns for this chat RIGHT NOW. Dialog flags,
    # the title, the peer id shape and any earlier selection are not evidence.
    try:
        peer_type = await history_service.classify_chat(client, chat.peer_id)
    except history_service.HistoryError as exc:
        _clear_selection()
        return _panel_view(f"{sym.STATE_FAILED} {exc}")
    if peer_type is PeerType.UNKNOWN:
        _clear_selection()
        return _panel_view(f"{sym.STATE_FAILED} {history_policy.UNKNOWN_REFUSAL}")
    _STATE.chat_id = chat.peer_id
    _STATE.chat_name = chat.name
    _STATE.peer_type = peer_type
    # Cited Summary is a per-request choice, never a source-level preference.
    _STATE.cited = False
    if _STATE.count not in history_policy.choices_for(peer_type):
        # A NEW selection starts from the shared default; this is not a clamp of
        # a request the owner made for this peer.
        _STATE.count = DEFAULT_COUNT
    return _panel_view(f"Selected: {chat.name}")


async def _count_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    try:
        value = int(extra)
    except (TypeError, ValueError):
        value = -1
    if not _STATE.chat_id:
        return _panel_view(
            f"{sym.STATE_FAILED} Select a chat first; the available message counts "
            "depend on the chat's type."
        )
    # The callback is NOT trusted: it may be an old panel's 1,000-message button
    # arriving after the selected peer changed to a 300-cap chat (or the group
    # itself migrated). Re-resolve and re-classify the CURRENT entity first.
    try:
        peer_type = await history_service.classify_chat(
            get_self_client(), _STATE.chat_id,
        )
    except history_service.HistoryError as exc:
        _STATE.peer_type = None
        return _panel_view(f"{sym.STATE_FAILED} {exc}")
    if peer_type is PeerType.UNKNOWN:
        _STATE.peer_type = None
        return _panel_view(f"{sym.STATE_FAILED} {history_policy.UNKNOWN_REFUSAL}")
    if peer_type is not _STATE.peer_type:
        _STATE.peer_type = peer_type
        if _STATE.count not in history_policy.choices_for(peer_type):
            _STATE.count = DEFAULT_COUNT
    refusal = history_policy.validate_choice(peer_type, value)
    if refusal is None:
        _STATE.count = value
        return _panel_view(f"Message count set to {value}.")
    refusal = history_policy.validate_count(peer_type, value) or refusal
    return _panel_view(f"{sym.STATE_FAILED} {refusal}")


def _manager() -> Any:
    """The existing runtime provider manager, or None. Never constructs a new one."""
    try:
        return get_engine().provider_manager
    except Exception as exc:  # noqa: BLE001 — reported by the panel
        logger.warning("HISTORY_PROVIDER_MANAGER_FAILED error=%s", type(exc).__name__)
        return None


def _editor(
    chat_id: int, msg_id: int, inline_id: Any, generation: int = 0,
) -> ExistingPanelEditor:
    """The ONE editor for a History panel: the Helper Bot's inline edit.

    The panel is an inline message whose inline-bot identity belongs to the
    Helper Bot, so ``messages.editInlineBotMessage`` (Telethon's
    ``edit_message(InputBotInlineMessageID, ...)``) is the supported edit. The
    owner's self-bot client is deliberately NOT supplied: the account that sent
    an inline-bot result cannot edit it, and substituting that account would
    hide a real ownership failure instead of reporting it.
    """
    return ExistingPanelEditor(
        chat_id=chat_id,
        msg_id=msg_id,
        inline_id=inline_id,
        helper=get_client(),
        self_client=None,
        generation=generation,
    )


async def _paint(editor: ExistingPanelEditor, body: str, buttons: list | None = None) -> bool:
    return await editor.edit(f"**{TITLE}**\n\n{body}", buttons)


def _result_text(body: str) -> str:
    return f"**{TITLE}**\n\n{body}"


def _text_units(text: str) -> int:
    """Telegram counts a message in UTF-16 code units, not Python characters."""
    return len(str(text or "").encode("utf-16-le")) // 2


def _rendered_units(text: str) -> int:
    """UTF-16 units of the text EXACTLY as the panel renderer emits it.

    The Glass UI font can replace Latin letters with non-BMP mathematical
    glyphs (two UTF-16 units each), so a raw character count can understate the
    real Telegram length. Measuring through ``render_edit`` — the same call the
    editor makes before sending — keeps every page within the true limit.
    """
    try:
        from backend.helper.panel_render import render_edit

        rendered, _built = render_edit("", str(text or ""), [])
        return _text_units(rendered)
    except Exception:  # noqa: BLE001 — measurement must never block delivery
        return _text_units(text)


def _page_text(content: str, index: int, total: int) -> str:
    """One page's rendered text, including the title and page indicator.

    The page indicator is part of the SAME message, so its characters are part
    of the Telegram limit the caller must respect.
    """
    header = f"**{TITLE}**\n\n"
    if total <= 1:
        return f"{header}{content}"
    return f"{header}Page {index + 1}/{total}\n\n{content}"


def _pack_units(
    parts: list[str], joiner: str, limit: int, measure: Any,
) -> list[str]:
    """Greedily pack already-splittable pieces into limit-respecting chunks."""
    chunks: list[str] = []
    current = ""
    for part in parts:
        candidate = f"{current}{joiner}{part}" if current else part
        if measure(candidate) <= limit:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = part
    if current:
        chunks.append(current)
    return chunks


def _markdown_safe_cut(text: str, cut: int) -> int:
    """Back a hard cut out of an unclosed inline-Markdown span when possible.

    Only ``**`` and backticks are considered; a span larger than a whole page
    cannot be kept intact and is split at a word/character boundary instead.
    """
    for marker in ("**", "`"):
        if text[:cut].count(marker) % 2 == 1:
            opening = text.rfind(marker, 0, cut)
            if opening > 0:
                cut = opening
    return cut


def _hard_split(text: str, limit: int, measure: Any) -> list[str]:
    """The last resort: cut by measured units, avoiding a split word/marker."""
    out: list[str] = []
    rest = text
    while rest:
        if measure(rest) <= limit:
            out.append(rest)
            break
        low, high = 1, len(rest)
        while low < high:
            middle = (low + high + 1) // 2
            if measure(rest[:middle]) <= limit:
                low = middle
            else:
                high = middle - 1
        cut = _markdown_safe_cut(rest, low) or low
        out.append(rest[:cut])
        rest = rest[cut:]
    return out


def _split_sentence(text: str, limit: int, measure: Any) -> list[str]:
    if measure(text) <= limit:
        return [text]
    words = text.split(" ")
    if len(words) > 1:
        pieces: list[str] = []
        for word in words:
            pieces.extend(_hard_split(word, limit, measure))
        return _pack_units(pieces, " ", limit, measure)
    return _hard_split(text, limit, measure)


def _split_line(line: str, limit: int, measure: Any) -> list[str]:
    if measure(line) <= limit:
        return [line]
    # Sentence boundaries first (English and common RTL terminators).
    sentences = re.split(r"(?<=[.!?؟…۔])\s+", line)
    if len(sentences) > 1:
        pieces: list[str] = []
        for sentence in sentences:
            pieces.extend(_split_sentence(sentence, limit, measure))
        return _pack_units(pieces, " ", limit, measure)
    return _split_sentence(line, limit, measure)


def _split_block(block: str, limit: int, measure: Any) -> list[str]:
    """Split one paragraph: lines, then sentences, then words, then units."""
    if measure(block) <= limit:
        return [block]
    lines = block.split("\n")
    if len(lines) > 1:
        pieces: list[str] = []
        for line in lines:
            pieces.extend(_split_line(line, limit, measure))
        return _pack_units(pieces, "\n", limit, measure)
    return _split_line(block, limit, measure)


def _split_prefix(text: str, budget: int, measure: Any) -> tuple[str, str]:
    """Largest boundary-safe prefix that fits ``budget``, plus the remainder."""
    if measure(text) <= budget:
        return text, ""
    pieces = _split_block(text, max(32, budget), measure)
    first = pieces[0]
    return first, text[len(first):].lstrip("\n ")


def _split_blocks(body: str, limit: int, measure: Any) -> list[str]:
    """Pack paragraphs into pages, splitting only blocks that cannot fit.

    A block that overflows the page already in progress is split against the
    REMAINING space first, so a short metadata block does not waste page 1 and
    the summary begins on the page the owner receives.
    """
    blocks = [block for block in re.split(r"\n{2,}", body) if block.strip()]
    pages: list[str] = []
    current = ""
    for block in blocks:
        if current:
            remaining = limit - measure(current) - 2
            if measure(block) <= remaining:
                current = f"{current}\n\n{block}"
                continue
            first, remainder = _split_prefix(block, remaining, measure)
            if first.strip():
                current = f"{current}\n\n{first}"
                pages.append(current)
                current = ""
                block = remainder
            else:
                pages.append(current)
                current = ""
        if not block.strip():
            continue
        pieces = (
            [block] if measure(block) <= limit
            else _split_block(block, limit, measure)
        )
        for piece in pieces:
            candidate = f"{current}\n\n{piece}" if current else piece
            if measure(candidate) <= limit:
                current = candidate
            else:
                if current:
                    pages.append(current)
                current = piece
    if current:
        pages.append(current)
    return pages or [""]


def _paginate(body: str, limit: int, measure: Any = _rendered_units) -> list[str]:
    """The body as one or more pages that each fit ``limit`` INCLUDING chrome.

    A body that already fits is returned unchanged (a single page, no paging
    controls). Otherwise paragraphs are packed first and only a paragraph that
    cannot fit is split, so words, lines and most Markdown structure survive.
    """
    if measure(_page_text(body, 0, 1)) <= limit:
        return [body]
    # Reserve the title AND the widest realistic "Page N/N" indicator so the
    # content budget is measured against everything the message will contain.
    reserve = measure(f"**{TITLE}**\n\nPage 99/99\n\n")
    content_limit = max(64, limit - reserve)
    pages = _split_blocks(body, content_limit, measure)
    # The reserve covers "Page 99/99"; verify against the real indicators and
    # shrink deterministically if a pathologically small limit needs it.
    for _ in range(32):
        total = len(pages)
        if all(
            measure(_page_text(page, index, total)) <= limit
            for index, page in enumerate(pages)
        ):
            break
        content_limit = max(48, content_limit - 8)
        pages = _split_blocks(body, content_limit, measure)
    return pages


#: Telegram error → a stable, non-sensitive failure category for the log line.
_EDIT_ERROR_KINDS: dict[str, str] = {
    "MessageAuthorRequiredError": "not_author",
    "ChatAdminRequiredError": "permission",
    "ChatWriteForbiddenError": "permission",
    "MessageDeleteForbiddenError": "permission",
    "MessageIdInvalidError": "invalid_reference",
    "MessageNotModifiedError": "not_modified",
    "MessageTooLongError": "text_too_long",
    "MediaCaptionTooLongError": "caption_too_long",
    "NoEditablePanel": "no_inline_panel_handle",
}


def _edit_failure_kind(error: str) -> str:
    return _EDIT_ERROR_KINDS.get(str(error or ""), "telegram_error")


def _panel_limit(panel_chat_id: int, panel_msg_id: int) -> tuple[int, bool]:
    """The Telegram text limit of THIS panel and whether it is a media panel."""
    state = appearance_service.delivered_state(panel_chat_id, panel_msg_id)
    media_panel = (
        state[0] in ("media", "video")
        if state else appearance_service.preview_active()
    )
    limit = (
        appearance_service.MAX_CAPTION_CHARS if media_panel
        else MAX_RESULT_TEXT_CHARS
    )
    return limit, media_panel


def _forget_panel_pages(panel_chat_id: int, panel_msg_id: int) -> None:
    """Invalidate every retained page state for one panel message."""
    key = (int(panel_chat_id or 0), int(panel_msg_id or 0))
    for token, state in list(_PAGE_STATES.items()):
        if (state.chat_id, state.msg_id) == key:
            _PAGE_STATES.pop(token, None)


def _prune_pages(now: float | None = None) -> None:
    moment = time.monotonic() if now is None else now
    for token, state in list(_PAGE_STATES.items()):
        if moment - state.touched > _PAGE_STATE_TTL_S:
            _PAGE_STATES.pop(token, None)
    while len(_PAGE_STATES) > _PAGE_STATE_MAX:
        _PAGE_STATES.popitem(last=False)


def _remember_pages(
    chat_id: int, msg_id: int, pages: list[str], token: str,
) -> str:
    """Retain one bounded page state for this panel under its emitted token."""
    _prune_pages()
    _forget_panel_pages(chat_id, msg_id)
    moment = time.monotonic()
    _PAGE_STATES[token] = _PageState(
        token=token,
        chat_id=int(chat_id or 0),
        msg_id=int(msg_id or 0),
        pages=tuple(pages),
        created=moment,
        touched=moment,
    )
    while len(_PAGE_STATES) > _PAGE_STATE_MAX:
        _PAGE_STATES.popitem(last=False)
    return token


def _page_state(token: str) -> _PageState | None:
    _prune_pages()
    state = _PAGE_STATES.get(str(token or ""))
    if state is not None:
        _PAGE_STATES.move_to_end(state.token)
    return state


def _paged_buttons(index: int, total: int, token: str) -> list:
    """Page controls for a multi-page result; nothing extra for one page."""
    builder = InlinePanelBuilder()
    if total > 1:
        if index > 0:
            builder.add_row("Previous", f"action:history_page:{token}:{index - 1}")
        if index + 1 < total:
            builder.add_row("Next", f"action:history_page:{token}:{index + 1}")
    builder.add_row("New Summary", f"panel:{PANEL_ID}")
    builder.add_row(sym.label(sym.OP_HOME, "Home"), "panel:_nav:home")
    builder.add_row(sym.label(sym.OP_CLOSE, "Close"), "panel:_nav:close")
    return builder.build()


async def _deliver_result(
    editor: ExistingPanelEditor,
    body: str,
    *,
    panel_chat_id: int,
    panel_msg_id: int,
) -> tuple[bool, str]:
    """Edit the ORIGINAL panel with page 1; never replace or redirect it.

    The panel's on-screen delivery state decides only how much text Telegram
    can carry (media caption vs text message) — it never changes the
    destination. The Helper Bot performs the edit (``_editor`` builds an
    inline-only editor); a refusal is returned as an honest failure and no
    other panel, chat or message is created.
    """
    limit, media_panel = _panel_limit(panel_chat_id, panel_msg_id)
    pages = _paginate(body, limit)
    total = len(pages)
    retained_chars = sum(_text_units(page) for page in pages)
    if total > MAX_RESULT_PAGES or retained_chars > MAX_RETAINED_RESULT_CHARS:
        logger.warning(
            "HISTORY_RESULT_PAGINATION_UNBOUNDED pages=%s chars=%s",
            total, retained_chars,
        )
        await editor.edit(
            _result_text(
                f"{sym.STATE_FAILED} This summary is too long to page safely "
                f"({retained_chars} characters). Nothing was sent anywhere else."
            ),
            _result_buttons(),
        )
        return False, "result_too_long"
    token = uuid.uuid4().hex[:12] if total > 1 else ""
    text = _page_text(pages[0], 0, total)
    buttons = _paged_buttons(0, total, token) if total > 1 else _result_buttons()
    if await editor.edit(text, buttons):
        if total > 1:
            _remember_pages(panel_chat_id, panel_msg_id, pages, token)
        logger.info(
            "HISTORY_RESULT_DELIVERED path=helper-inline-panel media=%s "
            "pages=%s chars=%s",
            media_panel, total, _text_units(text),
        )
        return True, ""
    error = editor.last_error or "NoEditablePanel"
    kind = _edit_failure_kind(error)
    logger.warning(
        "HISTORY_RESULT_DELIVERY_FAILED reason=helper_panel_edit_failed "
        "error=%s kind=%s", error, kind,
    )
    return False, kind


async def _paint_page_unavailable(
    event: Any, chat_id: int, msg_id: int, reason: str,
) -> None:
    """Say on the SAME panel that its paged result is no longer available."""
    editor = _editor(
        chat_id, msg_id, inline_message_id_from_event(event),
    )
    await editor.edit(
        _result_text(
            f"{sym.STATE_FAILED} These result pages are no longer available "
            f"({reason}). Run the summary again."
        ),
        _result_buttons(),
    )


async def _page_action(event, extra: str, chat_id: int):
    """Navigate one retained result page in the ORIGINAL panel.

    Registered as ``action:history_page:<token>:<index>``. The token binds the
    click to one panel message and one generation of the result; the callback's
    own inline-message handle is the only edit surface. Nothing is created.
    """
    token, _, raw_index = str(extra or "").partition(":")
    state = _page_state(token)
    msg_id = int(getattr(event, "message_id", 0) or 0)
    if state is None:
        logger.info("HISTORY_PAGE_EXPIRED token=%s", str(token)[:12])
        await _paint_page_unavailable(event, chat_id, msg_id, "expired")
        return None
    if state.chat_id != int(chat_id or 0) or (msg_id and state.msg_id != msg_id):
        logger.warning(
            "HISTORY_PAGE_STALE token=%s chat=%s msg=%s",
            str(token)[:12], chat_id, msg_id,
        )
        return None
    try:
        index = int(raw_index)
    except (TypeError, ValueError):
        logger.warning("HISTORY_PAGE_INVALID token=%s", str(token)[:12])
        return None
    total = len(state.pages)
    if not 0 <= index < total:
        logger.warning(
            "HISTORY_PAGE_INVALID token=%s index=%s total=%s",
            str(token)[:12], index, total,
        )
        return None
    editor = _editor(
        chat_id, msg_id or state.msg_id, inline_message_id_from_event(event),
    )
    text = _page_text(state.pages[index], index, total)
    if await editor.edit(text, _paged_buttons(index, total, token)):
        state.index = index
        state.touched = time.monotonic()
        _PAGE_STATES.move_to_end(token)
        logger.info(
            "HISTORY_PAGE_DELIVERED token=%s page=%s/%s",
            str(token)[:12], index + 1, total,
        )
    else:
        logger.warning(
            "HISTORY_PAGE_EDIT_FAILED token=%s error=%s kind=%s",
            str(token)[:12], editor.last_error or "NoEditablePanel",
            _edit_failure_kind(editor.last_error),
        )
    return None


def _range_line(data: dict[str, Any]) -> str:
    first = data.get("first_message_id")
    last = data.get("last_message_id")
    if first is None or last is None:
        return "Range: no eligible messages"
    return f"Range: #{first} – #{last}"


def _history_line(data: dict[str, Any]) -> str:
    processed = data.get("processed") or 0
    if not processed:
        return "History: empty."
    if data.get("capped"):
        return (
            f"History: bounded to {history_service.MAX_HISTORY_MESSAGES} messages "
            "(the per-request maximum)."
        )
    if data.get("truncated"):
        return f"History: bounded at {processed} messages; older eligible messages remain."
    return "History: complete for this requested window."


def _summary_body(
    text: str, data: dict[str, Any], *, chat_name: str, ending_at: int | None = None,
) -> str:
    processed = data.get("processed")
    requested = data.get("requested")
    lines = [
        f"Chat: {chat_name}",
        f"Processed: {processed if processed is not None else 'unknown'}"
        + (f" of {requested} requested" if requested is not None else ""),
        _range_line(data),
    ]
    if ending_at is not None:
        lines.append(f"Ending at: #{ending_at}")
    if data.get("language"):
        # The requested/effective language, never a claim that the provider
        # complied. Auto states whether it detected the source or fell back.
        detail = f"Language: {data['language']}"
        if data.get("language_mode") == "auto":
            detail += (
                " (auto, detected from source)"
                if data.get("language_detected")
                else " (auto fallback: source language unresolved)"
            )
        elif data.get("language_source") == "global":
            detail += " (global default)"
        lines.append(detail)
    lines.append(_history_line(data))
    body = "\n".join(lines)
    summary = str(text or "").strip()
    if summary:
        # The complete generated summary is retained; pagination, not a
        # display cap, is what makes it fit Telegram's per-message limit.
        body = f"{body}\n\n{summary}"
    return body


def _result_buttons() -> list:
    builder = InlinePanelBuilder()
    builder.add_row("New Summary", f"panel:{PANEL_ID}")
    builder.add_row("Evidence Explorer", "panel:evidence")
    builder.add_row(sym.label(sym.OP_HOME, "Home"), "panel:_nav:home")
    builder.add_row(sym.label(sym.OP_CLOSE, "Close"), "panel:_nav:close")
    return builder.build()


async def _run_summary(
    client: Any,
    manager: Any,
    *,
    chat_id: int,
    chat_name: str,
    count: int,
    focus: str,
    panel_chat_id: int,
    panel_msg_id: int,
    inline_id: Any,
    generation: int,
    current_message_id: int | None = None,
    ending_at: int | None = None,
    language: str = "",
    cited: bool = False,
    ttl_days: int = evidence_constants.DEFAULT_TTL_DAYS,
    peer_type: Any = None,
) -> None:
    editor = _editor(panel_chat_id, panel_msg_id, inline_id, generation)
    # A new run invalidates the previous run's page buttons IMMEDIATELY, so a
    # stale page click can never show a page that no longer matches this panel.
    _forget_panel_pages(panel_chat_id, panel_msg_id)
    try:
        await _paint(
            editor,
            f"Summarizing {chat_name} ({count} messages)…",
            _progress_buttons(),
        )
        try:
            if cited:
                # Cited Summary is opt-in and bounded to 50 refs. The owner sees
                # the truncation note below; no valid active run is evicted.
                effective_count = min(max(1, int(count)), evidence_constants.MAX_CITED_COUNT)
                result = await asyncio.wait_for(
                    get_evidence_service().run_cited_summary(
                        client,
                        owner_id=_OWNER_ID,
                        peer_id=chat_id,
                        peer_name=chat_name,
                        count=effective_count,
                        ttl_days=ttl_days,
                        instruction=focus or "",
                        language=language or _global_language(),
                        provider_manager=manager,
                        current_message_id=current_message_id,
                        timeout_s=OPERATION_TIMEOUT_S,
                        request_id="glass-history-cited",
                        peer_type=peer_type,
                        opt_in=bool(cited),
                    ),
                    timeout=OPERATION_TIMEOUT_S,
                )
                ok = True
                text = result.summary
                data = dict(result.data)
                data["citations"] = len(result.citations)
                data["citation_lines"] = [
                    f"{citation.key}: {citation.link}"
                    for citation in result.citations
                ]
                if int(count) > evidence_constants.MAX_CITED_COUNT:
                    data["cited_window_note"] = (
                        f"Cited Summary used the most recent "
                        f"{evidence_constants.MAX_CITED_COUNT} of {int(count)} "
                        "requested messages."
                    )
            else:
                ok, text, data = await asyncio.wait_for(
                    history_ai_service.summarize_history(
                        client,
                        chat_id,
                        count=count,
                        language=language or None,
                        global_language=_global_language(),
                        instruction=focus or None,
                        provider_manager=manager,
                        current_message_id=current_message_id,
                        request_id="glass-history",
                        timeout_s=OPERATION_TIMEOUT_S,
                        with_identifiers=False,
                    ),
                    timeout=OPERATION_TIMEOUT_S,
                )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            ok, text, data = (
                False,
                f"{sym.STATE_FAILED} Summarization timed out after {OPERATION_TIMEOUT_S:.0f}s.",
                {"error": "operation_timeout"},
            )
        except EvidenceError as exc:
            ok, text, data = (
                False,
                f"{sym.STATE_FAILED} Cited Summary failed: {exc}",
                {"error": getattr(exc, "code", "evidence_error")},
            )
        except Exception as exc:  # noqa: BLE001 — never fabricate a result
            logger.warning("HISTORY_SUMMARY_FAILED error=%s", type(exc).__name__)
            ok, text, data = (
                False,
                f"{sym.STATE_FAILED} Summarization failed ({type(exc).__name__}).",
                {"error": "execution_failed"},
            )

        if ok:
            body = _summary_body(
                text, data, chat_name=chat_name, ending_at=ending_at,
            )
            if cited:
                note = str(data.pop("cited_window_note", "") or "")
                citation_lines = data.pop("citation_lines", [])
                if note:
                    body += f"\n\n{sym.STATE_WARNING} {note}"
                if citation_lines:
                    body += "\n\nLocally constructed citations:\n" + "\n".join(
                        citation_lines
                    )
        else:
            body = (
                f"Chat: {chat_name}\n{text or (sym.STATE_FAILED + ' Summarization failed.')}"
            )
        delivered, kind = await _deliver_result(
            editor,
            body,
            panel_chat_id=panel_chat_id,
            panel_msg_id=panel_msg_id,
        )
        if not delivered:
            logger.warning(
                "HISTORY_RESULT_DELIVERY_FAILED reason=no_safe_panel_edit "
                "kind=%s", kind,
            )
            # The result exists but this panel could not be edited. Say so on
            # the SAME panel through the SAME Helper Bot edit; a failed edit is
            # never reported as a delivered summary, and no other chat or
            # message is ever created.
            await editor.edit(
                _result_text(
                    f"{sym.STATE_FAILED} The summary could not be delivered to "
                    f"this panel ({kind}). Nothing was sent anywhere else."
                ),
                _result_buttons(),
            )
    finally:
        finish_panel_operation(panel_chat_id, panel_msg_id, generation)


async def _validated_chat(client: Any) -> str:
    """Revalidate the selection against the CURRENT entity before any AI work.

    This runs on every manual run, so an old panel callback or a peer whose type
    changed (for example a basic group Telegram migrated to a supergroup, or a
    new selection) can never be summarized under a stale policy. Returns the
    deterministic refusal text, or an empty string when the request is allowed.
    """
    if not _STATE.chat_id:
        return "Select a chat first."
    chats, error = await _list_chats(client)
    if error:
        return error
    if not any(chat.peer_id == _STATE.chat_id for chat in chats):
        return "The selected chat is no longer accessible. Select it again."
    try:
        peer_type = await history_service.classify_chat(client, _STATE.chat_id)
    except history_service.HistoryError as exc:
        _STATE.peer_type = None
        return str(exc)
    if peer_type is PeerType.UNKNOWN:
        _STATE.peer_type = None
        return history_policy.UNKNOWN_REFUSAL
    _STATE.peer_type = peer_type
    refusal = history_policy.validate_count(peer_type, _STATE.count)
    if refusal is None:
        refusal = history_policy.validate_choice(peer_type, _STATE.count)
    return refusal or ""


async def _run_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    client = get_self_client()
    problem = await _validated_chat(client)
    if problem:
        return _panel_view(f"{sym.STATE_FAILED} {problem}")
    manager = _manager()
    if manager is None:
        return _panel_view(f"{sym.STATE_FAILED} The AI engine is not running.")
    panel_msg_id = int(getattr(event, "message_id", 0) or 0)
    generation = begin_panel_operation(chat_id, panel_msg_id)
    snapshot = _State(
        chat_id=_STATE.chat_id,
        chat_name=_STATE.chat_name,
        peer_type=_STATE.peer_type,
        count=_STATE.count,
        focus=_STATE.focus,
        language=_STATE.language,
        cited=_STATE.cited,
        ttl_days=_STATE.ttl_days,
    )
    try:
        guarded_create_task(
            _run_summary(
                client,
                manager,
                chat_id=snapshot.chat_id,
                chat_name=snapshot.chat_name,
                count=snapshot.count,
                focus=snapshot.focus,
                language=snapshot.language,
                cited=snapshot.cited,
                ttl_days=snapshot.ttl_days,
                peer_type=snapshot.peer_type,
                panel_chat_id=chat_id,
                panel_msg_id=panel_msg_id,
                inline_id=inline_message_id_from_event(event),
                generation=generation,
            ),
            name="history:summarize",
        )
    except Exception as exc:  # noqa: BLE001 — launching is the only thing left
        finish_panel_operation(chat_id, panel_msg_id, generation)
        logger.warning("HISTORY_LAUNCH_FAILED error=%s", type(exc).__name__)
        return _panel_view(f"{sym.STATE_FAILED} Could not start the summary.")
    # The decision was captured in the snapshot above; do not silently carry an
    # opt-in citation mode into a later, separate request.
    _STATE.cited = False
    return None


async def _language_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Cycle the request-level summary language; the panel is not trusted."""
    _STATE.language = _next_language()
    return _panel_view(f"Summary language set to {_language_text()}.")


async def _citations_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Toggle Cited Summary for THIS request; it is never persisted per source."""
    _STATE.cited = not _STATE.cited
    return _panel_view(
        "Cited Summary is ON for the next run; ordinary summaries remain plain."
        if _STATE.cited else
        "Cited Summary is OFF; the next run uses the ordinary plain summary."
    )


def _ttl_choices() -> tuple[int, ...]:
    return (1, 3, 7, 14, 30)


async def _ttl_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Cycle the creation-time TTL; no run TTL is ever extended later."""
    choices = _ttl_choices()
    try:
        index = choices.index(int(_STATE.ttl_days))
    except (TypeError, ValueError):
        index = choices.index(evidence_constants.DEFAULT_TTL_DAYS)
    _STATE.ttl_days = choices[(index + 1) % len(choices)]
    return _panel_view(
        f"New active runs will use a {_STATE.ttl_days}-day TTL. "
        "An existing run's TTL is immutable."
    )


async def _ttl_input_handler(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id, inline_id=None,
):
    try:
        value = int(str(text or "").strip())
    except (TypeError, ValueError):
        value = 0
    if value < evidence_constants.MIN_TTL_DAYS or value > evidence_constants.MAX_TTL_DAYS:
        notice = (
            f"{sym.STATE_FAILED} TTL must be between "
            f"{evidence_constants.MIN_TTL_DAYS} and {evidence_constants.MAX_TTL_DAYS} days. "
            f"Still: {_STATE.ttl_days} days."
        )
    else:
        _STATE.ttl_days = value
        notice = f"New active runs will use a {value}-day TTL."
    client = get_self_client()
    editor = _editor(inline_chat_id or chat_id, inline_msg_id or msg_id, inline_id)
    await _paint(editor, _panel_body(notice), _panel_buttons())
    if client is not None and msg_id:
        try:
            await client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


def _normalize_focus(value: Any) -> str | None:
    text = " ".join(str(value or "").split())
    if len(text) > history_ai_service.MAX_INSTRUCTION_CHARS:
        return None
    return text


async def _focus_input_handler(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id, inline_id=None,
):
    value = _normalize_focus(text)
    if value is None:
        notice = (
            f"{sym.STATE_FAILED} Focus instructions must be "
            f"{history_ai_service.MAX_INSTRUCTION_CHARS} characters or fewer. "
            f"Still: {_STATE.focus or 'none'}."
        )
    else:
        _STATE.focus = value
        notice = "Focus: " + (value or "cleared")
    client = get_self_client()
    editor = _editor(inline_chat_id or chat_id, inline_msg_id or msg_id, inline_id)
    await _paint(editor, _panel_body(notice), _panel_buttons())
    if client is not None and msg_id:
        try:
            await client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


def _link_error_text(exc: save_service.LinkResolutionError) -> str:
    return save_service._link_failure_text(exc)


async def _resolve_link(
    client: Any, target: save_service.LinkTarget,
) -> tuple[Any | None, str]:
    try:
        message = await asyncio.wait_for(
            save_service._fetch_linked_message(client, target),
            timeout=LINK_RESOLVE_TIMEOUT_S,
        )
    except asyncio.CancelledError:
        raise
    except save_service.LinkResolutionError as exc:
        return None, _link_error_text(exc)
    except asyncio.TimeoutError:
        return None, f"{sym.STATE_FAILED} Resolving the link timed out."
    except Exception as exc:  # noqa: BLE001 — an honest resolution failure
        logger.warning("HISTORY_LINK_RESOLVE_FAILED error=%s", type(exc).__name__)
        return None, f"{sym.STATE_FAILED} Could not resolve that link ({type(exc).__name__})."
    return message, ""


async def _run_link(
    client: Any,
    manager: Any,
    target: save_service.LinkTarget,
    *,
    count: int,
    focus: str,
    panel_chat_id: int,
    panel_msg_id: int,
    inline_id: Any,
    generation: int,
    cited: bool = False,
    ttl_days: int = evidence_constants.DEFAULT_TTL_DAYS,
    peer_type: Any = None,
) -> None:
    editor = _editor(panel_chat_id, panel_msg_id, inline_id, generation)
    try:
        await _paint(editor, "Resolving the message link…", _progress_buttons())
        message, error = await _resolve_link(client, target)
        if message is None:
            await _paint(editor, error, _result_buttons())
            return

        actual_id = int(getattr(message, "id", 0) or 0)
        actual_chat = int(getattr(message, "chat_id", 0) or 0)
        if actual_id != target.message_id:
            await _paint(
                editor,
                f"{sym.STATE_FAILED} The link did not resolve to the requested message.",
                _result_buttons(),
            )
            return
        if target.chat_id and actual_chat != target.chat_id:
            await _paint(
                editor,
                f"{sym.STATE_FAILED} The link did not resolve to the requested chat.",
                _result_buttons(),
            )
            return
        if not actual_chat:
            await _paint(
                editor,
                f"{sym.STATE_FAILED} The linked message has no readable chat.",
                _result_buttons(),
            )
            return

        chat_name = _entity_name(getattr(message, "chat", None))
        if chat_name == "Unnamed chat" and target.username:
            chat_name = _short("@" + target.username.lstrip("@"))
        # The linked message's OWN peer is classified from the entity Telegram
        # returned with it; when that entity is absent it is resolved through the
        # same boundary. A count the linked peer does not permit is refused
        # BEFORE a summary is painted or any AI work starts.
        peer_type = classify_entity(getattr(message, "chat", None))
        if peer_type is PeerType.UNKNOWN:
            try:
                peer_type = await history_service.classify_chat(client, actual_chat)
            except history_service.HistoryError as exc:
                await _paint(editor, f"{sym.STATE_FAILED} {exc}", _result_buttons())
                return
        refusal = history_policy.validate_count(peer_type, count)
        if refusal is None:
            refusal = history_policy.validate_choice(peer_type, count)
        if refusal is not None:
            await _paint(editor, f"{sym.STATE_FAILED} {refusal}", _result_buttons())
            return
        # The history API's upper bound is EXCLUSIVE: linked_id + 1 includes the
        # linked message itself and excludes everything newer than it.
        await _run_summary(
            client,
            manager,
            chat_id=actual_chat,
            chat_name=chat_name,
            count=count,
            focus=focus,
            panel_chat_id=panel_chat_id,
            panel_msg_id=panel_msg_id,
            inline_id=inline_id,
            generation=generation,
            current_message_id=target.message_id + 1,
            ending_at=target.message_id,
            cited=cited,
            ttl_days=ttl_days,
        )
    finally:
        finish_panel_operation(panel_chat_id, panel_msg_id, generation)


async def _link_input_handler(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id, inline_id=None,
):
    target = save_service.parse_link_target(text)
    client = get_self_client()
    panel_chat_id = inline_chat_id or chat_id
    panel_msg_id = inline_msg_id or msg_id
    if target.error:
        editor = _editor(panel_chat_id, panel_msg_id, inline_id)
        await _paint(
            editor,
            f"{sym.STATE_FAILED} {target.error}.",
            _panel_buttons(),
        )
    else:
        manager = _manager()
        if client is None:
            editor = _editor(panel_chat_id, panel_msg_id, inline_id)
            await _paint(
                editor,
                f"{sym.STATE_FAILED} Telegram is not connected right now.",
                _panel_buttons(),
            )
        elif manager is None:
            editor = _editor(panel_chat_id, panel_msg_id, inline_id)
            await _paint(
                editor,
                f"{sym.STATE_FAILED} The AI engine is not running.",
                _panel_buttons(),
            )
        else:
            generation = begin_panel_operation(panel_chat_id, panel_msg_id)
            try:
                guarded_create_task(
                    _run_link(
                        client,
                        manager,
                        target,
                        count=_STATE.count,
                        focus=_STATE.focus,
                        panel_chat_id=panel_chat_id,
                        panel_msg_id=panel_msg_id,
                        inline_id=inline_id,
                        generation=generation,
                        cited=_STATE.cited,
                        ttl_days=_STATE.ttl_days,
                    ),
                    name="history:link-summarize",
                )
            except Exception as exc:  # noqa: BLE001
                finish_panel_operation(panel_chat_id, panel_msg_id, generation)
                logger.warning("HISTORY_LINK_LAUNCH_FAILED error=%s", type(exc).__name__)
        # The link run captured the toggle above; consent is never carried into
        # a later request, exactly like the main Run action.
        _STATE.cited = False
    if client is not None and msg_id:
        try:
            await client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


# ── Summary Archive ─────────────────────────────────────────────────────────
#
# A READ-ONLY window onto the durable ``history_schedules`` rows: ONE cumulative
# checkpoint per chat, owned by a Scheduled History task. It is not a per-run
# archive, it never re-summarizes anything, and it never sends a message.


def _archive_store():
    """Return ``(repository, "")`` or ``(None, honest reason)``.

    Scheduled History is durable-only: when the store cannot be confirmed, the
    archive says so instead of presenting process memory as durable state.
    """
    from backend.ai.database.manager import get_repository_manager

    manager = get_repository_manager()
    repository = getattr(manager, "task", None)
    if not (
        getattr(manager, "supabase_available", False)
        and getattr(repository, "supports_durable_history", False)
    ):
        return None, (
            f"{sym.STATE_FAILED} Durable History storage is unavailable; "
            "no stored summary can be shown."
        )
    return repository, ""


def _archive_page_index(extra: str) -> int | None:
    raw = str(extra or "")
    if not raw:
        return 0
    if not raw.startswith("page:"):
        return None
    try:
        page = int(raw.split(":", 1)[1])
    except (TypeError, ValueError):
        return None
    return page if page >= 0 else None


def _archive_item_target(extra: str) -> tuple[int, int] | None:
    parts = str(extra or "").split(":")
    if not parts or not parts[0]:
        return None
    try:
        peer_id = int(parts[0])
    except (TypeError, ValueError):
        return None
    if peer_id == 0:
        return None
    page = 0
    if len(parts) > 1:
        try:
            page = int(parts[1])
        except (TypeError, ValueError):
            return None
        if page < 0:
            return None
    return peer_id, page


def _archive_time(value) -> str:
    if value is None:
        return "never"
    try:
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except (AttributeError, TypeError, ValueError, OSError):
        return "unknown"


def _summary_page_bounds(text: str) -> list[int]:
    """Contiguous page boundaries over the STORED summary.

    Computed from the text alone (no cached pages), so the same stored text
    always yields the same pages and no character is lost between two pages.
    """
    bounds = [0]
    length = len(text)
    while bounds[-1] < length:
        start = bounds[-1]
        end = min(start + ARCHIVE_SUMMARY_CHARS, length)
        if end < length:
            floor = start + ARCHIVE_SUMMARY_CHARS // 2
            cut = max(text.rfind("\n", floor, end), text.rfind(" ", floor, end))
            if cut > start:
                end = cut
        bounds.append(end)
    return bounds


def _summary_page(text: str, page: int) -> tuple[str, int, int] | None:
    bounds = _summary_page_bounds(text)
    if page >= len(bounds):
        return None
    start = bounds[page]
    end = bounds[page + 1] if page + 1 < len(bounds) else len(text)
    return text[start:end], page, len(bounds)


async def _archive_label(repository, record) -> str:
    """The owning task's own bounded label, else a label that claims nothing."""
    fallback = f"Chat {record.peer_id}"
    try:
        task = await repository.get_task(_OWNER_ID, record.task_id)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a label is never worth failing the read
        return fallback
    if task is None or getattr(task, "owner_id", _OWNER_ID) != _OWNER_ID:
        return fallback
    if getattr(task, "fallback_backend", ""):
        # A degraded task read is process memory, not durable metadata.
        return fallback
    return str(getattr(task, "label", "") or "").strip() or fallback


async def _archive_panel(event, extra: str) -> tuple[str, str, list] | None:
    return await _archive_list_view(extra)


async def _archive_list_view(extra: str) -> tuple[str, str, list]:
    page = _archive_page_index(extra)
    if page is None:
        return ARCHIVE_TITLE, (
            f"{sym.STATE_FAILED} That archive page is not valid. "
            "Open the Summary Archive again."
        ), []
    if _OWNER_ID <= 0:
        return ARCHIVE_TITLE, f"{sym.STATE_FAILED} The owner id is unavailable.", []
    repository, unavailable = _archive_store()
    if repository is None:
        return ARCHIVE_TITLE, unavailable, []
    try:
        rows = await repository.list_history_schedules(
            _OWNER_ID,
            limit=ARCHIVE_PAGE_SIZE + 1,
            offset=page * ARCHIVE_PAGE_SIZE,
        )
    except asyncio.CancelledError:
        raise
    except HistoryStorageUnavailable:
        return ARCHIVE_TITLE, (
            f"{sym.STATE_FAILED} Durable History storage is unavailable; "
            "no stored summary can be shown."
        ), []
    except Exception as exc:  # noqa: BLE001 - never show a guess as data
        logger.warning("HISTORY_ARCHIVE_LIST_FAILED error=%s", type(exc).__name__)
        return ARCHIVE_TITLE, (
            f"{sym.STATE_FAILED} The archive could not be read "
            f"({type(exc).__name__}). Nothing is being shown from memory."
        ), []

    if not rows:
        if page > 0:
            return ARCHIVE_TITLE, (
                f"{sym.STATE_WARNING} That archive page no longer exists. "
                "The stored checkpoints may have changed; open the archive again."
            ), []
        return ARCHIVE_TITLE, (
            "No Scheduled History checkpoints exist yet. Create one in "
            "Scheduled History to start a cumulative summary for a chat."
        ), []

    builder = InlinePanelBuilder()
    visible = rows[:ARCHIVE_PAGE_SIZE]
    committed = 0
    for record in visible:
        label = await _archive_label(repository, record)
        has_summary = bool((record.summary or "").strip())
        committed += 1 if has_summary else 0
        marker = f"r{record.revision}" if has_summary else "no summary yet"
        builder.add_row(
            f"{_short(label, 32)} · {marker}",
            f"panel:{ARCHIVE_ITEM_PANEL_ID}:{record.peer_id}",
        )
    if page > 0:
        builder.add_row(
            sym.label(sym.OP_PREV, "Previous"),
            f"panel:{ARCHIVE_PANEL_ID}:page:{page - 1}",
        )
    if len(rows) > ARCHIVE_PAGE_SIZE:
        builder.add_row(
            sym.label(sym.OP_NEXT, "Next"),
            f"panel:{ARCHIVE_PANEL_ID}:page:{page + 1}",
        )

    body = (
        "The latest cumulative Scheduled History checkpoint for each chat. "
        "This is one durable record per chat, not a per-run archive.\n\n"
        f"Page {page + 1} · {len(visible)} checkpoint(s) on this page."
    )
    if committed == 0:
        body += " None of these checkpoints has committed a summary yet."
    return ARCHIVE_TITLE, body, builder.build()


async def _archive_item_panel(event, extra: str) -> tuple[str, str, list] | None:
    return await _archive_item_view(extra)


async def _archive_item_view(extra: str) -> tuple[str, str, list]:
    target = _archive_item_target(extra)
    if target is None:
        return ARCHIVE_TITLE, (
            f"{sym.STATE_FAILED} That archive item is not valid. "
            "Open the Summary Archive again."
        ), []
    peer_id, page = target
    if _OWNER_ID <= 0:
        return ARCHIVE_TITLE, f"{sym.STATE_FAILED} The owner id is unavailable.", []
    repository, unavailable = _archive_store()
    if repository is None:
        return ARCHIVE_TITLE, unavailable, []
    try:
        record = await repository.get_history_schedule_by_peer(_OWNER_ID, peer_id)
    except asyncio.CancelledError:
        raise
    except HistoryStorageUnavailable:
        return ARCHIVE_TITLE, (
            f"{sym.STATE_FAILED} Durable History storage is unavailable; "
            "no stored summary can be shown."
        ), []
    except Exception as exc:  # noqa: BLE001 - never show a guess as data
        logger.warning("HISTORY_ARCHIVE_ITEM_FAILED error=%s", type(exc).__name__)
        return ARCHIVE_TITLE, (
            f"{sym.STATE_FAILED} This checkpoint could not be read "
            f"({type(exc).__name__}). Nothing is being shown from memory."
        ), []

    if record is None or record.status == "deleted":
        return ARCHIVE_TITLE, (
            f"{sym.STATE_FAILED} That checkpoint no longer exists. "
            "It may have been removed with its Scheduled History task."
        ), []

    label = await _archive_label(repository, record)
    summary = record.summary or ""
    if not summary.strip():
        return ARCHIVE_TITLE, "\n".join([
            f"Chat: {label}",
            f"Peer: {record.peer_id} · Task: #{record.task_id}",
            f"Revision: {record.revision} · Status: {record.status}",
            f"Last committed: {_archive_time(record.last_committed_at)}",
            "",
            "No summary has been committed yet for this chat. A scheduled run "
            "commits one only after it scans new messages.",
        ]), []

    rendered = _summary_page(summary, page)
    if rendered is None:
        builder = InlinePanelBuilder()
        builder.add_row(
            sym.label(sym.OP_BACK, "Show from the beginning"),
            f"panel:{ARCHIVE_ITEM_PANEL_ID}:{record.peer_id}",
        )
        return ARCHIVE_TITLE, (
            f"{sym.STATE_WARNING} That summary page is no longer available. "
            "The stored summary may have changed; open it from the beginning."
        ), builder.build()

    chunk, index, total = rendered
    lines = [
        f"Chat: {label}",
        f"Peer: {record.peer_id} · Task: #{record.task_id}",
        f"Revision: {record.revision} · Status: {record.status}",
        f"Scanned: {record.scanned_cursor} · Summarized: {record.summarized_cursor}",
        f"Last committed: {_archive_time(record.last_committed_at)}",
    ]
    if (record.last_error or "").strip():
        lines.append(f"Last error: {_short(record.last_error, 160)}")
    lines.append("")
    if total > 1:
        lines.extend([f"Summary page {index + 1} of {total}", ""])
    lines.append(chunk)

    builder = InlinePanelBuilder()
    if index > 0:
        builder.add_row(
            sym.label(sym.OP_PREV, "Previous"),
            f"panel:{ARCHIVE_ITEM_PANEL_ID}:{record.peer_id}:{index - 1}",
        )
    if index + 1 < total:
        builder.add_row(
            sym.label(sym.OP_NEXT, "Next"),
            f"panel:{ARCHIVE_ITEM_PANEL_ID}:{record.peer_id}:{index + 1}",
        )
    return ARCHIVE_TITLE, "\n".join(lines), builder.build()


async def _inline_builder(event, extra: str) -> list:
    result = await _panel_handler(event, extra)
    title, body, buttons = result if result is not None else (TITLE, "", [])
    return [render(title, body, buttons)]


def register(client=None, owner_id: int = 0, tz_str: str = "UTC") -> None:
    """Register the History & Intelligence panel. No listener is added."""
    global _OWNER_ID, _DEFAULT_TZ, _SCHEDULE
    _OWNER_ID = int(owner_id or 0)
    try:
        from zoneinfo import ZoneInfo

        _DEFAULT_TZ = str(tz_str).strip() if tz_str and str(tz_str).strip() else "UTC"
        ZoneInfo(_DEFAULT_TZ)
    except Exception:  # noqa: BLE001 - a bad configured zone falls back safely
        _DEFAULT_TZ = "UTC"
    _SCHEDULE = _ScheduleState()
    register_panel(PANEL_ID, _panel_handler, parent="menu", title=TITLE)
    register_panel(
        SCHEDULE_PANEL_ID, _schedule_panel, parent=PANEL_ID, title=SCHEDULE_TITLE,
    )
    register_panel(
        ARCHIVE_PANEL_ID, _archive_panel, parent=PANEL_ID, title=ARCHIVE_TITLE,
    )
    register_panel(
        ARCHIVE_ITEM_PANEL_ID, _archive_item_panel, parent=ARCHIVE_PANEL_ID,
        title=ARCHIVE_TITLE,
    )
    register_inline_builder(PANEL_ID, _inline_builder)
    register_action("history_count", _count_action)
    register_action("history_language", _language_action)
    register_action("history_citations", _citations_action)
    register_action("history_ttl", _ttl_action)
    register_action("history_run", _run_action)
    register_action("history_page", _page_action)
    register_action("history_schedule", _schedule_action)
    register_input(
        PANEL_ID,
        "focus",
        {
            "handler": _focus_input_handler,
            "prompt": (
                "**Focus Instruction**\n\n"
                f"Optional. Up to {history_ai_service.MAX_INSTRUCTION_CHARS} characters. "
                "Send an empty message to clear.\n\n_Reply below._"
            ),
            "back": f"panel:{PANEL_ID}",
        },
    )
    register_input(
        PANEL_ID,
        "ttl",
        {
            "handler": _ttl_input_handler,
            "prompt": (
                "**Active-run TTL**\n\n"
                f"Send a whole number of days from {evidence_constants.MIN_TTL_DAYS} "
                f"to {evidence_constants.MAX_TTL_DAYS}. The default is "
                f"{evidence_constants.DEFAULT_TTL_DAYS}. TTL applies to new runs "
                "only and cannot be extended.\n\n_Reply below._"
            ),
            "back": f"panel:{PANEL_ID}",
        },
    )
    register_input(
        PANEL_ID,
        "link",
        {
            "handler": _link_input_handler,
            "prompt": (
                "**Summarize Message Link**\n\n"
                "Send a Telegram message link:\n"
                "https://t.me/<username>/<id>\n"
                "https://t.me/c/<chat>/<id>\n"
                "tg://openmessage?user_id=<id>&message_id=<id>\n\n_Reply below._"
            ),
            "back": f"panel:{PANEL_ID}",
        },
    )
