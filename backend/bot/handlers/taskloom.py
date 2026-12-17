"""
Taskloom — Telegram-native Task management interface (AI section).

A dedicated visual surface over the EXISTING durable task system:

    Taskloom panels (this file, Glass UI only)
      -> TaskManagementService      (backend/ai/task_management.py)
        -> TaskRepository           (owner-scoped, CAS transitions)
          -> durable ai_tasks / ai_task_occurrences

The UI never touches the database or Telegram directly: every read goes
through TaskManagementService (list/inspect), every mutation goes through
the service's CAS-guarded operations (pause/resume/complete) and its real
deletion (delete removes the durable task row). No second scheduler, no
second executor, no persistence layer.

Entry point: the AI panel button "Taskloom" -> panel:taskloom.

The "＋ New task" wizard is a CREATION UX over the SAME boundary: structured
choices are mapped to the same TaskCandidate the natural-language path
produces (``backend.ai.task_wizard``) and persisted through the SAME
TaskCreationService -> TaskRepository. No second scheduler, executor, or
persistence path.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from backend.helper import (
    InlinePanelBuilder,
    register_action,
    register_input,
    register_panel,
    register_inline_builder,
    render,
)
from backend.helper.font_style import FONT_KEYS
from backend.ai import task_wizard
from backend.ai.task_wizard import (
    ACTION_DEFINITIONS,
    ACTION_ORDER,
    AI_MODE,
    LANGUAGE_NAMES,
    SCHEDULE_BUTTONS,
    STATIC_MODE,
    STEP_ACTION,
    STEP_CONTENT,
    STEP_DETAILS,
    STEP_EDIT,
    STEP_MODEL,
    STEP_MODEL_FB_NAME,
    STEP_MODEL_FB_PROVIDER,
    STEP_MODEL_NAME,
    STEP_MODEL_PROVIDER,
    STEP_REVIEW,
    STEP_SCHEDULE,
    WEEKDAYS,
    TaskDraft,
    TaskWizardError,
)
from backend.helper.styles import DANGER
from backend.helper import selection_state
from backend.helper import symbols as sym

logger = logging.getLogger(__name__)

_MAX_LIST_ROWS = 4
_MAX_INSPECT_OCC = 8

# Taskloom's selection is isolated from Stash's in the SAME bounded store.
_TASK_SELECTION_SCOPE = "taskloom"
_TASK_BULK_ACTIONS = ("pause", "resume", "complete", "delete")
_TERMINAL_TASK_STATUSES = frozenset({"completed", "deleted", "expired"})

# In-progress wizard drafts, keyed by owner. Per-owner UI state only — the
# draft carries no execution authority and is persisted nowhere until the
# owner confirms the review, at which point it becomes the SAME task
# candidate contract the natural-language path produces.
_drafts: dict[int, TaskDraft] = {}
_DEFAULT_TZ = "UTC"

# Complete per-provider catalogs discovered for the Taskloom selector. This
# is process-local UI state only: the durable choice is the task definition's
# model_routing, never this snapshot. A successful discovery is reused for a
# short time; a failure is retried sooner, and Refresh always forces a new
# provider request.
_MODEL_CATALOGS: dict[str, dict] = {}
_MODEL_CATALOG_TTL_S = 300.0
_MODEL_CATALOG_RETRY_S = 30.0

#: Set by ``register`` from trusted runtime configuration; used only to render
#: the owner's global content language in review/editor lines.
_OWNER_ID = 0
_WIZARD_PANEL = "taskloom_new"

_STATUS_ICON = {k: v.glyph for k, v in sym.TASK_STATE_SYMBOLS.items()}
_SCHEDULE_ICON = {k: v.glyph for k, v in sym.SCHEDULE_SYMBOLS.items()}


def _service(owner_id: int):
    from backend.ai.task_management import TaskManagementService
    from backend.ai.database.manager import get_repository_manager
    return TaskManagementService(get_repository_manager().task, owner_id)


def _fmt_dt(value) -> str:
    if value is None:
        return "—"
    from datetime import timezone
    from zoneinfo import ZoneInfo

    if getattr(value, "tzinfo", None) is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZoneInfo("Asia/Tehran")).strftime("%m-%d %H:%M")


def _task_title(task, limit: int = 38) -> str:
    label = " ".join(str(task.label or "").split())
    return label[:limit] + ("…" if len(label) > limit else "")


def _task_row(task) -> tuple[str, str]:
    return f"Task {task.id}: {_task_title(task)}", f"panel:taskloom_task:{task.id}"


def _task_selection_label(task) -> str:
    """Presentation only. The callback and selection use the task id."""
    return f"Task {task.id}: {_task_title(task)}"


def _is_todo(task) -> bool:
    from backend.ai.database.task_repository import is_todo_schedule_type

    return is_todo_schedule_type(task.schedule_type)


def _task_icon(task) -> str:
    return _STATUS_ICON.get(task.status, sym.STATE_FAILED)


def _parse_task_toggle_extra(extra: str) -> tuple[int, int] | None:
    parts = (extra or "").split(":")
    if len(parts) != 2:
        return None
    try:
        task_id, version = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if task_id <= 0 or version <= 0:
        return None
    return task_id, version


def _selection_page(extra: str) -> int:
    tail = (extra or "").rsplit("page:", 1)[-1]
    return max(1, int(tail)) if tail.isdigit() else 1


def _selected_task_ids(owner_id: int) -> set[str]:
    return {
        selection_state.normalize_code(code)
        for code, _label, _version in selection_state.entries(
            owner_id, _TASK_SELECTION_SCOPE
        )
    }


def _nav(builder: InlinePanelBuilder) -> None:
    builder.add_buttons(
        (sym.label(sym.OP_BACK, "Back"), "panel:_nav:back"),
        (sym.label(sym.OP_HOME, "Home"), "panel:_nav:home"),
    )


def _wizard_footer(builder: InlinePanelBuilder, *, editing: bool = False) -> None:
    """Wizard-only navigation footer (never a panel-stack Back).

    The wizard owns its navigation: "← Back" is always the wizard's own
    PREVIOUS STEP (a deterministic draft step rendered by the step branches),
    and "Close" closes the panel. No ``panel:_nav:back`` is emitted anywhere in
    the wizard, so the shared panel finalizer can never inject a stack-popping
    Back that jumps out of the editor.

    Cancel differs by mode: while EDITING it DISCARDS the draft and returns to
    the edited task's detail view (an action, so the draft is really cleared and
    can never resurface as a later "＋ New task" form); while creating it returns
    to the Taskloom list. Back never cancels and never discards the draft.
    """
    if editing:
        builder.add_row(sym.label(sym.OP_CLOSE, "Discard changes"), "action:taskloom_wizard:cancel", DANGER)
    else:
        builder.add_row(sym.label(sym.OP_CLOSE, "Cancel"), "panel:taskloom", DANGER)
    builder.add_row(sym.label(sym.OP_CLOSE, "Close"), "panel:_nav:close")


def _summary_line(counts) -> str:
    active = counts.get("active", 0)
    paused = counts.get("paused", 0)
    done = counts.get("completed", 0) + counts.get("failed", 0) + counts.get("expired", 0)
    return (
        f"{sym.STATE_ACTIVE} {active} active {sym.SEPARATOR} "
        f"{sym.STATE_PAUSED} {paused} paused {sym.SEPARATOR} "
        f"{sym.STATE_COMPLETED} {done} closed"
    )


def _add_selection_bulk_rows(builder: InlinePanelBuilder, owner_id: int, tasks) -> None:
    """Only offer actions that the CURRENT selected task set can accept.

    Availability is derived from an authoritative snapshot, but the values
    here are presentation only: every action re-reads each selected task and
    uses its CAS version before mutating anything.
    """
    selected_ids = _selected_task_ids(owner_id)
    chosen = [task for task in tasks if selection_state.normalize_code(task.id) in selected_ids]
    if not chosen:
        return
    if any(task.status == "active" and not _is_todo(task) for task in chosen):
        builder.add_row(sym.label(sym.OP_PAUSE, "Pause selected"), "action:taskloom_bulk:pause")
    if any(task.status == "paused" and not _is_todo(task) for task in chosen):
        builder.add_row(sym.label(sym.OP_RESUME, "Resume selected"), "action:taskloom_bulk:resume")
    if any(task.status in ("active", "paused") for task in chosen):
        builder.add_row(sym.label(sym.OP_SAVE, "Complete selected"), "action:taskloom_bulk:complete")
    builder.add_row(sym.label(sym.OP_DELETE, "Delete selected"), "action:taskloom_bulk:delete")


async def _render_taskloom_selection(
    owner_id: int, page: int | None = None, notice: str = ""
) -> tuple[str, str, list]:
    """The Taskloom multi-select view over the SAME authoritative task read."""
    page = selection_state.set_page(
        owner_id,
        page if page is not None else selection_state.current_page(
            owner_id, _TASK_SELECTION_SCOPE
        ),
        _TASK_SELECTION_SCOPE,
    )
    service = _service(owner_id)
    snapshot = await service.snapshot()
    tasks = snapshot.tasks
    counts = snapshot.counts()
    page_count = max(1, (len(tasks) + _MAX_LIST_ROWS - 1) // _MAX_LIST_ROWS)
    page = min(page, page_count)
    selection_state.set_page(owner_id, page, _TASK_SELECTION_SCOPE)
    visible = tasks[(page - 1) * _MAX_LIST_ROWS:page * _MAX_LIST_ROWS]
    chosen = selection_state.count(owner_id, _TASK_SELECTION_SCOPE)

    lines = [
        f"{sym.PANEL_HEADING} **Taskloom**",
        _summary_line(counts),
        "",
        f"_{len(tasks)} tasks {sym.SEPARATOR} page {page}/{page_count} {sym.SEPARATOR} "
        f"{chosen} selected_",
    ]
    if notice:
        lines += ["", notice]
    if not tasks:
        lines += ["", "_No tasks yet._"]
        if snapshot.fallback_active:
            from backend.ai.task_management_interface import fallback_note

            lines += ["", fallback_note(snapshot.fallback_reason)]
    else:
        lines += [
            "",
            f"_{sym.SELECT_EMPTY} tap a task to select it {sym.SEPARATOR} "
            f"{sym.SELECT_MARKED} selected_",
        ]

    builder = InlinePanelBuilder()
    for task in visible:
        mark = (
            sym.SELECT_MARKED
            if selection_state.is_selected(
                owner_id, str(task.id), _TASK_SELECTION_SCOPE
            )
            else sym.SELECT_EMPTY
        )
        builder.add_row(
            f"{mark} {_task_icon(task)} {_task_selection_label(task)}",
            f"action:taskloom_toggle:{task.id}:{task.version}",
        )

    _add_selection_bulk_rows(builder, owner_id, tasks)
    if chosen:
        builder.add_row(
            sym.label(sym.OP_CLOSE, "Clear selection"), "panel:taskloom:select:cancel"
        )

    if page_count > 1:
        page_row = []
        if page > 1:
            page_row.append(
                (sym.label(sym.OP_PREV, "Prev"), f"panel:taskloom:select:page:{page - 1}")
            )
        page_row.append(
            (f"{page}/{page_count}", "panel:taskloom:select:back")
        )
        if page < page_count:
            page_row.append(
                (f"Next {sym.OP_NEXT}", f"panel:taskloom:select:page:{page + 1}")
            )
        builder.add_buttons(*page_row)
    if snapshot.fallback_active and tasks:
        from backend.ai.task_management_interface import fallback_note

        lines += ["", fallback_note(snapshot.fallback_reason)]
    _nav(builder)
    return "Taskloom", "\n".join(lines), builder.build()


def _taskloom_delete_review(owner_id: int) -> tuple[str, str, list]:
    """Dedicated destructive confirmation: exact operation, scope and count."""
    entries = selection_state.entries(owner_id, _TASK_SELECTION_SCOPE)
    builder = InlinePanelBuilder()
    if not entries:
        builder.add_row(sym.label(sym.OP_BACK, "Back to selection"), "panel:taskloom:select:back")
        return (
            "Delete Tasks",
            f"{sym.STATE_WARNING} No tasks are selected — select at least one first.",
            builder.build(),
        )
    noun = "task" if len(entries) == 1 else "tasks"
    lines = [f"_{len(entries)} selected {noun}_", ""]
    for _code, label, _version in entries:
        lines.append(f"{sym.SELECT_MARKED} {label}")
    lines += [
        "",
        f"{sym.STATE_WARNING} This permanently deletes the selected {noun}, "
        "their schedule and their occurrence history. This cannot be undone.",
        "",
        "_Every target is re-read and version-checked before deletion._",
    ]
    builder.add_row(
        sym.label(sym.OP_DELETE, f"Delete {len(entries)} {noun}"),
        "action:taskloom_bulk_delete:confirm",
        DANGER,
    )
    builder.add_row(sym.label(sym.OP_BACK, "Cancel"), "panel:taskloom:select:back")
    return "Delete Tasks", "\n".join(lines), builder.build()


def _task_bulk_result(
    action: str, outcomes: list[tuple[str, bool, str]]
) -> tuple[str, str, list]:
    title = f"{action.title()} Selected"
    total = len(outcomes)
    succeeded = sum(1 for _label, ok, _message in outcomes if ok)
    past = {
        "pause": "Paused",
        "resume": "Resumed",
        "complete": "Completed",
        "delete": "Deleted",
    }.get(action, action.title())
    icon = sym.OP_SAVE if succeeded == total and total else sym.STATE_FAILED
    lines = [f"{icon} {past} {succeeded} of {total} selected tasks."]
    for label, ok, message in outcomes:
        mark = sym.STATE_COMPLETED if ok else sym.STATE_FAILED
        lines.append(f"{mark} {label} — {message}")
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_BACK, "Back to tasks"), "panel:taskloom")
    builder.add_row(sym.label(sym.ICON_SELECT, "Select tasks"), "panel:taskloom:select")
    return title, "\n".join(lines), builder.build()


async def _taskloom_apply_bulk(
    owner_id: int, action: str
) -> tuple[str, str, list]:
    """Apply one bulk action through the existing owner-scoped CAS service.

    Every target is re-read by id and checked against the version rendered
    when it was selected. A missing, foreign, changed or status-inapplicable
    target is refused individually; valid targets are still processed, and
    the result reports exactly what happened to each item.
    """
    entries = selection_state.entries(owner_id, _TASK_SELECTION_SCOPE)
    if not entries:
        builder = InlinePanelBuilder()
        builder.add_row(sym.label(sym.OP_BACK, "Back to tasks"), "panel:taskloom")
        return (
            f"{action.title()} Selected",
            f"{sym.STATE_WARNING} No tasks are selected — nothing was changed.",
            builder.build(),
        )

    service = _service(owner_id)
    outcomes: list[tuple[str, bool, str]] = []
    for code, label, selected_version in entries:
        try:
            task_id = int(code)
        except (TypeError, ValueError):
            outcomes.append((label, False, "invalid task id; not applied"))
            continue
        try:
            view = await service.inspect(task_id, occurrence_limit=0)
            if view is None:
                outcomes.append((label, False, "not found for this owner; not applied"))
                continue
            task = view.task
            if selected_version is None or int(task.version) != int(selected_version):
                outcomes.append(
                    (label, False, f"changed since selection (now v{task.version}); not applied")
                )
                continue
            status = str(task.status)
            if action == "pause" and status != "active":
                outcomes.append((label, False, f"status is {status}; not paused"))
                continue
            if action == "resume" and status != "paused":
                outcomes.append((label, False, f"status is {status}; not resumed"))
                continue
            if action == "complete" and status in _TERMINAL_TASK_STATUSES:
                outcomes.append((label, False, f"status is {status}; not completed"))
                continue
            if action in ("pause", "resume") and _is_todo(task):
                outcomes.append((label, False, "a todo cannot be paused or resumed"))
                continue
            if action == "delete":
                result = await service.delete(task_id, int(selected_version))
                if result.deleted:
                    note = "deleted" if result.durable else "deleted in memory only — not durable"
                    outcomes.append((label, True, note))
                elif result.outcome == "stale":
                    outcomes.append((label, False, "version is stale; not deleted"))
                else:
                    outcomes.append((label, False, "not found for this owner; not deleted"))
                continue
            try:
                updated = await getattr(service, action)(task_id, int(selected_version))
            except ValueError as exc:
                outcomes.append((label, False, str(exc)))
                continue
            if updated is None:
                outcomes.append((label, False, "service did not confirm the change; not applied"))
            else:
                outcomes.append((label, True, f"{action}d {sym.SEPARATOR} v{updated.version}"))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Taskloom bulk %s failed for task %s", action, code)
            outcomes.append((label, False, "operation failed; no change was confirmed"))

    selection_state.clear(owner_id, _TASK_SELECTION_SCOPE)
    return _task_bulk_result(action, outcomes)


async def _taskloom_toggle_action(event, extra: str, chat_id: int):
    """Tick/untick ONE exact task id rendered at ONE exact version."""
    from backend.helper.inline_engine import _owner_id

    owner_id = _owner_id
    parsed = _parse_task_toggle_extra(extra)
    if parsed is None:
        return await _render_taskloom_selection(
            owner_id, notice=f"{sym.STATE_FAILED} Invalid task selection."
        )
    task_id, version = parsed
    view = await _service(owner_id).inspect(task_id, occurrence_limit=0)
    if view is None:
        return await _render_taskloom_selection(
            owner_id,
            notice=f"{sym.STATE_FAILED} Task #{task_id} is not one of your tasks — nothing was selected.",
        )
    if int(view.task.version) != version:
        return await _render_taskloom_selection(
            owner_id,
            notice=(
                f"{sym.STATE_WARNING} Task #{task_id} changed since this page was shown "
                "— nothing was selected."
            ),
        )
    label = _task_selection_label(view.task)
    _selected, reason = selection_state.toggle(
        owner_id, str(task_id), label, _TASK_SELECTION_SCOPE, version=version
    )
    notice = (
        f"{sym.STATE_WARNING} Task #{task_id} was not selected: {reason}."
        if reason else ""
    )
    return await _render_taskloom_selection(owner_id, notice=notice)


async def _taskloom_bulk_action(event, extra: str, chat_id: int):
    from backend.helper.inline_engine import _owner_id

    action = (extra or "").strip()
    if action == "delete":
        return _taskloom_delete_review(_owner_id)
    if action not in _TASK_BULK_ACTIONS:
        return "Taskloom", f"{sym.STATE_FAILED} Unknown bulk action.", []
    return await _taskloom_apply_bulk(_owner_id, action)


async def _taskloom_bulk_delete_confirm(event, extra: str, chat_id: int):
    from backend.helper.inline_engine import _owner_id

    if (extra or "").strip() != "confirm":
        return (
            "Delete Tasks",
            f"{sym.STATE_WARNING} Confirmation is required — nothing was deleted.",
            [],
        )
    return await _taskloom_apply_bulk(_owner_id, "delete")


async def _taskloom_panel(event, extra: str) -> tuple[str, str, list] | None:
    """LEVEL 1 — compact paginated task list, plus its multi-select view."""
    from backend.ai.task_management_interface import fallback_note
    from backend.helper.inline_engine import _owner_id

    owner_id = _owner_id
    extra = (extra or "").strip()
    if extra == "select":
        selection_state.clear(owner_id, _TASK_SELECTION_SCOPE)
        return await _render_taskloom_selection(owner_id, 1)
    if extra == "select:cancel":
        selection_state.clear(owner_id, _TASK_SELECTION_SCOPE)
        extra = "0"
    elif extra == "select:back":
        return await _render_taskloom_selection(owner_id)
    elif extra.startswith("select:page:"):
        return await _render_taskloom_selection(owner_id, _selection_page(extra))
    elif extra.startswith("select"):
        return await _render_taskloom_selection(owner_id)

    service = _service(owner_id)
    # ONE authoritative read. The rows, the status counters and the degraded
    # marker below all describe the same repository call: two independent reads
    # could observe different states (the bounded local-resource cooldown
    # expiring, a recovery, a concurrent write) and render a list whose
    # counters contradict it.
    snapshot = await service.snapshot()
    tasks = snapshot.tasks
    counts = snapshot.counts()
    try:
        page = max(0, int(extra or 0))
    except (TypeError, ValueError):
        page = 0
    page_count = max(1, (len(tasks) + _MAX_LIST_ROWS - 1) // _MAX_LIST_ROWS)
    # A page can become invalid after an edit/delete shrinks the list; clamp
    # deterministically onto the nearest valid page instead of rendering empty.
    page = min(page, page_count - 1)
    visible = tasks[page * _MAX_LIST_ROWS:(page + 1) * _MAX_LIST_ROWS]

    active = counts.get("active", 0)
    paused = counts.get("paused", 0)
    done = counts.get("completed", 0) + counts.get("failed", 0) + counts.get("expired", 0)

    lines = [
        f"{sym.PANEL_HEADING} **Taskloom**",
        f"{sym.STATE_ACTIVE} {active} active {sym.SEPARATOR} "
        f"{sym.STATE_PAUSED} {paused} paused {sym.SEPARATOR} "
        f"{sym.STATE_COMPLETED} {done} closed",
        "",
    ]
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_CREATE, "New task"), f"panel:{_WIZARD_PANEL}:new")

    if not tasks:
        if snapshot.fallback_active:
            # A degraded read is NOT an authoritative empty list: the owner's
            # durable tasks may exist and simply could not be read. Never
            # render the genuine empty state for it.
            lines.append("_Task list unavailable — the durable store could not be read._")
            lines.append("")
            lines.append(fallback_note(snapshot.fallback_reason))
        else:
            lines.append("_No tasks yet._")
            lines.append("_Say e.g. **every minute write hello**_")
    else:
        for task in visible:
            text, cb = _task_row(task)
            builder.add_row(text, cb)
        builder.add_row(
            sym.label(sym.ICON_SELECT, "Select tasks"), "panel:taskloom:select"
        )
        if page_count > 1:
            builder.add_row(
                sym.OP_PREV if page > 0 else sym.SEPARATOR,
                f"panel:taskloom:{page - 1}" if page > 0 else "panel:taskloom",
            )
            builder.add_row(
                f"{sym.PAGE_CURRENT} {page + 1} / {page_count}",
                f"panel:taskloom:{page + 1}" if page + 1 < page_count else f"panel:taskloom:{page}",
            )
            if page + 1 < page_count:
                builder.add_row(sym.OP_NEXT, f"panel:taskloom:{page + 1}")
        if snapshot.fallback_active:
            # The rows above are a NON-DURABLE view: say so instead of letting
            # a memory-only list look authoritative.
            lines.append("")
            lines.append(fallback_note(snapshot.fallback_reason))

    _nav(builder)
    return "Taskloom", "\n".join(lines), builder.build()


async def _taskloom_inline_builder(event, extra: str) -> list:
    result = await _taskloom_panel(event, extra)
    if result is None:
        return [render("Taskloom", "Error loading panel.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _task_detail_panel(event, extra: str) -> tuple[str, str, list] | None:
    """LEVEL 2 — one task: metadata + last occurrences + CAS-guarded actions."""
    from backend.helper.inline_engine import _owner_id
    try:
        task_id = int(extra)
    except (TypeError, ValueError):
        return "Taskloom", f"{sym.STATE_FAILED} Invalid task id.", []

    service = _service(_owner_id)
    view = await service.inspect(task_id, occurrence_limit=_MAX_INSPECT_OCC)
    if view is None:
        return "Taskloom", f"{sym.STATE_FAILED} Task not found.", []

    task, occurrences = view.task, view.occurrences
    icon = _STATUS_ICON.get(task.status, sym.STATE_FAILED)
    destination = task.notification_destination or {}
    destination_label = destination.get("chat_title") or (
        "Current chat" if destination.get("chat_id") else "Unavailable"
    )
    lines = [
        f"{icon} **Task {task.id}**",
        f"`{task.label[:60]}`",
        "",
        f"**Schedule:** {_SCHEDULE_ICON.get(task.schedule_type, sym.SEPARATOR)} {task.schedule_type} {sym.SEPARATOR} v{task.version}",
        f"**Destination:** {sym.DESTINATION} {destination_label}",
        f"**Timezone:** {task.timezone}",
        f"**Next run:** {_fmt_dt(task.next_run_at)}",
        f"**Updated:** {_fmt_dt(task.updated_at)}",
        "",
        "**Actions:**",
    ]
    for a in task.actions[:3]:
        name = a.get("name", "?")
        args = a.get("arguments", {})
        brief = ", ".join(f"{k}={str(v)[:24]}" for k, v in list(args.items())[:2])
        lines.append(f"  {sym.SEPARATOR} `{name}`({brief})")

    if occurrences:
        lines += ["", "**Recent occurrences:**"]
        for occ in occurrences[:5]:
            oicon = _STATUS_ICON.get(occ.status, sym.STATE_FAILED)
            lines.append(
                f"  {oicon} {_fmt_dt(occ.scheduled_for)} {sym.SEPARATOR} {occ.status} "
                f"{sym.SEPARATOR} try {occ.attempt}"
            )

    builder = InlinePanelBuilder()
    if task.status == "active":
        builder.add_row(sym.label(sym.OP_PAUSE, "Pause task"), f"action:taskloom_pause:{task.id}:{task.version}")
    elif task.status == "paused":
        builder.add_row(sym.label(sym.OP_RESUME, "Resume task"), f"action:taskloom_resume:{task.id}:{task.version}")
    if task.status not in ("completed", "deleted", "expired"):
        builder.add_row(sym.label(sym.OP_SAVE, "Complete task"), f"action:taskloom_complete:{task.id}:{task.version}")
    builder.add_row(sym.label(sym.OP_EDIT, "Edit task"), f"panel:{_WIZARD_PANEL}:edit:{task.id}")
    if task.status not in ("deleted",):
        builder.add_row(sym.label(sym.OP_DELETE, "Delete task"), f"action:taskloom_delete:{task.id}:{task.version}")
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh"), f"panel:taskloom_task:{task.id}")
    _nav(builder)
    return f"Task #{task.id}", "\n".join(lines), builder.build()


async def _task_detail_inline_builder(event, extra: str) -> list:
    result = await _task_detail_panel(event, extra)
    if result is None:
        return [render("Taskloom", "Error loading panel.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


def _parse_action_extra(extra: str) -> tuple[int, int] | None:
    parts = extra.split(":")
    if len(parts) != 2:
        return None
    try:
        task_id, version = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if task_id <= 0 or version <= 0:
        return None
    return task_id, version


async def _mutate(event, extra: str, verb: str) -> tuple[str, str, list] | None:
    """Shared CAS mutation: parse -> service.<verb> -> refreshed detail panel."""
    from backend.helper.inline_engine import _owner_id
    parsed = _parse_action_extra(extra)
    if parsed is None:
        return "Taskloom", f"{sym.STATE_FAILED} Invalid action arguments.", []
    task_id, version = parsed
    service = _service(_owner_id)
    try:
        task = await getattr(service, verb)(task_id, version)
    except Exception:
        logger.exception("Taskloom %s failed for task %s", verb, task_id)
        return f"Task #{task_id}", f"{sym.STATE_FAILED} Operation failed; no change was confirmed.", []
    if task is None:
        return f"Task #{task_id}", f"{sym.STATE_FAILED} Task not found, ownership check failed, or version is stale.", []
    notice = f"{sym.OP_SAVE} {verb}d task #{task.id} {sym.SEPARATOR} v{task.version}\n\n"
    result = await _task_detail_panel(event, str(task_id))
    if result is None:
        return f"Task #{task_id}", notice.rstrip(), []
    title, body, buttons = result
    return title, notice + body, buttons


async def _pause_action(event, extra: str, chat_id: int):
    return await _mutate(event, extra, "pause")


async def _resume_action(event, extra: str, chat_id: int):
    return await _mutate(event, extra, "resume")


async def _complete_action(event, extra: str, chat_id: int):
    return await _mutate(event, extra, "complete")


async def _delete_action(event, extra: str, chat_id: int):
    """Delete a task for real (durable row removal), then show the list.

    Deletion is not a status transition, so it cannot reuse the shared
    ``_mutate`` verb helper: the service returns a deletion outcome that
    distinguishes a real removal from a missing task, a stale version, and a
    degraded (non-durable) deletion.
    """
    from backend.helper.inline_engine import _owner_id
    from backend.ai.database.task_repository import DELETION_STALE

    parsed = _parse_action_extra(extra)
    if parsed is None:
        return "Taskloom", f"{sym.STATE_FAILED} Invalid action arguments.", []
    task_id, version = parsed
    service = _service(_owner_id)
    try:
        result = await service.delete(task_id, version)
    except Exception:
        logger.exception("Taskloom delete failed for task %s", task_id)
        return f"Task #{task_id}", f"{sym.STATE_FAILED} Operation failed; no change was confirmed.", []
    if not result.deleted:
        if result.fallback_backend:
            from backend.ai.database.task_repository import FALLBACK_REASON_LOCAL_RESOURCE

            if getattr(result, "fallback_reason", "") == FALLBACK_REASON_LOCAL_RESOURCE:
                return (
                    f"Task #{task_id}",
                    f"{sym.STATE_FAILED} Local resource error; the durable store was not reached, "
                    "so nothing durable was deleted.",
                    [],
                )
            return f"Task #{task_id}", f"{sym.STATE_FAILED} Supabase unavailable; nothing durable was deleted.", []
        if result.outcome == DELETION_STALE:
            return f"Task #{task_id}", f"{sym.STATE_FAILED} Version is stale; nothing was deleted.", []
        return f"Task #{task_id}", f"{sym.STATE_FAILED} Task not found or ownership check failed.", []
    notice = (
        f"{sym.OP_SAVE} Deleted task #{task_id}\n\n"
        if result.durable
        else f"{sym.OP_SAVE} Deleted task #{task_id} (memory only — not durable)\n\n"
    )
    refreshed = await _taskloom_panel(event, "")
    if refreshed is None:
        return "Taskloom", notice.rstrip(), []
    title, body, buttons = refreshed
    return title, notice + body, buttons


# ── Task creation wizard (deterministic candidate -> TaskCreationService) ──


def _owner(owner_id: int | None = None) -> int:
    if owner_id is not None:
        return owner_id
    from backend.helper.inline_engine import _owner_id
    return _owner_id


def _draft(owner_id: int | None = None) -> TaskDraft:
    owner = _owner(owner_id)
    draft = _drafts.get(owner)
    if draft is None:
        draft = TaskDraft(timezone=_DEFAULT_TZ, step=STEP_ACTION)
        _drafts[owner] = draft
    return draft


def _store(draft: TaskDraft, owner_id: int | None = None) -> None:
    _drafts[_owner(owner_id)] = draft


# The panel QUERY the natural-language bridge sends to surface this wizard
# (``send_inline_panel(client, chat_id, taskloom.WIZARD_PANEL_QUERY)``).
WIZARD_PANEL_QUERY = _WIZARD_PANEL


def reset_wizard_draft(owner_id: int | None = None, notice: str = "") -> TaskDraft:
    """Start a FRESH wizard draft for this owner — pure UI state, nothing durable.

    The one shared entry into the wizard (the direct "＋ New task" button and
    the natural-language bridge both render the same draft). Nothing is
    prefilled from the request and no task is created here: the owner's own
    choices build the candidate that the SAME ``TaskCreationService`` -> the
    SAME ``TaskRepository`` later persists.
    """
    draft = TaskDraft(timezone=_DEFAULT_TZ, step=STEP_ACTION, notice=notice)
    _drafts[_owner(owner_id)] = draft
    return draft


def _step_position(step: str) -> tuple[int, str]:
    order = {
        STEP_ACTION: (1, "Action"),
        STEP_CONTENT: (2, "Content"),
        STEP_DETAILS: (3, "Content details"),
        STEP_SCHEDULE: (4, "Schedule"),
        STEP_REVIEW: (4, "Review"),
        STEP_MODEL: (2, "Model"),
        STEP_MODEL_PROVIDER: (2, "Model provider"),
        STEP_MODEL_NAME: (2, "Model"),
        STEP_MODEL_FB_PROVIDER: (2, "Fallback provider"),
        STEP_MODEL_FB_NAME: (2, "Fallback model"),
        STEP_EDIT: (1, "Choose"),
    }
    index, label = order.get(step, (1, "Action"))
    return index, label


def _wizard_back_step(draft: TaskDraft, create_mode_target: str) -> str:
    """The wizard's own PREVIOUS step — never a panel-stack pop.

    While EDITING every field step returns to the edit hub, so the editor is a
    deterministic hub-and-spoke form (Content / Schedule / Review) instead of
    the linear creation wizard. Outside edit mode the creation order is
    unchanged.
    """
    return STEP_EDIT if draft.editing_task_id else create_mode_target


def _wizard_render(draft: TaskDraft, owner_id: int | None = None) -> tuple[str, str, list]:
    """Render the current wizard step. Every value shown is derived from the
    wizard draft / the candidate it produces — never invented here."""
    step = draft.step or STEP_ACTION
    index, label = _step_position(step)
    if draft.editing_task_id:
        header = f"**{sym.OP_EDIT} Editing task #{draft.editing_task_id} {sym.SEPARATOR} {label}**"
    else:
        header = f"**{sym.STEP_CURRENT} Step {index}/4 {sym.SEPARATOR} {label}**"
    lines = [header, ""]
    if draft.notice:
        lines.insert(0, draft.notice)
        lines.insert(1, "")
    builder = InlinePanelBuilder()

    if step == STEP_EDIT:
        # EDIT HUB: the definition is summarised so the owner can see what they
        # are editing, and each row jumps STRAIGHT to the field it names — no
        # walking through unrelated creation steps.
        definition = ACTION_DEFINITIONS.get(draft.action)
        lines.append("What do you want to edit?")
        lines.append("")
        lines.append(f"**Action:** {definition.title if definition else '—'}")
        lines.append(f"**Schedule:** {_schedule_line(draft)}")
        if draft.content_mode == AI_MODE:
            lines.append(
                f"**Content:** {sym.CONTENT_AI} AI-generated {sym.SEPARATOR} source "
                f"{draft.source or 'Any'} {sym.SEPARATOR} language "
                f"{task_wizard.language_label(draft.language, global_language=_global_language())}"
                + (
                    f" {sym.SEPARATOR} show source {'Yes' if draft.show_source else 'No'}"
                    if draft.action == "bio" and draft.source
                    else ""
                )
            )
        else:
            lines.append(f"**Content:** {sym.CONTENT_STATIC} `{draft.text.strip() or '— not set —'}`")
            if definition is not None and definition.key == "message":
                lines.append(f"**Font:** {task_wizard.font_label(draft.font)}")
                lines.append(
                    "**After send:** "
                    f"{task_wizard.post_send_label(draft.post_send, draft.delete_after_minutes)}"
                )
        if draft.content_mode == AI_MODE:
            lines.append(f"**Model:** {task_wizard.routing_label(draft)}")
        builder.add_row(sym.label(sym.OP_EDIT, "Edit content"), f"action:taskloom_wizard:step:{STEP_DETAILS}")
        # The post-send choice is a first-class editable setting: this row goes
        # STRAIGHT to the renderer that owns its three buttons, so the owner
        # never has to know it lives inside the content page.
        if definition is not None and definition.key == "message":
            builder.add_row(
                sym.label(sym.OP_EDIT, "After-send behavior"),
                f"action:taskloom_wizard:step:{STEP_DETAILS}",
            )
        if draft.content_mode == AI_MODE:
            builder.add_row(
                sym.label(sym.ICON_MODEL, "Model routing"),
                f"action:taskloom_wizard:step:{STEP_MODEL}",
            )
        builder.add_row(sym.label(sym.SCHEDULE_DAILY, "Schedule"), f"action:taskloom_wizard:step:{STEP_SCHEDULE}")
        builder.add_row(sym.label(sym.OP_SAVE, "Review changes"), f"action:taskloom_wizard:step:{STEP_REVIEW}")
        # Explicit, user-chosen discard: re-prefill from the stored task (and
        # adopt its current version after a stale save) without ever doing it
        # silently.
        builder.add_row(sym.label(sym.OP_REFRESH, "Reload from task"), "action:taskloom_wizard:reload")
        # The edit hub's parent surface is the edited task's DETAIL view, so its
        # Back LEAVES the editor there with the pending draft intact. It is an
        # action (rendered in place), so the nav stack is untouched and the
        # detail view keeps its own Back. "✕ Cancel edit" below stays the only
        # control that discards.
        builder.add_row(sym.label(sym.OP_BACK, "Back"), "action:taskloom_wizard:leave")
    elif step == STEP_ACTION:
        lines.append("What should this task do?")
        for key in ACTION_ORDER:
            definition = ACTION_DEFINITIONS[key]
            builder.add_row(definition.button, f"action:taskloom_wizard:set:action:{key}")
    elif step == STEP_CONTENT:
        lines.append("How should the content be produced each run?")
        builder.add_row(sym.label(sym.CONTENT_AI, "AI-generated (fresh each run)"), "action:taskloom_wizard:set:mode:ai")
        builder.add_row(sym.label(sym.CONTENT_STATIC, "Static text (same every run)"), "action:taskloom_wizard:set:mode:static")
        builder.add_row(
            sym.label(sym.OP_BACK, "Back"),
            f"action:taskloom_wizard:step:{_wizard_back_step(draft, STEP_ACTION)}",
        )
    elif step == STEP_DETAILS:
        definition = ACTION_DEFINITIONS.get(draft.action)
        if definition is not None and draft.content_mode == AI_MODE:
            lines.append(f"{definition.title} {sym.SEPARATOR} generated content. Optional constraints;")
            lines.append("anything left unset imposes no constraint.")
            lines.append("")
            lines.append(f"Source: {draft.source or 'Any'}")
            lines.append(
                "Language: "
                f"{task_wizard.language_label(draft.language, global_language=_global_language())}"
            )
            lines.append(
                f"Maximum length: {f'at most {draft.max_length}' if draft.max_length else 'Any'}"
            )
            if draft.source:
                lines.append(f"Show source: {'Yes' if draft.show_source else 'No'}")
            builder.add_row("Character / source…", f"input:{_WIZARD_PANEL}:source")
            if draft.source:
                builder.add_row("Clear source", "action:taskloom_wizard:set:source:none")
            for code, word in LANGUAGE_NAMES:
                builder.add_row(f"Language: {word}", f"action:taskloom_wizard:set:lang:{code}")
            builder.add_row("Language: any", "action:taskloom_wizard:set:lang:none")
            builder.add_row("Maximum length…", f"input:{_WIZARD_PANEL}:maxlen")
            if draft.max_length:
                builder.add_row("Clear maximum length", "action:taskloom_wizard:set:maxlen:none")
            # The model this task generates with: the SAME setting the editor
            # exposes, reachable in creation too — never creation-only.
            lines.append("")
            lines.append(f"**Model:** {task_wizard.routing_label(draft)}")
            builder.add_row(
                sym.label(sym.ICON_MODEL, "Model routing"),
                f"action:taskloom_wizard:step:{STEP_MODEL}",
            )
            if draft.source and definition is not None and definition.key == "bio":
                # Source DISPLAY is opt-in and Bio-specific. The button always
                # names the value it will set; the default is No, so a named
                # source constrains generation without being rendered.
                builder.add_row(
                    "Show source: " + ("No" if draft.show_source else "Yes"),
                    "action:taskloom_wizard:set:show_source:"
                    + ("0" if draft.show_source else "1"),
                )
        else:
            lines.append("Text to use every run:")
            lines.append(f"`{draft.text.strip() or '— not set —'}`")
            builder.add_row("Enter text…", f"input:{_WIZARD_PANEL}:text")
            if definition is not None and definition.key == "message":
                # The display font is the EXISTING canonical font registry
                # (backend.helper.font_style) — exposed here, applied by the
                # send tool at execution time, never re-implemented.
                lines.append(f"Font: {task_wizard.font_label(draft.font)}")
                if draft.font != "default":
                    lines.append(f"Preview: {task_wizard.font_preview(draft.font)}")
                builder.add_row("Font…", f"input:{_WIZARD_PANEL}:font")
                if draft.font != "default":
                    builder.add_row(
                        "Clear font", "action:taskloom_wizard:set:font:default"
                    )
                # The ONE deterministic two-step workflow: delete the EXACT
                # message this task sent, either instantly or after a bounded
                # custom delay.
                lines.append("")
                lines.append(
                    "**After send:** "
                    f"{task_wizard.post_send_label(draft.post_send, draft.delete_after_minutes)}"
                )
                for behavior in task_wizard.POST_SEND_VALUES:
                    builder.add_row(
                        task_wizard.POST_SEND_LABELS[behavior],
                        f"action:taskloom_wizard:set:post_send:{behavior}",
                    )
                if draft.post_send == task_wizard.POST_SEND_DELAY:
                    builder.add_row(
                        "Set delete delay…", f"input:{_WIZARD_PANEL}:delete_after"
                    )
        builder.add_row(f"Next: schedule {sym.OP_NEXT}", f"action:taskloom_wizard:step:{STEP_SCHEDULE}")
        back_step = (
            STEP_CONTENT
            if (definition is not None and definition.supports_ai and draft.content_mode)
            else STEP_ACTION
        )
        builder.add_row(
            sym.label(sym.OP_BACK, "Back"),
            f"action:taskloom_wizard:step:{_wizard_back_step(draft, back_step)}",
        )
    elif step in (
        STEP_MODEL, STEP_MODEL_PROVIDER, STEP_MODEL_NAME,
        STEP_MODEL_FB_PROVIDER, STEP_MODEL_FB_NAME,
    ):
        _render_model_step(builder, lines, draft, step)
    elif step == STEP_SCHEDULE:
        lines.append("Scheduling is required.")
        lines.append("")
        lines.append(f"Schedule: {_schedule_line(draft)}")
        lines.append(f"Timezone: {draft.timezone}")
        for kind, button in SCHEDULE_BUTTONS:
            builder.add_row(button, f"input:{_WIZARD_PANEL}:{kind}")
        builder.add_row("Timezone…", f"input:{_WIZARD_PANEL}:tz")
        problem = task_wizard.missing_requirement(draft, reference=datetime.now(timezone.utc))
        if problem is None:
            builder.add_row(sym.label(sym.OP_SAVE, "Review changes"), f"action:taskloom_wizard:step:{STEP_REVIEW}")
        else:
            lines.append("")
            lines.append(f"_Cannot continue yet: {problem}_")
        builder.add_row(
            sym.label(sym.OP_BACK, "Back"),
            f"action:taskloom_wizard:step:{_wizard_back_step(draft, STEP_DETAILS)}",
        )
    elif step == STEP_REVIEW:
        lines.append("Save these changes?" if draft.editing_task_id else "Create this task?")
        lines.append("")
        try:
            rows = task_wizard.review_lines(
                draft,
                reference=datetime.now(timezone.utc),
                global_language=_global_language(),
            )
        except TaskWizardError as exc:
            lines.append(f"_Incomplete: {exc}_")
            rows = []
        for key, value in rows:
            lines.append(f"**{key}:** {value}")
        if rows:
            builder.add_row(
                sym.label(sym.OP_SAVE, "Save changes") if draft.editing_task_id else sym.label(sym.OP_SAVE, "Create task"),
                "action:taskloom_wizard:create",
            )
        builder.add_row(
            sym.label(sym.OP_BACK, "Back"),
            f"action:taskloom_wizard:step:{_wizard_back_step(draft, STEP_SCHEDULE)}",
        )
        # Cancel lives in the shared footer and is mode-aware there.

    _wizard_footer(builder, editing=bool(draft.editing_task_id))
    title = f"{sym.OP_EDIT} Edit task #{draft.editing_task_id}" if draft.editing_task_id else sym.label(sym.OP_CREATE, "New task")
    return title, "\n".join(lines), builder.build()


def _schedule_line(draft: TaskDraft) -> str:
    kind = draft.schedule_type
    if kind == "interval" and draft.interval_minutes:
        return task_wizard.schedule_summary("interval", {"seconds": draft.interval_minutes * 60})
    if kind == "daily" and draft.clock:
        try:
            hour, minute = task_wizard.parse_clock(draft.clock)
        except TaskWizardError:
            return "_not set_"
        return task_wizard.schedule_summary("daily", {"hour": hour, "minute": minute})
    if kind == "weekly" and draft.clock and draft.weekday is not None:
        try:
            hour, minute = task_wizard.parse_clock(draft.clock)
        except TaskWizardError:
            return "_not set_"
        return task_wizard.schedule_summary(
            "weekly", {"weekday": draft.weekday, "hour": hour, "minute": minute}
        )
    if kind == "once" and draft.once_at:
        return task_wizard.schedule_summary("once", {"at": draft.once_at})
    return "_not set_"


async def _wizard_panel(event, extra: str) -> tuple[str, str, list] | None:
    """Render the wizard; ``edit:<task_id>`` opens it prefilled for that task.

    ``new`` starts a FRESH draft (the explicit "＋ New task" entry). A bare
    entry RESUMES the current draft, which is what the shared input prompt's
    Cancel returns to — so abandoning one field never loses the draft.

    ``edit:<task_id>`` RESUMES an in-progress edit of the SAME task. The panel
    is reachable again from any re-dispatch — a navigation Back landing on it,
    a repaint, the inline builder — and re-prefilling on every re-entry would
    rebuild the draft from the STORED definition, discarding every value the
    owner has already changed. Live symptom: flipping "Show source" to No
    reverted to the stored Yes by the time Review (and Save) ran, so the Bio
    kept rendering the speaker label. The stored definition is read only when
    an edit actually STARTS (no draft, or a different task) and on the explicit
    "⟳ Reload from task" — never on a re-entry.
    """
    extra = (extra or "").strip()
    if extra.startswith("edit:"):
        raw = extra[len("edit:"):]
        try:
            task_id = int(raw)
        except (TypeError, ValueError):
            task_id = 0
        existing = _drafts.get(_owner())
        if task_id and existing is not None and existing.editing_task_id == task_id:
            # RESUMING the same edit: the in-progress draft is the source of
            # truth until Save or Cancel, never the stored definition.
            return _wizard_render(existing)
        return await _start_edit(raw)
    if extra == "new":
        # The explicit New-task entry always starts fresh: an abandoned edit
        # draft (or a stale one) must never resurface here as a new-task form.
        return _wizard_render(reset_wizard_draft())
    return _wizard_render(_draft())


async def _start_edit(raw_task_id: str) -> tuple[str, str, list]:
    """Open the wizard in EDIT mode for one of the owner's own tasks.

    The prefill comes from the STORED definition only (trusted values); the
    confirmed result is persisted through the SAME CAS update path
    (``TaskManagementService.update_definition``), never a second task
    definition or a second persistence path. The editor opens on the hub, so
    the owner chooses the field instead of walking the creation steps.
    """
    from backend.helper.inline_engine import _owner_id

    owner = _owner_id
    try:
        task_id = int(raw_task_id)
    except (TypeError, ValueError):
        return "Taskloom", f"{sym.STATE_FAILED} Invalid task id.", []
    view = await _service(owner).inspect(task_id, occurrence_limit=1)
    if view is None:
        return "Taskloom", f"{sym.STATE_FAILED} Task not found.", []
    try:
        draft = task_wizard.draft_from_task(view.task, step=STEP_EDIT)
    except TaskWizardError as exc:
        return f"Task #{task_id}", f"{sym.STATE_FAILED} {exc}", []
    draft = draft.updated(
        notice=f"Editing task #{task_id} · v{view.task.version}"
    )
    _store(draft, owner)
    return _wizard_render(draft, owner)


async def _wizard_inline_builder(event, extra: str) -> list:
    title, body, buttons = _wizard_render(_draft())
    return [render(title, body, buttons)]


def _wizard_set_action(draft: TaskDraft, key: str) -> TaskDraft:
    definition = ACTION_DEFINITIONS.get(key)
    if definition is None:
        return draft.updated(notice=f"{sym.STATE_FAILED} Unknown action.")
    return draft.updated(
        action=key,
        content_mode="" if definition.supports_ai else STATIC_MODE,
        step=STEP_CONTENT if definition.supports_ai else STEP_DETAILS,
        source="", language="", max_length=None, show_source=False,
        text="", post_send=task_wizard.POST_SEND_KEEP,
        delete_after_minutes=0,
        model_mode=task_wizard.task_model_routing.ROUTING_AUTO,
        model_provider="", model_name="", fallback_enabled=False,
        fallback_scope=task_wizard.task_model_routing.FALLBACK_SCOPE_SAME_PROVIDER,
        fallback_entries=(), fallback_pick_provider="",
        notice="",
    )


def _wizard_apply(draft: TaskDraft, field: str, raw: str) -> TaskDraft:
    """Apply one wizard field deterministically; reject unrepresentable values."""
    try:
        if field == "action":
            return _wizard_set_action(draft, raw)
        if field.startswith("model_") or field.startswith("fb_"):
            return _apply_model_setting(draft, field, raw)
        if field == "mode":
            if raw not in (AI_MODE, STATIC_MODE):
                raise TaskWizardError("choose a content mode")
            definition = ACTION_DEFINITIONS.get(draft.action)
            if raw == AI_MODE and (definition is None or not definition.supports_ai):
                raise TaskWizardError("this action requires static text")
            return draft.updated(content_mode=raw, step=STEP_DETAILS, notice="")
        if field == "lang":
            code = "" if raw in ("none", "any", "") else raw
            if code and code not in task_wizard.LANGUAGE_POLICY:
                raise TaskWizardError("unknown language")
            trial = draft.updated(language=code)
            problem = task_wizard.instruction_problem(trial)
            if problem:
                raise TaskWizardError(problem)
            return trial.updated(notice="")
        if field == "maxlen":
            value = None if raw in ("none", "") else task_wizard.parse_max_length(raw)
            trial = draft.updated(max_length=value)
            problem = task_wizard.instruction_problem(trial)
            if problem:
                raise TaskWizardError(problem)
            return trial.updated(notice="")
        if field == "font":
            key = " ".join((raw or "").split()).lower()
            if key in ("", "none", "default", "clear", "off", "-"):
                return draft.updated(font="default", notice="")
            if not task_wizard.valid_font_key(key):
                raise TaskWizardError("unknown font key")
            return draft.updated(font=key, notice="")
        if field == "post_send":
            if draft.action != "message":
                raise TaskWizardError(
                    "post-send deletion is available for message tasks only"
                )
            behavior = raw.strip()
            if behavior not in task_wizard.POST_SEND_VALUES:
                raise TaskWizardError("unknown post-send behavior")
            minutes = (
                draft.delete_after_minutes
                if behavior == task_wizard.POST_SEND_DELAY
                else 0
            )
            return draft.updated(
                post_send=behavior, delete_after_minutes=minutes, notice=""
            )
        if field == "delete_after":
            minutes = task_wizard.parse_delete_after(raw)
            return draft.updated(
                post_send=task_wizard.POST_SEND_DELAY,
                delete_after_minutes=minutes,
                notice="",
            )
        if field == "show_source":
            trial = draft.updated(show_source=raw == "1")
            problem = task_wizard.instruction_problem(trial)
            if problem:
                raise TaskWizardError(problem)
            return trial.updated(notice="")
        if field == "source":
            return draft.updated(source="", show_source=False, notice="")
        raise TaskWizardError("unknown setting")
    except TaskWizardError as exc:
        return draft.updated(notice=f"{sym.STATE_FAILED} {exc}")


async def _wizard_create(draft: TaskDraft, chat_id: int) -> tuple[str, str, list]:
    owner = _owner()
    now = datetime.now(timezone.utc)
    # Edit mode keeps the task's STORED destination: the candidate is built
    # without inventing one, and the update path only replaces it when the
    # edit explicitly chose a chat.
    effective_chat = 0 if draft.editing_task_id else chat_id
    problem = task_wizard.missing_requirement(draft, effective_chat, now)
    if problem is not None:
        return _wizard_render(draft.updated(step=STEP_REVIEW, notice=f"{sym.STATE_FAILED} {problem}"))
    try:
        from backend.ai.task_candidate import TaskCandidate
        from backend.ai.database.manager import get_repository_manager

        candidate = task_wizard.build_candidate(draft, effective_chat, now)
        validated = TaskCandidate.from_untrusted(candidate)
        repository = get_repository_manager().task
        if draft.editing_task_id:
            from backend.ai.task_management import TaskManagementService

            task = await TaskManagementService(repository, owner).update_definition(
                draft.editing_task_id,
                draft.editing_version,
                validated.as_creation_candidate(),
                now,
            )
            if task is None:
                # Stale CAS: keep the WHOLE draft and stay in the editor. The
                # hub's "⟳ Reload from task" adopts the current version
                # deliberately — never silently.
                return _wizard_render(
                    draft.updated(
                        step=STEP_REVIEW,
                        notice=(
                            f"{sym.STATE_FAILED} The task changed since the form was opened "
                            "(stale version); nothing was saved. "
                            f"{sym.OP_BACK} Back {sym.OP_NEXT} {sym.OP_REFRESH} Reload from task to adopt the current version."
                        ),
                    )
                )
        else:
            from backend.ai.task_creation import TaskCreationService

            task = await TaskCreationService(repository, owner).create(validated, now)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Taskloom wizard persistence failed")
        return _wizard_render(
            draft.updated(step=STEP_REVIEW, notice=f"{sym.STATE_FAILED} Save failed ({type(exc).__name__}); nothing durable was written.")
        )
    _drafts.pop(owner, None)
    note = (
        f"{sym.OP_SAVE} Task #{task.id} updated {sym.SEPARATOR} v{task.version}"
        if draft.editing_task_id
        else f"{sym.OP_SAVE} Task #{task.id} created — {task.label}"
    )
    fallback_backend = getattr(task, "fallback_backend", None)
    if fallback_backend:
        from backend.ai.task_management_interface import fallback_note
        note += f" (memory only — not durable)\n\n{fallback_note(str(getattr(task, 'fallback_reason', '') or ''))}"
    refreshed = (
        await _task_detail_panel(None, str(task.id))
        if draft.editing_task_id
        else await _taskloom_panel(None, "")
    )
    if refreshed is None:
        return "Taskloom", note, []
    title, body, buttons = refreshed
    return title, f"{note}\n\n{body}", buttons


async def _wizard_cancel(draft: TaskDraft) -> tuple[str, str, list]:
    """Discard the draft and return to the surface that owns it.

    While editing that is the edited task's DETAIL view (never a step in the
    wizard chain, never a blank panel), so cancelling leaves the owner exactly
    where they started and the durable task untouched. The draft is really
    cleared, so a cancelled edit can never be silently resumed later.
    """
    _drafts.pop(_owner(), None)
    if draft.editing_task_id:
        detail = await _task_detail_panel(None, str(draft.editing_task_id))
        if detail is not None:
            return detail
        return f"Task #{draft.editing_task_id}", f"{sym.STATE_FAILED} Edit cancelled; nothing was saved.", []
    listed = await _taskloom_panel(None, "")
    if listed is not None:
        return listed
    return "Taskloom", f"{sym.STATE_FAILED} Cancelled.", []


async def _wizard_reload(draft: TaskDraft) -> tuple[str, str, list]:
    """Re-prefill the editor from the stored task (explicit, user-chosen)."""
    if not draft.editing_task_id:
        return _wizard_render(draft)
    return await _start_edit(str(draft.editing_task_id))


async def _wizard_leave(draft: TaskDraft) -> tuple[str, str, list]:
    """The edit hub's Back: return to the edited task's detail view.

    Unlike ``_wizard_cancel`` this PRESERVES the draft — leaving the editor is
    not abandoning the edit, so a Back never loses the owner's work, and the
    next "✎ Edit" on the SAME task resumes exactly what they had. The draft is
    dropped only by the explicit Cancel, and the durable task is untouched by
    either. Outside an edit there is no hub to leave, so the step re-renders.
    """
    if not draft.editing_task_id:
        return _wizard_render(draft)
    detail = await _task_detail_panel(None, str(draft.editing_task_id))
    if detail is not None:
        return detail
    return f"Task #{draft.editing_task_id}", "_Left the editor; nothing was saved._", []


def _field_provider(draft: TaskDraft, field: str, raw: str) -> str:
    """The provider a model-page field refers to, or an empty string."""
    if field in ("model_provider", "fb_provider"):
        choices = _provider_choices()
        try:
            return choices[_model_index(raw, len(choices))]["name"]
        except TaskWizardError:
            return ""
    if field == "model_name":
        return draft.model_provider
    if field == "fb_model":
        return draft.fallback_pick_provider
    return ""


async def _wizard_action(event, extra: str, chat_id: int):
    """One action for every wizard mutation (set/step/create/cancel/reload)."""
    verb, _, value = (extra or "").partition(":")
    draft = _draft()
    if verb == "set":
        field, _, raw = value.partition(":")
        provider = _field_provider(draft, field, raw)
        if provider:
            # Telegram model pages read the COMPLETE catalog through the same
            # discovery path as the Model Tester, not only the process cache.
            if field in ("model_provider", "fb_provider"):
                await _show_loading(event, f"Loading the {provider} model catalog…")
            await _ensure_model_catalog(provider)
        draft = _wizard_apply(draft, field, raw)
        _store(draft)
        return _wizard_render(draft)
    if verb == "step":
        reset_page = value in (STEP_MODEL_NAME, STEP_MODEL_FB_NAME)
        draft = draft.updated(
            step=value,
            notice="",
            model_page=0 if reset_page else draft.model_page,
        )
        if reset_page:
            provider = (
                draft.fallback_pick_provider
                if value == STEP_MODEL_FB_NAME
                else draft.model_provider
            )
            await _show_loading(event, f"Loading the {provider} model catalog…")
            await _ensure_model_catalog(provider)
        _store(draft)
        return _wizard_render(draft)
    if verb == "refresh_models":
        step = value or draft.step
        provider = (
            draft.fallback_pick_provider
            if step == STEP_MODEL_FB_NAME
            else draft.model_provider
        )
        await _show_loading(event, f"Refreshing the {provider} model catalog…")
        entry = await _ensure_model_catalog(provider, refresh=True)
        draft = draft.updated(notice=_refresh_notice(provider, entry))
        _store(draft)
        return _wizard_render(draft)
    if verb == "create":
        return await _wizard_create(draft, chat_id)
    if verb == "cancel":
        return await _wizard_cancel(draft)
    if verb == "leave":
        return await _wizard_leave(draft)
    if verb == "reload":
        return await _wizard_reload(draft)
    return _wizard_render(draft)


async def _wizard_finish(notice: str, chat_id: int, msg_id: int, inline_chat_id: int, inline_msg_id: int) -> None:
    """Close one wizard input: commit the value and re-render the SAME step.

    The panel message must stop showing the input prompt — otherwise the owner
    is left in the ambiguous state where the value looks like it is still being
    entered. The panel is edited through the helper bot when it exists; when
    the helper is disabled/unavailable the SAME message is edited in place with
    the self client (the documented text-panel fallback), never left on the
    prompt.
    """
    from backend.helper.client import get_client
    from backend.helper.inline_engine import _self_client
    from backend.helper.panel_render import render_edit

    if inline_chat_id and inline_msg_id:
        helper = get_client()
        editor = helper or _self_client
        if editor is not None:
            try:
                title, body, buttons = _wizard_render(_draft())
                text, built = render_edit(title, f"{notice}\n\n{body}", buttons)
                await editor.edit_message(inline_chat_id, inline_msg_id, text, buttons=built)
            except Exception:
                try:
                    await editor.edit_message(inline_chat_id, inline_msg_id, notice)
                except Exception:
                    pass
    if _self_client:
        try:
            await _self_client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


def _wizard_input_handler(field: str):
    """Build the input handler for one bounded wizard field."""

    async def _handler(text: str, chat_id: int, msg_id: int, inline_chat_id: int, inline_msg_id: int) -> None:
        draft = _draft()
        notice = ""
        try:
            if field == "source":
                source = task_wizard.clean_source(text)
                # A source is a NEW generation constraint, so its display choice
                # returns to the deliberate default (No): the owner opts in for
                # the source they actually named. Clearing the source clears the
                # flag with it — the contract forbids a display flag alone.
                trial = draft.updated(source=source, show_source=False)
                problem = task_wizard.instruction_problem(trial)
                if problem:
                    raise TaskWizardError(problem)
                draft = trial
                notice = f"{sym.OP_SAVE} Source: {source}" if source else f"{sym.OP_SAVE} Source cleared"
            elif field == "maxlen":
                value = task_wizard.parse_max_length(text)
                trial = draft.updated(max_length=value)
                problem = task_wizard.instruction_problem(trial)
                if problem:
                    raise TaskWizardError(problem)
                draft = trial
                notice = f"{sym.OP_SAVE} Maximum length: at most {value} characters" if value else f"{sym.OP_SAVE} Maximum length cleared"
            elif field == "text":
                value = text.strip()
                if not value:
                    raise TaskWizardError("text cannot be empty")
                if len(value) > task_wizard.MAX_TEXT_CHARS:
                    raise TaskWizardError("text is too long")
                draft = draft.updated(text=value)
                notice = f"{sym.OP_SAVE} Text saved"
            elif field == "interval":
                minutes = task_wizard.parse_interval_minutes(text)
                draft = draft.updated(schedule_type="interval", interval_minutes=minutes)
                notice = f"{sym.OP_SAVE} Every {minutes} minutes"
            elif field == "daily":
                hour, minute = task_wizard.parse_clock(text)
                draft = draft.updated(schedule_type="daily", clock=f"{hour:02d}:{minute:02d}")
                notice = f"{sym.OP_SAVE} Daily at {hour:02d}:{minute:02d}"
            elif field == "weekly":
                weekday, clock = _parse_weekly(text)
                draft = draft.updated(schedule_type="weekly", weekday=weekday, clock=clock)
                notice = f"{sym.OP_SAVE} Weekly on {WEEKDAYS[weekday]} at {clock}"
            elif field == "once":
                at = task_wizard.parse_once_at(text)
                draft = draft.updated(schedule_type="once", once_at=at)
                notice = f"{sym.OP_SAVE} Once at {at.replace('T', ' ')[:16]}"
            elif field == "delete_after":
                minutes = task_wizard.parse_delete_after(text)
                if minutes == 0:
                    raise TaskWizardError(
                        "the delete delay must be at least 1 minute; "
                        "use Keep Message to keep it"
                    )
                draft = draft.updated(
                    post_send=task_wizard.POST_SEND_DELAY,
                    delete_after_minutes=minutes,
                )
                notice = f"{sym.OP_SAVE} Delete after {minutes} minutes"
            elif field == "font":
                key = " ".join((text or "").split()).lower()
                if key in ("", "none", "default", "clear", "off", "-"):
                    draft = draft.updated(font="default")
                    notice = f"{sym.OP_SAVE} Font: Default"
                else:
                    if not task_wizard.valid_font_key(key):
                        raise TaskWizardError("unknown font key")
                    draft = draft.updated(font=key)
                    notice = f"{sym.OP_SAVE} Font: {task_wizard.font_label(key)}"
            elif field == "tz":
                zone = " ".join((text or "").split())
                if not task_wizard.valid_timezone(zone):
                    raise TaskWizardError("enter a valid IANA timezone like Asia/Tehran")
                draft = draft.updated(timezone=zone)
                notice = f"{sym.OP_SAVE} Timezone: {zone}"
            else:
                raise TaskWizardError("unknown input")
        except TaskWizardError as exc:
            notice = f"{sym.STATE_FAILED} {exc}"
        draft = draft.updated(notice=notice)
        _store(draft)
        await _wizard_finish(notice, chat_id, msg_id, inline_chat_id, inline_msg_id)

    return _handler


def _provider_choices() -> list[dict[str, str]]:
    return task_wizard.task_model_routing.chat_provider_choices()


def reset_model_catalog_cache() -> None:
    """Drop the selector's discovered-catalog snapshots (tests/explicit reset)."""
    _MODEL_CATALOGS.clear()


