"""Deterministic Taskloom task-creation wizard contract.

The wizard is a CREATION UX, not a second task system. Structured owner
choices are mapped to the SAME ``TaskCandidate`` the natural-language path
produces, and the candidate is persisted through the SAME
``TaskCreationService`` — no second scheduler, executor, task repository, or
persistence path.

Only actions already valid for SCHEDULED execution are offered, and each
action's editable fields follow its registered tool contract:

    bio_set_text        per-occurrence generated content allowed
    username_set_text   per-occurrence generated content allowed
    send_message        static text only — the candidate contract requires a
                        bounded non-blank message body, so it cannot be
                        AI-generated per occurrence

For generated content the wizard composes the durable ``ai_instruction``
from the selected fields in a canonical phrasing that the existing
``preparation_policy.derive_policy`` parses deterministically (language,
inclusive maximum length, named source, source display). Source display is
an explicitly OPT-IN presentation flag whose default is OFF: a named source
constrains generation without putting its name on screen, and the instruction
only carries the show clause when the owner asked for it. The composition is
verified by round-tripping it through ``derive_policy`` before a candidate is
ever returned, so the review screen can only show constraints that are
actually enforced at occurrence time.

The wizard NEVER generates content at creation time: the occurrence path
generates and validates fresh content per run.

Module status: STATELESS. Every function is pure over an immutable draft;
the single per-owner in-progress draft lives in the Telegram handler.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.ai import language as language_ai
from backend.ai import task_model_routing
from backend.ai.preparation_policy import derive_policy
from backend.helper.symbols import (
    SCHEDULE_ONCE,
    SCHEDULE_INTERVAL,
    SCHEDULE_DAILY,
    SCHEDULE_WEEKLY,
)

MAX_TEXT_CHARS = 4096
MAX_SOURCE_CHARS = 64
MAX_LABEL_CHARS = 256
MAX_INTERVAL_MINUTES = 7 * 24 * 60
MAX_LENGTH_VALUE = 1000
#: The bounded post-send delete delay this wizard can express (one day, the
#: same cap the relative wait contract enforces).
MAX_DELETE_AFTER_MINUTES = 24 * 60
#: The ONE registered single-message delete action a wizard workflow may use.
DELETE_MESSAGE_ACTION = "delete_message_by_id"

STEP_ACTION = "action"
STEP_CONTENT = "content"
STEP_DETAILS = "details"
STEP_SCHEDULE = "schedule"
STEP_REVIEW = "review"
# Per-task model routing pages. Auto needs no page; manual walks provider ->
# primary model. Fallback alternatives are automatic, so there are no fallback
# provider/model pages or selectors.
STEP_MODEL = "model"
STEP_MODEL_PROVIDER = "model_provider"
STEP_MODEL_NAME = "model_name"
# EDIT-mode hub: the entry step of the editor, where each row jumps straight to
# the field it names (never used by the creation flow).
STEP_EDIT = "edit"

STATIC_MODE = "static"
AI_MODE = "ai"

#: What happens to a message this task sends. The default keeps it; the other
#: two build the SAME durable chain: send -> relative wait -> exact delete.
POST_SEND_KEEP = "keep"
POST_SEND_INSTANT = "instant"
POST_SEND_DELAY = "delay"
POST_SEND_VALUES = (POST_SEND_KEEP, POST_SEND_INSTANT, POST_SEND_DELAY)
POST_SEND_LABELS = {
    POST_SEND_KEEP: "Keep Message",
    POST_SEND_INSTANT: "Delete Instantly",
    POST_SEND_DELAY: "Delete After Delay",
}
#: "Instantly" still uses the durable path: two seconds is enough for Telegram
#: to return the sent message's identity, and the wait still begins only after
#: the send action completed.
INSTANT_DELETE_SECONDS = 2

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# Wizard language choice -> the word the deterministic policy recognizes.
# ("" = no language constraint; the existing "no language named" semantics.)
# Both come from the ONE shared catalog, so there is no second language list.
LANGUAGE_NAMES = language_ai.TASK_LANGUAGE_NAMES
LANGUAGE_POLICY = {
    code: word.casefold() for code, word in LANGUAGE_NAMES
}
LANGUAGE_WORDS = dict(LANGUAGE_NAMES)


def language_label(code: str = "", *, global_language: Any = None) -> str:
    """The review label for a task's language contract.

    An explicit choice is shown by name. No explicit choice means the task
    freezes the owner's global default at creation, so the review reports that
    effective default instead of an empty "Any".
    """
    if code:
        entry = language_ai.get(code)
        return entry.label if entry is not None else LANGUAGE_WORDS.get(code, code)
    if global_language is None:
        return "Global default"
    decision = language_ai.resolve(global_value=global_language)
    return f"{decision.label} (global default)"

# The durable clause that turns the opt-in source display ON. The
# deterministic policy recognizes it, so the flag cannot drift from what is
# actually enforced at occurrence time.
SHOW_SOURCE_CLAUSE = "show the source name"


class TaskWizardError(ValueError):
    """The wizard draft cannot produce a safe, deterministic task candidate."""


@dataclass(frozen=True)
class ActionDefinition:
    key: str
    button: str
    title: str
    tool: str
    instruction_verb: str
    ai_clause: str
    ai_noun: str

    @property
    def supports_ai(self) -> bool:
        return bool(self.ai_clause)


ACTION_DEFINITIONS: dict[str, ActionDefinition] = {
    "bio": ActionDefinition(
        "bio", "Bio update", "Update Bio", "bio_set_text",
        "update my bio", "with a randomly generated dialogue", "dialogue",
    ),
    "username": ActionDefinition(
        "username", "Username update", "Update Username", "username_set_text",
        "update my username", "with a randomly generated line", "line",
    ),
    "message": ActionDefinition(
        "message", "Write a message", "Write a message", "send_message",
        "write a message", "", "",
    ),
}
ACTION_ORDER = ("bio", "username", "message")
# Canonical registered tool -> wizard action key (edit-mode prefill).
_ACTION_BY_TOOL = {definition.tool: key for key, definition in ACTION_DEFINITIONS.items()}
SCHEDULE_TYPES = ("once", "interval", "daily", "weekly")
SCHEDULE_BUTTONS = (
    ("once", f"{SCHEDULE_ONCE} Once…"),
    ("interval", f"{SCHEDULE_INTERVAL} Every N minutes…"),
    ("daily", f"{SCHEDULE_DAILY} Daily…"),
    ("weekly", f"{SCHEDULE_WEEKLY} Weekly…"),
)


@dataclass(frozen=True)
class TaskDraft:
    """One in-progress wizard draft (per-owner UI state, no authority)."""

    action: str = ""
    step: str = STEP_ACTION
    content_mode: str = ""
    # Display label of the task being EDITED. Creation derives the label from
    # the action; an edit keeps the stored one so an untouched field (and an
    # untouched label) are never rewritten behind the owner's back.
    label: str = ""
    text: str = ""
    source: str = ""
    language: str = ""
    max_length: int | None = None
    # Presentation flag, default OFF: the source constrains generation but is
    # not displayed unless the owner explicitly asked for it.
    show_source: bool = False
    schedule_type: str = ""
    interval_minutes: int | None = None
    clock: str = ""
    weekday: int | None = None
    once_at: str = ""
    timezone: str = "UTC"
    notice: str = ""
    # Display-font key for a static message action (the canonical
    # ``backend.helper.font_style`` allow-list; no second Unicode system).
    font: str = "default"
    # The post-send choice. A custom delay is stored in whole minutes; the
    # fixed instant delete is two seconds. Both use the ONE deterministic
    # two-step workflow, which uses only registered actions.
    post_send: str = POST_SEND_KEEP
    delete_after_minutes: int = 0
    # Per-task AI model routing. ``auto`` keeps the existing default routing;
    # ``manual`` names one primary provider/model plus the Automatic Fallback
    # on/off toggle. Fallback models are never selected or stored here — the
    # runtime uses the shared Model Testing pool when the toggle is on. Every
    # value is validated against the provider catalog before it can be stored.
    model_mode: str = task_model_routing.ROUTING_AUTO
    model_provider: str = ""
    model_name: str = ""
    fallback_enabled: bool = False
    #: Page of the provider's complete model list currently shown. UI state
    #: only: the catalog is never truncated, and pagination makes every model
    #: reachable inside Telegram's bounded keyboard.
    model_page: int = 0
    # Non-zero when this draft is EDITING an existing task: the same draft
    # contract and the same CAS update path, never a second task definition.
    editing_task_id: int = 0
    editing_version: int = 0
    # Fingerprint of the stored DEFINITION this draft was opened from. Runtime
    # bookkeeping (next_run_at / status / version) can advance while the form
    # is open; a version mismatch whose definition still matches this base is
    # rebased safely, while a real definition edit elsewhere stays stale.
    editing_base: str = ""

    def updated(self, **changes: Any) -> "TaskDraft":
        return replace(self, **changes)


# ── field parsing (deterministic, bounded) ──────────────────────────────────


def valid_timezone(name: str) -> bool:
    if not isinstance(name, str) or not name.strip():
        return False
    if name.strip() == "UTC":
        return True
    try:
        ZoneInfo(name.strip())
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return False
    return True


def clean_source(text: str) -> str:
    raw = " ".join((text or "").split())
    if raw.lower() in {"none", "any", "clear", "off", "-"}:
        return ""
    if len(raw) > MAX_SOURCE_CHARS:
        raise TaskWizardError(f"the source must be at most {MAX_SOURCE_CHARS} characters")
    return raw


def parse_clock(text: str) -> tuple[int, int]:
    raw = " ".join((text or "").split()).replace("٫", ":")
    if not raw:
        raise TaskWizardError("enter a time as HH:MM")
    parts = raw.split(":")
    if len(parts) > 2:
        raise TaskWizardError("enter a time as HH:MM")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) == 2 else 0
    except ValueError as exc:
        raise TaskWizardError("enter a time as HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise TaskWizardError("the time must be between 00:00 and 23:59")
    return hour, minute


def parse_interval_minutes(text: str) -> int:
    try:
        minutes = int(" ".join((text or "").split()))
    except ValueError as exc:
        raise TaskWizardError("enter the interval as a whole number of minutes") from exc
    if not 1 <= minutes <= MAX_INTERVAL_MINUTES:
        raise TaskWizardError(f"the interval must be 1–{MAX_INTERVAL_MINUTES} minutes")
    return minutes


def parse_max_length(text: str) -> int | None:
    raw = " ".join((text or "").split()).lower()
    if raw in {"none", "any", "clear", "off", "-"}:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise TaskWizardError("enter the maximum length as a whole number") from exc
    if not 1 <= value <= MAX_LENGTH_VALUE:
        raise TaskWizardError(f"the maximum length must be 1–{MAX_LENGTH_VALUE} characters")
    return value


def post_send_label(behavior: str, delay_minutes: int = 0) -> str:
    """The selected behavior in one short review line."""
    if behavior == POST_SEND_INSTANT:
        return f"Delete after {INSTANT_DELETE_SECONDS} seconds"
    if behavior == POST_SEND_DELAY:
        if isinstance(delay_minutes, int) and not isinstance(delay_minutes, bool) and delay_minutes > 0:
            return f"Delete after {delay_minutes} minutes"
        return POST_SEND_LABELS[POST_SEND_DELAY]
    return POST_SEND_LABELS[POST_SEND_KEEP]


def parse_delete_after(text: str) -> int:
    """A bounded post-send delete delay in minutes (0 clears it)."""
    raw = " ".join((text or "").split()).lower()
    if raw in {"none", "never", "off", "clear", "-", "0"}:
        return 0
    try:
        value = int(raw)
    except ValueError as exc:
        raise TaskWizardError("enter the delete delay as a whole number of minutes") from exc
    if not 1 <= value <= MAX_DELETE_AFTER_MINUTES:
        raise TaskWizardError(
            f"the delete delay must be 1–{MAX_DELETE_AFTER_MINUTES} minutes, or 0 to keep the message"
        )
    return value


def draft_routing(draft: TaskDraft) -> dict[str, Any]:
    """The routing payload this draft would store (``{}`` = auto/default).

    A static task uses no model, so it never carries routing data.
    """
    if draft.content_mode != AI_MODE or draft.model_mode != task_model_routing.ROUTING_MANUAL:
        return {}
    return {
        "mode": task_model_routing.ROUTING_MANUAL,
        "provider": draft.model_provider,
        "model": draft.model_name,
        "fallback": bool(draft.fallback_enabled),
    }


def routing_label(draft: TaskDraft) -> str:
    """The selected routing in one owner-facing line (never a guess)."""
    return task_model_routing.describe(draft_routing(draft))


def routing_problem(draft: TaskDraft) -> str | None:
    """Why the selected routing cannot be stored, or ``None``."""
    try:
        task_model_routing.normalize_routing(draft_routing(draft))
    except task_model_routing.TaskModelRoutingError as exc:
        return str(exc)
    return None


def parse_once_at(text: str) -> str:
    raw = " ".join((text or "").split())
    for fmt in (
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            return datetime.strptime(raw, fmt).isoformat()
        except ValueError:
            continue
    raise TaskWizardError("enter the start as YYYY-MM-DD HH:MM")


# ── instruction composition (the durable content contract) ──────────────────


def valid_font_key(key: str) -> bool:
    """Whether *key* is on the canonical display-font allow-list."""
    from backend.helper.font_style import is_valid_font

    return is_valid_font((key or "").strip())


def font_preview(key: str) -> str:
    """The selected font's own deterministic preview (canonical transform)."""
    from backend.helper.font_style import apply_font, normalize_font_key

    return apply_font("Abc 123", normalize_font_key(key))


