"""Centralized, language-agnostic AI output normalization and Telegram delivery."""
from __future__ import annotations
from backend.helper import symbols as sym
from backend.observability import egress_attribution as egress

import io
import logging
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from telethon.tl import types as tg_types

from backend.ai.context.provenance import (
    AI_PROVENANCE_MARKER,
    apply_ai_provenance_marker,
    has_ai_provenance_marker,
)

logger = logging.getLogger(__name__)
SAFE_LIMIT = 4000
_MIN_SPLIT_CHUNK = 100

#: Name of the single attached document the media path uses when ONE result
#: cannot fit in ONE Telegram message (see ``deliver_single_message``).
_MEDIA_ATTACHMENT_NAME = "media-extract.txt"

@dataclass(frozen=True)
class OutputProfile:
    scripts: tuple[str, ...]
    direction: str
    mixed_direction: bool
    markdown_detected: bool

@dataclass(frozen=True)
class RenderedOutput:
    text: str
    profile: OutputProfile
    changed: bool
    entity_count: int
    entities: tuple[Any, ...] = ()

_RTL_SCRIPTS = {"ARABIC", "HEBREW"}
_MARKDOWN_RE = re.compile(r"(?:\*\*|__|(?<!\\)[*_`]\S|\[[^\]]+\]\([^)]*\))")
_PROTECTED_RE = re.compile(r"```.*?```|`[^`\n]*`|https?://[^\s<>]+|www\.[^\s<>]+|@[A-Za-z0-9_]{1,64}|/\w+(?:@[A-Za-z0-9_]+)?", re.S)


def _script(char: str) -> str:
    name = unicodedata.name(char, "")
    for candidate in ("ARABIC", "HEBREW", "CYRILLIC", "GREEK", "HIRAGANA", "KATAKANA", "HANGUL", "CJK", "LATIN"):
        if candidate in name:
            return candidate
    return "OTHER"


def _profile(text: str) -> OutputProfile:
    scripts: set[str] = set()
    rtl = ltr = False
    for char in text:
        if not char.isalpha():
            continue
        script = _script(char)
        scripts.add(script)
        if script in _RTL_SCRIPTS:
            rtl = True
        else:
            ltr = True
    direction = "rtl" if rtl and not ltr else "ltr" if ltr and not rtl else "neutral"
    return OutputProfile(tuple(sorted(scripts)), direction, rtl and ltr, bool(_MARKDOWN_RE.search(text)))


def _protect(text: str) -> tuple[str, list[str]]:
    tokens: list[str] = []
    def hold(match: re.Match[str]) -> str:
        tokens.append(match.group(0))
        return f"\u0000{len(tokens) - 1}\u0000"
    return _PROTECTED_RE.sub(hold, text), tokens


def _restore(text: str, tokens: list[str]) -> str:
    for index, token in enumerate(tokens):
        text = text.replace(f"\u0000{index}\u0000", token)
    return text


def _normalize_plain(text: str) -> str:
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    persian_markers = "پچژگ"
    if any(char in persian_markers for char in text):
        text = text.replace("ي", "ی").replace("ك", "ک")
    text, tokens = _protect(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n[ \t]*", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    text = re.sub(r" +([,.;:!?،؛؟])", r"\1", text)
    # Sentence spacing after punctuation only. `.` and `:` are excluded so
    # filenames, extensions, bare domains, and abbreviations stay intact
    # (e.g. main.py, report.txt, example.com, e.g.). ",";"/"!"/"?" and the
    # Arabic marks are sentence/clause punctuation and keep their space.
    text = re.sub(r"([,;!?،؛؟])(?=[A-Za-zА-Яа-яء-ي])", r"\1 ", text)
    return _restore(text, tokens)


def _render_markdown(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", text)
    text, tokens = _protect(text)
    # Emphasis is stripped only at word boundaries; intraword delimiters
    # (snake_case, math like 2*3*4) are ambiguous and must stay literal.
    text = re.sub(r"(?<!\w)\*\*(?!\s)(.+?)(?<!\s)\*\*(?!\w)|(?<!\w)__(?!\s)(.+?)(?<!\s)__(?!\w)", lambda m: m.group(1) or m.group(2), text, flags=re.S)
    text = re.sub(r"(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)|(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", lambda m: m.group(1) or m.group(2), text, flags=re.S)
    text = re.sub(r"^[ \t]{0,3}#{1,6}[ \t]+", "", text, flags=re.M)
    text = re.sub(r"^[ \t]*[-*+][ \t]+", f"{sym.BULLET} ", text, flags=re.M)
    text = re.sub(r"^[ \t]*>[ \t]?", "▎ ", text, flags=re.M)
    text = text.replace("\\\\", "\\")
    return _restore(text, tokens)


def _display_width(char: str) -> int:
    """Monospace display width of a single character.

    Combining marks, zero-width joiners/non-joiners, variation selectors and
    zero-width spaces occupy no visual column; East Asian wide/fullwidth
    characters and supplementary-plane characters (emoji) occupy two;
    everything else (Latin, Persian, Arabic, digits) occupies one.
    """
    if unicodedata.combining(char) or char in "\u200d\u200c\u200b\ufe0e\ufe0f":
        return 0
    if unicodedata.east_asian_width(char) in ("W", "F") or ord(char) > 0xFFFF:
        return 2
    return 1


def _cell_display_width(cell: str) -> int:
    return sum(_display_width(char) for char in cell)


def _pad_cell(cell: str, width: int) -> str:
    return cell + " " * max(0, width - _cell_display_width(cell))


def _split_table_row(line: str) -> list[str] | None:
    """Split a table row on ``|``. Returns ``None`` when the line is not a
    pipe-delimited row (no pipe, or only a single empty cell)."""
    if "|" not in line:
        return None
    cells = line.split("|")
    if cells and cells[0].strip() == "":
        cells = cells[1:]
    if cells and cells[-1].strip() == "":
        cells = cells[:-1]
    if not cells:
        return None
    return [cell.strip() for cell in cells]


def _is_table_separator(line: str) -> bool:
    cells = _split_table_row(line)
    if not cells:
        return False
    return all(re.fullmatch(r":?-+:?", cell) for cell in cells)


def _build_table_block(rows: list[list[str]]) -> str | None:
    ncols = len(rows[0])
    widths = [0] * ncols
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], _cell_display_width(cell))

    def fmt(cells: list[str]) -> str:
        return " | ".join(_pad_cell(cell, widths[index]) for index, cell in enumerate(cells))

    parts = [fmt(rows[0]), " | ".join("-" * (width + 2) for width in widths)]
    parts.extend(fmt(row) for row in rows[1:])
    block = "\n".join(parts)
    if "```" in block:
        return None
    return f"```\n{block}\n```"