async def _ensure_model_catalog(provider: str, *, refresh: bool = False) -> dict:
    """Load one provider's COMPLETE chat catalog for the selector.

    This uses the SAME ``model_discovery.fetch_models`` path as the Model
    Tester and the catalog endpoints. Reading only the process cache was the
    defect: with nothing to populate that cache, the selector silently showed
    the curated two-model offline list. A newer complete discovery always
    replaces the stored snapshot; a failed or partial one is returned with
    its state so the panel can say so.
    """
    provider = " ".join(str(provider or "").split())[:64]
    if not provider:
        return {"models": [], "status": {"status": "unknown_provider"}, "at": 0.0}
    cached = _MODEL_CATALOGS.get(provider)
    if cached is not None and not refresh:
        state = str((cached.get("status") or {}).get("status") or "")
        ttl = _MODEL_CATALOG_TTL_S if state == "ok" else _MODEL_CATALOG_RETRY_S
        if (time.monotonic() - float(cached.get("at") or 0.0)) < ttl:
            return cached
    models, status = await task_wizard.task_model_routing.discover_catalog_models(
        provider, refresh=refresh
    )
    entry = {
        "models": list(models),
        "status": dict(status or {}),
        "at": time.monotonic(),
    }
    _MODEL_CATALOGS[provider] = entry
    return entry