def font_label(key: str) -> str:
    """Human label for the selected font key ("Default" when unset)."""
    from backend.helper.font_style import DEFAULT_FONT_KEY, normalize_font_key

    normalized = normalize_font_key(key)
    return "Default" if normalized == DEFAULT_FONT_KEY else normalized


def build_instruction(draft: TaskDraft) -> str:
    """Compose the canonical ``ai_instruction`` for the selected fields.

    The composition is what the deterministic preparation policy parses at
    occurrence time; it is verified by ``_instruction_problem`` before any
    candidate is returned, so a value the policy cannot represent is a hard
    error instead of a silently unenforced review line.
    """
    definition = ACTION_DEFINITIONS.get(draft.action)
    if definition is None:
        raise TaskWizardError("choose an action first")
    if not definition.supports_ai:
        raise TaskWizardError(f"{definition.title} tasks require static text")
    clauses = [definition.instruction_verb, definition.ai_clause]
    if draft.language in LANGUAGE_WORDS:
        clauses.append(f"in {LANGUAGE_WORDS[draft.language]}")
    if draft.max_length is not None:
        clauses.append(f"at most {draft.max_length} characters")
    if draft.source and draft.show_source:
        clauses.append(SHOW_SOURCE_CLAUSE)
    if draft.source:
        clauses.append(f"from {draft.source}")
    return ", ".join(clause for clause in clauses if clause)


