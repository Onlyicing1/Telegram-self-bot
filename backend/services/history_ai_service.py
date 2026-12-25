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
from dataclasses import dataclass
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
LARGE_CONTEXT_PER_MODEL_CONCURRENCY = 1
LARGE_CONTEXT_MAX_ATTEMPTS = 3
LARGE_CONTEXT_MAX_SYNTHESIS_LEVELS = 4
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
    plan: HistoryPlan,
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
        plan.messages, with_attribution=with_attribution,
        token_budget=token_budget, with_ids=with_ids, capacity=capacity,
    )
    return (
        f"{sym.STATE_FAILED} These {len(plan.messages)} messages need {needed} AI calls "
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


def _model_safe_input_tokens(model: Any, *, operation: str) -> int:
    """Safe history-text budget for ONE model, reserving instructions/output."""
    try:
        context = int(model.get("context_limit") or 0) if isinstance(model, dict) else 0
    except (TypeError, ValueError):
        context = 0
    if context <= 0:
        context = LARGE_CONTEXT_DEFAULT_MODEL_CONTEXT
    if operation == TRANSLATE:
        try:
            reserve_output = max(1, int(ProviderConfig().max_tokens))
        except Exception:  # noqa: BLE001
            reserve_output = 4096
    else:
        reserve_output = LARGE_CONTEXT_SUMMARY_OUTPUT_RESERVE_TOKENS
    usable = context - LARGE_CONTEXT_INSTRUCTION_RESERVE_TOKENS - reserve_output
    safe = int(usable * LARGE_CONTEXT_SAFETY_FACTOR)
    return max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, safe)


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


def _assign_payload_tokens(
    payload_tokens: Sequence[int], models: Sequence[_ContextModel],
) -> list[_ContextModel]:
    """Deterministic bounded distribution: one model per chunk, balanced."""
    counts: dict[tuple[str, str], int] = {model.pair: 0 for model in models}
    assignment: list[_ContextModel] = []
    max_safe = max((model.safe_input_tokens for model in models), default=0)
    for index, tokens in enumerate(payload_tokens):
        suitable = [m for m in models if m.safe_input_tokens >= tokens]
        if not suitable:
            raise HistoryAIError(
                f"part {index + 1} needs {tokens} input tokens, more than the "
                f"largest eligible model safe budget ({max_safe}); it was not "
                "split, truncated or omitted.",
                code=ERROR_TOO_LARGE,
                metadata={"chunks_failed": 1},
            )
        chosen = min(
            suitable,
            key=lambda m: (
                counts[m.pair],
                _model_selection_key(m),
            ),
        )
        counts[chosen.pair] += 1
        assignment.append(chosen)
    return assignment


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
    if not isinstance(raw_models, list) or not raw_models:
        return None
    models: list[_ContextModel] = []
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
    if not models:
        return None
    primary_raw = pool.get("primary") if isinstance(pool, dict) else None
    if not isinstance(primary_raw, dict) or not primary_raw.get("provider"):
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
    assignment = _assign_payload_tokens([chunk.tokens for chunk in chunks], selected)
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
        assignment=tuple(assignment),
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
    logger.info(
        "AI_LARGE_CONTEXT_TRACE request_id=%s operation=%s outcome=%s "
        "error=%s activation_reason=%s estimated_input_tokens=%d chunk_count=%d "
        "chunk_budget=%d model_count=%d model_assignment=%s concurrency=%d "
        "retries=%d failures=%d chunks_completed=%d chunks_failed=%d "
        "synthesis_ms=%.1f synthesis_levels=%d hierarchical=%s total_ms=%.1f",
        request_id or "-", plan.operation, "ok" if success else "failed",
        _safe_token(error_code, 48) if error_code else "-",
        plan.reason, plan.estimated_input_tokens, len(plan.chunks),
        plan.chunk_budget, len(plan.models), _assignment_token(plan.assignment),
        plan.concurrency,
        int(values.get("retries", 0) or 0),
        int(values.get("failures", 0) or 0),
        int(values.get("chunks_completed", 0) or 0),
        int(values.get("chunks_failed", 0) or 0),
        float(values.get("synthesis_ms", 0.0) or 0.0),
        int(values.get("levels", 0) or 0),
        str(bool(values.get("hierarchical", False))).lower(),
        float(values.get("total_ms", 0.0) or 0.0),
    )