def _render_tables(text: str) -> str:
    """Render pipe-delimited Markdown tables as aligned monospace blocks.

    Only lines satisfying real table structure are transformed: a header row
    followed by a dash separator row with the same column count, then body
    rows with the same column count. Protected regions (URLs, usernames,
    commands, inline/fenced code) are masked first, so table syntax inside
    them is never parsed. Ambiguous or ragged input fails closed and is left
    exactly as-is.
    """
    text, tokens = _protect(text)
    lines = text.split("\n")
    out: list[str] = []
    index = 0
    while index < len(lines):
        header = _split_table_row(lines[index])
        if header and index + 1 < len(lines):
            separator = _split_table_row(lines[index + 1])
            if separator and _is_table_separator(lines[index + 1]) and len(separator) == len(header):
                rows: list[list[str]] = [header]
                cursor = index + 2
                invalid = False
                while cursor < len(lines):
                    row = _split_table_row(lines[cursor])
                    if row is None:
                        break
                    if len(row) != len(header):
                        invalid = True
                        break
                    rows.append(row)
                    cursor += 1
                block = None if invalid else _build_table_block(rows)
                if block is not None:
                    out.append(block)
                    index = cursor
                    continue
        out.append(lines[index])
        index += 1
    return _restore("\n".join(out), tokens)


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _utf16_offset(text: str, index: int) -> int:
    return _utf16_units(text[:index])


def _entity_valid(entity: Any, text: str) -> bool:
    start = entity.offset
    end = start + entity.length
    total = _utf16_units(text)
    return 0 <= start <= end <= total


def _render_entities(text: str) -> tuple[Any, ...]:
    entities: list[Any] = []
    for match in re.finditer(r"\*\*(.+?)\*\*|(?<!\*)\*(.+?)(?<!\*)\*|`([^`\n]+)`", text, re.S):
        value = match.group(1) or match.group(2) or match.group(3)
        start = match.start(1) if match.group(1) else match.start(2) if match.group(2) else match.start(3)
        cls = tg_types.MessageEntityBold if match.group(1) else tg_types.MessageEntityItalic if match.group(2) else tg_types.MessageEntityCode
        entities.append(cls(_utf16_offset(text, start), _utf16_units(value)))
    return tuple(entity for entity in entities if _entity_valid(entity, text))


def process_output(text: str) -> RenderedOutput:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("AI output must be non-empty text")
    rendered = _render_tables(_render_markdown(_normalize_plain(text)))
    if not rendered.strip():
        raise ValueError("AI output became empty after rendering")
    entities = _render_entities(text)
    return RenderedOutput(rendered, _profile(rendered), rendered != text, len(entities), entities)


def render_answer_chunks(
    user_message: str, response_text: str, show_question: bool = False,
) -> list[str]:
    """Render one successful answer into its normal presentation chunk(s).

    Uses the exact same normalization, pagination, presentation and durable
    provenance as ``deliver_response``. Exposed for the Helper-Bot delivery
    path so it never invents a second renderer.
    """
    processed = process_output(response_text)
    rendered_text = processed.text
    return [
        apply_presentation_provenance(message, user_message, show_question)
        for message in _format_chunks(user_message, rendered_text, show_question)
    ]


def render_answer_message(
    user_message: str, response_text: str, show_question: bool = False,
    *, replace: bool = False,
) -> str:
    """Render one answer as a single presentation message (no chunking).

    Uses the exact normalization, RTL-aware question/answer connector layout
    and durable provenance of the normal answer renderer. With ``replace=True``
    it uses Replace mode's exact quoted-question connector layout (the same
    layout as ``render_replace_answer_chunks``) without splitting into chunks.
    The caller owns the Telegram size budget, so this function never splits or
    truncates.
    """
    processed = process_output(response_text)
    if replace:
        question = _replace_question_block(user_message)
        answer = _replace_answer_block(processed.text)
        if question:
            full = f"{question}\n{_replace_connector(user_message)}\n{answer}"
        else:
            full = answer
        return apply_ai_provenance_marker(full)
    presentation = format_presentation(
        user_message, processed.text, show_question,
    )
    return apply_presentation_provenance(presentation, user_message, show_question)

@dataclass(frozen=True)
class DeliveryResult:
    success: bool
    chunks_delivered: int
    total_chunks: int
    error: str = ""
    #: Telegram message ids actually created when the response was sent as new
    #: message(s). Empty for the classic edit-in-place path.
    message_ids: tuple[int, ...] = ()


# ── Chat presentation ────────────────────────────────────────────────────────
# Presentation-only rendering with four distinct states:
#
#   THINKING (format_thinking)        question bars + plain status, NO answer
#                                     connector — no structure may imply that
#                                     an answer already exists
#   FAILURE (format_failure)          question bars + notice, NO answer
#                                     connector — never looks like a success
#   ANSWER, question shown            question bars + blank `│` connector +
#                                     directional elbow answer block
#   ANSWER, question hidden           the PLAIN answer text — no `│`, no
#                                     `─`, no elbow, and no replacement
#                                     separator: the connector design
#                                     belongs ONLY to the quoted-question
#                                     mode
#
# The answer starts behind a directional elbow and every continuation line is
# indented by exactly four ASCII spaces so all answer text starts at the same
# visual column. There is no trigger label, header, emoji, or separator
# anywhere in the presentation. The renderer never alters the text itself and
# owns no preference — the caller decides whether the question is shown.
#
# ANSWER messages additionally carry the DURABLE, INVISIBLE AI provenance
# marker (backend/ai/context/provenance.py). It is added by
# `apply_presentation_provenance` AFTER the blocks below are rendered, so it
# changes no visible character: with the marker stripped the delivered text is
# byte-for-byte the rendered presentation.