def _instruction_problem(draft: TaskDraft, instruction: str) -> str | None:
    """Round-trip guard: the policy must derive exactly what was selected."""
    policy = derive_policy(instruction)
    expected_language = LANGUAGE_POLICY.get(draft.language) if draft.language else None
    if policy.language != expected_language:
        return "the selected language cannot be represented in the task contract"
    if policy.max_length != draft.max_length:
        return "the selected maximum length cannot be represented in the task contract"
    if policy.show_source != draft.show_source:
        return "the source display preference cannot be represented in the task contract"
    if draft.source:
        if policy.source.casefold() != draft.source.casefold():
            return "the selected source cannot be represented in the task contract"
    elif policy.source:
        return "the task contract derived an unexpected source"
    return None


def instruction_problem(draft: TaskDraft) -> str | None:
    """Why the composed instruction cannot represent the selected fields.

    Independent of schedule completeness, so a single field (source,
    language, maximum length) can be validated the moment it is entered.
    """
    try:
        instruction = build_instruction(draft)
    except TaskWizardError as exc:
        return str(exc)
    return _instruction_problem(draft, instruction)


# ── candidate construction (no persistence) ─────────────────────────────────


def _schedule_payload(
    draft: TaskDraft, timezone: str, reference: datetime | None,
) -> dict[str, Any]:
    kind = draft.schedule_type
    if kind == "interval":
        minutes = draft.interval_minutes
        if not isinstance(minutes, int) or minutes <= 0:
            raise TaskWizardError("enter the interval in minutes")
        return {"seconds": minutes * 60}
    if kind == "daily":
        hour, minute = parse_clock(draft.clock)
        return {"hour": hour, "minute": minute, "timezone": timezone}
    if kind == "weekly":
        weekday = draft.weekday
        if not isinstance(weekday, int) or not 0 <= weekday <= 6:
            raise TaskWizardError("choose a weekday")
        hour, minute = parse_clock(draft.clock)
        return {"weekday": weekday, "hour": hour, "minute": minute, "timezone": timezone}
    if kind == "once":
        at = parse_once_at(draft.once_at)
        if reference is not None:
            moment = datetime.fromisoformat(at).replace(tzinfo=ZoneInfo(timezone))
            if reference.tzinfo is None:
                raise TaskWizardError("reference datetime must be timezone-aware")
            if moment <= reference:
                raise TaskWizardError("the start time must be in the future")
        return {"at": at, "timezone": timezone}
    raise TaskWizardError("choose a schedule (once, every N minutes, daily, or weekly)")