async def _execute_large_batches(
    manager: Any,
    payloads: Sequence[str],
    payload_tokens: Sequence[int],
    assignment: Sequence[_ContextModel],
    models: Sequence[_ContextModel],
    *,
    system: str,
    operation: str,
    request_id: str,
    deadline: float,
    budget_s: float,
    stage_name: str = "large_context_chunk",
    parser: Any = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Run independent batches on ONE assigned model each; retry only a failed
    batch on another currently eligible model, preserving completed batches."""
    loop = asyncio.get_running_loop()
    stats: dict[str, Any] = {
        "calls": 0, "retries": 0, "failures": 0,
        "chunks_completed": 0, "chunks_failed": 0,
    }
    if not payloads:
        return [], stats
    global_sem = asyncio.Semaphore(
        max(1, min(LARGE_CONTEXT_MAX_CONCURRENCY, max(1, len(models))))
    )
    model_sems = {
        model.pair: asyncio.Semaphore(LARGE_CONTEXT_PER_MODEL_CONCURRENCY)
        for model in models
    }

    def _next_model(tokens: int, tried: set[tuple[str, str]]) -> _ContextModel | None:
        candidates = [
            model for model in models
            if model.pair not in tried
            and model.safe_input_tokens >= tokens
            and _model_currently_eligible(manager, model)
        ]
        if not candidates:
            return None
        return sorted(candidates, key=_model_selection_key)[0]

    async def _one(index: int, payload: str, tokens: int, initial: _ContextModel) -> Any:
        current = initial if _model_currently_eligible(manager, initial) else None
        if current is None:
            current = _next_model(tokens, set())
        if current is None:
            stats["chunks_failed"] += 1
            raise HistoryAIError(
                f"part {index + 1} has no currently eligible model with enough input capacity",
                code=ERROR_PROVIDER,
            )
        attempts = 0
        tried: set[tuple[str, str]] = set()
        last_error: HistoryAIError | None = None
        while True:
            if not _model_currently_eligible(manager, current):
                tried.add(current.pair)
                replacement = _next_model(tokens, tried)
                if replacement is None:
                    break
                current = replacement
            attempts += 1
            tried.add(current.pair)
            stats["calls"] += 1
            started = loop.time()
            try:
                async with global_sem:
                    async with model_sems.get(
                        current.pair, asyncio.Semaphore(1)
                    ):
                        raw = await _call(
                            manager,
                            system=system,
                            payload=payload,
                            request_id=request_id,
                            deadline=deadline,
                            routing=current.routing(),
                        )
                value = parser(raw, index) if parser is not None else raw
                duration_ms = (loop.time() - started) * 1000.0
                ai_latency.record_stage(
                    stage_name, duration_ms, ai_latency.OUTCOME_OK,
                    chunk_index=index,
                    provider=_safe_token(current.provider, 40),
                    model=_safe_token(current.model, 80),
                    attempt=attempts,
                    success=True,
                )
                logger.info(
                    "AI_LARGE_CONTEXT_CALL request_id=%s stage=%s operation=%s "
                    "item=%d provider=%s model=%s attempt=%d duration_ms=%.1f outcome=ok",
                    request_id or "-", stage_name, operation, index + 1,
                    _safe_token(current.provider, 40),
                    _safe_token(current.model, 80), attempts, duration_ms,
                )
                return value
            except asyncio.CancelledError:
                raise
            except HistoryAIError as exc:
                duration_ms = (loop.time() - started) * 1000.0
                stats["failures"] += 1
                ai_latency.record_stage(
                    stage_name, duration_ms, ai_latency.OUTCOME_FAILED,
                    chunk_index=index,
                    provider=_safe_token(current.provider, 40),
                    model=_safe_token(current.model, 80),
                    attempt=attempts,
                    success=False,
                    failure_type=_safe_token(exc.code, 48),
                )
                logger.warning(
                    "AI_LARGE_CONTEXT_CALL request_id=%s stage=%s operation=%s "
                    "item=%d provider=%s model=%s attempt=%d duration_ms=%.1f "
                    "outcome=failed error=%s",
                    request_id or "-", stage_name, operation, index + 1,
                    _safe_token(current.provider, 40),
                    _safe_token(current.model, 80), attempts, duration_ms,
                    _safe_token(exc.code, 48),
                )
                last_error = exc
            if attempts >= LARGE_CONTEXT_MAX_ATTEMPTS:
                break
            replacement = _next_model(tokens, tried)
            if replacement is None:
                break
            stats["retries"] += 1
            current = replacement
        stats["chunks_failed"] += 1
        code = last_error.code if isinstance(last_error, HistoryAIError) else ERROR_PROVIDER
        raise HistoryAIError(
            f"part {index + 1} of {len(payloads)} failed after {attempts} bounded model attempt(s)",
            code=code,
            metadata={
                "chunks_failed": 1,
                "chunks": len(payloads),
                "retries": stats["retries"],
                "failures": stats["failures"],
            },
        ) from last_error

    tasks = [
        asyncio.create_task(_one(index, payload, int(payload_tokens[index]), assignment[index]))
        for index, payload in enumerate(payloads)
    ]
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=max(MIN_PROVIDER_CALL_TIMEOUT_S, float(budget_s)),
        )
    except asyncio.TimeoutError as exc:
        raise HistoryAIError(
            f"the large-context work did not finish within {budget_s:.0f}s",
            code=ERROR_PROVIDER,
            metadata={
                "chunks_failed": len(payloads),
                "chunks": len(payloads),
                "retries": stats["retries"],
                "failures": stats["failures"],
            },
        ) from exc
    for result in results:
        if isinstance(result, asyncio.CancelledError):
            raise result
    failures = [item for item in results if isinstance(item, BaseException)]
    stats["chunks_completed"] = len(results) - len(failures)
    if failures:
        first = failures[0]
        code = first.code if isinstance(first, HistoryAIError) else ERROR_PROVIDER
        stats["chunks_failed"] = max(stats["chunks_failed"], len(failures))
        detail = (
            str(first) if isinstance(first, HistoryAIError)
            else type(first).__name__
        )
        raise HistoryAIError(
            f"{len(failures)} of {len(payloads)} part(s) failed after bounded retries; "
            f"no partial result was returned ({detail})",
            code=code,
            metadata={
                "chunks_failed": stats["chunks_failed"],
                "chunks": len(payloads),
                "chunks_completed": stats["chunks_completed"],
                "retries": stats["retries"],
                "failures": stats["failures"],
            },
        ) from first
    return results, stats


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


async def _synthesize_large(
    manager: Any,
    models: Sequence[_ContextModel],
    partials: Sequence[str],
    *,
    decision: language_ai.LanguageDecision,
    instruction: str,
    request_id: str,
    deadline: float,
) -> tuple[str, dict[str, Any]]:
    """Merge chunk summaries into one answer, hierarchically when needed."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    system = _with_instruction(
        f"{_REDUCE_SYSTEM}\n- {_language_clause(decision)}", instruction,
    )
    current = [str(part) for part in partials]
    levels = 0
    calls = 0
    retries = 0
    failures = 0
    hierarchical = False
    while True:
        if levels >= LARGE_CONTEXT_MAX_SYNTHESIS_LEVELS:
            raise HistoryAIError(
                "intermediate summaries still exceeded the final model budget "
                f"after {LARGE_CONTEXT_MAX_SYNTHESIS_LEVELS} merge levels",
                code=ERROR_TOO_LARGE,
                metadata={"levels": levels, "hierarchical": True},
            )
        remaining = remaining_s(deadline)
        if remaining is not None and remaining < MIN_PROVIDER_CALL_TIMEOUT_S:
            raise HistoryAIError(
                "the request's time budget ran out before final synthesis",
                code=ERROR_PROVIDER,
                metadata={"levels": levels, "hierarchical": hierarchical},
            )
        payload = _summarize_payload(current, instruction)
        payload_tokens = _estimate_tokens(payload)
        suitable = [
            model for model in models
            if model.safe_input_tokens >= payload_tokens
            and _model_currently_eligible(manager, model)
        ]
        if suitable:
            chosen = sorted(suitable, key=_model_selection_key)[0]
            budget_left = remaining_s(deadline)
            results, stats = await _execute_large_batches(
                manager, [payload], [payload_tokens], [chosen], list(models),
                system=system, operation="synthesis", request_id=request_id,
                deadline=deadline,
                budget_s=budget_left if budget_left is not None else MIN_LLM_BUDGET_S,
                stage_name="large_context_merge",
            )
            calls += int(stats.get("calls", 0) or 0)
            retries += int(stats.get("retries", 0) or 0)
            failures += int(stats.get("failures", 0) or 0)
            ai_latency.record_stage(
                "large_context_synthesis",
                (loop.time() - started) * 1000.0,
                ai_latency.OUTCOME_OK,
                provider=_safe_token(chosen.provider, 40),
                model=_safe_token(chosen.model, 80),
                calls=calls,
                retries=retries,
                failures=failures,
                levels=levels + 1,
                hierarchical=hierarchical,
                chunks=len(current),
            )
            return str(results[0]), {
                "calls": calls,
                "retries": retries,
                "failures": failures,
                "levels": levels + 1,
                "hierarchical": hierarchical,
                "synthesis_ms": (loop.time() - started) * 1000.0,
            }
        # Oversized intermediate summaries: batch and merge hierarchically.
        hierarchical = True
        levels += 1
        max_budget = max(model.safe_input_tokens for model in models)
        batch_budget = max(LARGE_CONTEXT_MIN_CHUNK_TOKENS, max_budget)
        pieces: list[str] = []
        for text in current:
            if _estimate_tokens(text) <= batch_budget:
                pieces.append(text)
            else:
                pieces.extend(_split_text_by_tokens(text, batch_budget))
        if not pieces:
            raise HistoryAIError(
                "there was no intermediate summary text to merge",
                code=ERROR_PROVIDER,
                metadata={"levels": levels, "hierarchical": True},
            )
        batches: list[str] = []
        pending: list[str] = []
        for piece in pieces:
            candidate = _summarize_payload(pending + [piece], instruction)
            if pending and _estimate_tokens(candidate) > batch_budget:
                batches.append(_summarize_payload(pending, instruction))
                pending = [piece]
            else:
                pending.append(piece)
        if pending:
            batches.append(_summarize_payload(pending, instruction))
        batch_tokens = [_estimate_tokens(batch) for batch in batches]
        selected = _select_context_models(models)
        assignment = _assign_payload_tokens(batch_tokens, selected)
        budget_left = remaining_s(deadline)
        results, stats = await _execute_large_batches(
            manager, batches, batch_tokens, assignment, selected,
            system=system, operation="synthesis", request_id=request_id,
            deadline=deadline,
            budget_s=budget_left if budget_left is not None else MIN_LLM_BUDGET_S,
            stage_name="large_context_merge",
        )
        calls += int(stats.get("calls", 0) or 0)
        retries += int(stats.get("retries", 0) or 0)
        failures += int(stats.get("failures", 0) or 0)
        current = [str(item) for item in results]


