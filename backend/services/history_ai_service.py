"""
History AI service — LLM translation and summarization of Telegram history.

This is the orchestration boundary for the two explicit history operations the
owner can ask for:

    "translate the last 500 messages"
    "summarize the last 1000 messages"

Layering:

    Telegram -> backend/telegram_api -> backend/services/history_service.py
             -> this module (chunk + LLM map + LLM reduce)
             -> backend/ai/tools/history_ai.py (thin tools)

Rules this module exists to enforce:

  * Telegram history comes EXCLUSIVELY from ``backend/services/history_service``.
    No Telethon import, no ``iter_messages``, no cursor handling here.
  * Provenance eligibility is NOT re-implemented here. The history service
    already excludes AI-provenance-bearing messages (and strips the marker), so
    this module never inspects the marker.
  * Both operations are genuine LLM work through the existing
    ``ProviderManager`` (``manager.chat``), exactly like
    ``backend/ai/task_interpreter.py`` does for task interpretation. There is no
    local extractive/frequency/keyword "summarizer" and no heuristic translation.
  * Chunking keeps a single request inside the existing architecture: the
    history is cut into chunks whose size is derived from the project's own
    token estimator, the context budget and the active provider's output budget.
    The map phase is PACED (``MAX_CALL_SPACING_S``) and bounded to
    ``MAP_CONCURRENCY`` calls in flight, so a large history never arrives at a
    provider as a burst — the burst is what used to trip a 429, and the provider
    manager then cools that provider down for 60s, failing the whole operation.
    The whole operation is bounded by a budget derived from the request's own
    envelope (``AIRequest.timeout_s``, threaded through
    ``ToolContext.extra["request_timeout_s"]``). Inside that budget every single
    provider call is bounded by :func:`call_timeout` — the provider safety
    ceiling intersected with the time left in the operation — so no step of a
    long operation is cut back to the bare provider HTTP timeout and no call is
    ever unbounded.
  * Failures are honest: a retrieval, provider, or budget failure returns
    ``success=False`` with the real reason. Partial work is never presented as a
    completed translation or summary.
"""
from __future__ import annotations
from backend.helper import symbols as sym

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from backend.ai import language as language_ai
from backend.ai import latency as ai_latency
from backend.ai.prompt.budget import (
    DEFAULT_MAX_CONTEXT_TOKENS,
    estimate_tokens_script_aware,
)
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.task_trace import occurrence_trace
from backend.services import history_policy, history_service
from backend.services.history_service import HistoryError, HistoryMessage

logger = logging.getLogger(__name__)

TRANSLATE = "translate"
SUMMARIZE = "summarize"

#: Below this many messages a request is not worth chunking at all.
DEFAULT_COUNT = 100

#: Envelope assumed only when a caller supplies none. It mirrors the handler's
#: long-running execution backstop (``ai_unified._AI_EXECUTE_TIMEOUT``) because
#: these tools are declared ``long_running`` — the authoritative value is always
#: the caller's own (``AIRequest.timeout_s``, threaded through
#: ``ToolContext.extra["request_timeout_s"]``), so a tighter caller stays
#: tighter; this default must not silently refuse work the caller would allow.
DEFAULT_ENVELOPE_S = 240.0
#: Time inside the envelope reserved for retrieval, the initial provider round
#: and final delivery. Only the remainder may be spent on chunked LLM work.
ENVELOPE_RESERVE_S = 20.0
#: Floor for the LLM budget, so a very small envelope still allows one call.
MIN_LLM_BUDGET_S = 20.0
#: Concurrency of the map phase. Bounded to 2 so a large history never puts a
#: burst of simultaneous requests on one provider (the 429 that follows is
#: expensive: ``providers/manager/health.py::DEFAULT_COOLDOWN_SECONDS`` cools
#: that provider down for 60s, which then fails the rest of the operation).
MAP_CONCURRENCY = 2
#: Minimum interval between two map-call starts. This is the rate-limit guard:
#: the old behaviour fired every chunk at once. 5s spacing holds a big request
#: to at most ~12 provider calls per minute, below the per-minute quotas of the
#: providers this project supports (e.g. Gemini free tier 15 RPM).
MAX_CALL_SPACING_S = 5.0
#: Latency assumed for ONE provider call when pacing the map phase and sizing
#: how many calls fit a budget. Mirrors
#: ``backend/ai/task_interpreter.py::INTERPRET_TIMEOUT_SECONDS`` and
#: ``ProviderConfig.timeout`` (30s), the provider HTTP bound — i.e. a typical
#: call. This is a PACING assumption, not the bound a call actually runs under:
#: that is :func:`call_timeout`.
ASSUMED_CALL_LATENCY_S = 30.0
#: Finite safety ceiling for ONE provider call, derived from the operation's own
#: default envelope (half of it): a single call may never consume the whole
#: operation, but it must be allowed to exceed the provider HTTP bound, because
#: ``ProviderManager.chat`` walks a model-level candidate chain — every candidate
#: contributing its configured model and then a retry — so one successful call's
#: wall time is not one HTTP timeout. The effective per-call timeout is
#: ``min(this, time left in the operation)``.
PROVIDER_CALL_SAFETY_TIMEOUT_S = DEFAULT_ENVELOPE_S / 2
#: A provider call is not worth starting with less time left than one pacing
#: interval: the operation fails honestly instead of starting work it cannot
#: finish before its deadline.
MIN_PROVIDER_CALL_TIMEOUT_S = MAX_CALL_SPACING_S

#: Tokens of history text per TRANSLATION chunk. A translated chunk is roughly
#: as long as its input, so it is bounded by the provider's configured output
#: budget (``ProviderConfig.max_tokens``, 4096 by default) as well as by the
#: context budget.
TRANSLATE_CHUNK_TOKEN_BUDGET = min(
    DEFAULT_MAX_CONTEXT_TOKENS, ProviderConfig().max_tokens // 2,
)
#: Tokens of history text per SUMMARIZATION chunk. A chunk summary is far
#: shorter than its input, so the binding constraint is the context budget, not
#: the output budget — using it means far fewer provider calls for the same
#: history (which is exactly what keeps a 500/1000-message request under the
#: provider's rate limit).
SUMMARIZE_CHUNK_TOKEN_BUDGET = DEFAULT_MAX_CONTEXT_TOKENS

# ── exceptional large-context processing ─────────────────────────────────
# Activated only when the assembled history exceeds the selected model's safe
# input budget or the existing single-model path cannot safely process it.
LARGE_CONTEXT_MAX_MODELS = 4
LARGE_CONTEXT_MAX_CONCURRENCY = 4
LARGE_CONTEXT_PER_PROVIDER_CONCURRENCY = 1
LARGE_CONTEXT_PER_MODEL_CONCURRENCY = 1
LARGE_CONTEXT_MAX_ATTEMPTS = 3
LARGE_CONTEXT_MAX_SYNTHESIS_LEVELS = 4
LARGE_CONTEXT_MAX_SYNTHESIS_CALLS = 64
LARGE_CONTEXT_MAX_SPLIT_DEPTH = 3
LARGE_CONTEXT_MAX_SPLIT_EVENTS = 32
LARGE_CONTEXT_MAX_RECOVERY_WAIT_S = 10.0
LARGE_CONTEXT_DEFAULT_MODEL_CONTEXT = 8192
LARGE_CONTEXT_INSTRUCTION_RESERVE_TOKENS = 1024
LARGE_CONTEXT_SUMMARY_OUTPUT_RESERVE_TOKENS = 1024
LARGE_CONTEXT_SAFETY_FACTOR = 0.85
LARGE_CONTEXT_MIN_CHUNK_TOKENS = 256
LARGE_CONTEXT_SYNTHESIS_RESERVE_S = ASSUMED_CALL_LATENCY_S * 2


# ── budget / pacing ───────────────────────────────────────────────────────


def llm_budget(envelope_s: Any) -> float:
    """LLM time available inside a request envelope (never below the floor)."""
    try:
        envelope = float(envelope_s)
    except (TypeError, ValueError):
        envelope = DEFAULT_ENVELOPE_S
    if envelope <= 0:
        envelope = DEFAULT_ENVELOPE_S
    return max(MIN_LLM_BUDGET_S, envelope - ENVELOPE_RESERVE_S)


def max_map_calls(budget_s: float) -> int:
    """Paced provider calls that fit in ``budget_s``.

    One call's worst-case latency is reserved at the end, because the last
    paced call still has to run to completion inside the same budget.
    """
    if budget_s <= ASSUMED_CALL_LATENCY_S:
        return max(1, int(budget_s / MAX_CALL_SPACING_S))
    return max(1, int((budget_s - ASSUMED_CALL_LATENCY_S) / MAX_CALL_SPACING_S) + 1)


def call_spacing(calls: int, budget_s: float) -> float:
    """Start interval that fits ``calls`` paced calls inside ``budget_s``."""
    if calls <= 1:
        return 0.0
    room = budget_s - ASSUMED_CALL_LATENCY_S
    if room <= 0:
        return MAX_CALL_SPACING_S
    return min(MAX_CALL_SPACING_S, room / (calls - 1))


def llm_deadline(budget_s: Any) -> float:
    """Monotonic deadline for an LLM phase that starts now."""
    try:
        budget = float(budget_s)
    except (TypeError, ValueError):
        budget = MIN_LLM_BUDGET_S
    return asyncio.get_running_loop().time() + max(0.0, budget)


def remaining_s(deadline: float | None) -> float | None:
    """Seconds left before ``deadline``; ``None`` when there is no deadline."""
    if deadline is None:
        return None
    return max(0.0, float(deadline) - asyncio.get_running_loop().time())