def _model_choices(provider: str) -> list[str]:
    """The COMPLETE catalog-backed model list for one provider (never cut)."""
    provider = " ".join(str(provider or "").split())
    entry = _MODEL_CATALOGS.get(provider)
    if entry is not None:
        return list(entry.get("models") or [])
    return task_wizard.task_model_routing.catalog_models(provider)


def _model_catalog_status(provider: str) -> dict:
    entry = _MODEL_CATALOGS.get(" ".join(str(provider or "").split()))
    return dict(entry.get("status") or {}) if entry else {}


def _catalog_state_line(provider: str, status: dict, count: int) -> str:
    """Owner-facing state for a discovery result that is not plainly OK."""
    state = str(status.get("status") or "")
    if not state or state == "ok":
        return ""
    if state == "unknown_provider":
        return "This provider is not supported."
    if state == "no_key":
        return (
            f"No API key is configured for {provider}; showing the offline "
            f"list of {count} model(s)."
        )
    if state == "incomplete":
        return (
            "Live discovery did not finish; its partial result was discarded. "
            f"Showing the offline list of {count} model(s). Press Refresh to retry."
        )
    if state == "empty":
        return (
            f"The provider returned no chat-capable model; showing the offline "
            f"list of {count} model(s). Press Refresh to retry."
            if count
            else "The provider returned no chat-capable model. Press Refresh to retry."
        )
    return (
        f"Live discovery failed ({state}). Showing the offline list of "
        f"{count} model(s). Press Refresh to retry."
        if count
        else f"Live discovery failed ({state}). Press Refresh to retry."
    )