async def _summarize_large(
    manager: Any,
    plan: HistoryPlan,
    decision: language_ai.LanguageDecision,
    large: _LargeContextPlan,
    request_id: str,
) -> tuple[str, dict[str, Any]]:
    started = asyncio.get_running_loop().time()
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
    partials, stats = await _execute_large_batches(
        manager, payloads, tokens, large.assignment, large.models,
        system=system, operation=SUMMARIZE, request_id=request_id,
        deadline=map_deadline, budget_s=map_budget,
        stage_name="large_context_chunk",
    )
    if len(partials) == 1:
        final = str(partials[0])
        synthesis = {
            "calls": 0, "retries": 0, "failures": 0,
            "levels": 0, "hierarchical": False, "synthesis_ms": 0.0,
        }
        ai_latency.mark_skipped("large_context_synthesis", "single_chunk")
    else:
        final, synthesis = await _synthesize_large(
            manager, large.models, [str(part) for part in partials],
            decision=decision, instruction=plan.instruction,
            request_id=request_id, deadline=deadline,
        )
    final = final.strip()
    if not final:
        raise HistoryAIError(
            "the AI provider returned an empty summary", code=ERROR_PROVIDER,
        )
    stats.update(synthesis)
    stats["chunks_completed"] = len(partials)
    stats["total_ms"] = (asyncio.get_running_loop().time() - started) * 1000.0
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

    def _parse(raw: str, index: int) -> dict[int, str]:
        return _parse_translation(raw, large.chunks[index].message_ids)

    results, stats = await _execute_large_batches(
        manager, payloads, tokens, large.assignment, large.models,
        system=system, operation=TRANSLATE, request_id=request_id,
        deadline=deadline, budget_s=large.budget_s,
        stage_name="large_context_chunk", parser=_parse,
    )
    translated: dict[int, str] = {}
    for result in results:
        if isinstance(result, dict):
            translated.update(result)
    stats["chunks_completed"] = len(results)
    stats["levels"] = 0
    stats["hierarchical"] = False
    stats["synthesis_ms"] = 0.0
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
        ) from exc

    metadata = getattr(response, "metadata", None) or {}
    provider = str(getattr(response, "provider_name", "") or "") or "-"
    if not getattr(response, "success", False):
        logger.warning(
            "AI_EXEC_TRACE request_id=%s stage=provider_call_failed error=%s",
            request_id or "-", _failure_reason(response),
        )
        diagnostics = _provider_diagnostics(metadata)
        occurrence_trace(
            "provider_call_result", outcome="provider_failed",
            provider=provider, failure_origin=_safe_failure_origin(metadata),
            fallback_exhausted=_safe_fallback_exhausted(metadata),
            category="provider_response_failure", **diagnostics,
        )
        raise HistoryAIError(
            f"the AI provider failed ({_failure_reason(response)})",
            code=ERROR_PROVIDER,
            metadata=diagnostics,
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
            "the AI provider returned an empty response", code=ERROR_PROVIDER,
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
        if message_id in expected and body and message_id not in parsed:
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
                ai_latency.set_meta(
                    retries=int(large_stats.get("retries", 0) or 0),
                    failures=int(large_stats.get("failures", 0) or 0),
                    chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                    chunks_failed=0,
                    synthesis_ms=0.0,
                    levels=0,
                    hierarchical=False,
                    total_latency_ms=round(total_ms, 3),
                )
                large_span.add_meta(
                    retries=int(large_stats.get("retries", 0) or 0),
                    failures=int(large_stats.get("failures", 0) or 0),
                    chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                    chunks_failed=0,
                    synthesis_ms=0.0,
                    total_latency_ms=round(total_ms, 3),
                )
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
                chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                chunks_failed=int(large_stats.get("chunks_failed", 0) or 0),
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
            plan, chunks=len(chunks), reduce_calls=0, capacity=capacity,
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
                ai_latency.set_meta(
                    retries=int(large_stats.get("retries", 0) or 0),
                    failures=int(large_stats.get("failures", 0) or 0),
                    chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                    chunks_failed=0,
                    synthesis_ms=round(float(large_stats.get("synthesis_ms", 0.0) or 0.0), 3),
                    levels=int(large_stats.get("levels", 0) or 0),
                    hierarchical=bool(large_stats.get("hierarchical", False)),
                    total_latency_ms=round(total_ms, 3),
                )
                large_span.add_meta(
                    retries=int(large_stats.get("retries", 0) or 0),
                    failures=int(large_stats.get("failures", 0) or 0),
                    chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                    chunks_failed=0,
                    synthesis_ms=round(float(large_stats.get("synthesis_ms", 0.0) or 0.0), 3),
                    levels=int(large_stats.get("levels", 0) or 0),
                    hierarchical=bool(large_stats.get("hierarchical", False)),
                    total_latency_ms=round(total_ms, 3),
                )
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
                chunks_completed=int(large_stats.get("chunks_completed", 0) or 0),
                chunks_failed=int(large_stats.get("chunks_failed", 0) or 0),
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
            plan, chunks=len(chunks), reduce_calls=reduce_calls, capacity=capacity,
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