def map_call_capacity(budget_s: float) -> int:
    """Provider calls one map phase can actually FINISH inside ``budget_s``.

    Two independent constraints, and the smaller one wins:

    * **Pacing.** Starts are at most ``MAX_CALL_SPACING_S`` apart, so the last
      start plus one planned call must fit (``max_map_calls``).
    * **Concurrency.** At most ``MAP_CONCURRENCY`` calls run at once; a call is
      planned at ``ASSUMED_CALL_LATENCY_S``, so the phase can complete at most
      ``MAP_CONCURRENCY`` calls per planning interval. Scheduled start times
      alone are not a completion bound: N starts five seconds apart do not mean
      N completions by the deadline when only two calls run concurrently.

    ``ASSUMED_CALL_LATENCY_S`` is a PLANNING value (the provider HTTP bound, the
    same one pacing uses), not a guarantee: the hard guarantee stays
    :func:`call_timeout`'s bound and the phase deadline itself. A call slower
    than planned consumes the remaining budget and fails the operation honestly
    instead of silently overshooting it.
    """
    try:
        budget = float(budget_s)
    except (TypeError, ValueError):
        budget = 0.0
    paced = max_map_calls(budget)
    if budget <= 0:
        return 1
    concurrent = MAP_CONCURRENCY * int(budget // ASSUMED_CALL_LATENCY_S)
    return max(1, min(paced, concurrent))


def required_ai_calls(chunk_count: int) -> int:
    """Provider calls ONE history operation makes: a call per part, plus a merge.

    One chunk needs no merge. Zero chunks (nothing with text) make no call.
    ``ProviderManager``'s retries and fallbacks stay inside a single call and
    are never counted as separate History-level passes.
    """
    if not isinstance(chunk_count, int) or chunk_count <= 0:
        return 0
    return chunk_count + (1 if chunk_count > 1 else 0)


def _affordable_message_count(
    messages: Sequence[HistoryMessage],
    *,
    with_attribution: bool,
    token_budget: int,
    with_ids: bool,
    capacity: int,
) -> int:
    """Largest leading message count whose chunk count fits ``capacity``.

    Used only to make a refusal actionable; it runs on the already-fetched
    history (no Telegram read, no provider call) and reuses the exact chunker,
    so the number it reports is the one the gate would accept.
    """
    limit = max(1, int(capacity))
    low, high = 0, len(messages)
    while low < high:
        middle = (low + high + 1) // 2
        chunks = _chunk_history(
            messages[:middle], with_attribution=with_attribution,
            token_budget=token_budget, with_ids=with_ids,
        )
        if len(chunks) <= limit:
            low = middle
        else:
            high = middle - 1
    return low


def _capacity_refusal(
    messages: Sequence[HistoryMessage],
    *,
    chunks: int,
    reduce_calls: int,
    capacity: int,
    budget_s: float,
    with_attribution: bool,
    token_budget: int,
    with_ids: bool,
) -> str:
    """Honest, actionable refusal naming the REAL constraint.

    The limit is the operation's own AI time budget under the existing pacing
    and concurrency, not a provider rate-limit quota (no RPM/RPD value is read
    anywhere). The text also states how much work one request can hold.
    """
    needed = chunks + reduce_calls
    parts = f"{chunks} to cover the parts"
    if reduce_calls:
        parts += f" + {reduce_calls} to merge them"
    affordable = _affordable_message_count(
        messages, with_attribution=with_attribution,
        token_budget=token_budget, with_ids=with_ids, capacity=capacity,
    )
    return (
        f"{sym.STATE_FAILED} These {len(messages)} messages need {needed} AI calls "
        f"({parts}), more than the {capacity} one request can finish inside its "
        f"{budget_s:.0f}s AI budget while staying paced at one call every "
        f"{MAX_CALL_SPACING_S:g}s with {MAP_CONCURRENCY} in flight. "
        f"About {affordable} messages fit in one request."
    )


def call_timeout(deadline: float | None) -> float:
    """Effective timeout for ONE provider call.

    ``min(provider safety ceiling, time left in the operation)`` — finite in both
    directions: a genuinely stuck HTTP/provider operation can never wait forever,
    and a step of a long operation is never cut back to the provider HTTP timeout
    while the operation still has minutes of its envelope left.
    """
    left = remaining_s(deadline)
    if left is None:
        return PROVIDER_CALL_SAFETY_TIMEOUT_S
    return min(PROVIDER_CALL_SAFETY_TIMEOUT_S, left)

MAX_INSTRUCTION_CHARS = 500

MEDIA_PLACEHOLDER = "[media]"
EMPTY_PLACEHOLDER = "(empty message)"

#: Which failure codes the caller can distinguish. ``success=False`` always
#: carries one of these, so a failure is never confused with an empty history.
ERROR_HISTORY = "history_unavailable"
ERROR_PROVIDER = "ai_provider_failed"
ERROR_TOO_LARGE = "history_too_large_for_one_request"
ERROR_ENGINE = "ai_engine_unavailable"
#: The requested count is not permitted for this chat's peer type. This is a
#: PRODUCT policy refusal, distinct from retrieval and AI-capacity failures.
ERROR_POLICY = "history_peer_policy"
#: An externally supplied output language is not in the shared catalog (or Auto
#: was requested for an operation where it has no documented meaning).
ERROR_LANGUAGE = "language_unsupported"


class HistoryAIError(Exception):
    """Raised inside this module when the operation cannot be completed."""

    def __init__(
        self,
        message: str,
        *,
        code: str = ERROR_PROVIDER,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        #: Bounded, provider-side scalars only (never prompt/body/identifiers).
        self.metadata = dict(metadata or {})


# ── planning ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class HistoryPlan:
    """The eligible history for one operation, already bounded and noted."""

    operation: str
    requested: int
    count: int
    capped: bool
    language: str
    instruction: str
    messages: tuple[HistoryMessage, ...]
    truncated: bool

    @property
    def text_messages(self) -> tuple[HistoryMessage, ...]:
        """Messages that actually carry text (media-only ones cannot be translated)."""
        return tuple(m for m in self.messages if m.text.strip())

    def notes(self) -> list[str]:
        """Honest scope notes — never presented as a complete processing claim."""
        notes: list[str] = []
        if self.capped:
            notes.append(
                f"{sym.STATE_WARNING} The most recent {history_service.MAX_HISTORY_MESSAGES} messages "
                "is the maximum per request."
            )
        if len(self.messages) < self.count:
            notes.append(
                f"{sym.STATE_WARNING} Only {len(self.messages)} of the requested {self.count} "
                "messages were available"
                + (", and older messages may exist." if self.truncated else ".")
            )
        return notes


def _coerce_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clamp_instruction(value: Any) -> str:
    text = value if isinstance(value, str) else ""
    return " ".join(text.split())[:MAX_INSTRUCTION_CHARS]


async def _prepare(
    source: Any,
    chat_id: Any,
    *,
    operation: str,
    count: Any,
    language: Any = None,
    instruction: Any = None,
    current_message_id: Any = None,
    request_id: str = "",
) -> HistoryPlan:
    """Retrieve the eligible history for one operation through the history service.

    ``current_message_id`` is the Telegram message that triggered this request.
    It becomes the history service's exclusive ``before_id`` cursor, so the
    owner's own command can never be part of the history it asked about.
    """
    bound = history_service.MAX_HISTORY_MESSAGES
    requested = _coerce_int(count, DEFAULT_COUNT)
    if requested <= 0:
        requested = DEFAULT_COUNT
    capped = requested > bound
    effective = min(requested, bound)
    before_id = _coerce_int(current_message_id, 0) or None

    # Product policy runs BEFORE any Telegram read or provider call: the chat's
    # CURRENT entity is resolved and classified, then the count is validated
    # against its peer type. The 1,000-message global bound above keeps its
    # explicit "capped" note (never a silent clamp); the per-peer cap is NEVER
    # clamped — an over-limit request is refused here.
    try:
        peer_type = await history_service.classify_chat(source, chat_id)
    except HistoryError as exc:
        logger.warning(
            "AI_EXEC_TRACE request_id=%s stage=history_peer_resolve_failed "
            "operation=%s error=%s",
            request_id or "-", operation, exc,
        )
        raise HistoryAIError(str(exc), code=ERROR_HISTORY) from exc
    refusal = history_policy.validate_count(peer_type, effective)
    if refusal is not None:
        logger.warning(
            "AI_EXEC_TRACE request_id=%s stage=history_peer_policy_refused "
            "operation=%s peer_type=%s count=%s",
            request_id or "-", operation, peer_type.value, effective,
        )
        raise HistoryAIError(refusal, code=ERROR_POLICY)

    logger.info(
        "AI_EXEC_TRACE request_id=%s stage=history_retrieval_started "
        "operation=%s count=%s before_id=%s",
        request_id or "-", operation, effective, before_id if before_id else "-",
    )
    try:
        slice_ = await history_service.fetch_recent_history(
            source, chat_id, count=effective, before_id=before_id,
        )
    except HistoryError as exc:
        logger.warning(
            "AI_EXEC_TRACE request_id=%s stage=history_retrieval_failed "
            "operation=%s error=%s",
            request_id or "-", operation, exc,
        )
        raise HistoryAIError(str(exc), code=ERROR_HISTORY) from exc
    logger.info(
        "AI_EXEC_TRACE request_id=%s stage=history_retrieval_completed "
        "operation=%s messages=%s truncated=%s",
        request_id or "-", operation, len(slice_.messages), slice_.truncated,
    )

    language_text = _clamp_instruction(language)
    return HistoryPlan(
        operation=operation,
        requested=requested,
        count=effective,
        capped=capped,
        language=language_text,
        instruction=_clamp_instruction(instruction),
        messages=tuple(slice_.messages),
        truncated=slice_.truncated,
    )


# ── chunking ──────────────────────────────────────────────────────────────


def _estimate_tokens(text: str) -> int:
    """Script-aware conservative estimate (see ``estimate_tokens_script_aware``).

    Latin-only text uses the documented 4 chars/token ratio; any non-ASCII
    character (Persian, Arabic, mixed script, accented Latin, emoji) keeps the
    2 chars/token worst case. The chunk budget itself is unchanged — only the
    number of characters that fit inside it is measured correctly.
    """
    return estimate_tokens_script_aware(text)


def _visible_body(message: HistoryMessage) -> str:
    body = message.text.strip()
    if body:
        return body
    return MEDIA_PLACEHOLDER if message.has_media else EMPTY_PLACEHOLDER


def scheduled_summary_payload(
    messages: Sequence[HistoryMessage], *, instruction: Any = "",
) -> str:
    """The ONLY text a scheduled History summarization may send to a model.

    Message bodies and the owner-authored instruction, nothing else: no chat,
    peer, sender or message identifiers, no sender attribution, no dates, no
    media/task/occurrence/database metadata and no unrelated history. Empty and
    media-only messages contribute nothing (there is no text to summarize).
    Identifiers that the owner themselves typed INSIDE a message body are
    content and are not semantically redacted.
    """
    body = "\n\n".join(
        message.text.strip() for message in messages if message.text.strip()
    )
    instruction_text = _clamp_instruction(instruction)
    if instruction_text and body:
        return f"Owner instruction: {instruction_text}\n\n{body}"
    if instruction_text:
        return f"Owner instruction: {instruction_text}"
    return body


def _attribution(message: HistoryMessage) -> str:
    """Speaker label — same convention as the bounded Telegram context."""
    if message.out:
        return "You"
    return f"User {message.sender_id}" if message.sender_id else "Unknown"


@dataclass(frozen=True)
class _Chunk:
    """One bounded slice of history with its rendered prompt lines.

    Only messages that carry text are ever placed here: a media-only or empty
    message has nothing to translate or summarize, so it is never sent to the
    model (which also removes any chance of the model inventing text for it).
    Its place in the translated output is restored locally from the message
    itself.
    """

    lines: tuple[str, ...]
    message_ids: tuple[int, ...]


def _render_line(
    message: HistoryMessage, *, with_attribution: bool, with_id: bool = True,
) -> str:
    body = _visible_body(message)
    prefix = f"[{message.message_id}] " if with_id else ""
    if with_attribution:
        return f"{prefix}{_attribution(message)}: {body}"
    return f"{prefix}{body}"


def _chunk_history(
    messages: Sequence[HistoryMessage],
    *,
    with_attribution: bool,
    token_budget: int,
    with_ids: bool = True,
) -> list[_Chunk]:
    """Cut the text-bearing messages into chunks that fit ``token_budget``.

    A message is never split and never dropped: a single message larger than the
    budget becomes its own chunk. Order is preserved across chunks.
    """
    chunks: list[_Chunk] = []
    lines: list[str] = []
    ids: list[int] = []
    used = 0

    def _flush() -> None:
        nonlocal lines, ids, used
        if lines:
            chunks.append(_Chunk(lines=tuple(lines), message_ids=tuple(ids)))
        lines, ids, used = [], [], 0

    for message in messages:
        if not message.text.strip():
            continue
        line = _render_line(
            message, with_attribution=with_attribution, with_id=with_ids,
        )
        cost = _estimate_tokens(line) + 1
        if lines and used + cost > token_budget:
            _flush()
        lines.append(line)
        ids.append(message.message_id)
        used += cost
    _flush()
    return chunks


# ── exceptional large-context processing ─────────────────────────────────


def _safe_token(value: Any, limit: int = 80) -> str:
    """Bounded machine token for logs/traces (never message or prompt text)."""
    text = "".join(
        char if (char.isalnum() or char in "._:/@-+,") else "_"
        for char in str(value or "")
    )
    return text[:limit] or "-"


@dataclass(frozen=True)
class _LargeChunk:
    lines: tuple[str, ...]
    message_ids: tuple[int, ...]
    tokens: int


@dataclass
class _WorkItem:
    """One ordered unit of pending large-context work."""

    uid: int
    order: tuple[int, ...]
    units: tuple[str, ...]
    message_ids: tuple[int, ...]
    tokens: int
    split_depth: int = 0
    attempts: int = 0
    group_size: int = 1
    tried: set[tuple[str, str]] = field(default_factory=set)


@dataclass(frozen=True)
class _ContextModel:
    provider: str
    model: str
    source: str
    context_limit: int
    safe_input_tokens: int
    average_latency_s: float
    requests: int
    success_rate: float

    @property
    def pair(self) -> tuple[str, str]:
        return (self.provider, self.model)

    def routing(self) -> dict[str, Any]:
        # Pinned to ONE model; bounded page retries belong to this service.
        return {
            "mode": "manual",
            "provider": self.provider,
            "model": self.model,
            "fallback": False,
        }


@dataclass
class _LargeContextState:
    """Request-scoped learned limits shared by chunk and synthesis stages.

    A context-length failure on one model must teach the later synthesis stage
    (and later reduction levels) that the same payload size cannot fit there
    again. 404/auth exclusions also stay request-scoped instead of resetting
    at every stage call.
    """

    budgets: dict[tuple[str, str], int] = field(default_factory=dict)
    excluded_models: set[tuple[str, str]] = field(default_factory=set)
    excluded_providers: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _LargeContextPlan:
    operation: str
    reason: str
    estimated_input_tokens: int
    primary_safe_input_tokens: int
    chunks: tuple[_LargeChunk, ...]
    models: tuple[_ContextModel, ...]
    assignment: tuple[_ContextModel, ...]
    concurrency: int
    budget_s: float
    chunk_budget: int


def _render_large_line(
    message: HistoryMessage, *, with_attribution: bool, with_id: bool = True,
) -> str:
    line = _render_line(
        message, with_attribution=with_attribution, with_id=with_id,
    )
    if with_id and message.reply_to_msg_id:
        line = f"{line} (reply to message {message.reply_to_msg_id})"
    return line


def _estimated_history_tokens(
    messages: Sequence[HistoryMessage],
    *,
    with_attribution: bool,
    with_ids: bool = True,
) -> int:
    total = 0
    for message in messages:
        if not message.text.strip():
            continue
        line = _render_large_line(
            message, with_attribution=with_attribution, with_id=with_ids,
        )
        total += _estimate_tokens(line) + 1
    return total


def _large_history_chunks(
    messages: Sequence[HistoryMessage],
    *,
    with_attribution: bool,
    token_budget: int,
    with_ids: bool = True,
) -> list[_LargeChunk]:
    """Token-budgeted chunks preserving chronology, message boundaries and
    available reply relationships. A single message is never split or dropped."""
    budget = max(1, int(token_budget))
    chunks: list[_LargeChunk] = []
    lines: list[str] = []
    ids: list[int] = []
    used = 0

    def _flush() -> None:
        nonlocal lines, ids, used
        if lines:
            chunks.append(_LargeChunk(tuple(lines), tuple(ids), used))
        lines, ids, used = [], [], 0

    for message in messages:
        if not message.text.strip():
            continue
        line = _render_large_line(
            message, with_attribution=with_attribution, with_id=with_ids,
        )
        cost = _estimate_tokens(line) + 1
        if lines and used + cost > budget:
            _flush()
        lines.append(line)
        ids.append(message.message_id)
        used += cost
    _flush()
    return chunks


def _output_reserve_tokens(operation: str) -> int:
    """Reserved output tokens for ONE operation's model context budget."""
    if operation == TRANSLATE:
        try:
            return max(1, int(ProviderConfig().max_tokens))
        except Exception:  # noqa: BLE001
            return 4096
    return LARGE_CONTEXT_SUMMARY_OUTPUT_RESERVE_TOKENS


def _model_safe_input_tokens(model: Any, *, operation: str) -> int:
    """Safe history-text budget for ONE model, reserving instructions/output."""
    try:
        context = int(model.get("context_limit") or 0) if isinstance(model, dict) else 0
    except (TypeError, ValueError):
        context = 0
    if context <= 0:
        context = LARGE_CONTEXT_DEFAULT_MODEL_CONTEXT
    reserve_output = _output_reserve_tokens(operation)
    usable = context - LARGE_CONTEXT_INSTRUCTION_RESERVE_TOKENS - reserve_output
    safe = int(usable * LARGE_CONTEXT_SAFETY_FACTOR)
    return max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, safe)


def _model_synthesis_payload_tokens(
    model: _ContextModel,
    *,
    system: str,
    state: _LargeContextState | None = None,
) -> int:
    """Full synthesis input budget for ONE model (payload + system + output).

    The returned value bounds the user payload (which includes any owner
    instruction). The reduce system prompt and the reserved output are
    subtracted from the model's context window first, and the same 15% safety
    margin applies. A learned context-length reduction from an earlier stage
    can only lower this value.
    """
    context = int(model.context_limit or 0)
    if context <= 0:
        context = LARGE_CONTEXT_DEFAULT_MODEL_CONTEXT
    reserve_output = _output_reserve_tokens("synthesis")
    system_tokens = _estimate_tokens(system) + 1
    usable = context - system_tokens - reserve_output
    safe = int(max(0, usable) * LARGE_CONTEXT_SAFETY_FACTOR)
    calculated = max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, safe)
    base = min(int(model.safe_input_tokens or calculated), calculated)
    learned = state.budgets.get(model.pair) if state is not None else None
    if learned:
        base = min(base, int(learned))
    return max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, base)


def _model_selection_key(model: _ContextModel) -> tuple[Any, ...]:
    latency = (
        (0, float(model.average_latency_s or 0.0))
        if model.requests > 0 else (1, 0.0)
    )
    return (
        -model.safe_input_tokens,
        latency,
        0 if model.source == "primary" else 1,
        model.provider,
        model.model,
    )


def _select_context_models(models: Sequence[_ContextModel]) -> list[_ContextModel]:
    return sorted(models, key=_model_selection_key)[:LARGE_CONTEXT_MAX_MODELS]


def _classify_provider_failure(metadata: Any, text: str = "") -> str:
    """Normalize a provider failure into one recovery category."""
    meta = metadata if isinstance(metadata, dict) else {}
    ftype = str(meta.get("failure_type") or "").strip().lower()
    try:
        status = int(meta.get("http_status") or 0)
    except (TypeError, ValueError):
        status = 0
    matrix_categories: list[str] = []
    matrix_texts: list[str] = []
    matrix = meta.get("provider_matrix")
    if isinstance(matrix, list):
        for entry in matrix:
            if not isinstance(entry, dict) or entry.get("outcome") != "failed":
                continue
            category = str(entry.get("category") or "").strip().lower()
            if category:
                matrix_categories.append(category)
            if entry.get("reason"):
                matrix_texts.append(str(entry.get("reason")))
    parts = [str(text or ""), *matrix_texts]
    for key in (
        "provider_error_message", "provider_error_code", "provider_error_type",
        "provider_error_reasons", "error",
    ):
        if meta.get(key):
            parts.append(str(meta.get(key)))
    parts.extend(matrix_categories)
    blob = " ".join(parts).lower()
    context_markers = (
        "context length", "context window", "maximum context", "max context",
        "context_length", "too many tokens", "token limit", "input length",
        "prompt is too long", "reduce the length", "maximum number of tokens",
        "exceeds the maximum", "request too large", "input too long",
        "context limit", "too long for",
    )
    if ftype in ("rate_limited", "rate_limit") or status == 429 or "rate_limited" in matrix_categories:
        return "rate_limit"
    if ftype in ("model_not_found", "model_lookup") or status == 404 or "model_not_found" in matrix_categories:
        return "model_not_found"
    if status == 413 or ftype == "context_length" or any(marker in blob for marker in context_markers):
        return "context_length"
    if ftype in ("auth", "billing") or status in (401, 402, 403) or any(
        category in ("auth", "billing") for category in matrix_categories
    ):
        return "auth"
    if ftype == "timeout" or "timeout" in matrix_categories:
        return "timeout"
    if ftype in ("server", "network") or (500 <= status < 600) or any(
        category in ("server", "network") for category in matrix_categories
    ):
        return "transient"
    if ftype == "empty_response":
        return "empty"
    if ftype == "request" or "request" in matrix_categories:
        return "invalid_request"
    return "provider"


def _model_currently_eligible(manager: Any, model: _ContextModel) -> bool:
    checker = getattr(manager, "context_model_eligible", None)
    if not callable(checker):
        return True
    try:
        return bool(checker(
            model.provider, model.model, needs_tools=False, needs_json=False,
        ))
    except Exception:  # noqa: BLE001 — an unreadable state is not eligibility
        return False