_QUESTION_MARK = "│"
_ANSWER_INDENT = "    "
_QUESTION_PREFIX = f"{_QUESTION_MARK} "
# Box-drawing glyphs are BiDi-neutral, so the elbow pair is chosen from the
# DOMINANT DIRECTION OF THE RENDERED TEXT instead of one fixed form.
#
# The RTL elbow line is anchored right-to-left (see _bidi_isolate), and an RTL
# paragraph lays its characters out from the right, so its LOGICAL order is the
# reverse of the intended VISUAL order. Live Telegram evidence: the previous
# logical `─┘` rendered with the corner on the LEFT, so the RTL logical order is
# the swapped pair below.
#   LTR  logical "└─ " → visual "└─ "  (U+2514 U+2500, corner on the LEFT,
#                                       arm extending right toward the text)
#   RTL  logical "┘─ " → visual "─┘ "  (U+2518 U+2500, corner on the RIGHT,
#                                       arm extending left toward the text)
#
# The RTL elbow deliberately carries NO leading space. The `│` question bar
# and the `│` spacer are both the FIRST visible character of their isolate, so
# they start flush at the isolate's edge and share one visual column. A leading
# space on the RTL elbow is laid out first inside the right-to-left run and
# would push the `┘` corner one column INWARD, breaking that single-column
# alignment (live Telegram evidence: the corner sat slightly back from the bar
# column). Keeping the corner flush restores it; the TRAILING space is what
# separates the arm from the answer text, so both directions reserve the same
# two columns before the text (LTR "└─ ", RTL "┘─ "). The answer text itself
# is never reordered.
_LTR_ANSWER_MARK = "└─"
_RTL_ANSWER_MARK = "┘─"
_LTR_ANSWER_PREFIX = f"{_LTR_ANSWER_MARK} "
_RTL_ANSWER_PREFIX = f"{_RTL_ANSWER_MARK} "
_ANSWER_MARK = _LTR_ANSWER_MARK
_BIDI_LRI = "\u2066"
_BIDI_RLI = "\u2067"
_BIDI_LRM = "\u200e"
_BIDI_RLM = "\u200f"
_BIDI_PDI = "\u2069"
_BIDI_ISOLATE_UNITS = _utf16_units(_BIDI_RLI + _BIDI_RLM + _BIDI_PDI)
# The durable provenance marker is appended to every delivered chunk, so its
# UTF-16 cost is reserved out of the pagination budget: a delivered message
# stays within SAFE_LIMIT *including* the invisible marker.
_AI_PROVENANCE_UNITS = _utf16_units(AI_PROVENANCE_MARKER)


def _bidi_isolate(text: str, rtl: bool) -> str:
    """Anchor neutral connector glyphs to the intended paragraph direction.

    Isolates constrain surrounding text but do not assign a direction to a
    line containing only neutral box-drawing characters. A matching strong
    directional mark makes the spacer resolve with the question paragraph,
    and also keeps neutral elbows stable when a line contains only LTR/neutral
    content inside an RTL answer block.
    """
    opener = _BIDI_RLI if rtl else _BIDI_LRI
    anchor = _BIDI_RLM if rtl else _BIDI_LRM
    return f"{opener}{anchor}{text}{_BIDI_PDI}"


def _presentation_lines(text: str) -> list[str]:
    """Split into lines WITHOUT touching line content: the renderer adds
    prefixes only, so the answer text (including significant indentation and
    table padding) survives byte for byte."""
    if not isinstance(text, str) or not text:
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.split("\n")


def _is_rtl_text(text: str) -> bool:
    """Dominant visual direction of ``text`` for the connector glyphs.

    Reuses the output pipeline's script classifier (the same ``_script`` /
    ``_RTL_SCRIPTS`` that build ``OutputProfile``): clear RTL or clear LTR
    follows the whole text, mixed RTL/LTR content follows the FIRST strong
    directional character (mirroring the Unicode BiDi paragraph rule that
    decides which side the text starts on), neutral text is LTR. The
    owner's language setting is never consulted.
    """
    profile = _profile(text or "")
    if profile.mixed_direction:
        for char in text:
            if not char.isalpha():
                continue
            return _script(char) in _RTL_SCRIPTS
        return False
    return profile.direction == "rtl"


def _question_block(user_message: str) -> str:
    """Quote every line of the owner's message behind ``│``.

    Leading/trailing blank lines are dropped (they would read as stray bars);
    an inner blank line renders as a bare ``│``.
    """
    lines = _presentation_lines(user_message)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    rtl = _is_rtl_text(user_message)
    return "\n".join(
        _bidi_isolate(
            f"{_QUESTION_PREFIX}{line}" if line.strip() else _QUESTION_MARK,
            rtl,
        )
        for line in lines
    )


def _question_connector(user_message: str) -> str:
    return _bidi_isolate(_QUESTION_MARK, _is_rtl_text(user_message))


def _answer_block(response_text: str, decorated: bool = True) -> str:
    """Render an answer block.

    ``decorated`` (question-shown mode): the directional elbow on the first
    line and exactly four ASCII spaces on every continuation line.
    Plain (question-hidden mode): the answer text exactly as produced — the
    elbow is part of the quoted-question design and must never appear
    without the question, so no connector or separator is added.
    """
    lines = _presentation_lines(response_text)
    if not lines:
        return _ANSWER_MARK if decorated else ""
    if not decorated:
        return "\n".join(lines)
    rtl = _is_rtl_text(response_text)
    prefix = _RTL_ANSWER_PREFIX if rtl else _LTR_ANSWER_PREFIX
    rendered = [_bidi_isolate(f"{prefix}{lines[0]}", rtl)]
    # Keep the required four ASCII spaces as the literal line prefix while
    # isolating the content so an English continuation cannot change an RTL
    # answer block's paragraph direction.
    rendered.extend(f"{_ANSWER_INDENT}{_bidi_isolate(line, rtl)}" for line in lines[1:])
    return "\n".join(rendered)


def format_presentation(user_message: str, response_text: str, show_question: bool) -> str:
    """ANSWER state: the final presentation for a produced answer.

    With ``show_question`` the question block and exactly one blank bar
    connector precede the decorated answer; without it the result is the
    PLAIN answer text only — no `│`, no `─`, no elbow, no replacement
    separator. ``show_question`` is presentation state only: it changes
    nothing about the model input, history, prompts, providers, or tools.
    """
    if not show_question:
        return _answer_block(response_text, decorated=False)
    answer = _answer_block(response_text)
    question = _question_block(user_message)
    if not question:
        return answer
    return f"{question}\n{_question_connector(user_message)}\n{answer}"


# Replace mode always uses the quoted-question connector layout. Its RTL
# anchor is the exact ZWNJ + RLM pair the live Helper message layout requires,
# so the connector column stays anchored without changing the shared Edit
# presentation above.
_REPLACE_RTL_PREFIX = "\u200c\u200f"
_REPLACE_PDI = "\u2069"


def _replace_isolate(text: str, rtl: bool) -> str:
    if rtl:
        return f"{_REPLACE_RTL_PREFIX}{text}{_REPLACE_PDI}"
    return _bidi_isolate(text, False)


def _replace_question_block(user_message: str) -> str:
    lines = _presentation_lines(user_message)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    rtl = _is_rtl_text(user_message)
    return "\n".join(
        _replace_isolate(
            f"{_QUESTION_PREFIX}{line}" if line.strip() else _QUESTION_MARK,
            rtl,
        )
        for line in lines
    )


def _replace_connector(user_message: str) -> str:
    return _replace_isolate(_QUESTION_MARK, _is_rtl_text(user_message))