def _label(draft: TaskDraft, definition: ActionDefinition) -> str:
    if draft.editing_task_id and draft.label.strip():
        return draft.label.strip()[:MAX_LABEL_CHARS]
    if definition.key == "message":
        return (draft.text.strip() or "Message")[:MAX_LABEL_CHARS]
    return definition.title


def build_candidate(
    draft: TaskDraft, chat_id: int = 0, reference: datetime | None = None,
) -> dict[str, Any]:
    """Map a complete draft to the existing task candidate contract.

    Raises ``TaskWizardError`` with the first missing/invalid requirement, so
    the wizard can never create a task without a valid schedule or with a
    constraint the deterministic policy would not enforce.
    """
    definition = ACTION_DEFINITIONS.get(draft.action)
    if definition is None:
        raise TaskWizardError("choose an action (Bio, Username, or Message) first")
    mode = draft.content_mode
    if mode not in (AI_MODE, STATIC_MODE):
        raise TaskWizardError("choose a content mode")
    if mode == AI_MODE and not definition.supports_ai:
        raise TaskWizardError(f"{definition.title} tasks require static text")
    text = draft.text.strip()
    if mode == STATIC_MODE:
        if not text:
            raise TaskWizardError("static content text is required")
        if len(text) > MAX_TEXT_CHARS:
            raise TaskWizardError(f"static content must be at most {MAX_TEXT_CHARS} characters")
    timezone = " ".join((draft.timezone or "").split())
    if not valid_timezone(timezone):
        raise TaskWizardError("the timezone must be a valid IANA name")
    schedule = _schedule_payload(draft, timezone, reference)
    arguments: dict[str, Any] = {"text": "" if mode == AI_MODE else text}
    if mode == STATIC_MODE and definition.key == "message":
        # The display font travels as a bounded allow-listed key on the
        # action; the send tool applies the canonical transform at execution
        # time, so the stored definition stays the RAW text (re-editable and
        # never double-styled).
        from backend.helper.font_style import DEFAULT_FONT_KEY, normalize_font_key

        font = normalize_font_key(draft.font)
        if font != DEFAULT_FONT_KEY:
            arguments["font"] = font
    actions = [{"name": definition.tool, "arguments": arguments}]
    behavior = draft.post_send
    # Existing callers/tests set only the custom delay; it still means
    # "Delete After Delay" unless the owner explicitly chose another behavior.
    if behavior == POST_SEND_KEEP and draft.delete_after_minutes:
        behavior = POST_SEND_DELAY
    if definition.key != "message":
        if behavior != POST_SEND_KEEP:
            raise TaskWizardError(
                "post-send deletion requires a static message task"
            )
    elif behavior not in POST_SEND_VALUES:
        raise TaskWizardError("choose what happens to the sent message")
    elif behavior != POST_SEND_KEEP:
        if mode != STATIC_MODE:
            raise TaskWizardError(
                "deleting the sent message requires a static message task"
            )
        minutes = draft.delete_after_minutes
        if behavior == POST_SEND_INSTANT:
            seconds = INSTANT_DELETE_SECONDS
        else:
            if (
                isinstance(minutes, bool)
                or not isinstance(minutes, int)
                or not 1 <= minutes <= MAX_DELETE_AFTER_MINUTES
            ):
                raise TaskWizardError(
                    f"the delete delay must be 1–{MAX_DELETE_AFTER_MINUTES} minutes"
                )
            seconds = minutes * 60
        # The EXACT id and chat the send produced: bounded references to action
        # 1's declared output. The wait is RELATIVE, so every recurrence waits
        # its own delay. No chat history is searched.
        actions.append(
            {
                "name": DELETE_MESSAGE_ACTION,
                "arguments": {
                    "message_id": {"$ref": {"action": 1, "field": "message_id"}},
                    "chat_id": {"$ref": {"action": 1, "field": "chat_id"}},
                },
                "not_before_seconds": seconds,
            }
        )
    candidate: dict[str, Any] = {
        "label": _label(draft, definition),
        "schedule_type": draft.schedule_type,
        "schedule": schedule,
        "timezone": timezone,
        "actions": actions,
        "notification_destination": (
            {"chat_id": int(chat_id)}
            if definition.key == "message" and isinstance(chat_id, int) and chat_id != 0
            else {}
        ),
    }
    if mode == AI_MODE:
        instruction = build_instruction(draft)
        problem = _instruction_problem(draft, instruction)
        if problem:
            raise TaskWizardError(problem)
        candidate["ai_instruction"] = instruction
        problem = routing_problem(draft)
        if problem:
            raise TaskWizardError(problem)
        candidate["model_routing"] = draft_routing(draft)
    else:
        # A static task runs no model, so it never stores routing data. The
        # key is still present on an EDIT so switching to a static task clears
        # a previously stored preference instead of leaving it behind.
        candidate["model_routing"] = {}
    return candidate