def _assignment_token(assignment: Sequence[_ContextModel]) -> str:
    seen: list[str] = []
    for model in assignment:
        token = f"{_safe_token(model.provider, 40)}:{_safe_token(model.model, 80)}"
        if token not in seen:
            seen.append(token)
    return ",".join(seen)[:240] or "-"


def _large_context_capacity(
    chunk_count: int,
    model_count: int,
    budget_s: float,
    synthesis_reserve_s: float,
) -> tuple[int, int]:
    concurrency = max(1, min(LARGE_CONTEXT_MAX_CONCURRENCY, max(1, model_count)))
    usable = max(0.0, float(budget_s) - max(0.0, float(synthesis_reserve_s)))
    waves = max(1, int(usable // ASSUMED_CALL_LATENCY_S))
    return concurrency, concurrency * waves


def _maybe_large_context_plan(
    manager: Any,
    messages: Sequence[HistoryMessage],
    *,
    operation: str,
    existing_chunk_budget: int,
    with_attribution: bool,
    with_ids: bool,
    timeout_s: Any,
) -> _LargeContextPlan | None:
    pool_api = getattr(manager, "context_model_pool", None)
    if not callable(pool_api):
        return None
    try:
        pool = pool_api(
            max_models=LARGE_CONTEXT_MAX_MODELS,
            needs_tools=False,
            needs_json=False,
        )
    except Exception as exc:  # noqa: BLE001 — normal path stays available
        logger.info(
            "AI_LARGE_CONTEXT_POOL_UNAVAILABLE error=%s", type(exc).__name__,
        )
        return None
    raw_models = pool.get("models") if isinstance(pool, dict) else None
    models: list[_ContextModel] = []
    if isinstance(raw_models, list):
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            provider = str(item.get("provider") or "").strip()
            model_id = str(item.get("model") or "").strip()
            if not provider or not model_id:
                continue
            models.append(_ContextModel(
                provider=provider,
                model=model_id,
                source=str(item.get("source") or "tested_pool"),
                context_limit=int(item.get("context_limit") or 0),
                safe_input_tokens=_model_safe_input_tokens(item, operation=operation),
                average_latency_s=float(item.get("average_latency_s") or 0.0),
                requests=int(item.get("requests") or 0),
                success_rate=float(item.get("success_rate") or 1.0),
            ))
    primary_raw = pool.get("primary") if isinstance(pool, dict) else None
    if not isinstance(primary_raw, dict) or not primary_raw.get("provider"):
        if not models:
            return None
        primary_raw = {
            "provider": models[0].provider,
            "model": models[0].model,
            "context_limit": models[0].context_limit,
        }
    primary_safe = _model_safe_input_tokens(primary_raw, operation=operation)
    total_tokens = _estimated_history_tokens(
        messages, with_attribution=with_attribution, with_ids=with_ids,
    )
    existing_chunks = _chunk_history(
        messages,
        with_attribution=with_attribution,
        token_budget=existing_chunk_budget,
        with_ids=with_ids,
    )
    context_over_budget = total_tokens > primary_safe
    if not context_over_budget and len(existing_chunks) <= 1:
        # The normal single-request path is safe and needs no extra budget read.
        return None
    budget = llm_budget(timeout_s)
    existing_reduce = operation == SUMMARIZE and len(existing_chunks) > 1
    existing_map_budget = budget - ASSUMED_CALL_LATENCY_S if existing_reduce else budget
    existing_capacity = map_call_capacity(existing_map_budget)
    existing_over_capacity = len(existing_chunks) > existing_capacity
    if not context_over_budget and not existing_over_capacity:
        return None
    if not models:
        budget = llm_budget(timeout_s)
        existing_reduce = operation == SUMMARIZE and len(existing_chunks) > 1
        existing_map_budget = budget - ASSUMED_CALL_LATENCY_S if existing_reduce else budget
        existing_capacity = map_call_capacity(existing_map_budget)
        if not context_over_budget or len(existing_chunks) <= existing_capacity:
            # The normal single-request path still owns this request; no
            # untested model is dispatched by the large-context scheduler.
            return None
        raise HistoryAIError(
            _capacity_refusal(
                messages, chunks=len(existing_chunks),
                reduce_calls=1 if existing_reduce else 0,
                capacity=existing_capacity, budget_s=existing_map_budget,
                with_attribution=with_attribution,
                token_budget=existing_chunk_budget, with_ids=with_ids,
            ),
            code=ERROR_TOO_LARGE,
            metadata={"failure_category": "no_eligible_models"},
        )
    reason = (
        "context_exceeds_safe_input_budget"
        if context_over_budget else "existing_path_capacity_exceeded"
    )
    selected = _select_context_models(models)
    chunk_budget = min(m.safe_input_tokens for m in selected)
    chunks = _large_history_chunks(
        messages,
        with_attribution=with_attribution,
        token_budget=chunk_budget,
        with_ids=with_ids,
    )
    if not chunks:
        return None
    if not context_over_budget and existing_over_capacity and len(chunks) <= 1:
        # The context fits ONE model safely and needs no parallel chunks: keep
        # the existing path's own capacity decision (and its honest refusal).
        return None
    synthesis_reserve = (
        LARGE_CONTEXT_SYNTHESIS_RESERVE_S
        if operation == SUMMARIZE and len(chunks) > 1 else 0.0
    )
    concurrency, capacity = _large_context_capacity(
        len(chunks), len(selected), budget, synthesis_reserve,
    )
    if len(chunks) > capacity:
        raise HistoryAIError(
            f"These {len(messages)} messages need {len(chunks)} parallel chunks, "
            f"more than the {capacity} chunks {len(selected)} eligible model(s) at "
            f"concurrency {concurrency} can finish inside the {budget:.0f}s budget.",
            code=ERROR_TOO_LARGE,
            metadata={"chunks": len(chunks), "capacity": capacity},
        )
    return _LargeContextPlan(
        operation=operation,
        reason=reason,
        estimated_input_tokens=total_tokens,
        primary_safe_input_tokens=primary_safe,
        chunks=tuple(chunks),
        models=tuple(selected),
        assignment=tuple(selected),
        concurrency=concurrency,
        budget_s=budget,
        chunk_budget=chunk_budget,
    )


def _record_large_context_activation(
    plan: _LargeContextPlan, request_id: str,
) -> None:
    assignment = _assignment_token(plan.assignment)
    meta = dict(
        activation_reason=plan.reason,
        estimated_input_tokens=plan.estimated_input_tokens,
        chunk_count=len(plan.chunks),
        chunks_total=len(plan.chunks),
        chunks_pending=len(plan.chunks),
        chunks_split=0,
        chunk_budget=plan.chunk_budget,
        model_count=len(plan.models),
        model_assignment=assignment,
        concurrency=plan.concurrency,
    )
    ai_latency.set_meta(**meta)
    ai_latency.record_stage(
        "large_context_activation", 0.0, ai_latency.OUTCOME_OK, **meta,
    )
    logger.info(
        "AI_LARGE_CONTEXT_ACTIVATED request_id=%s operation=%s activation_reason=%s "
        "estimated_input_tokens=%d primary_safe_input_tokens=%d chunk_count=%d "
        "chunk_budget=%d model_count=%d model_assignment=%s concurrency=%d",
        request_id or "-", plan.operation, plan.reason,
        plan.estimated_input_tokens, plan.primary_safe_input_tokens,
        len(plan.chunks), plan.chunk_budget, len(plan.models),
        assignment, plan.concurrency,
    )


def _log_large_context_trace(
    plan: _LargeContextPlan,
    *,
    request_id: str,
    success: bool,
    stats: dict[str, Any] | None = None,
    error_code: str = "",
) -> None:
    values = dict(stats or {})
    synthesis_status = str(values.get("synthesis_status") or "not_run")
    outcome = (
        "partial" if synthesis_status == "partial"
        else ("ok" if success else "failed")
    )
    assignment = _safe_token(
        values.get("model_assignment") or _assignment_token(plan.assignment), 240,
    )
    reasons = values.get("reassignment_reasons")
    if isinstance(reasons, dict) and reasons:
        reason_token = _safe_token(
            ",".join(f"{key}:{int(value)}" for key, value in sorted(reasons.items())),
            240,
        )
    else:
        reason_token = _safe_token(reasons, 240) if reasons else "-"
    logger.info(
        "AI_LARGE_CONTEXT_TRACE request_id=%s operation=%s outcome=%s "
        "error=%s activation_reason=%s estimated_input_tokens=%d chunk_count=%d "
        "chunks_total=%d chunks_pending=%d chunks_in_flight=%d chunks_split=%d "
        "chunk_budget=%d model_count=%d model_assignment=%s concurrency=%d "
        "retries=%d failures=%d chunks_completed=%d chunks_failed=%d "
        "reassignment_reasons=%s provider_limits=%s synthesis_status=%s "
        "synthesis_error=%s synthesis_ms=%.1f synthesis_levels=%d "
        "hierarchical=%s total_ms=%.1f",
        request_id or "-", plan.operation, outcome,
        _safe_token(error_code, 48) if error_code else "-",
        plan.reason, plan.estimated_input_tokens, len(plan.chunks),
        int(values.get("chunks_total", len(plan.chunks)) or 0),
        int(values.get("chunks_pending", 0) or 0),
        int(values.get("chunks_in_flight", 0) or 0),
        int(values.get("chunks_split", 0) or 0),
        plan.chunk_budget, len(plan.models), assignment, plan.concurrency,
        int(values.get("retries", 0) or 0),
        int(values.get("failures", 0) or 0),
        int(values.get("chunks_completed", 0) or 0),
        int(values.get("chunks_failed", 0) or 0),
        reason_token,
        _safe_token(values.get("provider_limits") or "-", 240),
        _safe_token(synthesis_status, 48),
        _safe_token(values.get("synthesis_error") or "-", 48),
        float(values.get("synthesis_ms", 0.0) or 0.0),
        int(values.get("levels", 0) or 0),
        str(bool(values.get("hierarchical", False))).lower(),
        float(values.get("total_ms", 0.0) or 0.0),
    )


def _failure_category_of(exc: BaseException) -> str:
    if isinstance(exc, HistoryAIError):
        category = str((exc.metadata or {}).get("failure_category") or "").strip()
        if category:
            return category[:48]
        if exc.code == ERROR_TOO_LARGE:
            return "context_length"
    return "provider"


async def _execute_large_batches(
    manager: Any,
    payloads: Sequence[str],
    payload_tokens: Sequence[int],
    models: Sequence[_ContextModel],
    *,
    system: str,
    operation: str,
    request_id: str,
    deadline: float,
    budget_s: float,
    stage_name: str = "large_context_chunk",
    parser: Any = None,
    payload_units: Sequence[Sequence[str]] | None = None,
    payload_message_ids: Sequence[Sequence[int]] | None = None,
    payload_group_sizes: Sequence[int] | None = None,
    state: _LargeContextState | None = None,
    budget_overrides: dict[tuple[str, str], int] | None = None,
    wait_limit_s: float | None = LARGE_CONTEXT_MAX_RECOVERY_WAIT_S,
    call_limit: int | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Run a bounded, work-conserving shared queue of large-context work.

    Any eligible model with capacity takes the next compatible pending item;
    a failed item is requeued or split, while completed items are preserved.
    Global, per-provider and per-model concurrency are enforced together.
    ``state`` carries learned model budgets and request-scoped exclusions
    between the chunk and synthesis stages. ``wait_limit_s=None`` lets the
    existing request deadline be the only recovery-wait bound (used for
    synthesis); the chunk stage keeps its tighter explicit wait cap.
    """
    loop = asyncio.get_running_loop()
    stats: dict[str, Any] = {
        "calls": 0, "total_attempts": 0, "retries": 0, "failures": 0,
        "chunks_total": len(payloads), "chunks_pending": len(payloads),
        "chunks_in_flight": 0, "chunks_completed": 0, "chunks_failed": 0,
        "chunks_split": 0, "reassignment_reasons": {},
    }
    if not payloads:
        stats["chunks_pending"] = 0
        return [], stats
    models_list = list(models)
    if not models_list:
        raise HistoryAIError(
            "No eligible model is available for this large-context work.",
            code=ERROR_PROVIDER,
            metadata={**stats, "failure_category": "no_eligible_models"},
        )
    global_limit = max(1, min(LARGE_CONTEXT_MAX_CONCURRENCY, len(models_list)))

    def _provider_limit(name: str) -> int:
        getter = getattr(manager, "provider_concurrency_limit", None)
        if callable(getter):
            try:
                return max(1, min(
                    LARGE_CONTEXT_PER_PROVIDER_CONCURRENCY, int(getter(name)),
                ))
            except Exception:  # noqa: BLE001
                pass
        return LARGE_CONTEXT_PER_PROVIDER_CONCURRENCY

    provider_limits = {
        model.provider: _provider_limit(model.provider) for model in models_list
    }
    state = state if state is not None else _LargeContextState()
    excluded_models = state.excluded_models
    excluded_providers = state.excluded_providers
    provider_active = {provider: 0 for provider in provider_limits}
    model_active = {model.pair: 0 for model in models_list}
    model_budget: dict[tuple[str, str], int] = {}
    for model in models_list:
        base = int(
            (budget_overrides or {}).get(model.pair, model.safe_input_tokens)
            or LARGE_CONTEXT_MIN_CHUNK_TOKENS
        )
        learned = state.budgets.get(model.pair)
        budget = min(base, int(learned)) if learned else base
        budget = max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, budget)
        model_budget[model.pair] = budget
        state.budgets[model.pair] = min(state.budgets.get(model.pair, budget), budget)
    assigned_counts = {model.pair: 0 for model in models_list}
    total_calls_limit = max(1, len(payloads)) * (
        LARGE_CONTEXT_MAX_ATTEMPTS + LARGE_CONTEXT_MAX_SPLIT_DEPTH + 2
    )
    if call_limit is not None:
        total_calls_limit = max(1, min(total_calls_limit, int(call_limit)))
    uid = 0
    pending: list[_WorkItem] = []
    for index, payload in enumerate(payloads):
        if payload_units is not None and index < len(payload_units):
            units = tuple(str(unit) for unit in payload_units[index])
        else:
            units = (str(payload),) if str(payload) else ()
        mids = (
            tuple(int(mid) for mid in payload_message_ids[index])
            if payload_message_ids is not None and index < len(payload_message_ids)
            else ()
        )
        group_size = (
            int(payload_group_sizes[index])
            if payload_group_sizes is not None and index < len(payload_group_sizes)
            else 1
        )
        pending.append(_WorkItem(
            uid=uid, order=(index,), units=units, message_ids=mids,
            tokens=int(payload_tokens[index]), split_depth=0,
            group_size=max(1, group_size),
        ))
        uid += 1
    in_flight: dict[asyncio.Task[Any], tuple[_WorkItem, _ContextModel]] = {}
    completed: list[tuple[tuple[int, ...], Any]] = []
    active_total = 0
    total_calls = 0
    splits_total = 0
    reasons: dict[str, int] = stats["reassignment_reasons"]

    def _note_reason(reason: str) -> None:
        reasons[reason] = int(reasons.get(reason, 0)) + 1

    def _provider_limits_token() -> str:
        return ",".join(
            f"{_safe_token(name, 40)}:{limit}"
            for name, limit in sorted(provider_limits.items())
        )

    def _usage_token() -> str:
        return ",".join(
            f"{_safe_token(model.provider, 40)}:{_safe_token(model.model, 80)}:{count}"
            for model in models_list for count in [assigned_counts.get(model.pair, 0)]
            if count
        )[:240] or "-"

    def _stats_meta(failed_count: int | None = None) -> dict[str, Any]:
        stats["calls"] = total_calls
        stats["total_attempts"] = total_calls
        stats["chunks_pending"] = len(pending)
        stats["chunks_in_flight"] = len(in_flight)
        stats["chunks_completed"] = len(completed)
        if failed_count is not None:
            stats["chunks_failed"] = int(failed_count)
        stats["reassignment_reasons"] = dict(reasons)
        stats["provider_limits"] = _provider_limits_token()
        stats["model_assignment"] = _usage_token()
        return stats

    def _wait_cap() -> float:
        remaining = max(0.0, deadline - loop.time())
        usable = max(0.0, remaining - MIN_PROVIDER_CALL_TIMEOUT_S)
        if wait_limit_s is None:
            return usable
        return min(usable, max(0.0, float(wait_limit_s)))

    def _wait_for_pair(model: _ContextModel) -> float | None:
        if model.pair in excluded_models or model.provider in excluded_providers:
            return None
        getter = getattr(manager, "context_model_wait_seconds", None)
        if callable(getter):
            try:
                wait = getter(model.provider, model.model)
            except Exception:  # noqa: BLE001
                return None
            if wait is None:
                return None
            try:
                return max(0.0, float(wait))
            except (TypeError, ValueError):
                return None
        return 0.0 if _model_currently_eligible(manager, model) else None

    def _split_item(item: _WorkItem, target_override: int | None = None) -> list[tuple[tuple[str, ...], tuple[int, ...], int]]:
        if item.split_depth >= LARGE_CONTEXT_MAX_SPLIT_DEPTH:
            return []
        if item.tokens <= LARGE_CONTEXT_MIN_CHUNK_TOKENS:
            return []
        if splits_total >= LARGE_CONTEXT_MAX_SPLIT_EVENTS:
            return []
        budgets = [
            model_budget.get(model.pair, 0)
            for model in models_list
            if _wait_for_pair(model) is not None
        ]
        max_budget = max(budgets or [LARGE_CONTEXT_MIN_CHUNK_TOKENS])
        target = item.tokens // 2 if target_override is None else int(target_override)
        target = max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, min(target, max_budget))
        if target >= item.tokens:
            target = max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, item.tokens // 2)
        if target >= item.tokens:
            return []
        return _split_work_item(item, target)

    def _replace_with_subitems(
        item: _WorkItem,
        pieces: Sequence[tuple[tuple[str, ...], tuple[int, ...], int]],
    ) -> None:
        nonlocal uid, splits_total
        if item in pending:
            pending.remove(item)
        for sub_index, (units, mids, tokens) in enumerate(pieces):
            pending.append(_WorkItem(
                uid=uid, order=item.order + (sub_index,), units=units,
                message_ids=mids, tokens=tokens,
                split_depth=item.split_depth + 1,
            ))
            uid += 1
        pending.sort(key=lambda entry: entry.order)
        splits_total += 1
        stats["chunks_split"] = int(stats.get("chunks_split", 0)) + 1
        _note_reason("context_length_split")

    async def _run_item(model: _ContextModel, item: _WorkItem) -> Any:
        started = loop.time()
        attempt = item.attempts
        index = item.order[0]
        output_reserve = _output_reserve_tokens(operation)
        try:
            raw = await _call(
                manager,
                system=system,
                payload="\n".join(item.units),
                request_id=request_id,
                deadline=deadline,
                routing=model.routing(),
            )
            if parser is not None:
                try:
                    value = parser(raw, item)
                except HistoryAIError as exc:
                    exc.metadata.setdefault("failure_category", "invalid_output")
                    raise
            else:
                value = raw
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            duration_ms = (loop.time() - started) * 1000.0
            category = _failure_category_of(exc)
            ai_latency.record_stage(
                stage_name, duration_ms, ai_latency.OUTCOME_FAILED,
                chunk_index=index,
                provider=_safe_token(model.provider, 40),
                model=_safe_token(model.model, 80),
                attempt=attempt, split_depth=item.split_depth,
                success=False, failure_type=_safe_token(category, 48),
            )
            cooldown = _wait_for_pair(model)
            logger.warning(
                "AI_LARGE_CONTEXT_CALL request_id=%s stage=%s operation=%s "
                "item=%d group_size=%d provider=%s model=%s attempt=%d "
                "split_depth=%d estimated_input_tokens=%d "
                "estimated_output_tokens=%d remaining_s=%.1f duration_ms=%.1f "
                "outcome=failed error=%s cooldown_s=%.1f",
                request_id or "-", stage_name, operation, index + 1,
                item.group_size, _safe_token(model.provider, 40),
                _safe_token(model.model, 80), attempt, item.split_depth,
                item.tokens, output_reserve,
                remaining_s(deadline) or 0.0, duration_ms,
                _safe_token(category, 48), float(cooldown or 0.0),
            )
            raise
        duration_ms = (loop.time() - started) * 1000.0
        ai_latency.record_stage(
            stage_name, duration_ms, ai_latency.OUTCOME_OK,
            chunk_index=index,
            provider=_safe_token(model.provider, 40),
            model=_safe_token(model.model, 80),
            attempt=attempt, split_depth=item.split_depth,
            success=True,
        )
        logger.info(
            "AI_LARGE_CONTEXT_CALL request_id=%s stage=%s operation=%s "
            "item=%d group_size=%d provider=%s model=%s attempt=%d "
            "split_depth=%d estimated_input_tokens=%d "
            "estimated_output_tokens=%d remaining_s=%.1f duration_ms=%.1f "
            "outcome=ok",
            request_id or "-", stage_name, operation, index + 1,
            item.group_size, _safe_token(model.provider, 40),
            _safe_token(model.model, 80), attempt, item.split_depth,
            item.tokens, output_reserve, remaining_s(deadline) or 0.0,
            duration_ms,
        )
        return value

    async def _cancel_in_flight() -> None:
        tasks = list(in_flight)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        in_flight.clear()
        stats["chunks_in_flight"] = 0

    def _deadline_error(detail: str) -> HistoryAIError:
        return HistoryAIError(
            detail,
            code=ERROR_PROVIDER,
            metadata={**_stats_meta(max(1, len(pending))),
                      "failure_category": "deadline"},
        )

    def _try_split_unfit_pending() -> bool:
        if not pending:
            return False
        for item in sorted(pending, key=lambda entry: entry.order):
            viable = [
                model for model in models_list
                if model.pair not in excluded_models
                and model.provider not in excluded_providers
                and model.pair not in item.tried
                and _wait_for_pair(model) is not None
            ]
            if accessible_model(item, viable):
                continue
            if not viable:
                return False
            pieces = _split_item(item)
            if not pieces:
                raise HistoryAIError(
                    f"part {item.order[0] + 1} needs {item.tokens} input tokens, "
                    "more than every remaining eligible model can accept; it "
                    "could not be split further.",
                    code=ERROR_TOO_LARGE,
                    metadata={**_stats_meta(1),
                              "failure_category": "context_length"},
                )
            _replace_with_subitems(item, pieces)
            return True
        return False

    def accessible_model(item: _WorkItem, candidates: Sequence[_ContextModel]) -> bool:
        for model in candidates:
            if (
                model.pair not in item.tried
                and model_budget.get(model.pair, 0) >= item.tokens
            ):
                return True
        return False

    try:
        while pending or in_flight:
            if loop.time() >= deadline:
                await _cancel_in_flight()
                raise _deadline_error(
                    f"the large-context work for {len(payloads)} part(s) did not "
                    f"finish within the remaining request budget",
                )
            _stats_meta()
            if _try_split_unfit_pending():
                continue

            while (
                pending and active_total < global_limit
                and total_calls < total_calls_limit
            ):
                available: list[_ContextModel] = []
                for model in models_list:
                    if model.pair in excluded_models or model.provider in excluded_providers:
                        continue
                    if model_active.get(model.pair, 0) >= LARGE_CONTEXT_PER_MODEL_CONCURRENCY:
                        continue
                    if provider_active.get(model.provider, 0) >= provider_limits.get(model.provider, 1):
                        continue
                    if not _model_currently_eligible(manager, model):
                        continue
                    available.append(model)
                if not available:
                    break
                available.sort(key=lambda model: (
                    assigned_counts.get(model.pair, 0), _model_selection_key(model),
                ))
                progressed = False
                for model in available:
                    if active_total >= global_limit or total_calls >= total_calls_limit:
                        break
                    if model_active.get(model.pair, 0) >= LARGE_CONTEXT_PER_MODEL_CONCURRENCY:
                        continue
                    if provider_active.get(model.provider, 0) >= provider_limits.get(model.provider, 1):
                        continue
                    chosen_index = None
                    for index, item in enumerate(pending):
                        if (
                            item.tokens <= model_budget.get(model.pair, 0)
                            and model.pair not in item.tried
                        ):
                            chosen_index = index
                            break
                    if chosen_index is None:
                        continue
                    item = pending.pop(chosen_index)
                    item.attempts += 1
                    item.tried.add(model.pair)
                    total_calls += 1
                    assigned_counts[model.pair] = assigned_counts.get(model.pair, 0) + 1
                    model_active[model.pair] = model_active.get(model.pair, 0) + 1
                    provider_active[model.provider] = provider_active.get(model.provider, 0) + 1
                    active_total += 1
                    stats["calls"] = total_calls
                    stats["total_attempts"] = total_calls
                    task = asyncio.create_task(_run_item(model, item))
                    in_flight[task] = (item, model)
                    progressed = True
                if not progressed:
                    break

            if pending and total_calls >= total_calls_limit:
                await _cancel_in_flight()
                raise HistoryAIError(
                    "the large-context work reached its bounded total attempt limit",
                    code=ERROR_PROVIDER,
                    metadata={**_stats_meta(1),
                              "failure_category": "attempt_limit"},
                )

            if not in_flight:
                if not pending:
                    break
                # No model can run right now: wait only for a recoverable
                # cooldown/quarantine that fits both the wait bound and deadline.
                remaining = max(0.0, deadline - loop.time())
                wait_cap = _wait_cap()
                waits: list[float] = []
                for item in pending:
                    for model in models_list:
                        if model.pair in excluded_models or model.provider in excluded_providers:
                            continue
                        if model.pair in item.tried:
                            continue
                        if model_budget.get(model.pair, 0) < item.tokens:
                            continue
                        wait = _wait_for_pair(model)
                        if wait is not None and wait <= wait_cap:
                            waits.append(wait)
                if waits:
                    delay = min(waits)
                    logger.info(
                        "AI_LARGE_CONTEXT_WAIT request_id=%s stage=%s operation=%s "
                        "pending=%d cooldown_s=%.2f remaining_s=%.1f",
                        request_id or "-", stage_name, operation,
                        len(pending), delay, remaining,
                    )
                    await asyncio.sleep(min(
                        max(0.01, delay + 0.01), max(0.01, remaining),
                    ))
                    continue
                await _cancel_in_flight()
                raise HistoryAIError(
                    "no eligible model can complete the remaining parts within "
                    "the request deadline",
                    code=ERROR_PROVIDER,
                    metadata={**_stats_meta(max(1, len(pending))),
                              "failure_category": "no_eligible_model"},
                )

            timeout = max(0.0, deadline - loop.time())
            done, _ = await asyncio.wait(
                set(in_flight), timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                await _cancel_in_flight()
                raise _deadline_error(
                    "the large-context work did not finish before the request deadline",
                )
            for task in done:
                item, model = in_flight.pop(task)
                model_active[model.pair] = max(0, model_active.get(model.pair, 0) - 1)
                provider_active[model.provider] = max(
                    0, provider_active.get(model.provider, 0) - 1,
                )
                active_total = max(0, active_total - 1)
                try:
                    value = task.result()
                except asyncio.CancelledError:
                    await _cancel_in_flight()
                    raise
                except Exception as exc:
                    stats["failures"] = int(stats.get("failures", 0)) + 1
                    category = _failure_category_of(exc)
                    if category == "model_not_found":
                        state.excluded_models.add(model.pair)
                    elif category == "auth":
                        state.excluded_providers.add(model.provider)
                    if category == "context_length":
                        old = model_budget.get(model.pair, model.safe_input_tokens)
                        reduced = max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, item.tokens // 2)
                        if reduced < old:
                            model_budget[model.pair] = reduced
                            state.budgets[model.pair] = min(
                                state.budgets.get(model.pair, reduced), reduced,
                            )
                    remaining = max(0.0, deadline - loop.time())
                    wait_cap = _wait_cap()
                    offers: list[_ContextModel] = []
                    for candidate in models_list:
                        if candidate.pair in excluded_models or candidate.provider in excluded_providers:
                            continue
                        if candidate.pair in item.tried:
                            continue
                        if model_budget.get(candidate.pair, 0) < item.tokens:
                            continue
                        wait = _wait_for_pair(candidate)
                        if wait is not None and wait <= wait_cap:
                            offers.append(candidate)
                    if category == "context_length":
                        if (
                            offers
                            and item.attempts < LARGE_CONTEXT_MAX_ATTEMPTS
                            and total_calls < total_calls_limit
                        ):
                            pending.append(item)
                            pending.sort(key=lambda entry: entry.order)
                            stats["retries"] = int(stats.get("retries", 0)) + 1
                            _note_reason("context_length")
                            logger.info(
                                "AI_LARGE_CONTEXT_REQUEUE request_id=%s item=%d reason=context_length "
                                "provider=%s model=%s attempt=%d cooldown_s=%.2f "
                                "remaining_s=%.1f",
                                request_id or "-", item.order[0] + 1,
                                _safe_token(model.provider, 40),
                                _safe_token(model.model, 80), item.attempts,
                                float(_wait_for_pair(model) or 0.0), remaining,
                            )
                        else:
                            pieces = _split_item(item, target_override=(
                                max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, item.tokens // 2)
                            ))
                            if pieces:
                                stats["retries"] = int(stats.get("retries", 0)) + 1
                                _replace_with_subitems(item, pieces)
                                logger.info(
                                    "AI_LARGE_CONTEXT_SPLIT request_id=%s item=%d "
                                    "chunks=%d depth=%d reason=context_length "
                                    "remaining_s=%.1f",
                                    request_id or "-", item.order[0] + 1,
                                    len(pieces), item.split_depth + 1, remaining,
                                )
                            elif item.attempts < LARGE_CONTEXT_MAX_ATTEMPTS and offers:
                                pending.append(item)
                                pending.sort(key=lambda entry: entry.order)
                                stats["retries"] = int(stats.get("retries", 0)) + 1
                                _note_reason("context_length")
                            else:
                                await _cancel_in_flight()
                                raise HistoryAIError(
                                    f"part {item.order[0] + 1} failed with a context-length "
                                    "error and could not be recovered by bounded splitting",
                                    code=ERROR_PROVIDER,
                                    metadata={**_stats_meta(1),
                                              "failure_category": "context_length"},
                                ) from exc
                    else:
                        same_model_retry = False
                        if (
                            not offers
                            and item.attempts < LARGE_CONTEXT_MAX_ATTEMPTS
                            and total_calls < total_calls_limit
                            and category in (
                                "rate_limit", "timeout", "transient", "empty",
                                "invalid_output", "provider",
                            )
                        ):
                            wait = _wait_for_pair(model)
                            if wait is not None and wait <= wait_cap:
                                offers = [model]
                                item.tried.discard(model.pair)
                                same_model_retry = True
                        if (
                            offers
                            and item.attempts < LARGE_CONTEXT_MAX_ATTEMPTS
                            and total_calls < total_calls_limit
                        ):
                            pending.append(item)
                            pending.sort(key=lambda entry: entry.order)
                            stats["retries"] = int(stats.get("retries", 0)) + 1
                            _note_reason(category)
                            logger.info(
                                "AI_LARGE_CONTEXT_REQUEUE request_id=%s item=%d reason=%s "
                                "provider=%s model=%s attempt=%d same_model=%s "
                                "cooldown_s=%.2f remaining_s=%.1f",
                                request_id or "-", item.order[0] + 1,
                                _safe_token(category, 48),
                                _safe_token(model.provider, 40),
                                _safe_token(model.model, 80), item.attempts,
                                str(same_model_retry).lower(),
                                float(_wait_for_pair(model) or 0.0), remaining,
                            )
                        else:
                            await _cancel_in_flight()
                            raise HistoryAIError(
                                f"part {item.order[0] + 1} of {len(payloads)} failed after "
                                f"{item.attempts} bounded attempt(s) ({category}); "
                                "no partial result was returned",
                                code=ERROR_PROVIDER,
                                metadata={**_stats_meta(1),
                                          "failure_category": category},
                            ) from exc
                    continue
                completed.append((item.order, value))
                stats["chunks_completed"] = len(completed)
    except asyncio.CancelledError:
        await _cancel_in_flight()
        raise
    except Exception:
        await _cancel_in_flight()
        raise

    completed.sort(key=lambda entry: entry[0])
    stats["chunks_completed"] = len(completed)
    stats["chunks_failed"] = 0
    _stats_meta(0)
    return [value for _order, value in completed], stats


def _split_text_by_tokens(text: str, max_tokens: int) -> list[str]:
    """Split oversized intermediate summary text at natural boundaries (no loss)."""
    max_tokens = max(1, int(max_tokens))
    remaining = str(text or "")
    if _estimate_tokens(remaining) <= max_tokens:
        return [remaining] if remaining.strip() else []
    pieces: list[str] = []
    while remaining and _estimate_tokens(remaining) > max_tokens:
        low, high, best = 1, len(remaining), 1
        while low <= high:
            middle = (low + high) // 2
            if _estimate_tokens(remaining[:middle]) <= max_tokens:
                best = middle
                low = middle + 1
            else:
                high = middle - 1
        cut = best
        for marker in ("\n\n", "\n", " "):
            found = remaining.rfind(marker, 0, best)
            if found >= max(1, best // 2):
                cut = found + len(marker)
                break
        pieces.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        pieces.append(remaining)
    return [piece for piece in pieces if piece.strip()]


def _split_rendered_line(line: str, max_tokens: int) -> list[str]:
    """Split one oversized message line without dropping text, id or reply info."""
    budget = max(1, int(max_tokens))
    if _estimate_tokens(line) <= budget:
        return [line]
    prefix = ""
    rest = line
    match = re.match(r"^(\[\d+\] )(.*)$", line, re.S)
    if match:
        prefix, rest = match.group(1), match.group(2)
    suffix = ""
    reply = re.search(r"( \(reply to message \d+\))$", rest)
    if reply:
        rest = rest[:reply.start()]
        suffix = reply.group(1)
    overhead = _estimate_tokens(prefix) + _estimate_tokens(suffix) + 1
    text_budget = max(1, budget - overhead)
    pieces = _split_text_by_tokens(rest, text_budget)
    if not pieces:
        return [line]
    rendered = [f"{prefix}{piece}{suffix}" for piece in pieces if piece.strip()]
    return rendered or [line]


def _split_work_item(
    item: _WorkItem, target_tokens: int,
) -> list[tuple[tuple[str, ...], tuple[int, ...], int]]:
    """Split one work item into ordered token-bounded subitems (no loss)."""
    budget = max(1, int(target_tokens))
    expanded: list[tuple[str, int | None]] = []
    for index, unit in enumerate(item.units):
        mid = item.message_ids[index] if index < len(item.message_ids) else None
        if _estimate_tokens(unit) + 1 <= budget:
            expanded.append((unit, mid))
        else:
            for piece in _split_rendered_line(unit, budget):
                expanded.append((piece, mid))
    if len(expanded) <= 1:
        return []
    grouped: list[tuple[tuple[str, ...], tuple[int, ...], int]] = []
    cur_units: list[str] = []
    cur_ids: list[int] = []
    cur_tokens = 0

    def _flush() -> None:
        nonlocal cur_units, cur_ids, cur_tokens
        if cur_units:
            grouped.append((tuple(cur_units), tuple(cur_ids), cur_tokens))
        cur_units, cur_ids, cur_tokens = [], [], 0

    for unit, mid in expanded:
        cost = _estimate_tokens(unit) + 1
        if cur_units and cur_tokens + cost > budget:
            _flush()
        cur_units.append(unit)
        if mid is not None:
            cur_ids.append(mid)
        cur_tokens += cost
    _flush()
    if len(grouped) <= 1:
        return []
    if tuple(cur_units for cur_units, _ids, _tokens in grouped) == (item.units,):
        return []
    return grouped


async def _synthesize_large(
    manager: Any,
    models: Sequence[_ContextModel],
    partials: Sequence[str],
    *,
    decision: language_ai.LanguageDecision,
    instruction: str,
    request_id: str,
    deadline: float,
    state: _LargeContextState | None = None,
) -> tuple[str, dict[str, Any]]:
    """Merge chunk summaries into one answer, hierarchically when needed.

    Every candidate is sized against its OWN full synthesis budget (reduce
    system prompt + payload/instruction + reserved output), and only models
    whose budget fits are offered the work. Oversized intermediate summaries
    are reduced in chronological groups through the shared dynamic queue; a
    context-length rejection reduces that model's learned budget for all later
    levels, and rate limits reuse the manager's cooldown state. Completed
    chunk processing is never restarted.
    """
    loop = asyncio.get_running_loop()
    started = loop.time()
    state = state if state is not None else _LargeContextState()
    system = _with_instruction(
        f"{_REDUCE_SYSTEM}\n- {_language_clause(decision)}", instruction,
    )
    current = [str(part) for part in partials]
    levels = 0
    calls = 0
    retries = 0
    failures = 0
    chunks_split = 0
    hierarchical = False
    no_progress = False
    max_synthesis_calls = max(
        8,
        min(
            LARGE_CONTEXT_MAX_SYNTHESIS_CALLS,
            max(1, len(partials)) * (LARGE_CONTEXT_MAX_ATTEMPTS + 2),
        ),
    )

    def _fail(
        detail: str,
        *,
        code: str = ERROR_PROVIDER,
        category: str = "synthesis",
    ) -> HistoryAIError:
        return HistoryAIError(detail, code=code, metadata={
            "calls": calls,
            "retries": retries,
            "failures": failures,
            "chunks_split": chunks_split,
            "levels": levels,
            "hierarchical": hierarchical,
            "synthesis_status": "failed",
            "synthesis_error": category,
            "synthesis_ms": (loop.time() - started) * 1000.0,
        })

    def _absorb(exc: HistoryAIError, *, chunks: int) -> HistoryAIError:
        meta = exc.metadata
        meta["calls"] = calls + int(meta.get("calls", 0) or 0)
        meta["retries"] = retries + int(meta.get("retries", 0) or 0)
        meta["failures"] = failures + int(meta.get("failures", 0) or 0)
        meta["chunks_split"] = chunks_split + int(meta.get("chunks_split", 0) or 0)
        meta.setdefault("synthesis_status", "failed")
        meta.setdefault("levels", levels)
        meta.setdefault("hierarchical", hierarchical)
        meta.setdefault("synthesis_error", _failure_category_of(exc))
        meta.setdefault("synthesis_ms", (loop.time() - started) * 1000.0)
        ai_latency.record_stage(
            "large_context_synthesis",
            float(meta.get("synthesis_ms", 0.0) or 0.0),
            ai_latency.OUTCOME_FAILED,
            levels=int(meta.get("levels", levels) or 0),
            hierarchical=bool(meta.get("hierarchical", hierarchical)),
            chunks=chunks,
            failure_type=_safe_token(exc.code or "provider", 48),
        )
        return exc

    if not current:
        raise _fail("there was no intermediate summary text to merge", category="empty")
    while True:
        remaining = remaining_s(deadline)
        if remaining is not None and remaining < MIN_PROVIDER_CALL_TIMEOUT_S:
            raise _fail(
                "the request's time budget ran out before final synthesis",
                category="deadline",
            )
        models_left = [
            model for model in models
            if model.pair not in state.excluded_models
            and model.provider not in state.excluded_providers
        ]
        if not models_left:
            raise _fail(
                "no eligible model remained for synthesis",
                category="no_eligible_model",
            )
        budgets = {
            model.pair: _model_synthesis_payload_tokens(
                model, system=system, state=state,
            )
            for model in models_left
        }
        final_payload = _summarize_payload(current, instruction)
        final_tokens = _estimate_tokens(final_payload)
        compatible = [
            model for model in models_left
            if budgets.get(model.pair, 0) >= final_tokens
        ]
        max_budget = max(budgets.values())
        remaining_calls = max_synthesis_calls - calls
        if remaining_calls <= 0:
            raise _fail(
                "synthesis reached its bounded total request limit",
                category="attempt_limit",
            )
        if compatible:
            if levels >= LARGE_CONTEXT_MAX_SYNTHESIS_LEVELS:
                raise _fail(
                    "intermediate summaries still exceeded the final model budget "
                    f"after {LARGE_CONTEXT_MAX_SYNTHESIS_LEVELS} merge levels",
                    code=ERROR_TOO_LARGE,
                    category="levels_exhausted",
                )
            logger.info(
                "AI_LARGE_CONTEXT_SYNTHESIS request_id=%s stage=final_merge "
                "operation=synthesis levels=%d reduction_depth=%d "
                "group_count=%d group_sizes=%s "
                "estimated_input_tokens=%d estimated_output_tokens=%d "
                "target_budget=%d model_count=%d remaining_s=%.1f "
                "hierarchical=%s",
                request_id or "-", levels, levels, 1, str(len(current)),
                final_tokens, _output_reserve_tokens("synthesis"),
                max_budget, len(compatible),
                remaining if remaining is not None else 0.0,
                str(hierarchical).lower(),
            )
            try:
                results, stats = await _execute_large_batches(
                    manager, [final_payload], [final_tokens], compatible,
                    system=system, operation="synthesis", request_id=request_id,
                    deadline=deadline,
                    budget_s=remaining if remaining is not None else MIN_LLM_BUDGET_S,
                    stage_name="large_context_merge",
                    payload_units=[(final_payload,)],
                    payload_message_ids=[()],
                    payload_group_sizes=[len(current)],
                    state=state, budget_overrides=budgets,
                    wait_limit_s=None, call_limit=remaining_calls,
                )
            except HistoryAIError as exc:
                raise _absorb(exc, chunks=len(current))
            calls += int(stats.get("calls", 0) or 0)
            retries += int(stats.get("retries", 0) or 0)
            failures += int(stats.get("failures", 0) or 0)
            chunks_split += int(stats.get("chunks_split", 0) or 0)
            if len(results) == 1:
                elapsed = (loop.time() - started) * 1000.0
                logger.info(
                    "AI_LARGE_CONTEXT_SYNTHESIS_DONE request_id=%s "
                    "operation=synthesis outcome=ok levels=%d reduction_depth=%d "
                    "hierarchical=%s "
                    "calls=%d retries=%d failures=%d synthesis_ms=%.1f "
                    "remaining_s=%.1f",
                    request_id or "-", levels, levels, str(hierarchical).lower(),
                    calls, retries, failures, elapsed,
                    remaining_s(deadline) or 0.0,
                )
                ai_latency.record_stage(
                    "large_context_synthesis", elapsed,
                    ai_latency.OUTCOME_OK,
                    calls=calls, retries=retries, failures=failures,
                    levels=levels + 1, hierarchical=hierarchical,
                    chunks=len(current),
                    model_assignment=_safe_token(
                        stats.get("model_assignment") or "-", 240,
                    ),
                )
                return str(results[0]), {
                    "calls": calls,
                    "retries": retries,
                    "failures": failures,
                    "chunks_split": chunks_split,
                    "levels": levels + 1,
                    "hierarchical": hierarchical,
                    "synthesis_ms": elapsed,
                    "synthesis_status": "ok",
                    "synthesis_error": "",
                    "partial": False,
                }
            # A context-length split inside the merge call produced ordered
            # partial reductions; reduce them again at the next level.
            current = [str(item) for item in results]
            levels += 1
            hierarchical = True
            continue
        # Oversized intermediate summaries: batch and merge hierarchically.
        hierarchical = True
        if levels >= LARGE_CONTEXT_MAX_SYNTHESIS_LEVELS:
            raise _fail(
                "intermediate summaries still exceeded the final model budget "
                f"after {LARGE_CONTEXT_MAX_SYNTHESIS_LEVELS} merge levels",
                code=ERROR_TOO_LARGE,
                category="levels_exhausted",
            )
        current_tokens = sum(_estimate_tokens(str(text)) + 1 for text in current)
        eligible_budgets = [
            budgets[model.pair] for model in models_left
            if _model_currently_eligible(manager, model)
        ]
        target_budget = max(eligible_budgets or list(budgets.values()))
        target_budget = max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, int(target_budget))
        wrapper_tokens = _estimate_tokens(_summarize_payload([], instruction)) + 2
        text_budget = max(1, target_budget - wrapper_tokens)
        pieces: list[str] = []
        for text in current:
            if _estimate_tokens(_summarize_payload([text], instruction)) <= target_budget:
                pieces.append(text)
            else:
                pieces.extend(_split_text_by_tokens(text, text_budget))
        if not pieces:
            raise _fail(
                "there was no intermediate summary text to merge",
                category="empty",
            )
        groups: list[list[str]] = []
        pending_group: list[str] = []
        for piece in pieces:
            candidate = _summarize_payload(pending_group + [piece], instruction)
            if pending_group and _estimate_tokens(candidate) > target_budget:
                groups.append(pending_group)
                pending_group = [piece]
            else:
                pending_group.append(piece)
        if pending_group:
            groups.append(pending_group)
        if len(groups) <= 1:
            raise _fail(
                "the intermediate summaries could not be reduced into smaller groups",
                code=ERROR_TOO_LARGE,
                category="no_progress",
            )
        payloads = [_summarize_payload(group, instruction) for group in groups]
        payload_tokens = [_estimate_tokens(payload) for payload in payloads]
        group_sizes = [len(group) for group in groups]
        logger.info(
            "AI_LARGE_CONTEXT_SYNTHESIS request_id=%s stage=hierarchical_groups "
            "operation=synthesis levels=%d reduction_depth=%d "
            "group_count=%d group_sizes=%s "
            "estimated_input_tokens=%d estimated_output_tokens=%d "
            "target_budget=%d model_count=%d remaining_s=%.1f "
            "hierarchical=true",
            request_id or "-", levels, levels, len(groups),
            ",".join(str(size) for size in group_sizes)[:120],
            sum(payload_tokens), _output_reserve_tokens("synthesis"),
            target_budget, len(models_left),
            remaining if remaining is not None else 0.0,
        )
        try:
            results, stats = await _execute_large_batches(
                manager, payloads, payload_tokens, models_left,
                system=system, operation="synthesis", request_id=request_id,
                deadline=deadline,
                budget_s=remaining if remaining is not None else MIN_LLM_BUDGET_S,
                stage_name="large_context_merge",
                payload_units=[(payload,) for payload in payloads],
                payload_message_ids=[() for _ in payloads],
                payload_group_sizes=group_sizes,
                state=state, budget_overrides=budgets,
                wait_limit_s=None, call_limit=remaining_calls,
            )
        except HistoryAIError as exc:
            raise _absorb(exc, chunks=len(payloads))
        calls += int(stats.get("calls", 0) or 0)
        retries += int(stats.get("retries", 0) or 0)
        failures += int(stats.get("failures", 0) or 0)
        chunks_split += int(stats.get("chunks_split", 0) or 0)
        levels += 1
        new_current = [str(item) for item in results]
        if not new_current:
            raise _fail("the reduction step returned no summary", category="empty")
        new_tokens = sum(_estimate_tokens(str(text)) + 1 for text in new_current)
        if new_tokens >= current_tokens and len(new_current) >= len(current):
            no_progress = True
        if no_progress:
            raise _fail(
                "hierarchical synthesis made no progress (outputs did not shrink)",
                code=ERROR_TOO_LARGE,
                category="no_progress",
            )
        current = new_current


def _assemble_partial_summary(
    partials: Sequence[str],
    large: _LargeContextPlan,
    reason: str,
) -> str:
    """Labeled chronological fallback built ONLY from completed chunk summaries.

    Never used when any chunk is missing or invalid: the chunk stage already
    requires every chunk to succeed before synthesis starts. Every successful
    section is kept in order and the final-merge failure is stated explicitly,
    so this can never be read as a complete merged summary.
    """
    total = len(partials)
    sections: list[str] = []
    for index, part in enumerate(partials, 1):
        text = str(part or "").strip() or "(empty summary)"
        sections.append(f"Part {index} of {total}:\n{text}")
    if not sections:
        return ""
    header = (
        f"{sym.STATE_WARNING} Partial summary: the final merge step failed "
        f"({_safe_token(reason, 48)}). All {total} processed section(s) are "
        "shown below in chronological order, without a final merge."
    )
    return header + "\n\n" + "\n\n".join(sections)


async def _summarize_large(
    manager: Any,
    plan: HistoryPlan,
    decision: language_ai.LanguageDecision,
    large: _LargeContextPlan,
    request_id: str,
) -> tuple[str, dict[str, Any]]:
    loop = asyncio.get_running_loop()
    started = loop.time()
    deadline = llm_deadline(large.budget_s)
    synthesis_reserve = (
        LARGE_CONTEXT_SYNTHESIS_RESERVE_S
        if len(large.chunks) > 1 else 0.0
    )
    map_budget = max(MIN_LLM_BUDGET_S, large.budget_s - synthesis_reserve)
    map_deadline = min(deadline, llm_deadline(map_budget))
    system = _with_instruction(
        f"{_SUMMARIZE_SYSTEM}\n- {_language_clause(decision)}", plan.instruction,
    )
    payloads = ["\n".join(chunk.lines) for chunk in large.chunks]
    tokens = [chunk.tokens for chunk in large.chunks]
    state = _LargeContextState()
    partials, stats = await _execute_large_batches(
        manager, payloads, tokens, large.models,
        system=system, operation=SUMMARIZE, request_id=request_id,
        deadline=map_deadline, budget_s=map_budget,
        stage_name="large_context_chunk",
        payload_units=[chunk.lines for chunk in large.chunks],
        payload_message_ids=[chunk.message_ids for chunk in large.chunks],
        payload_group_sizes=[len(chunk.lines) for chunk in large.chunks],
        state=state,
    )
    if len(partials) == 1:
        final = str(partials[0])
        synthesis = {
            "calls": 0, "retries": 0, "failures": 0, "chunks_split": 0,
            "levels": 0, "hierarchical": False, "synthesis_ms": 0.0,
            "synthesis_status": "skipped", "synthesis_error": "",
            "partial": False,
        }
        ai_latency.mark_skipped("large_context_synthesis", "single_chunk")
    else:
        try:
            final, synthesis = await _synthesize_large(
                manager, large.models, [str(part) for part in partials],
                decision=decision, instruction=plan.instruction,
                request_id=request_id, deadline=deadline, state=state,
            )
        except HistoryAIError as exc:
            meta = dict(exc.metadata or {})
            error_category = str(
                meta.get("synthesis_error") or _failure_category_of(exc)
            )
            synthesis = {
                "calls": int(meta.get("calls", 0) or 0),
                "retries": int(meta.get("retries", 0) or 0),
                "failures": int(meta.get("failures", 0) or 0),
                "chunks_split": int(meta.get("chunks_split", 0) or 0),
                "levels": int(meta.get("levels", 0) or 0),
                "hierarchical": bool(meta.get("hierarchical", False)),
                "synthesis_ms": (
                    float(meta.get("synthesis_ms", 0.0) or 0.0)
                    or (loop.time() - started) * 1000.0
                ),
                "synthesis_status": "partial",
                "synthesis_error": error_category,
                "partial": True,
            }
            partial_text = _assemble_partial_summary(
                [str(part) for part in partials], large, error_category,
            )
            if not partial_text:
                meta["retries"] = int(stats.get("retries", 0) or 0) + int(meta.get("retries", 0) or 0)
                meta["failures"] = int(stats.get("failures", 0) or 0) + int(meta.get("failures", 0) or 0)
                meta["total_attempts"] = (
                    int(stats.get("total_attempts", 0) or 0)
                    + int(meta.get("total_attempts", 0) or 0)
                )
                meta["chunks_split"] = (
                    int(stats.get("chunks_split", 0) or 0)
                    + int(meta.get("chunks_split", 0) or 0)
                )
                meta.setdefault("chunks_total", int(stats.get("chunks_total", len(large.chunks)) or 0))
                meta.setdefault("chunks_completed", len(partials))
                meta.setdefault("model_assignment", stats.get("model_assignment") or "-")
                meta.setdefault("provider_limits", stats.get("provider_limits") or "-")
                meta.setdefault("synthesis_status", "failed")
                meta.setdefault("total_ms", (loop.time() - started) * 1000.0)
                raise
            final = partial_text
            for key in ("model_assignment", "provider_limits"):
                if meta.get(key) and not stats.get(key):
                    stats[key] = meta[key]
            logger.warning(
                "AI_LARGE_CONTEXT_PARTIAL request_id=%s operation=%s "
                "stage=partial_summary chunks_total=%d chunks_completed=%d "
                "reason=%s levels=%d reduction_depth=%d hierarchical=%s "
                "synthesis_ms=%.1f remaining_s=%.1f",
                request_id or "-", SUMMARIZE, len(large.chunks), len(partials),
                _safe_token(error_category, 48),
                synthesis["levels"], synthesis["levels"],
                str(synthesis["hierarchical"]).lower(),
                synthesis["synthesis_ms"], remaining_s(deadline) or 0.0,
            )
    final = final.strip()
    if not final:
        raise HistoryAIError(
            "the AI provider returned an empty summary", code=ERROR_PROVIDER,
        )
    stats["calls"] = int(stats.get("calls", 0) or 0) + int(synthesis.get("calls", 0) or 0)
    stats["retries"] = int(stats.get("retries", 0) or 0) + int(synthesis.get("retries", 0) or 0)
    stats["failures"] = int(stats.get("failures", 0) or 0) + int(synthesis.get("failures", 0) or 0)
    stats["chunks_split"] = int(stats.get("chunks_split", 0) or 0) + int(synthesis.get("chunks_split", 0) or 0)
    stats["levels"] = int(synthesis.get("levels", 0) or 0)
    stats["hierarchical"] = bool(synthesis.get("hierarchical", False))
    stats["synthesis_ms"] = float(synthesis.get("synthesis_ms", 0.0) or 0.0)
    stats["synthesis_status"] = str(synthesis.get("synthesis_status") or "ok")
    stats["synthesis_error"] = str(synthesis.get("synthesis_error", "") or "")
    stats["partial"] = bool(synthesis.get("partial", False))
    stats["chunks_completed"] = len(partials)
    stats["total_ms"] = (loop.time() - started) * 1000.0
    return final, stats


async def _translate_large(
    manager: Any,
    plan: HistoryPlan,
    decision: language_ai.LanguageDecision,
    large: _LargeContextPlan,
    request_id: str,
) -> tuple[dict[int, str], dict[str, Any]]:
    started = asyncio.get_running_loop().time()
    deadline = llm_deadline(large.budget_s)
    system = _with_instruction(
        f"{_TRANSLATE_SYSTEM}\n- {_language_clause(decision)}", plan.instruction,
    )
    payloads = ["\n".join(chunk.lines) for chunk in large.chunks]
    tokens = [chunk.tokens for chunk in large.chunks]

    def _parse(raw: str, item: _WorkItem) -> dict[int, str]:
        expected = tuple(dict.fromkeys(item.message_ids))
        return _parse_translation(raw, expected)

    results, stats = await _execute_large_batches(
        manager, payloads, tokens, large.models,
        system=system, operation=TRANSLATE, request_id=request_id,
        deadline=deadline, budget_s=large.budget_s,
        stage_name="large_context_chunk", parser=_parse,
        payload_units=[chunk.lines for chunk in large.chunks],
        payload_message_ids=[chunk.message_ids for chunk in large.chunks],
    )
    translated: dict[int, str] = {}
    for result in results:
        if not isinstance(result, dict):
            continue
        for message_id, text in result.items():
            if message_id in translated:
                translated[message_id] = f"{translated[message_id]} {text}".strip()
            else:
                translated[message_id] = text
    stats["chunks_completed"] = len(results)
    stats["levels"] = 0
    stats["hierarchical"] = False
    stats["synthesis_ms"] = 0.0
    stats["synthesis_status"] = "not_applicable"
    stats["total_ms"] = (asyncio.get_running_loop().time() - started) * 1000.0
    return translated, stats


# ── provider calls ────────────────────────────────────────────────────────


_SAFE_FAILURE_ORIGINS = {
    "authentication": "auth",
    "auth": "auth",
    "endpoint": "endpoint",
    "internal": "internal",
    "model_lookup": "model_not_found",
    "model_not_found": "model_not_found",
    "network": "network",
    "provider": "provider",
    "rate_limit": "rate_limit",
    "rate_limited": "rate_limit",
    "request": "request",
    "request_validation": "request",
    "server": "server",
    "timeout": "timeout",
}
_SAFE_FINISH_REASONS = {
    "blocked": "blocked",
    "content_filter": "content_filter",
    "function_call": "tool_calls",
    "length": "length",
    "max_tokens": "length",
    "recitation": "recitation",
    "safety": "safety",
    "stop": "stop",
    "tool_call": "tool_calls",
    "tool_calls": "tool_calls",
}


def _safe_failure_origin(metadata: Any) -> str:
    """Map only known provider metadata values; arbitrary strings stay hidden."""
    if not isinstance(metadata, dict):
        return "unknown"
    raw = metadata.get("failure_origin") or metadata.get("failure_type")
    if not isinstance(raw, str):
        return "unknown"
    return _SAFE_FAILURE_ORIGINS.get(raw.strip().lower(), "unknown")


def _safe_finish_reason(metadata: Any) -> str:
    """Allowlist the stable completion reasons; never echo provider text."""
    if not isinstance(metadata, dict):
        return "none"
    raw = metadata.get("finish_reason")
    if not isinstance(raw, str):
        return "none"
    key = raw.strip().lower()
    if not key:
        return "none"
    return _SAFE_FINISH_REASONS.get(key, "unknown")


def _safe_fallback_exhausted(metadata: Any) -> bool | str:
    """Return only a real boolean (or explicitly unknown), never truthiness."""
    if not isinstance(metadata, dict) or "fallback_exhausted" not in metadata:
        return False
    value = metadata.get("fallback_exhausted")
    return value if isinstance(value, bool) else "unknown"


#: Bounds for the routing diagnostics copied out of the manager's matrix.
_MAX_DIAGNOSTIC_CANDIDATES = 32
_MAX_DIAGNOSTIC_CATEGORIES = 8


def _provider_diagnostics(metadata: Any) -> dict[str, Any]:
    """Bounded provider-side failure counts from the manager's matrix.

    Keeps only scalar counts and normalized failure categories. The matrix's
    free-text ``reason`` (provider response text), prompts, message bodies,
    Telegram identifiers and credentials are never copied.
    """
    if not isinstance(metadata, dict):
        return {}
    matrix = metadata.get("provider_matrix")
    if not isinstance(matrix, list) or not matrix:
        return {}
    failed = skipped = 0
    categories: list[str] = []
    for entry in matrix[:_MAX_DIAGNOSTIC_CANDIDATES]:
        if not isinstance(entry, dict):
            continue
        outcome = str(entry.get("outcome") or "")
        if outcome == "failed":
            failed += 1
        elif outcome == "skipped":
            skipped += 1
        category = str(entry.get("category") or "").strip()
        if category and category not in categories:
            categories.append(category[:40])
    diagnostics: dict[str, Any] = {"candidates_failed": failed}
    if skipped:
        diagnostics["candidates_skipped"] = skipped
    if categories:
        diagnostics["failure_categories"] = ",".join(
            categories[:_MAX_DIAGNOSTIC_CATEGORIES]
        )
    return diagnostics


def _failure_reason(response: Any) -> str:
    metadata = getattr(response, "metadata", None) or {}
    category = str(metadata.get("failure_type") or "").strip()
    text = str(getattr(response, "text", "") or "").strip()
    if text and category:
        return f"{category}: {text}"
    return text or category or "unknown provider error"


async def _call(
    manager: Any,
    *,
    system: str,
    payload: str,
    request_id: str = "",
    deadline: float | None = None,
    routing: dict[str, Any] | None = None,
) -> str:
    """One LLM call through the existing ProviderManager, bounded by ``deadline``.

    ``tools=[]`` keeps the auxiliary call a plain completion — the history
    operations never request further tool calls. The bound is
    :func:`call_timeout`: the provider safety ceiling intersected with the time
    left in the operation — never unlimited, never a bare HTTP timeout.
    """
    timeout = call_timeout(deadline)
    if timeout < MIN_PROVIDER_CALL_TIMEOUT_S:
        logger.warning(
            "AI_EXEC_TRACE request_id=%s stage=provider_call_failed "
            "error=deadline_exhausted timeout_s=%.1f",
            request_id or "-", timeout,
        )
        raise HistoryAIError(
            "the AI work did not finish: the request's time budget ran out "
            "before this AI provider call",
            code=ERROR_PROVIDER,
            metadata={"failure_category": "deadline"},
        )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": payload},
    ]
    logger.info(
        "AI_EXEC_TRACE request_id=%s stage=provider_call_started timeout_s=%.1f",
        request_id or "-", timeout,
    )
    occurrence_trace("provider_call_started", timeout_s=f"{timeout:.1f}")
    chat_kwargs: dict[str, Any] = {"tools": []}
    if routing is not None:
        # The large-context scheduler pins ONE eligible model per part.
        chat_kwargs["routing"] = routing
    try:
        response = await asyncio.wait_for(
            manager.chat(messages, **chat_kwargs),
            timeout=timeout,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError as exc:
        logger.warning(
            "AI_EXEC_TRACE request_id=%s stage=provider_call_failed error=timeout "
            "timeout_s=%.1f",
            request_id or "-", timeout,
        )
        occurrence_trace(
            "provider_call_result", outcome="timeout",
            timeout_s=f"{timeout:.1f}", category="provider_timeout",
        )
        raise HistoryAIError(
            f"the AI provider did not respond within {timeout:g}s",
            code=ERROR_PROVIDER,
            metadata={"failure_category": "timeout"},
        ) from exc
    except Exception as exc:  # noqa: BLE001 — provider mesh boundary
        logger.warning(
            "AI_EXEC_TRACE request_id=%s stage=provider_call_failed error=%s",
            request_id or "-", type(exc).__name__,
        )
        occurrence_trace(
            "provider_call_result", outcome="exception",
            exception=type(exc).__name__, category="provider_exception",
        )
        raise HistoryAIError(
            f"the AI provider call failed: {type(exc).__name__}: {exc}",
            code=ERROR_PROVIDER,
            metadata={"failure_category": "provider"},
        ) from exc

    metadata = getattr(response, "metadata", None) or {}
    provider = str(getattr(response, "provider_name", "") or "") or "-"
    if not getattr(response, "success", False):
        logger.warning(
            "AI_EXEC_TRACE request_id=%s stage=provider_call_failed error=%s",
            request_id or "-", _failure_reason(response),
        )
        diagnostics = _provider_diagnostics(metadata)
        failure_category = _classify_provider_failure(
            metadata, str(getattr(response, "text", "") or ""),
        )
        occurrence_trace(
            "provider_call_result", outcome="provider_failed",
            provider=provider, failure_origin=_safe_failure_origin(metadata),
            fallback_exhausted=_safe_fallback_exhausted(metadata),
            category=f"provider_response_failure:{failure_category}",
            **diagnostics,
        )
        raise HistoryAIError(
            f"the AI provider failed ({_failure_reason(response)})",
            code=ERROR_PROVIDER,
            metadata={**diagnostics, "failure_category": failure_category},
        )
    text = str(getattr(response, "text", "") or "").strip()
    if not text:
        logger.warning(
            "AI_EXEC_TRACE request_id=%s stage=provider_call_failed error=empty_response",
            request_id or "-",
        )
        occurrence_trace(
            "provider_call_result", outcome="empty_output", provider=provider,
            category="provider_empty_output",
            finish_reason=_safe_finish_reason(metadata),
        )
        raise HistoryAIError(
            "the AI provider returned an empty response",
            code=ERROR_PROVIDER,
            metadata={"failure_category": "empty"},
        )
    logger.info(
        "AI_EXEC_TRACE request_id=%s stage=provider_call_completed chars=%s",
        request_id or "-", len(text),
    )
    occurrence_trace(
        "provider_call_result", outcome="completed", provider=provider,
        output_chars=len(text),
    )
    return text


async def _map(
    manager: Any,
    chunks: Sequence[_Chunk],
    worker: Any,
    *,
    budget_s: float,
    request_id: str = "",
) -> list[str]:
    """Run the map phase paced inside the budget (never as one burst).

    Starts are spaced by :func:`call_spacing` so a large history does not put a
    simultaneous wave of requests on one provider; the semaphore still bounds
    how many are in flight at once. Results keep the chunk order.
    """
    semaphore = asyncio.Semaphore(MAP_CONCURRENCY)
    spacing = call_spacing(len(chunks), budget_s)
    loop = asyncio.get_running_loop()
    base = loop.time()
    logger.info(
        "AI_EXEC_TRACE request_id=%s stage=map_planned calls=%s spacing_s=%.2f "
        "budget_s=%.0f concurrency=%s",
        request_id or "-", len(chunks), spacing, budget_s, MAP_CONCURRENCY,
    )
    occurrence_trace(
        "ai_map_started", calls=len(chunks), budget_s=f"{budget_s:.0f}",
        concurrency=MAP_CONCURRENCY,
    )

    async def _one(index: int, chunk: _Chunk) -> str:
        if spacing:
            wait = (base + index * spacing) - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
        async with semaphore:
            return await worker(chunk)

    try:
        results = await asyncio.wait_for(
            asyncio.gather(
                *(_one(index, chunk) for index, chunk in enumerate(chunks)),
                return_exceptions=True,
            ),
            timeout=budget_s,
        )
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError as exc:
        raise HistoryAIError(
            f"the AI work did not finish within {budget_s:.0f}s",
            code=ERROR_PROVIDER,
        ) from exc

    for result in results:
        if isinstance(result, asyncio.CancelledError):
            raise result
    failures = [r for r in results if isinstance(r, BaseException)]
    if failures:
        occurrence_trace(
            "ai_map_result", outcome="failed", failures=len(failures),
            exception=type(failures[0]).__name__, category="provider_failure",
        )
        first = failures[0]
        if isinstance(first, HistoryAIError):
            raise first
        raise HistoryAIError(
            f"the AI provider failed: {type(first).__name__}: {first}",
            code=ERROR_PROVIDER,
        )
    occurrence_trace("ai_map_result", outcome="completed", calls=len(results))
    return [str(r) for r in results]


# ── prompt construction ───────────────────────────────────────────────────


_TRANSLATE_SYSTEM = (
    "You are a precise translator working inside a Telegram assistant.\n"
    "Translate the messages the user sends.\n"
    "Rules:\n"
    "- Return EXACTLY one line per input message, in the same order, formatted "
    "as: [id] translation\n"
    "- Copy the numeric id inside the brackets exactly as given. Never invent, "
    "merge, split, reorder or omit a message.\n"
    "- Keep each translation on a single line (no line breaks inside a message).\n"
    "- Translate only; do not answer, comment, explain or add headings, "
    "numbering or notes.\n"
    "- Keep placeholders such as [media] as they are."
)

_SUMMARIZE_SYSTEM = (
    "You write faithful summaries of Telegram conversations.\n"
    "Rules:\n"
    "- Summarize ONLY what the provided messages contain. Never invent facts, "
    "names, numbers, dates or decisions.\n"
    "- Write flowing prose (or a short bullet list when that is clearly more "
    "readable). Do not include message ids, speaker ids, chunk numbers or any "
    "technical detail about your input.\n"
    "- Be concise and specific: cover the topics, decisions, questions and open "
    "items.\n"
    "- Output the summary text only: no preamble, no 'Summary:' heading, no "
    "notes about your process."
)

_REDUCE_SYSTEM = (
    "You merge partial summaries of ONE Telegram conversation into a single "
    "coherent final summary.\n"
    "Rules:\n"
    "- Merge them into one flowing summary; remove repetition, keep concrete "
    "facts, names, numbers, dates, decisions and open questions.\n"
    "- Never invent anything that is not present in the partial summaries.\n"
    "- Do not mention this merge step, the number of parts, or any chunk/"
    "message id.\n"
    "- Output the final summary text only: no preamble, no headings, no notes."
)


def _language_clause(decision: language_ai.LanguageDecision) -> str:
    """The ONE language line every map/reduce call receives.

    Auto reports its documented behavior honestly: a resolved source language is
    named, and an unresolved source is stated as the English fallback instead of
    claiming detection succeeded.
    """
    if decision.mode == "auto" and decision.detected:
        return (
            f"Write the result in {decision.label}, the dominant language of the "
            "source messages."
        )
    if decision.mode == "auto":
        return (
            "Write the result in English: the source language could not be "
            "resolved, so this is the documented Auto fallback."
        )
    return f"Write the result in {decision.label}."


def _with_instruction(system: str, instruction: str) -> str:
    if not instruction:
        return system
    return f"{system}\n- The owner added this instruction: {instruction}"


def _summarize_payload(chunks: Sequence[str], instruction: str = "") -> str:
    body = "\n\n".join(chunks)
    if instruction:
        return f"Owner instruction: {instruction}\n\n{body}"
    return body


# ── result parsing / assembly ─────────────────────────────────────────────


def _parse_translation(raw: str, expected_ids: Sequence[int]) -> dict[int, str]:
    """Parse ``[id] text`` lines and require every expected id.

    A missing message is an honest failure — never a silently dropped
    translation.
    """
    expected = set(expected_ids)
    parsed: dict[int, str] = {}
    for line in raw.splitlines():
        match = re.match(r"^\s*\[(\d+)\]\s*(.*)$", line)
        if not match:
            continue
        message_id = int(match.group(1))
        body = match.group(2).strip()
        if message_id in expected and body:
            if message_id in parsed:
                parsed[message_id] = f"{parsed[message_id]} {body}".strip()
            else:
                parsed[message_id] = body
    missing = sorted(expected - set(parsed))
    if missing:
        raise HistoryAIError(
            f"the AI provider returned no translation for {len(missing)} of "
            f"{len(expected)} messages",
            code=ERROR_PROVIDER,
        )
    return parsed


def _resolve_manager(provider_manager: Any) -> Any:
    if provider_manager is not None:
        return provider_manager
    from backend.ai.engine.engine import get_engine

    engine = get_engine()
    return getattr(engine, "provider_manager", None) if engine is not None else None


def _result_data(
    plan: HistoryPlan,
    *,
    language: str = "",
    decision: language_ai.LanguageDecision | None = None,
) -> dict[str, Any]:
    """Small structured payload. Never carries message bodies or internals."""
    first = plan.messages[0].message_id if plan.messages else None
    last = plan.messages[-1].message_id if plan.messages else None
    payload = {
        "operation": plan.operation,
        "requested": plan.requested,
        "processed": len(plan.messages),
        "text_messages": len(plan.text_messages),
        "truncated": plan.truncated,
        "capped": plan.capped,
        "language": language,
        # The exact eligible range the operation covered, for callers that must
        # report it (the History & Intelligence panel). Additive metadata: no
        # message body, sender identity or peer id is exposed here.
        "first_message_id": first,
        "last_message_id": last,
    }
    if decision is not None:
        # The effective language and WHY it was chosen travel with the result;
        # the provider is never reported as having complied.
        payload.update(decision.as_metadata())
    return payload


def _prepare_failure(exc: HistoryAIError) -> tuple[bool, str, dict[str, Any]]:
    """The honest result for a planning failure.

    A product-policy refusal is not a retrieval failure and must not be worded
    as one: the chat was read fine, its type simply does not permit that count.
    """
    if exc.code == ERROR_POLICY:
        return False, f"{sym.STATE_FAILED} {exc}", {"error": exc.code}
    return False, f"{sym.STATE_FAILED} Couldn't read the Telegram history: {exc}", {
        "error": exc.code,
    }


def _finish(
    plan: HistoryPlan,
    body: str,
    language: str = "",
    decision: language_ai.LanguageDecision | None = None,
    *,
    extra: dict[str, Any] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    notes = plan.notes()
    text = body.strip()
    if notes:
        text = f"{text}\n\n" + "\n".join(notes) if text else "\n".join(notes)
    data = _result_data(plan, language=language, decision=decision)
    if extra:
        data.update(extra)
    return True, text, data


def _decision_for(
    messages: Sequence[HistoryMessage],
    *,
    language: Any,
    global_language: Any,
) -> language_ai.LanguageDecision:
    """Resolve request > global > default for an already-fetched history.

    Raises ``HistoryAIError`` for an unsupported value so the operation refuses
    deterministically instead of quietly using a different language.
    """
    try:
        return language_ai.resolve(
            request=language,
            global_value=global_language,
            source_texts=[m.text for m in messages],
        )
    except language_ai.LanguageError as exc:
        raise HistoryAIError(str(exc), code=ERROR_LANGUAGE) from exc


# ── public API ────────────────────────────────────────────────────────────


async def translate_history(
    source: Any,
    chat_id: Any,
    *,
    count: Any = DEFAULT_COUNT,
    language: Any = None,
    global_language: Any = None,
    instruction: Any = None,
    provider_manager: Any = None,
    current_message_id: Any = None,
    request_id: str = "",
    timeout_s: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Translate the most recent eligible Telegram messages.

    Returns ``(success, text, data)`` — the same shape as
    ``backend/services/web_search_service.do_web_search``. Message ids and
    chronological order are preserved; empty/media-only messages keep their
    place with a placeholder instead of being dropped.

    ``current_message_id`` excludes the requesting command from the history.
    """
    manager = _resolve_manager(provider_manager)
    if manager is None:
        return False, f"{sym.STATE_FAILED} Translation unavailable — the AI engine is not running.", {
            "error": ERROR_ENGINE,
        }

    try:
        plan = await _prepare(
            source, chat_id, operation=TRANSLATE, count=count,
            language=language, instruction=instruction,
            current_message_id=current_message_id, request_id=request_id,
        )
    except HistoryAIError as exc:
        return _prepare_failure(exc)

    try:
        decision = _decision_for(
            plan.text_messages, language=language, global_language=global_language,
        )
    except HistoryAIError as exc:
        return False, f"{sym.STATE_FAILED} Translation failed: {exc}", {
            "error": exc.code,
        }
    if decision.is_auto:
        return False, (
            f"{sym.STATE_FAILED} Translation needs a concrete target language; "
            "Auto is available for summaries."
        ), {"error": ERROR_LANGUAGE}

    if not plan.messages:
        return True, "There are no messages to translate in this chat.", _result_data(
            plan, decision=decision,
        )

    try:
        large_plan = _maybe_large_context_plan(
            manager,
            plan.messages,
            operation=TRANSLATE,
            existing_chunk_budget=TRANSLATE_CHUNK_TOKEN_BUDGET,
            with_attribution=False,
            with_ids=True,
            timeout_s=timeout_s,
        )
    except HistoryAIError as exc:
        return False, f"{sym.STATE_FAILED} Translation failed: {exc}", {
            "error": exc.code, **_result_data(plan, decision=decision),
        }
    if large_plan is not None:
        started = asyncio.get_running_loop().time()
        try:
            async with ai_latency.stage("large_context") as large_span:
                _record_large_context_activation(large_plan, request_id)
                translated, large_stats = await _translate_large(
                    manager, plan, decision, large_plan, request_id,
                )
                total_ms = (asyncio.get_running_loop().time() - started) * 1000.0
                large_stats["total_ms"] = total_ms
                _log_large_context_trace(
                    large_plan, request_id=request_id, success=True,
                    stats=large_stats,
                )
                extra_meta = dict(
                    retries=int(large_stats.get("retries", 0) or 0),
                    failures=int(large_stats.get("failures", 0) or 0),
                    chunks_total=int(large_stats.get("chunks_total", len(large_plan.chunks)) or 0),
                    chunks_pending=int(large_stats.get("chunks_pending", 0) or 0),
                    chunks_in_flight=int(large_stats.get("chunks_in_flight", 0) or 0),
                    chunks_split=int(large_stats.get("chunks_split", 0) or 0),
                    chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                    chunks_failed=0,
                    total_attempts=int(large_stats.get("total_attempts", 0) or 0),
                    provider_limits=str(large_stats.get("provider_limits") or "-"),
                    synthesis_status=str(large_stats.get("synthesis_status") or "not_applicable"),
                    synthesis_ms=0.0,
                    levels=0,
                    hierarchical=False,
                    total_latency_ms=round(total_ms, 3),
                )
                reasons = large_stats.get("reassignment_reasons")
                if isinstance(reasons, dict) and reasons:
                    extra_meta["reassignment_reasons"] = ",".join(
                        f"{key}:{int(value)}" for key, value in sorted(reasons.items())
                    )
                ai_latency.set_meta(**extra_meta)
                large_span.add_meta(**extra_meta)
        except asyncio.CancelledError:
            raise
        except HistoryAIError as exc:
            total_ms = (asyncio.get_running_loop().time() - started) * 1000.0
            large_stats = dict(exc.metadata or {})
            large_stats.setdefault("total_ms", total_ms)
            _log_large_context_trace(
                large_plan, request_id=request_id, success=False,
                stats=large_stats, error_code=exc.code,
            )
            ai_latency.set_meta(
                retries=int(large_stats.get("retries", 0) or 0),
                failures=int(large_stats.get("failures", 0) or 0),
                chunks_total=int(large_stats.get("chunks_total", len(large_plan.chunks)) or 0),
                chunks_pending=int(large_stats.get("chunks_pending", 0) or 0),
                chunks_in_flight=int(large_stats.get("chunks_in_flight", 0) or 0),
                chunks_split=int(large_stats.get("chunks_split", 0) or 0),
                chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                chunks_failed=int(large_stats.get("chunks_failed", 0) or 0),
                synthesis_status=str(large_stats.get("synthesis_status") or "not_applicable"),
                total_latency_ms=round(total_ms, 3),
            )
            return False, f"{sym.STATE_FAILED} Translation failed: {exc}", {
                "error": exc.code, **_result_data(plan, decision=decision),
            }
        lines = [
            f"[{m.message_id}] {translated.get(m.message_id) or _visible_body(m)}"
            for m in plan.messages
        ]
        return _finish(
            plan, "\n".join(lines), language=decision.label, decision=decision,
            extra={
                "large_context": True,
                "chunks": len(large_plan.chunks),
                "estimated_input_tokens": large_plan.estimated_input_tokens,
            },
        )

    chunks = _chunk_history(
        plan.messages, with_attribution=False,
        token_budget=TRANSLATE_CHUNK_TOKEN_BUDGET,
    )
    budget = llm_budget(timeout_s)
    deadline = llm_deadline(budget)
    capacity = map_call_capacity(budget)
    if len(chunks) > capacity:
        return False, _capacity_refusal(
            plan.messages, chunks=len(chunks), reduce_calls=0, capacity=capacity,
            budget_s=budget, with_attribution=False,
            token_budget=TRANSLATE_CHUNK_TOKEN_BUDGET, with_ids=True,
        ), {"error": ERROR_TOO_LARGE, **_result_data(plan, decision=decision)}

    if not chunks:
        # Messages exist but none has text: keep identity, translate nothing.
        body = "\n".join(f"[{m.message_id}] {_visible_body(m)}" for m in plan.messages)
        return _finish(plan, body, decision=decision)

    system = _with_instruction(
        f"{_TRANSLATE_SYSTEM}\n- {_language_clause(decision)}", plan.instruction,
    )

    async def _translate_chunk(chunk: _Chunk) -> str:
        return await _call(
            manager, system=system, payload="\n".join(chunk.lines),
            request_id=request_id, deadline=deadline,
        )

    try:
        raw_results = await _map(
            manager, chunks, _translate_chunk,
            budget_s=budget, request_id=request_id,
        )
        translated: dict[int, str] = {}
        for chunk, raw in zip(chunks, raw_results, strict=False):
            translated.update(_parse_translation(raw, chunk.message_ids))
    except HistoryAIError as exc:
        return False, f"{sym.STATE_FAILED} Translation failed: {exc}", {
            "error": exc.code, **_result_data(plan, decision=decision),
        }

    lines = [
        f"[{m.message_id}] {translated.get(m.message_id) or _visible_body(m)}"
        for m in plan.messages
    ]
    return _finish(
        plan, "\n".join(lines), language=decision.label, decision=decision,
    )


async def summarize_incremental(
    messages: Sequence[HistoryMessage],
    *,
    previous_summary: Any = "",
    instruction: Any = "",
    language: Any = None,
    global_language: Any = None,
    provider_manager: Any = None,
    request_id: str = "",
    timeout_s: Any = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Extend ONE cumulative summary with an already-fetched message batch.

    This is the scheduled-History boundary: the caller owns retrieval, cursor
    selection and the durable commit. The provider receives only message bodies
    and the owner-authored instruction (no ids, attribution, peer or task
    metadata), reusing the same chunking, pacing and bounded provider calls as
    the manual summarizer. An empty batch is a successful no-op; an over-limit
    result is an honest failure, never a truncation.
    """
    manager = _resolve_manager(provider_manager)
    if manager is None:
        occurrence_trace(
            "ai_summarization_result", outcome="engine_unavailable",
            category="ai_engine_unavailable",
        )
        return False, f"{sym.STATE_FAILED} Summarization unavailable — the AI engine is not running.", {
            "error": ERROR_ENGINE,
        }

    text_messages = tuple(message for message in messages if message.text.strip())
    try:
        decision = _decision_for(
            text_messages, language=language, global_language=global_language,
        )
    except HistoryAIError as exc:
        return False, f"{sym.STATE_FAILED} Summary failed: {exc}", {"error": exc.code}
    if not text_messages:
        occurrence_trace(
            "ai_summarization_result", outcome="no_text_messages",
            text_messages=0,
        )
        return True, "", {"processed": len(messages), "text_messages": 0}

    chunks = _chunk_history(
        text_messages,
        with_attribution=False,
        token_budget=SUMMARIZE_CHUNK_TOKEN_BUDGET,
        with_ids=False,
    )
    occurrence_trace(
        "ai_chunking_result", text_messages=len(text_messages), chunks=len(chunks),
        previous_summary_present=bool(str(previous_summary or "").strip()),
    )
    budget = llm_budget(timeout_s)
    deadline = llm_deadline(budget)
    map_budget = budget - ASSUMED_CALL_LATENCY_S if len(chunks) > 1 else budget
    map_deadline = min(deadline, llm_deadline(map_budget))
    capacity = map_call_capacity(map_budget)
    if len(chunks) > capacity:
        occurrence_trace(
            "ai_capacity_result", outcome="refused", chunks=len(chunks),
            capacity=capacity, category="ai_time_budget",
        )
        return False, (
            f"{sym.STATE_FAILED} This batch needs {len(chunks)} AI calls, more "
            f"than the {capacity} one scheduled run can finish inside its "
            f"{map_budget:.0f}s budget."
        ), {"error": ERROR_TOO_LARGE, "processed": len(messages), "chunks": len(chunks)}
    occurrence_trace(
        "ai_capacity_result", outcome="accepted", chunks=len(chunks),
        capacity=capacity,
    )
    system = _with_instruction(
        f"{_SUMMARIZE_SYSTEM}\n- {_language_clause(decision)}",
        _clamp_instruction(instruction),
    )

    async def _summarize_chunk(chunk: _Chunk) -> str:
        return await _call(
            manager, system=system, payload="\n".join(chunk.lines),
            request_id=request_id, deadline=map_deadline,
        )

    try:
        partials = await _map(
            manager, chunks, _summarize_chunk,
            budget_s=map_budget, request_id=request_id,
        )
        prior = str(previous_summary or "").strip()
        if prior and len(prior.encode("utf-8")) > 32768:
            return False, f"{sym.STATE_FAILED} The previous summary is over the durable size limit.", {
                "error": ERROR_TOO_LARGE,
            }
        if prior or len(partials) > 1:
            reduce_inputs = ([prior] if prior else []) + partials
            final = await _call(
                manager,
                system=_with_instruction(
                    f"{_REDUCE_SYSTEM}\n- {_language_clause(decision)}",
                    _clamp_instruction(instruction),
                ),
                payload=_summarize_payload(reduce_inputs, _clamp_instruction(instruction)),
                request_id=request_id,
                deadline=deadline,
            )
        else:
            final = partials[0]
    except asyncio.CancelledError:
        raise
    except HistoryAIError as exc:
        occurrence_trace(
            "ai_summarization_result", outcome="failed", error_code=exc.code,
            chunks=len(chunks), category="provider_failure",
        )
        return False, f"{sym.STATE_FAILED} Summary failed: {exc}", {
            "error": exc.code, "processed": len(messages), "chunks": len(chunks),
            **exc.metadata,
        }

    final = final.strip()
    if not final:
        occurrence_trace(
            "ai_output_result", outcome="empty", chunks=len(chunks),
            category="empty_generated_output",
        )
        return False, f"{sym.STATE_FAILED} The AI provider returned an empty summary.", {
            "error": ERROR_PROVIDER, "processed": len(messages), "chunks": len(chunks),
        }
    occurrence_trace(
        "ai_output_result", outcome="generated", chunks=len(chunks),
        output_chars=len(final),
    )
    return True, final, {
        "processed": len(messages),
        "text_messages": len(text_messages),
        "chunks": len(chunks),
        **decision.as_metadata(),
    }


async def summarize_history(
    source: Any,
    chat_id: Any,
    *,
    count: Any = DEFAULT_COUNT,
    language: Any = None,
    global_language: Any = None,
    instruction: Any = None,
    provider_manager: Any = None,
    current_message_id: Any = None,
    request_id: str = "",
    timeout_s: Any = None,
    with_identifiers: bool = True,
) -> tuple[bool, str, dict[str, Any]]:
    """Summarize the most recent eligible Telegram messages with the LLM.

    Hierarchical (map-reduce): each bounded chunk is summarized by the provider,
    then the chunk summaries are merged by one further provider call when the
    history spans more than one chunk. A single-chunk history returns that one
    summary — no fake aggregation step.

    ``current_message_id`` excludes the requesting command from the history.
    ``with_identifiers=False`` is the deterministic UI mode: the provider gets
    only message text and the owner's instruction, never message ids or sender
    ids. The default ``True`` preserves every existing caller's prompt.

    ``language`` is the explicit request-level selection (a catalog code, label
    or ``auto``); ``global_language`` is the owner's stored default. The shared
    resolver applies request > global > English exactly once, and the SAME
    decision drives the map and reduce prompts.
    """
    manager = _resolve_manager(provider_manager)
    if manager is None:
        return False, f"{sym.STATE_FAILED} Summarization unavailable — the AI engine is not running.", {
            "error": ERROR_ENGINE,
        }

    try:
        plan = await _prepare(
            source, chat_id, operation=SUMMARIZE, count=count,
            instruction=instruction,
            current_message_id=current_message_id, request_id=request_id,
        )
    except HistoryAIError as exc:
        return _prepare_failure(exc)

    try:
        decision = _decision_for(
            plan.text_messages, language=language, global_language=global_language,
        )
    except HistoryAIError as exc:
        return False, f"{sym.STATE_FAILED} Summary failed: {exc}", {"error": exc.code}

    if not plan.text_messages:
        if plan.messages:
            return True, "None of these messages contains text to summarize.", _result_data(
                plan, decision=decision,
            )
        return True, "There are no messages to summarize in this chat.", _result_data(
            plan, decision=decision,
        )

    try:
        large_plan = _maybe_large_context_plan(
            manager,
            plan.messages,
            operation=SUMMARIZE,
            existing_chunk_budget=SUMMARIZE_CHUNK_TOKEN_BUDGET,
            with_attribution=with_identifiers,
            with_ids=with_identifiers,
            timeout_s=timeout_s,
        )
    except HistoryAIError as exc:
        return False, f"{sym.STATE_FAILED} Summary failed: {exc}", {
            "error": exc.code, **_result_data(plan, decision=decision),
        }
    if large_plan is not None:
        started = asyncio.get_running_loop().time()
        try:
            async with ai_latency.stage("large_context") as large_span:
                _record_large_context_activation(large_plan, request_id)
                final, large_stats = await _summarize_large(
                    manager, plan, decision, large_plan, request_id,
                )
                total_ms = (asyncio.get_running_loop().time() - started) * 1000.0
                large_stats["total_ms"] = total_ms
                _log_large_context_trace(
                    large_plan, request_id=request_id, success=True,
                    stats=large_stats,
                )
                extra_meta = dict(
                    retries=int(large_stats.get("retries", 0) or 0),
                    failures=int(large_stats.get("failures", 0) or 0),
                    chunks_total=int(large_stats.get("chunks_total", len(large_plan.chunks)) or 0),
                    chunks_pending=int(large_stats.get("chunks_pending", 0) or 0),
                    chunks_in_flight=int(large_stats.get("chunks_in_flight", 0) or 0),
                    chunks_split=int(large_stats.get("chunks_split", 0) or 0),
                    chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                    chunks_failed=0,
                    total_attempts=int(large_stats.get("total_attempts", 0) or 0),
                    provider_limits=str(large_stats.get("provider_limits") or "-"),
                    synthesis_status=str(large_stats.get("synthesis_status") or "ok"),
                    synthesis_error=str(large_stats.get("synthesis_error") or ""),
                    partial_summary=bool(large_stats.get("partial", False)),
                    synthesis_ms=round(float(large_stats.get("synthesis_ms", 0.0) or 0.0), 3),
                    levels=int(large_stats.get("levels", 0) or 0),
                    hierarchical=bool(large_stats.get("hierarchical", False)),
                    total_latency_ms=round(total_ms, 3),
                )
                reasons = large_stats.get("reassignment_reasons")
                if isinstance(reasons, dict) and reasons:
                    extra_meta["reassignment_reasons"] = ",".join(
                        f"{key}:{int(value)}" for key, value in sorted(reasons.items())
                    )
                ai_latency.set_meta(**extra_meta)
                large_span.add_meta(**extra_meta)
        except asyncio.CancelledError:
            raise
        except HistoryAIError as exc:
            total_ms = (asyncio.get_running_loop().time() - started) * 1000.0
            large_stats = dict(exc.metadata or {})
            large_stats.setdefault("total_ms", total_ms)
            _log_large_context_trace(
                large_plan, request_id=request_id, success=False,
                stats=large_stats, error_code=exc.code,
            )
            ai_latency.set_meta(
                retries=int(large_stats.get("retries", 0) or 0),
                failures=int(large_stats.get("failures", 0) or 0),
                chunks_total=int(large_stats.get("chunks_total", len(large_plan.chunks)) or 0),
                chunks_pending=int(large_stats.get("chunks_pending", 0) or 0),
                chunks_in_flight=int(large_stats.get("chunks_in_flight", 0) or 0),
                chunks_split=int(large_stats.get("chunks_split", 0) or 0),
                chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                chunks_failed=int(large_stats.get("chunks_failed", 0) or 0),
                synthesis_status=str(large_stats.get("synthesis_status") or "failed"),
                synthesis_ms=round(float(large_stats.get("synthesis_ms", 0.0) or 0.0), 3),
                levels=int(large_stats.get("levels", 0) or 0),
                hierarchical=bool(large_stats.get("hierarchical", False)),
                total_latency_ms=round(total_ms, 3),
            )
            return False, f"{sym.STATE_FAILED} Summary failed: {exc}", {
                "error": exc.code, **_result_data(plan, decision=decision),
            }
        return _finish(
            plan, final, language=decision.label, decision=decision,
            extra={
                "large_context": True,
                "chunks": len(large_plan.chunks),
                "estimated_input_tokens": large_plan.estimated_input_tokens,
                "synthesis_status": str(large_stats.get("synthesis_status") or "ok"),
                "synthesis_error": str(large_stats.get("synthesis_error") or ""),
                "partial": bool(large_stats.get("partial", False)),
            },
        )

    chunks = _chunk_history(
        plan.messages, with_attribution=with_identifiers,
        token_budget=SUMMARIZE_CHUNK_TOKEN_BUDGET,
        with_ids=with_identifiers,
    )
    budget = llm_budget(timeout_s)
    # One deadline for the whole operation; every call is bounded by what is left
    # of it (capped by the provider safety ceiling in :func:`call_timeout`).
    deadline = llm_deadline(budget)
    # When a reduce step follows, the map phase stops one call short of the
    # deadline so the reduce still has room — the reduce itself is NOT capped at
    # that reservation: it may use the remaining budget up to the ceiling.
    map_budget = budget - ASSUMED_CALL_LATENCY_S if len(chunks) > 1 else budget
    map_deadline = min(deadline, llm_deadline(map_budget))
    # One merge call after the map phase when the history spans >1 chunk; its
    # time is already reserved by ``map_budget`` above. The gate counts it, so
    # the number in the message is the number of provider calls the operation
    # actually makes (retries/fallbacks stay inside one call).
    reduce_calls = 1 if len(chunks) > 1 else 0
    capacity = map_call_capacity(map_budget)
    if len(chunks) > capacity:
        return False, _capacity_refusal(
            plan.messages, chunks=len(chunks), reduce_calls=reduce_calls, capacity=capacity,
            budget_s=map_budget, with_attribution=with_identifiers,
            token_budget=SUMMARIZE_CHUNK_TOKEN_BUDGET, with_ids=with_identifiers,
        ), {"error": ERROR_TOO_LARGE, **_result_data(plan, decision=decision)}

    system = _with_instruction(
        f"{_SUMMARIZE_SYSTEM}\n- {_language_clause(decision)}", plan.instruction,
    )

    async def _summarize_chunk(chunk: _Chunk) -> str:
        return await _call(
            manager, system=system, payload="\n".join(chunk.lines),
            request_id=request_id, deadline=map_deadline,
        )

    try:
        partials = await _map(
            manager, chunks, _summarize_chunk,
            budget_s=map_budget, request_id=request_id,
        )
        if len(partials) == 1:
            final = partials[0]
        else:
            # Bounded by the operation's remaining time (up to the provider
            # safety ceiling) — not by one call's assumed latency.
            final = await _call(
                manager,
                system=_with_instruction(
                    f"{_REDUCE_SYSTEM}\n- {_language_clause(decision)}",
                    plan.instruction,
                ),
                payload=_summarize_payload(partials, plan.instruction),
                request_id=request_id,
                deadline=deadline,
            )
    except asyncio.CancelledError:
        raise
    except HistoryAIError as exc:
        return False, f"{sym.STATE_FAILED} Summary failed: {exc}", {
            "error": exc.code, **_result_data(plan, decision=decision),
        }

    return _finish(plan, final, language=decision.label, decision=decision)