def _replace_answer_block(response_text: str) -> str:
    lines = _presentation_lines(response_text)
    if not lines:
        return _replace_isolate(_RTL_ANSWER_MARK, _is_rtl_text(response_text))
    rtl = _is_rtl_text(response_text)
    prefix = _RTL_ANSWER_PREFIX if rtl else _LTR_ANSWER_PREFIX
    rendered = [_replace_isolate(f"{prefix}{lines[0]}", rtl)]
    rendered.extend(
        f"{_ANSWER_INDENT}{_replace_isolate(line, rtl)}" for line in lines[1:]
    )
    return "\n".join(rendered)


def format_replace_status(user_message: str, status: str = "Working...") -> str:
    """Progress state for Replace mode: question bars, connector, status only."""
    body = status.strip() if isinstance(status, str) and status.strip() else "Working..."
    question = _replace_question_block(user_message)
    if not question:
        return body
    return f"{question}\n{_replace_connector(user_message)}\n{body}"


def render_replace_answer_chunks(user_message: str, response_text: str) -> list[str]:
    """Render Replace mode's answer layout with the shared normalization.

    The exact layout is question bars, one blank bar connector, then the
    directional elbow answer block. The answer's own paragraphs, lists and
    line breaks are preserved by the same normalization used by Edit mode.
    """
    processed = process_output(response_text)
    rendered_text = processed.text
    question = _replace_question_block(user_message)
    answer = _replace_answer_block(rendered_text)
    if question:
        full = f"{question}\n{_replace_connector(user_message)}\n{answer}"
    else:
        full = answer
    budget = SAFE_LIMIT - _AI_PROVENANCE_UNITS
    if _utf16_units(full) <= budget:
        chunks = [full]
    else:
        chunks = _split_text(full, budget)
    return [apply_ai_provenance_marker(chunk) for chunk in chunks]


def apply_presentation_provenance(
    presentation: str, user_message: str = "", show_question: bool = False
) -> str:
    """Add the invisible durable AI provenance marker to a FINAL answer.

    Called only on an already-rendered successful answer, so the visible
    presentation is never recomputed, reordered, or reformatted — the marker
    is the sole difference between the input and the output (proved by
    ``strip_ai_provenance_marker``). Placement follows the presentation mode:

      * ``show_question``: the marker is inserted at the question/answer
        boundary — after the ``│`` connector, before the answer block — so it
        never touches either block's own characters;
      * otherwise (and whenever no question block was rendered): the marker is
        appended at the absolute end of the answer.

    Neither placement adds a line, a separator, a space, or any other visible
    character, and the call is idempotent.
    """
    if not isinstance(presentation, str) or not presentation:
        return presentation
    if has_ai_provenance_marker(presentation):
        return presentation
    if show_question and user_message:
        # Boundary = the exact rendered question block + its connector line, as
        # produced above. When it is not a prefix (hidden/empty question, a
        # continuation chunk) the answer is the whole message and the marker
        # belongs at its end.
        boundary = f"{_question_block(user_message)}\n{_question_connector(user_message)}"
        if boundary and presentation.startswith(f"{boundary}\n"):
            remainder = presentation[len(boundary):]
            return f"{boundary}{AI_PROVENANCE_MARKER}{remainder}"
    return apply_ai_provenance_marker(presentation)


def format_thinking(user_message: str, show_question: bool) -> str:
    """THINKING state: no answer connector and no answer structure, the
    AI has not answered yet, so nothing may look like an answer."""
    if not show_question:
        return "Thinking…"
    question = _question_block(user_message)
    if not question:
        return "Thinking…"
    return f"{question}\n{_question_connector(user_message)}\nThinking…"


def format_status(user_message: str, status: str, show_question: bool) -> str:
    """THINKING-state progress note under the question (never an answer
    connector); empty/whitespace status falls back to the plain state."""
    if not isinstance(status, str) or not status.strip():
        return format_thinking(user_message, show_question)
    body = status.strip()
    if not show_question:
        return body
    question = _question_block(user_message)
    if not question:
        return body
    return f"{question}\n{_question_connector(user_message)}\n{body}"


def format_failure(user_message: str, notice: str, show_question: bool) -> str:
    """FAILURE state: the notice only, never a successful-answer elbow,
    so a failure can never read as an answer."""
    if not isinstance(notice, str) or not notice.strip():
        notice = f"{sym.STATE_FAILED} Couldn't get a response"
    if not show_question:
        return notice
    question = _question_block(user_message)
    if not question:
        return notice
    return f"{question}\n{_question_connector(user_message)}\n{notice}"


def _format_continuation(response: str, part: int, total: int) -> str:
    return f"{response}\n\n_({part}/{total})_"


def _find_split_point(chunk: str) -> int | None:
    for marker in ("\n\n", "\n", " "):
        index = chunk.rfind(marker)
        if index > _MIN_SPLIT_CHUNK:
            return index + len(marker)
    return None


def _split_text(text: str, limit: int) -> list[str]:
    """Split ``text`` so every chunk is at most ``limit`` UTF-16 code units.

    `limit` is a Telegram text-size boundary measured in UTF-16 code units,
    matching Telegram/entity offset accounting. Supplementary-plane
    characters (e.g. many emoji) occupy 2 UTF-16 units, so the limit is
    enforced against ``_utf16_units``, never Python character count.
    Surrogate pairs are never split. The concatenation of the returned
    chunks preserves the complete content.
    """
    chunks: list[str] = []
    rest = text
    while _utf16_units(rest) > limit:
        # Locate the UTF-16 boundary; drop to a character boundary when
        # needed so a leading surrogate of a supplementary pair is never
        # cut from the chunk and left orphaned.
        point = _split_point_at_utf16(rest, limit)
        chunks.append(rest[:point])
        rest = rest[point:]
    if rest:
        chunks.append(rest)
    return chunks or [""]


def _split_point_at_utf16(text: str, limit: int) -> int:
    """Return the character index at which a legal split occurs.

    First attempts paragraph/newline/word-boundary splits within the UTF-16
    budget (mirroring the existing preference order); if none fits, falls
    back to a character boundary that does not split a surrogate pair.
    """
    candidate = _find_split_point(_upto_utf16(text, limit)) or len(_upto_utf16(text, limit))
    candidate = _align_to_character(text, candidate)
    if candidate <= 0 or candidate >= len(text):
        candidate = _align_to_character(text, limit)
    return candidate