def _refresh_notice(provider: str, entry: dict) -> str:
    state = str((entry.get("status") or {}).get("status") or "")
    count = len(entry.get("models") or [])
    if state == "ok":
        return f"{sym.OP_REFRESH} {provider}: {count} models discovered."
    if state == "no_key":
        return f"{sym.STATE_FAILED} No API key for {provider}; the offline list is shown."
    if state == "incomplete":
        return (
            f"{sym.STATE_FAILED} Discovery did not finish; the partial result was "
            "discarded."
        )
    return f"{sym.STATE_FAILED} Discovery failed ({state or 'error'})."


async def _show_loading(event, text: str) -> None:
    """Show an honest loading line on the SAME panel before a network read."""
    if event is None:
        return
    try:
        await event.edit(text)
    except asyncio.CancelledError:
        raise
    except Exception:
        return


def _model_index(raw: str, length: int) -> int:
    """A button's own list index, or a refusal (never a guessed model)."""
    try:
        index = int(str(raw or "").strip())
    except (TypeError, ValueError) as exc:
        raise TaskWizardError("choose one of the listed models") from exc
    if not 0 <= index < length:
        raise TaskWizardError("the model catalog changed; open the list again")
    return index


def _render_model_step(builder, lines: list[str], draft: TaskDraft, step: str) -> None:
    """Render the model-routing pages from the draft and the live catalog."""
    routing = task_wizard.task_model_routing
    manual = draft.model_mode == routing.ROUTING_MANUAL
    if step == STEP_MODEL:
        lines.append("Which AI model should generate this task's content?")
        lines.append("")
        lines.append(f"**Mode:** {'Manual selection' if manual else 'Auto (default routing)'}")
        if manual:
            lines.append(
                f"**Primary:** {draft.model_provider or '— none —'}"
                f"/{draft.model_name or '— none —'}"
            )
            lines.append(f"**Fallback:** {'On' if draft.fallback_enabled else 'Off'}")
            if draft.fallback_enabled:
                scope = (
                    "same provider"
                    if draft.fallback_scope == routing.FALLBACK_SCOPE_SAME_PROVIDER
                    else "cross-provider"
                )
                lines.append(f"**Scope:** {scope}")
                lines.append("**Order:**")
                if draft.model_provider and draft.model_name:
                    lines.append(f"1. {draft.model_provider}/{draft.model_name} (primary)")
                for number, (provider, model) in enumerate(draft.fallback_entries, start=2):
                    lines.append(f"{number}. {provider}/{model}")
                if not draft.fallback_entries:
                    lines.append(
                        "_No manual alternates — uses the shared Model Testing pool "
                        "when Automatic Fallback is enabled._"
                    )
        problem = task_wizard.routing_problem(draft)
        if problem and manual and draft.model_name:
            lines.append("")
            lines.append(f"_{problem}_")
        builder.add_row(
            "Auto (default routing)", "action:taskloom_wizard:set:model_mode:auto"
        )
        builder.add_row(
            "Manual: choose provider…", "action:taskloom_wizard:set:model_mode:manual"
        )
        if manual and draft.model_provider:
            builder.add_row(
                "Choose the exact model…",
                f"action:taskloom_wizard:step:{STEP_MODEL_NAME}",
            )
            builder.add_row(
                "Fallback: " + ("Off" if draft.fallback_enabled else "On"),
                "action:taskloom_wizard:set:model_fallback:"
                + ("0" if draft.fallback_enabled else "1"),
            )
            if draft.fallback_enabled:
                same_scope = (
                    draft.fallback_scope == routing.FALLBACK_SCOPE_SAME_PROVIDER
                )
                builder.add_row(
                    "Scope: cross-provider" if same_scope else "Scope: same provider",
                    "action:taskloom_wizard:set:model_scope:"
                    + ("cross" if same_scope else "same"),
                )
                if len(draft.fallback_entries) < routing.MAX_FALLBACKS:
                    builder.add_row(
                        "Add fallback…",
                        f"action:taskloom_wizard:step:{STEP_MODEL_FB_PROVIDER}",
                    )
                for position, (provider, model) in enumerate(draft.fallback_entries):
                    number = position + 1
                    lines.append(f"_{number}. {provider}/{model}_")
                    if position > 0:
                        builder.add_row(
                            f"Up {number}",
                            f"action:taskloom_wizard:set:fb_up:{position}",
                        )
                    if position + 1 < len(draft.fallback_entries):
                        builder.add_row(
                            f"Down {number}",
                            f"action:taskloom_wizard:set:fb_down:{position}",
                        )
                    builder.add_row(
                        f"Remove {number}",
                        f"action:taskloom_wizard:set:fb_del:{position}",
                    )
        builder.add_row(
            sym.label(sym.OP_BACK, "Back"),
            f"action:taskloom_wizard:step:{_wizard_back_step(draft, STEP_DETAILS)}",
        )
        return
    if step in (STEP_MODEL_PROVIDER, STEP_MODEL_FB_PROVIDER):
        fallback = step == STEP_MODEL_FB_PROVIDER
        lines.append(
            "Choose the fallback provider." if fallback else "Choose the primary provider."
        )
        lines.append("")
        choices = _provider_choices()
        if not choices:
            lines.append("_No AI provider is supported in this build._")
        verb = "fb_provider" if fallback else "model_provider"
        for index, item in enumerate(choices):
            builder.add_row(
                item["display_name"], f"action:taskloom_wizard:set:{verb}:{index}"
            )
        builder.add_row(
            sym.label(sym.OP_BACK, "Back"),
            f"action:taskloom_wizard:step:{STEP_MODEL}",
        )
        return
    fallback = step == STEP_MODEL_FB_NAME
    provider = draft.fallback_pick_provider if fallback else draft.model_provider
    lines.append(f"Choose the exact model from {provider or '—'}.")
    lines.append("")
    models = _model_choices(provider)
    page_size = max(1, int(routing.MAX_MODEL_CHOICES))
    total_pages = max(1, (len(models) + page_size - 1) // page_size)
    page = max(0, min(int(draft.model_page or 0), total_pages - 1))
    start = page * page_size
    page_models = models[start:start + page_size]
    if models:
        lines.append(f"_{len(models)} models · page {page + 1}/{total_pages}_")
    state_line = _catalog_state_line(
        provider, _model_catalog_status(provider), len(models)
    )
    if state_line:
        lines.append("")
        lines.append(f"_{state_line}_")
    if not models:
        lines.append("")
        lines.append("_No chat model catalog is available for this provider._")
    verb = "fb_model" if fallback else "model_name"
    for offset, model in enumerate(page_models):
        index = start + offset
        builder.add_row(model[:48], f"action:taskloom_wizard:set:{verb}:{index}")
    if page > 0:
        builder.add_row(
            sym.label(sym.OP_BACK, "Previous models"),
            f"action:taskloom_wizard:set:model_page:{page - 1}",
        )
    if page + 1 < total_pages:
        builder.add_row(
            sym.label(sym.OP_NEXT, "More models"),
            f"action:taskloom_wizard:set:model_page:{page + 1}",
        )
    builder.add_row(
        sym.label(sym.OP_REFRESH, "Refresh model catalog"),
        f"action:taskloom_wizard:refresh_models:{step}",
    )
    builder.add_row(
        sym.label(sym.OP_BACK, "Back"),
        f"action:taskloom_wizard:step:{STEP_MODEL}",
    )


def _apply_model_setting(draft: TaskDraft, field: str, raw: str) -> TaskDraft:
    """Apply ONE model-routing choice; every value comes from the catalog."""
    routing = task_wizard.task_model_routing
    if field == "model_mode":
        mode = (raw or "").strip()
        if mode == routing.ROUTING_AUTO:
            return draft.updated(
                model_mode=routing.ROUTING_AUTO,
                model_provider="",
                model_name="",
                fallback_enabled=False,
                fallback_entries=(),
                fallback_pick_provider="",
                model_page=0,
                step=STEP_MODEL,
                notice="",
            )
        if mode != routing.ROUTING_MANUAL:
            raise TaskWizardError("unknown model mode")
        if not _provider_choices():
            raise TaskWizardError("no AI provider is supported in this build")
        return draft.updated(
            model_mode=routing.ROUTING_MANUAL,
            model_page=0,
            step=STEP_MODEL_PROVIDER,
            notice="",
        )
    if field == "model_provider":
        choices = _provider_choices()
        provider = choices[_model_index(raw, len(choices))]["name"]
        entries = draft.fallback_entries
        notice = ""
        if draft.fallback_scope == routing.FALLBACK_SCOPE_SAME_PROVIDER:
            kept = tuple(entry for entry in entries if entry[0] == provider)
            if len(kept) != len(entries):
                entries = kept
                notice = (
                    "Same-provider fallback removed entries from another "
                    "provider; add them again or switch the scope."
                )
        return draft.updated(
            model_provider=provider,
            model_name="",
            fallback_entries=entries,
            model_page=0,
            step=STEP_MODEL_NAME,
            notice=notice,
        )
    if field == "model_name":
        models = _model_choices(draft.model_provider)
        model = models[_model_index(raw, len(models))]
        trial = draft.updated(model_name=model, step=STEP_MODEL, notice="")
        problem = task_wizard.routing_problem(trial)
        if problem:
            raise TaskWizardError(problem)
        return trial
    if field == "model_page":
        try:
            page = int(str(raw or "").strip())
        except (TypeError, ValueError) as exc:
            raise TaskWizardError("choose one of the listed model pages") from exc
        return draft.updated(model_page=max(0, page), notice="")
    if field == "model_fallback":
        enabled = raw.strip() == "1"
        return draft.updated(
            fallback_enabled=enabled,
            fallback_entries=draft.fallback_entries if enabled else (),
            step=STEP_MODEL,
            notice="",
        )
    if field == "model_scope":
        scope = routing.FALLBACK_SCOPE_SAME_PROVIDER if raw.strip() in {"same", "same_provider"} else routing.FALLBACK_SCOPE_CROSS_PROVIDER
        entries = draft.fallback_entries
        notice = ""
        if scope == routing.FALLBACK_SCOPE_SAME_PROVIDER:
            kept = tuple(entry for entry in entries if entry[0] == draft.model_provider)
            if len(kept) != len(entries):
                entries = kept
                notice = "Same-provider scope removed entries from another provider."
        return draft.updated(
            fallback_scope=scope, fallback_entries=entries, step=STEP_MODEL, notice=notice
        )
    if field == "fb_provider":
        choices = _provider_choices()
        provider = choices[_model_index(raw, len(choices))]["name"]
        if draft.fallback_scope == routing.FALLBACK_SCOPE_SAME_PROVIDER and provider != draft.model_provider:
            raise TaskWizardError(
                "same-provider fallback only accepts the primary provider's models"
            )
        return draft.updated(
            fallback_pick_provider=provider,
            model_page=0,
            step=STEP_MODEL_FB_NAME,
            notice="",
        )
    if field == "fb_model":
        models = _model_choices(draft.fallback_pick_provider)
        model = models[_model_index(raw, len(models))]
        entries = list(draft.fallback_entries) + [(draft.fallback_pick_provider, model)]
        trial = draft.updated(
            fallback_entries=tuple(entries),
            fallback_pick_provider="",
            model_page=0,
            step=STEP_MODEL,
            notice="",
        )
        problem = task_wizard.routing_problem(trial)
        if problem:
            raise TaskWizardError(problem)
        return trial
    if field in ("fb_up", "fb_down", "fb_del"):
        entries = list(draft.fallback_entries)
        position = _model_index(raw, len(entries))
        if field == "fb_del":
            entries.pop(position)
        else:
            target = position - 1 if field == "fb_up" else position + 1
            if not 0 <= target < len(entries):
                raise TaskWizardError("that fallback is already at the edge of the order")
            entries[position], entries[target] = entries[target], entries[position]
        return draft.updated(
            fallback_entries=tuple(entries), step=STEP_MODEL, notice=""
        )
    raise TaskWizardError("unknown model setting")


def _parse_weekly(text: str) -> tuple[int, str]:
    raw = " ".join((text or "").split())
    if not raw:
        raise TaskWizardError("enter a weekday and time, e.g. Monday 09:00")
    head, _, tail = raw.partition(" ")
    weekday: int | None = None
    for index, name in enumerate(WEEKDAYS):
        if head.casefold() == name.casefold():
            weekday = index
            break
    if weekday is None and head.isdigit() and 0 <= int(head) <= 6:
        weekday = int(head)
    if weekday is None:
        raise TaskWizardError("enter a weekday name (Monday–Sunday) followed by a time")
    hour, minute = task_wizard.parse_clock(tail)
    return weekday, f"{hour:02d}:{minute:02d}"


_INPUT_PROMPTS = {
    "source": "**Character / source**\n\nSend the exact name, or `none` to clear.\n\n_Reply below._",
    "maxlen": "**Maximum length**\n\nSend a whole number of characters (inclusive maximum), or `none` to clear.\n\n_Reply below._",
    "text": "**Content text**\n\nSend the exact text this task should use.\n\n_Reply below._",
    "interval": "**Interval**\n\nSend the number of minutes between runs (e.g. `2`).\n\n_Reply below._",
    "daily": "**Daily time**\n\nSend the local time as HH:MM (e.g. `09:30`).\n\n_Reply below._",
    "weekly": "**Weekly time**\n\nSend a weekday and time (e.g. `Monday 09:30`).\n\n_Reply below._",
    "once": "**Start time**\n\nSend the local start as YYYY-MM-DD HH:MM (e.g. `2026-09-20 09:30`).\n\n_Reply below._",
    "tz": "**Timezone**\n\nSend an IANA timezone (e.g. `Asia/Tehran`).\n\n_Reply below._",
    "delete_after": (
        "**Delete after delay**\n\nSend a whole number of minutes (1–1440) "
        "to wait after the message is sent.\n\n_Reply below._"
    ),
    "font": (
        "**Display font**\n\n"
        "Send one of:\n`"
        + "`\n`".join(FONT_KEYS)
        + "`\n\nor `none` to use the system font.\n\n_Reply below._"
    ),
}


def _global_language() -> str:
    """The owner's global content language, for honest review rendering only."""
    from backend.ai import language as language_ai

    return language_ai.global_preference(_OWNER_ID)


def register(client, owner_id: int, tz_str: str) -> None:
    global _DEFAULT_TZ, _OWNER_ID
    _DEFAULT_TZ = tz_str if task_wizard.valid_timezone(tz_str or "") else "UTC"
    _OWNER_ID = int(owner_id or 0)
    try:
        register_panel("taskloom", _taskloom_panel, parent="ai", title=sym.label(sym.ICON_LIBRARY, "Taskloom"))
        register_inline_builder("taskloom", _taskloom_inline_builder)
        register_panel("taskloom_task", _task_detail_panel, parent="taskloom", title="Task")
        register_inline_builder("taskloom_task", _task_detail_inline_builder)
        register_action("taskloom_pause", _pause_action)
        register_action("taskloom_resume", _resume_action)
        register_action("taskloom_complete", _complete_action)
        register_action("taskloom_delete", _delete_action)
        register_action("taskloom_toggle", _taskloom_toggle_action)
        register_action("taskloom_bulk", _taskloom_bulk_action)
        register_action("taskloom_bulk_delete", _taskloom_bulk_delete_confirm)
        register_panel(_WIZARD_PANEL, _wizard_panel, parent="taskloom", title=sym.label(sym.OP_CREATE, "New task"))
        register_inline_builder(_WIZARD_PANEL, _wizard_inline_builder)
        register_action("taskloom_wizard", _wizard_action)
        for field, prompt in _INPUT_PROMPTS.items():
            register_input(_WIZARD_PANEL, field, {
                "handler": _wizard_input_handler(field),
                "prompt": prompt,
                # A field input's "← Back" re-opens the wizard at the step that
                # opened it with the draft intact (the shared default). Editing
                # a field is not the same as abandoning the task, so the
                # explicit Cancel row really DISCARDS the draft — mode-aware in
                # the handler (edit → the task's detail view, create → the
                # Taskloom list).
                "extra_rows": ((sym.label(sym.STATE_FAILED, "Cancel"), "action:taskloom_wizard:cancel", DANGER),),
            })
        logger.info("Taskloom panels registered OK")
    except Exception as exc:
        logger.error("Taskloom registration FAILED: %s", exc)