def missing_requirement(
    draft: TaskDraft, chat_id: int = 0, reference: datetime | None = None,
) -> str | None:
    """The first reason this draft cannot create a task, or ``None``."""
    try:
        build_candidate(draft, chat_id, reference)
    except TaskWizardError as exc:
        return str(exc)
    return None


# ── edit-mode prefill (from a STORED task definition) ───────────────────────

def definition_fingerprint(task: Any) -> str:
    """Canonical digest of the editable DEFINITION of one stored task.

    Runtime-only fields (version, status, next_run_at, timestamps) are
    deliberately excluded: the scheduler advancing a boundary must not make a
    user's open edit form stale. Any field an edit can change is included so a
    genuine concurrent definition change still fails the CAS check.
    """
    raw_routing = getattr(task, "model_routing", None) or {}
    try:
        routing = task_model_routing.normalize_routing(
            raw_routing, require_catalog=False
        )
    except task_model_routing.TaskModelRoutingError:
        routing = raw_routing
    payload = {
        "label": str(getattr(task, "label", "") or ""),
        "schedule_type": str(getattr(task, "schedule_type", "") or ""),
        "schedule": dict(getattr(task, "schedule", None) or {}),
        "timezone": str(getattr(task, "timezone", "") or ""),
        "actions": list(getattr(task, "actions", None) or []),
        "ai_instruction": getattr(task, "ai_instruction", None),
        "model_routing": routing,
        "notification_destination": dict(
            getattr(task, "notification_destination", None) or {}
        ),
    }
    encoded = json.dumps(
        payload, sort_keys=True, default=str, ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()

def draft_from_task(task: Any, *, step: str = STEP_SCHEDULE) -> TaskDraft:
    """Prefill a draft from the owner's OWN stored task definition.

    Only persisted, already-validated values are used — never a value inferred
    from an untrusted request. The returned draft carries ``editing_task_id`` /
    ``editing_version`` so the SAME ``build_candidate`` output is persisted
    through the existing CAS update instead of a create.

    Raises ``TaskWizardError`` for a definition this wizard cannot faithfully
    represent (an event trigger, an unknown action). It never silently
    converts one shape into another.
    """
    actions = getattr(task, "actions", None) or []
    first = actions[0] if actions and isinstance(actions[0], dict) else {}
    tool = str(first.get("name") or "")
    key = _ACTION_BY_TOOL.get(tool)
    if key is None:
        raise TaskWizardError("this task's action cannot be edited here")
    definition = ACTION_DEFINITIONS[key]
    # A chain this editor cannot FAITHFULLY reproduce is refused instead of
    # being silently reduced to its first action (which would delete a real
    # part of the owner's definition on save).
    post_send = POST_SEND_KEEP
    delete_after_minutes = 0
    if len(actions) > 2:
        raise TaskWizardError("this task's action chain cannot be edited here")
    if len(actions) == 2:
        follow = actions[1] if isinstance(actions[1], dict) else {}
        follow_args = follow.get("arguments") if isinstance(follow.get("arguments"), dict) else {}
        seconds = follow.get("not_before_seconds")
        expected_message = {"$ref": {"action": 1, "field": "message_id"}}
        expected_chat = {"$ref": {"action": 1, "field": "chat_id"}}
        if (
            key != "message"
            or follow.get("name") != DELETE_MESSAGE_ACTION
            or follow_args.get("message_id") != expected_message
            or (
                follow_args.get("chat_id") is not None
                and follow_args.get("chat_id") != expected_chat
            )
            or isinstance(seconds, bool)
            or not isinstance(seconds, int)
        ):
            raise TaskWizardError("this task's action chain cannot be edited here")
        if seconds == INSTANT_DELETE_SECONDS:
            post_send = POST_SEND_INSTANT
        elif (
            seconds % 60 == 0
            and 1 <= seconds // 60 <= MAX_DELETE_AFTER_MINUTES
        ):
            post_send = POST_SEND_DELAY
            delete_after_minutes = seconds // 60
        else:
            raise TaskWizardError("this task's delete delay cannot be edited here")
    arguments = first.get("arguments") if isinstance(first.get("arguments"), dict) else {}
    instruction = getattr(task, "ai_instruction", None)
    if isinstance(instruction, str) and instruction.strip():
        if not definition.supports_ai:
            raise TaskWizardError("this task's action requires static text")
        policy = derive_policy(instruction)
        # A definition this editor cannot FAITHFULLY reproduce is refused
        # instead of silently rewritten: recomposing the instruction would drop
        # a constraint the editor has no field for, changing a value the owner
        # never touched.
        if policy.quote_exact:
            raise TaskWizardError(
                "this task asks for an exact canonical quote, a contract that fails "
                "closed and cannot be represented by this editor"
            )
        if policy.exact_length is not None:
            raise TaskWizardError(
                "this task requires an EXACT character length; this editor can only "
                "express a maximum, so editing it would change the requirement"
            )
        mode = AI_MODE
        language = next(
            (code for code, word in LANGUAGE_POLICY.items() if word == policy.language), ""
        )
        source = policy.source or ""
        max_length = policy.max_length
        show_source = bool(policy.source) and policy.show_source
    else:
        if not definition.supports_ai and not str(arguments.get("text") or "").strip():
            raise TaskWizardError("this task has no editable text")
        mode, language, source, max_length, show_source = STATIC_MODE, "", "", None, False
    schedule_type = str(getattr(task, "schedule_type", "") or "")
    if schedule_type not in SCHEDULE_TYPES:
        raise TaskWizardError("this task's schedule cannot be edited here")
    schedule = getattr(task, "schedule", None) or {}
    interval_minutes: int | None = None
    clock = ""
    weekday: int | None = None
    once_at = ""
    if schedule_type == "interval":
        seconds = schedule.get("seconds")
        if isinstance(seconds, (int, float)) and int(seconds) > 0 and int(seconds) % 60 == 0:
            interval_minutes = int(seconds) // 60
    elif schedule_type in ("daily", "weekly"):
        if "hour" in schedule:
            clock = f"{int(schedule['hour']):02d}:{int(schedule.get('minute', 0)):02d}"
        if schedule_type == "weekly" and isinstance(schedule.get("weekday"), int):
            weekday = int(schedule["weekday"])
    elif schedule_type == "once":
        once_at = str(schedule.get("at") or "")
    from backend.helper.font_style import DEFAULT_FONT_KEY, normalize_font_key

    stored_routing: dict[str, Any] = {}
    raw_routing = getattr(task, "model_routing", None)
    if raw_routing:
        try:
            # Reopening an existing task shows the STORED route even while the
            # catalog is degraded; the save path re-proves the catalog pair.
            stored_routing = task_model_routing.normalize_routing(
                raw_routing, require_catalog=False
            )
        except task_model_routing.TaskModelRoutingError as exc:
            raise TaskWizardError(
                f"this task's stored model routing is invalid: {exc}"
            ) from exc

    return TaskDraft(
        action=key,
        step=step,
        content_mode=mode,
        label=str(getattr(task, "label", "") or ""),
        text=str(arguments.get("text") or ""),
        font=normalize_font_key(arguments.get("font")) if arguments.get("font") else DEFAULT_FONT_KEY,
        post_send=post_send,
        delete_after_minutes=delete_after_minutes,
        source=source,
        language=language,
        max_length=max_length,
        show_source=show_source,
        schedule_type=schedule_type,
        interval_minutes=interval_minutes,
        clock=clock,
        weekday=weekday,
        once_at=once_at,
        timezone=str(getattr(task, "timezone", "") or "UTC"),
        model_mode=stored_routing.get("mode", task_model_routing.ROUTING_AUTO),
        model_provider=stored_routing.get("provider", ""),
        model_name=stored_routing.get("model", ""),
        fallback_enabled=bool(stored_routing.get("fallback")),
        editing_task_id=int(getattr(task, "id", 0) or 0),
        editing_version=int(getattr(task, "version", 1) or 1),
        editing_base=definition_fingerprint(task),
    )


# ── review rendering (derived from the candidate, never from the draft) ─────


def schedule_summary(schedule_type: str, schedule: dict[str, Any]) -> str:
    if schedule_type == "interval":
        seconds = int(schedule.get("seconds") or 0)
        if seconds and seconds % 60 == 0:
            minutes = seconds // 60
            return f"Every {minutes} minute" + ("s" if minutes != 1 else "")
        return f"Every {seconds} seconds"
    if schedule_type == "daily":
        return f"Daily at {int(schedule.get('hour', 0)):02d}:{int(schedule.get('minute', 0)):02d}"
    if schedule_type == "weekly":
        weekday = int(schedule.get("weekday", 0))
        clock = f"{int(schedule.get('hour', 0)):02d}:{int(schedule.get('minute', 0)):02d}"
        return f"Weekly on {WEEKDAYS[weekday]} at {clock}"
    if schedule_type == "once":
        return "Once at " + str(schedule.get("at", "")).replace("T", " ")[:16]
    return "Not set"


def first_run_summary(schedule_type: str, schedule: dict[str, Any]) -> str:
    """Truthful statement of the schedule contract's first-run semantics."""
    if schedule_type == "interval":
        return "one interval from now"
    if schedule_type == "once":
        return f"{str(schedule.get('at', '')).replace('T', ' ')[:16]} ({schedule.get('timezone', '')})"
    if schedule_type == "daily":
        return f"next {int(schedule.get('hour', 0)):02d}:{int(schedule.get('minute', 0)):02d} ({schedule.get('timezone', '')})"
    if schedule_type == "weekly":
        weekday = int(schedule.get("weekday", 0))
        clock = f"{int(schedule.get('hour', 0)):02d}:{int(schedule.get('minute', 0)):02d}"
        return f"next {WEEKDAYS[weekday]} {clock} ({schedule.get('timezone', '')})"
    return "—"


def review_lines(
    draft: TaskDraft,
    chat_id: int = 0,
    reference: datetime | None = None,
    *,
    global_language: Any = None,
) -> list[tuple[str, str]]:
    """The review screen: every row derived from the ACTUAL candidate."""
    candidate = build_candidate(draft, chat_id, reference)
    definition = ACTION_DEFINITIONS[draft.action]
    lines: list[tuple[str, str]] = [("Action", definition.title)]
    instruction = candidate.get("ai_instruction")
    if isinstance(instruction, str):
        policy = derive_policy(instruction)
        lines.append(("Content", f"Random generated {definition.ai_noun} (fresh each run)"))
        lines.append(("Source", policy.source or "Any"))
        explicit = next(
            (code for code, word in LANGUAGE_POLICY.items() if word == policy.language),
            "",
        )
        lines.append((
            "Language",
            language_label(explicit, global_language=global_language),
        ))
        lines.append((
            "Maximum length",
            f"at most {policy.max_length} characters" if policy.max_length else "Any",
        ))
        if policy.source:
            lines.append(("Show source", "Yes" if policy.show_source else "No"))
        lines.append(("Model", routing_label(draft)))
        routing = draft_routing(draft)
        if routing:
            lines.append((
                "Automatic Fallback",
                "On" if routing["fallback"] else "Off",
            ))
    else:
        lines.append(("Content", f'Static text: "{candidate["actions"][0]["arguments"]["text"]}"'))
        font = candidate["actions"][0]["arguments"].get("font")
        if font:
            lines.append(("Font", f"{font_label(font)} · {font_preview(font)}"))
        sent_actions = candidate["actions"]
        if len(sent_actions) > 1:
            seconds = int(sent_actions[1].get("not_before_seconds") or 0)
            after_send = (
                f"Delete after {INSTANT_DELETE_SECONDS} seconds"
                if seconds == INSTANT_DELETE_SECONDS
                else f"Delete after {seconds // 60} minutes"
            )
        else:
            after_send = POST_SEND_LABELS[POST_SEND_KEEP]
        lines.append(("After send", after_send))
    lines.append(("Schedule", schedule_summary(candidate["schedule_type"], candidate["schedule"])))
    lines.append(("Timezone", candidate["timezone"]))
    lines.append(("First run", first_run_summary(candidate["schedule_type"], candidate["schedule"])))
    return lines