def _upto_utf16(text: str, units: int) -> str:
    """Return the longest prefix of ``text`` whose UTF-16 length <= ``units``.

    Never splits a surrogate pair. Falls back to at least one character so
    progress always occurs.
    """
    if _utf16_units(text) <= units:
        return text
    prefix = text
    # Over-allocate then trim by units so a complete maximum-length prefix is
    # always found without widening the scan repeatedly.
    approx = min(len(text), (units // 2) + 4)
    prefix = prefix[:approx]
    while _utf16_units(prefix) > units:
        prefix = prefix[:_align_to_character(prefix, len(prefix) - 1)]
    if not prefix:
        prefix = text[:1]
    return prefix


def _align_to_character(text: str, units: int) -> int:
    """Return an index into ``text`` closest to ``units`` that does not split
    a supplementary surrogate pair, and at minimum splits after one char."""
    index = max(1, min(units, len(text)))
    while index < len(text) and 0xD800 <= ord(text[index]) <= 0xDFFF:
        index += 1
    if index == 0 and text:
        index = 1
    return index


def _rendered_cost(lines: list[str], *, boundary: bool) -> int:
    """UTF-16 cost of rendering ``lines`` as one answer page (the wider RTL
    elbow is assumed so the budget is conservative for both directions)."""
    if not lines:
        return 0
    total = _BIDI_ISOLATE_UNITS + _utf16_units(_RTL_ANSWER_PREFIX) + _utf16_units(lines[0])
    for line in lines[1:]:
        total += _BIDI_ISOLATE_UNITS + 1 + _utf16_units(_ANSWER_INDENT) + _utf16_units(line)
    if boundary:
        # A page that is not the last one keeps its terminating newline, which
        # renders as one extra four-space continuation line plus its isolate.
        total += 1 + _BIDI_ISOLATE_UNITS + _utf16_units(_ANSWER_INDENT)
    return total


def _paginate(body: str, budget: int) -> list[str]:
    """Split ``body`` into pages whose rendered presentation fits ``budget``
    UTF-16 units, preferring line boundaries; a single line wider than the
    budget is split by the UTF-16 splitter. A page that is not the last one
    keeps its terminating newline so the delivered chunks reconstruct the
    original body exactly.
    """
    lines = body.split("\n")
    pages: list[str] = []
    current: list[str] = []

    def flush(*, boundary: bool) -> None:
        pages.append("\n".join(current + ([""] if boundary else [])))
        current.clear()

    for index, line in enumerate(lines):
        last = index == len(lines) - 1
        if _rendered_cost([line], boundary=not last) > budget:
            if current:
                flush(boundary=True)
            pieces = _split_text(
                line,
                max(
                    _MIN_SPLIT_CHUNK,
                    budget - _utf16_units(_RTL_ANSWER_PREFIX) - _BIDI_ISOLATE_UNITS,
                ),
            )

            if not last:
                # Keep the newline that terminated the split line so no line
                # boundary is lost between two hard-split pages.
                pieces[-1] = pieces[-1] + "\n"
            pages.extend(pieces)
            continue
        if current and _rendered_cost(current + [line], boundary=not last) > budget:
            flush(boundary=True)
        current.append(line)
    if current:
        flush(boundary=False)
    return pages or [""]


def _format_chunks(user_message: str, response_text: str, show_question: bool = False) -> list[str]:
    full = format_presentation(user_message, response_text, show_question)
    if _utf16_units(full) <= SAFE_LIMIT:
        return [full]
    prefix = ""
    if show_question:
        candidate = f"{_question_block(user_message)}\n{_question_connector(user_message)}\n"
        if _utf16_units(candidate) < SAFE_LIMIT - _MIN_SPLIT_CHUNK:
            prefix = candidate
    footer_reserve = _utf16_units("\n\n_(9/99)_") + 2 + _AI_PROVENANCE_UNITS
    if not show_question:
        # Plain mode: no presentation prefix and no per-page elbow — each
        # page is the answer text itself, so no connector can leak into a
        # question-hidden continuation chunk either.
        budget = max(_MIN_SPLIT_CHUNK, SAFE_LIMIT - footer_reserve)
        pages = _paginate(response_text, budget)
        if len(pages) == 1:
            return _split_text(full, SAFE_LIMIT - _AI_PROVENANCE_UNITS)
        chunks = [pages[0]]
        chunks.extend(
            _format_continuation(page, index, len(pages))
            for index, page in enumerate(pages[1:], 2)
        )
        return chunks
    budget = max(_MIN_SPLIT_CHUNK, SAFE_LIMIT - _utf16_units(prefix) - footer_reserve)
    pages = _paginate(response_text, budget)
    if len(pages) == 1:
        # The (rare) oversized question, not the answer, overflowed the limit.
        return _split_text(full, SAFE_LIMIT - _AI_PROVENANCE_UNITS)
    chunks = [prefix + _answer_block(pages[0])]
    for index, page in enumerate(pages[1:], 2):
        chunks.append(_format_continuation(_answer_block(page), index, len(pages)))
    return chunks


def _attachment_notice(chars: int, notes_block: str = "") -> str:
    """The one honest line that stands in for an oversized single result.

    It states the size and names the attachment instead of pretending the result
    was truncated or silently split, and it is the ONLY place the owner is told
    the answer did not fit one message.
    """
    notice = (
        f"{sym.MEDIA_DOCUMENT} Extracted content is {chars} characters \u2014 too long for one "
        f"Telegram message. The complete result is attached as "
        f"{_MEDIA_ATTACHMENT_NAME} (nothing was truncated or split)."
    )
    return f"{notice}{notes_block}" if notes_block else notice


def _event_entity(event: Any) -> Any:
    """The peer an attachment belongs to: the event's own input peer, else its id."""
    try:
        peer = getattr(event, "input_chat", None)
    except Exception:  # noqa: BLE001 — an event without a resolvable peer
        peer = None
    return peer if peer is not None else getattr(event, "chat_id", None)


async def _reserve_attachment_bytes(byte_count: int) -> None:
    """Reserve the attachment's bytes BEFORE Telegram receives them.

    Imported lazily and never guarded: an unimportable governor or a denied
    reservation must refuse the attachment instead of uploading unaccounted.
    """
    from backend.services import outbound_bandwidth_service as governor

    await governor.reserve_outbound_bytes("telegram_media", byte_count)


async def _send_text_attachment(sender: Any, entity: Any, payload: bytes) -> None:
    """Send the COMPLETE result as ONE attached text document."""
    if sender is None or not hasattr(sender, "send_file"):
        raise RuntimeError("no Telegram client is available to attach the result")
    if entity is None:
        raise RuntimeError("the request has no chat to attach the result to")
    from backend.services import egress_emergency, outbound_bandwidth_service as governor

    await governor.ensure_action_allowed(
        governor.effective_media_action(governor.ACTION_FILE_UPLOAD),
        max(1, len(payload)),
    )
    try:
        admission = await egress_emergency.admit_transfer(
            len(payload), label="ai_attachment", hold_slot=True,
        )
    except egress_emergency.EgressEmergencyDenied as exc:
        raise RuntimeError(f"attachment refused: {exc.owner_message}") from exc
    try:
        await _reserve_attachment_bytes(len(payload))
        upload_egress = egress.telegram_upload("telegram_self_upload", "ai_attachment")
        upload_kwargs: dict[str, Any] = {}
        progress_cb = upload_egress.wrap(None)
        if progress_cb is not None:
            upload_kwargs["progress_callback"] = progress_cb
        with upload_egress:
            await sender.send_file(
                entity,
                io.BytesIO(payload),
                attributes=[tg_types.DocumentAttributeFilename(file_name=_MEDIA_ATTACHMENT_NAME)],
                force_document=True,
                **upload_kwargs,
            )
    finally:
        admission.release()


async def deliver_single_message(
    event: Any,
    user_message: str,
    response_text: str,
    show_question: bool = False,
    *,
    client: Any = None,
    notes: tuple[str, ...] = (),
    preserve_request: bool = False,
) -> DeliveryResult:
    """Deliver ONE logical result as exactly ONE controlled Telegram response.

    Used by the media-processing path, whose answer is a single logical value
    (one extraction, one transcript). ``deliver_response`` paginates anything
    longer than ``SAFE_LIMIT`` into one Telegram message per page, which for a
    large extraction is a burst of messages for a single request; media answers
    therefore use this path instead while EVERY other response keeps the
    paginating ``deliver_response`` unchanged.

    What does NOT change: the rendering (``process_output`` \u2192
    ``format_presentation`` \u2192 the durable provenance marker) is identical, so a
    result that fits one message is byte-for-byte the message the normal path
    would have produced. What DOES change is only the delivery:

      * fits one message \u2192 edited into the request message exactly once, with
        the same reply fallback the normal path uses;
      * too large for one message \u2192 the COMPLETE normalized result is sent as
        ONE attached document and the request message is edited into one honest
        notice. Nothing is truncated, nothing is split, no burst is emitted;
      * the attachment itself cannot be sent \u2192 the existing paginated delivery
        is used as a last resort so extracted content is never silently lost.
    """
    if isinstance(response_text, str) and not preserve_request:
        response_text = strip_source_sections(response_text)
    if not isinstance(response_text, str) or not response_text.strip():
        failure_text = format_failure(
            user_message, "Error\nAI returned no response.", show_question
        )
        if preserve_request:
            try:
                sent = await event.reply(failure_text)
            except Exception as exc:
                logger.warning("delivery: empty-response reply failed: %s", exc)
                return DeliveryResult(False, 0, 0, str(exc))
            msg_id = int(getattr(sent, "id", 0) or 0)
            return DeliveryResult(True, 1, 1, message_ids=((msg_id,) if msg_id > 0 else ()))
        try:
            await event.edit(failure_text)
        except Exception as exc:
            logger.warning("delivery: empty-response edit failed: %s", exc)
            return DeliveryResult(False, 0, 0, str(exc))
        return DeliveryResult(True, 1, 1)
    try:
        processed = process_output(response_text)
        response_text = processed.text
        logger.info(
            "AI_OUTPUT_NORMALIZED scripts=%s direction=%s mixed=%s markdown=%s "
            "changed=%s length=%d",
            ",".join(processed.profile.scripts) or "none", processed.profile.direction,
            processed.profile.mixed_direction, processed.profile.markdown_detected,
            processed.changed, len(response_text),
        )
    except Exception as exc:
        logger.warning(
            "AI_OUTPUT_NORMALIZATION_FALLBACK error_type=%s nonempty_after_strip=%s",
            type(exc).__name__, bool(response_text and response_text.strip()),
        )
    # The secondary notes (a backup-model note, the optional telemetry line) are
    # normalized by the same renderer the paginating path uses, then ride with the
    # delivered message when it fits and with the notice when the result is
    # attached — so neither mode can silently swallow them.
    notes_block = ""
    if notes:
        try:
            notes_block = "\n\n" + process_output("\n".join(notes)).text.strip()
        except Exception:  # noqa: BLE001 — a note is decoration, never the result
            notes_block = "\n\n" + "\n".join(notes)
    rendered = _format_chunks(user_message, f"{response_text}{notes_block}", show_question)
    if len(rendered) == 1:
        messages = [apply_presentation_provenance(rendered[0], user_message, show_question)]
        if preserve_request:
            try:
                sent = await event.reply(messages[0])
            except Exception as exc:
                return DeliveryResult(False, 0, 1, f"reply failed: {exc}")
            msg_id = int(getattr(sent, "id", 0) or 0)
            return DeliveryResult(
                True, 1, 1, message_ids=((msg_id,) if msg_id > 0 else ()),
            )
        delivered = 0
        try:
            await event.edit(messages[0])
            delivered += 1
        except Exception as exc:
            logger.warning("delivery: first chunk edit failed: %s", exc)
            try:
                await event.reply(messages[0])
                delivered += 1
            except Exception as exc2:
                return DeliveryResult(
                    False, delivered, 1, f"edit failed: {exc}; reply failed: {exc2}",
                )
        return DeliveryResult(True, delivered, 1)

    sender = client if client is not None else getattr(event, "client", None)
    try:
        await _send_text_attachment(
            sender, _event_entity(event), response_text.encode("utf-8", "replace"),
        )
    except Exception as exc:
        logger.warning(
            "delivery: single-message media attachment failed (%s) \u2014 falling back "
            "to the paginated delivery so the extracted content is never lost", exc,
        )
        return await deliver_response(
            event, user_message, response_text, show_question,
            preserve_request=preserve_request,
        )
    notice = apply_presentation_provenance(
        format_presentation(
            user_message, _attachment_notice(len(response_text), notes_block), show_question,
        ),
        user_message, show_question,
    )
    notice_id = 0
    if preserve_request:
        try:
            sent = await event.reply(notice)
            notice_id = int(getattr(sent, "id", 0) or 0)
        except Exception as exc:
            logger.warning("delivery: media attachment notice reply failed: %s", exc)
    else:
        try:
            await event.edit(notice)
        except Exception as exc:
            logger.warning("delivery: media attachment notice edit failed: %s", exc)
            try:
                await event.reply(notice)
            except Exception as exc2:
                logger.warning("delivery: media attachment notice reply failed: %s", exc2)
    logger.info(
        "delivery: media result delivered as ONE attachment chars=%d", len(response_text),
    )
    return DeliveryResult(
        True, 1, 1, message_ids=((notice_id,) if notice_id > 0 else ()),
    )


_SOURCE_LIST_LIMIT = 16
_SOURCE_LABEL_UNITS = 48
_SOURCE_SEPARATOR = "─" * 9
_SOURCE_HEADING = "Sources"
_SOURCE_LIST_MARKER_RE = re.compile(
    r"^(?:[-*•●▪◦–—]|\d+[.)]|[۰-۹٠-٩]+[.)])\s*"
)
_SOURCE_LINK_RE = re.compile(
    r"https?://|www\.|\]\(|\[[^\]\n]*\]\(", re.IGNORECASE,
)
_SOURCE_URLISH_RE = re.compile(
    r"https?://|www\.|\]\(|\[[^\]\n]*\]\(|\b[a-zA-Z0-9-]+\.[a-zA-Z]{2,}\b"
)
_SOURCE_MORE_RE = re.compile(
    r"^\s*(?:\+?\d+\s+)?more in Sources\s*$", re.IGNORECASE,
)
_SOURCE_LABEL_RE = re.compile(
    r"^(?:"
    r"منابع\s+برای\s+جزئیات\s+بیشتر|"
    r"منبع\s+برای\s+جزئیات\s+بیشتر|"
    r"منابع[\u200c ]?ها|"
    r"منبع[\u200c ]?ها|"
    r"منابع|"
    r"منبع|"
    r"references?|"
    r"sources?"
    r")(?=$|[\s:：*_~`.!。])",
    re.IGNORECASE,
)


def _looks_like_inline_source_paragraph(content: str) -> bool:
    stripped = str(content or "").strip()
    if not stripped:
        return False
    return bool(_SOURCE_LINK_RE.search(stripped))


def _source_paragraph_kind(line: str) -> str | None:
    """Classify a source heading or inline source paragraph line.

    Returns ``"heading"`` for a standalone source label, ``"inline"`` for a
    label followed by source links on the same line, or ``None``.
    """
    raw = str(line or "").strip()
    if not raw:
        return None
    raw = re.sub(r"^(?:>\s*)+", "", raw)
    raw = re.sub(r"^#{1,6}\s*", "", raw)
    raw = re.sub(r"^[-*+•●▪◦–—]\s+", "", raw)
    raw = raw.lstrip("*_~` \t")
    match = _SOURCE_LABEL_RE.match(raw)
    if not match:
        return None
    rest = raw[match.end():].lstrip()
    rest = rest.lstrip("*_~`").lstrip()
    if rest.startswith((":", "：")):
        rest = rest[1:].lstrip("*_~` \t")
        if not rest.strip("*_~` \t.!。"):
            return "heading"
        if _looks_like_inline_source_paragraph(rest):
            return "inline"
        return None
    if not rest.strip("*_~` \t.!。"):
        return "heading"
    return None


def _looks_like_source_section_line(line: str) -> bool:
    stripped = str(line or "").strip()
    if not stripped:
        return True
    if _SOURCE_LIST_MARKER_RE.match(stripped):
        return True
    if _SOURCE_URLISH_RE.search(stripped):
        return True
    if _SOURCE_MORE_RE.match(stripped):
        return True
    # A plain, short title line under a source heading is still a source entry.
    return len(stripped) <= 200 and not re.search(r"[.!?؟。]$", stripped)


def strip_source_sections(text: str) -> str:
    """Remove trailing model-generated duplicate source blocks from an answer.

    Handles standalone source headings (Sources, منبع, منابع, منابع برای
    جزئیات بیشتر) and inline source paragraphs such as ``منبع: [title](url)``
    with valid or malformed Markdown links. Only a trailing region is removed;
    inline answer URLs, citations and prose elsewhere are preserved.
    """
    if not isinstance(text, str) or not text.strip():
        return text
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    changed = False
    while True:
        last = -1
        for index in range(len(lines) - 1, -1, -1):
            if lines[index].strip():
                last = index
                break
        if last < 0:
            break
        if _SOURCE_MORE_RE.match(lines[last]):
            lines = lines[:last]
            while lines and not lines[-1].strip():
                lines.pop()
            changed = True
            continue
        cut: int | None = None
        for index in range(last, -1, -1):
            kind = _source_paragraph_kind(lines[index])
            if kind is None:
                continue
            tail = [
                line for line in lines[index + 1:last + 1]
                if line.strip()
            ]
            if all(_looks_like_source_section_line(line) for line in tail):
                cut = index
                break
        if cut is None:
            break
        lines = lines[:cut]
        while lines and not lines[-1].strip():
            lines.pop()
        changed = True
    if not changed:
        return text
    return "\n".join(lines).rstrip()


def _trim_source_label(text: str, max_units: int) -> str:
    value = str(text or "")
    if _utf16_units(value) <= max_units:
        return value
    out: list[str] = []
    used = 0
    for char in value:
        width = _utf16_units(char)
        if used + width > max_units:
            break
        out.append(char)
        used += width
    return "".join(out).rstrip()


def _compact_source_links(sources: Any) -> list[dict[str, str]]:
    """Normalize source records into short clickable labels and URLs."""
    if not isinstance(sources, (list, tuple)):
        return []
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for source in sources:
        if not isinstance(source, dict):
            continue
        url = str(source.get("url") or "").strip()
        if not url or url in seen:
            continue
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme.lower() not in ("http", "https")
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                continue
        except Exception:
            continue
        title = " ".join(str(source.get("title") or "").split())
        is_bare_url = "://" in title or title.lower().startswith("www.")
        if not title or is_bare_url:
            label = parsed.hostname or "source"
            if label.lower().startswith("www."):
                label = label[4:]
        else:
            label = title
        label = "".join(
            char for char in label if char >= " " and char != "\x7f"
        ).strip() or (parsed.hostname or "source")
        if _utf16_units(label) > _SOURCE_LABEL_UNITS:
            label = _trim_source_label(label, _SOURCE_LABEL_UNITS - 1) + "…"
        seen.add(url)
        items.append({"label": label, "url": url})
        if len(items) >= _SOURCE_LIST_LIMIT:
            break
    return items


def _source_raw_lines(items: list[dict[str, str]]) -> list[str]:
    return [_SOURCE_SEPARATOR, _SOURCE_HEADING] + [
        f"{sym.BULLET} {item['label']}" for item in items
    ]


def _render_source_suffix(
    items: list[dict[str, str]], *, show_question: bool, rtl: bool,
) -> str:
    raw_lines = _source_raw_lines(items)
    if show_question:
        # The source block continues the answer block: one continuation line
        # for the blank separator and one per source line, so RTL isolation
        # and indentation match the rest of the rendered answer.
        body = [
            f"{_ANSWER_INDENT}{_bidi_isolate(line, rtl)}"
            for line in [""] + raw_lines
        ]
        return "\n" + "\n".join(body)
    return "\n\n" + "\n".join(raw_lines)


def _append_source_block(
    messages: list[str],
    *,
    user_message: str,
    show_question: bool,
    response_text: str,
    items: list[dict[str, str]],
) -> list[str]:
    if not messages:
        return messages
    suffix = _render_source_suffix(
        items, show_question=show_question, rtl=_is_rtl_text(response_text),
    )
    last = messages[-1]
    footer = ""
    base_last = last
    if len(messages) > 1:
        footer = f"\n\n_({len(messages)}/{len(messages)})_"
        if last.endswith(footer):
            base_last = last[:-len(footer)]
    candidate = base_last + suffix + footer
    if _utf16_units(
        apply_presentation_provenance(candidate, user_message, show_question)
    ) <= SAFE_LIMIT:
        return messages[:-1] + [candidate]
    # A near-limit answer keeps its existing chunks and receives the compact
    # source block as one additional message instead of truncating either.
    source_raw = "\n".join(_source_raw_lines(items))
    source_message = apply_presentation_provenance(
        format_presentation(user_message, source_raw, show_question),
        user_message,
        show_question,
    )
    if _utf16_units(source_message) > SAFE_LIMIT:
        source_message = apply_presentation_provenance(
            source_raw, user_message, show_question,
        )
    return messages[:-1] + [last, source_message]


def _source_link_entities(
    final_text: str, items: list[dict[str, str]],
) -> tuple[Any, ...]:
    """Build Telegram TextUrl entities for the compact source labels."""
    entities: list[Any] = []
    cursor = len(final_text)
    prefix = f"{sym.BULLET} "
    for item in reversed(items):
        target = prefix + item["label"]
        index = final_text.rfind(target, 0, cursor)
        if index < 0:
            continue
        start = index + len(prefix)
        entity = tg_types.MessageEntityTextUrl(
            _utf16_offset(final_text, start),
            _utf16_units(item["label"]),
            item["url"],
        )
        if _entity_valid(entity, final_text):
            entities.append(entity)
        cursor = index
    entities.reverse()
    return tuple(entities)


async def deliver_response(
    event: Any,
    user_message: str,
    response_text: str,
    show_question: bool = False,
    *,
    preserve_request: bool = False,
    sources: Any = (),
) -> DeliveryResult:
    if isinstance(response_text, str) and not preserve_request:
        response_text = strip_source_sections(response_text)
    if not isinstance(response_text, str) or not response_text.strip():
        # A whitespace-only response is NO response (live evidence: response
        # == " " passed the truthiness check, then normalization raised
        # ValueError and a header-only shell was delivered anyway). FAILURE
        # state: no answer connector may imply a produced answer.
        failure_text = format_failure(
            user_message, "Error\nAI returned no response.", show_question
        )
        if preserve_request:
            try:
                sent = await event.reply(failure_text)
            except Exception as exc:
                logger.warning("delivery: empty-response reply failed: %s", exc)
                return DeliveryResult(False, 0, 0, str(exc))
            msg_id = int(getattr(sent, "id", 0) or 0)
            return DeliveryResult(True, 1, 1, message_ids=((msg_id,) if msg_id > 0 else ()))
        try:
            await event.edit(failure_text)
        except Exception as exc:
            logger.warning("delivery: empty-response edit failed: %s", exc)
            return DeliveryResult(False, 0, 0, str(exc))
        return DeliveryResult(True, 1, 1)
    try:
        processed = process_output(response_text)
        response_text = processed.text
        logger.info("AI_OUTPUT_NORMALIZED scripts=%s direction=%s mixed=%s markdown=%s changed=%s length=%d", ",".join(processed.profile.scripts) or "none", processed.profile.direction, processed.profile.mixed_direction, processed.profile.markdown_detected, processed.changed, len(response_text))
    except Exception as exc:
        # Content-free classification only: the failure is never hidden, but
        # raw AI output is never echoed to logs either.
        logger.warning(
            "AI_OUTPUT_NORMALIZATION_FALLBACK error_type=%s nonempty_after_strip=%s",
            type(exc).__name__, bool(response_text and response_text.strip()),
        )
    source_items = [] if preserve_request else _compact_source_links(sources)
    raw_messages = _format_chunks(user_message, response_text, show_question)
    if source_items:
        raw_messages = _append_source_block(
            raw_messages,
            user_message=user_message,
            show_question=show_question,
            response_text=response_text,
            items=source_items,
        )
    # Provenance is added HERE — after normalization, pagination, and UTF-16
    # splitting — so the marker can never be split across two messages and no
    # status/thinking/failure text can ever carry it. Every delivered chunk of
    # a successful answer is marked exactly once.
    messages = [
        apply_presentation_provenance(message, user_message, show_question)
        for message in raw_messages
    ]
    entities_by_index: dict[int, tuple[Any, ...]] = {}
    if source_items and messages:
        entities = _source_link_entities(messages[-1], source_items)
        if entities:
            entities_by_index[len(messages) - 1] = entities

    def _transfer_kwargs(index: int) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        entities = entities_by_index.get(index)
        if entities:
            kwargs["formatting_entities"] = list(entities)
        if source_items:
            kwargs["link_preview"] = False
        return kwargs

    if preserve_request:
        # Hybrid / Companion: the owner's request message stays untouched and
        # the normal answer is delivered as new reply message(s).
        delivered = 0
        message_ids: list[int] = []
        for index, message in enumerate(messages):
            try:
                sent = await event.reply(message, **_transfer_kwargs(index))
            except Exception as exc:
                return DeliveryResult(
                    False, delivered, len(messages),
                    f"chunk {index + 1}/{len(messages)} reply failed: {exc}",
                )
            delivered += 1
            msg_id = int(getattr(sent, "id", 0) or 0)
            if msg_id > 0:
                message_ids.append(msg_id)
        return DeliveryResult(
            True, delivered, len(messages), message_ids=tuple(message_ids),
        )
    delivered = 0
    try:
        await event.edit(messages[0], **_transfer_kwargs(0))
        delivered += 1
    except Exception as exc:
        logger.warning("delivery: first chunk edit failed: %s", exc)
        try:
            await event.reply(messages[0], **_transfer_kwargs(0))
            delivered += 1
        except Exception as exc2:
            return DeliveryResult(False, delivered, len(messages), f"edit failed: {exc}; reply failed: {exc2}")
    for index, message in enumerate(messages[1:], 1):
        try:
            await event.reply(message, **_transfer_kwargs(index))
            delivered += 1
        except Exception as exc:
            return DeliveryResult(False, delivered, len(messages), f"chunk {index + 1}/{len(messages)} reply failed: {exc}")
    return DeliveryResult(True, delivered, len(messages))
