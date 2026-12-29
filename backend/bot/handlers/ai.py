"""
AI Panel — simplified, user-friendly AI configuration.

The user never needs to know:
  - Provider names
  - ENV variable names
  - API key formats
  - Model names

Everything is discovered automatically. The panel flow is:

  AI → Provider (auto-detected) → Model (auto-listed) → Ready → Start Chat

Panels:
  ai             — Overview (model · provider state · last request · context)
  ai_usage       — Compact usage summary (requests, tokens, failures, fallbacks)
  ai_health      — Is the AI working? (overall + one-line causes)
  ai_details     — Precise per-request facts from the execution record
  ai_provider    — Provider selection (only available ones shown)
  ai_model       — Model selection (auto-fetched from provider API)
  ai_wizard      — Setup wizard (shown when no provider is configured)
  ai_settings    — Personal settings (wake words, reply stats, reply presentation)
  ai_settings_adv— Advanced (creativity, response length, memory, personality)
  ai_media       — Media Analysis (text recognition + speech-to-text) — owned by
                   backend/bot/handlers/ai_stt_settings.py, entered from here
  ai_diagnostics — Diagnostics (owner/developer only)
"""
from __future__ import annotations

import asyncio
import logging

from backend.helper import (
    InlinePanelBuilder,
    get_action,
    register_panel,
    register_inline_builder,
    register_action,
    register_input,
    render,
    render_edit,
)
from backend.helper import symbols as sym
from backend.runtime.task_guard import guarded_create_task

logger = logging.getLogger(__name__)


def _get_engine():
    try:
        from backend.ai.engine.engine import get_engine
        return get_engine()
    except Exception:
        return None


def _apply_runtime_selection(provider: str, model: str) -> None:
    """Push a (provider, model) selection into the runtime engine.

    Same authoritative path as the web API and the chat entry points —
    never a parallel config store. Failures are logged, not raised; the
    persisted config_store remains the source of truth and chat re-applies
    it on the next request.
    """
    try:
        from backend.ai.engine.engine import apply_runtime_selection
        apply_runtime_selection(provider, model)
    except Exception as exc:
        logger.warning("AI panel: runtime selection apply failed: %s", exc)


async def _get_owner_id() -> int:
    from backend.helper.inline_engine import _owner_id
    return _owner_id


async def _get_saved_config(owner_id: int) -> dict:
    from backend.ai.config_store import get_config
    config = await get_config(owner_id)
    logger.info("[AI_TRACE] _get_saved_config owner_id=%s provider='%s' model='%s'", owner_id, config.get("provider", ""), config.get("model", ""))
    return config


async def _save_config(owner_id: int, config: dict) -> bool:
    from backend.ai.config_store import save_config
    logger.info("[AI_TRACE] _save_config owner_id=%s provider='%s' model='%s'", owner_id, config.get("provider", ""), config.get("model", ""))
    result = await save_config(owner_id, config)
    logger.info("[AI_TRACE] _save_config result=%s", result)
    return result


async def _discover() -> list:
    from backend.ai.discovery import discover_providers
    return await discover_providers()


def _get_engine_info() -> dict:
    info: dict = {"provider": "—", "model": "—", "status": "UNKNOWN", "connected": False}
    engine = _get_engine()
    if engine is None:
        info["status"] = "No engine"
        return info
    try:
        mgr = engine.provider_manager
        active = mgr.get_active()
        info["provider"] = active.name
        info["connected"] = active.health().get("healthy", False)
        info["status"] = "Connected" if info["connected"] else "Disconnected"
        try:
            pconfig = mgr.get_provider_config(active.name)
            info["model"] = pconfig.default_model or "—"
        except Exception:
            pass
    except Exception:
        pass
    return info


def _effective_pair(engine_info: dict, config: dict) -> tuple[str, str]:
    """Resolve the (provider, model) pair a status surface must display.

    The ProviderManager (surfaced through ``engine_info``) is the
    authoritative runtime state — the same source the AI request path and
    the prompt's runtime context read. The persisted config is used only as
    a fallback when the engine reports nothing yet (e.g. no engine). Never
    invents a pair, so a persisted provider that is not registered at
    runtime can never be shown as if it were active.
    """
    provider = str(engine_info.get("provider") or "")
    if provider in ("", "—"):
        provider = str(config.get("provider", "") or "")
    model = str(engine_info.get("model") or "")
    if model in ("", "—"):
        model = str(config.get("model", "") or "")
    return provider, model


def _status_icon(connected: bool) -> str:
    return sym.STATE_ACTIVE if connected else sym.SCHEDULE_ONCE


_PROVIDER_DISPLAY_FALLBACK = {
    "gemini": "Google",
    "openai": "OpenAI",
    "groq": "Groq",
    "mistral": "Mistral",
    "cerebras": "Cerebras",
    "cohere": "Cohere",
    "nvidia": "NVIDIA",
    "zai": "Z.ai",
    "openrouter": "OpenRouter",
    "sambanova": "SambaNova",
    "siliconflow": "SiliconFlow",
    "fireworks": "Fireworks",
    "nararouter": "NaraRouter",
    "cloudflare": "Cloudflare",
    "dummy": "Built-in",
    "local": "Built-in",
}


def _provider_display(name: str) -> str:
    """User-facing provider name — never an internal id when avoidable."""
    clean = (name or "").strip()
    if not clean or clean == "—":
        return "—"
    try:
        from backend.ai.discovery import get_provider_info
        info = get_provider_info(clean)
        if info and info.get("display_name"):
            return str(info["display_name"])
    except Exception:
        pass
    return _PROVIDER_DISPLAY_FALLBACK.get(clean.lower(), clean.title())


async def _resolve_context_limit(provider: str, model: str) -> int:
    """Authoritative context limit for a model, from discovery metadata.

    Uses the discovery cache (refreshing it once if cold). Returns 0 when
    unknown — callers must show "limit unknown", never invent a number.
    """
    if not provider or not model or provider == "local":
        return 0
    from backend.ai.model_discovery import (
        fetch_models,
        get_api_key_for_provider,
        get_base_url_for_provider,
        get_model_context_length,
    )
    try:
        await fetch_models(
            provider,
            get_api_key_for_provider(provider),
            get_base_url_for_provider(provider),
        )
    except Exception:
        pass
    return get_model_context_length(provider, model)


def _context_line(context_tokens: int, max_context: int) -> str:
    """Honest context usage line — never invents a limit."""
    if context_tokens <= 0:
        return "Context unavailable"
    from backend.ai.engine.telemetry import format_tokens, remaining_context
    if max_context > 0:
        line = f"{format_tokens(context_tokens)} / {format_tokens(max_context)} context"
        left = remaining_context(context_tokens, max_context)
        if left is not None:
            line += f" · {format_tokens(left)} left"
        return line
    return f"{format_tokens(context_tokens)} context"


def _nav_buttons(builder: InlinePanelBuilder) -> None:
    builder.add_buttons(
        (sym.label(sym.OP_BACK, "Back"), "panel:_nav:back"),
        (sym.label(sym.OP_HOME, "Home"), "panel:_nav:home"),
    )


async def _ai_main_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    """LEVEL 1 — Overview. What the owner most commonly needs, nothing more.

    Renders from the normalized execution record (single source of truth);
    falls back to the persisted config only for identity when no request
    has run yet.
    """
    from backend.ai.engine.telemetry import compact_telemetry_line, telemetry

    owner_id = await _get_owner_id()
    config = await _get_saved_config(owner_id)
    engine_info = _get_engine_info()
    saved_provider, saved_model = _effective_pair(engine_info, config)

    if not saved_provider or saved_provider == "—":
        lines = ["**AI**\n", "! **No provider configured**", "",
                 "_Tap **Provider** to select one._"]
        builder = InlinePanelBuilder()
        builder.add_row(sym.label(sym.ICON_PROVIDER, "Select Provider"), "panel:ai_provider")
        builder.add_row(sym.label(sym.PANEL_HEADING, "Media Analysis"), "panel:ai_media")
        builder.add_row("Test Modules", "action:ai_test_models")
        _nav_buttons(builder)
        return "AI", "\n".join(lines), builder.build()

    if not saved_model or saved_model == "—":
        lines = ["**AI**\n",
                 f"{saved_provider.title()} · ! **No model selected**", "",
                 "_Tap **Model** to select one._"]
        builder = InlinePanelBuilder()
        builder.add_row(sym.label(sym.ICON_MODEL, "Select Model"), "panel:ai_model")
        builder.add_row(sym.label(sym.ICON_PROVIDER, "Change Provider"), "panel:ai_provider")
        builder.add_row(sym.label(sym.PANEL_HEADING, "Media Analysis"), "panel:ai_media")
        _nav_buttons(builder)
        return "AI", "\n".join(lines), builder.build()

    record = telemetry.last()
    connected = engine_info["connected"]
    state_text = "Ready" if connected else "Offline"

    lines = [f"**{saved_model}**"]
    lines.append(f"{_provider_display(saved_provider)} · {state_text}")
    lines.append("")
    if record is not None and record.status == "success":
        lines.append(compact_telemetry_line(record))
        limit = record.max_context
        if limit <= 0:
            limit = await _resolve_context_limit(
                record.provider or saved_provider, record.model or saved_model
            )
        lines.append(_context_line(record.context_tokens, limit))
    elif record is not None:
        lines.append(f"Last request failed — {record.error_reason}")
    else:
        lines.append("_No requests yet_")

    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_NEXT, "Start Chat"), "action:ai_start_chat")
    builder.add_row(sym.label(sym.META_ID, "Taskloom"), "panel:taskloom")
    builder.add_buttons((sym.label(sym.ICON_STATS, "Usage"), "panel:ai_usage"), (sym.label(sym.ICON_HEALTH, "Health"), "panel:ai_health"))
    builder.add_buttons((sym.label(sym.OP_SEARCH, "Details"), "panel:ai_details"), (sym.label(sym.ICON_MODEL, "Model"), "panel:ai_model"))
    builder.add_buttons((sym.label(sym.ICON_PROVIDER, "Provider"), "panel:ai_provider"), (sym.label(sym.OP_MANAGE, "Settings"), "panel:ai_settings"))
    builder.add_row(sym.label(sym.PANEL_HEADING, "Media Analysis"), "panel:ai_media")
    builder.add_row("Test Modules", "action:ai_test_models")
    builder.add_row("Model Maintenance", "panel:ai_model_maintenance")
    _nav_buttons(builder)
    return "AI", "\n".join(lines), builder.build()


async def _ai_main_inline_builder(event, extra: str) -> list:
    result = await _ai_main_panel_handler(event, extra)
    if result is None:
        return [render(f"{sym.MEDIA_VOICE} AI", "Error loading panel.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_provider_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    owner_id = await _get_owner_id()
    config = await _get_saved_config(owner_id)
    results = await _discover()
    chat_results = [p for p in results if p.capability_kind == "chat"]
    capability_results = [p for p in results if p.capability_kind != "chat"]
    available = [p for p in chat_results if p.status == "available"]
    invalid = [p for p in chat_results if p.status == "invalid"]
    available_capabilities = [p for p in capability_results if p.status == "available"]
    invalid_capabilities = [p for p in capability_results if p.status == "invalid"]
    current = config.get("provider", "")

    lines = [f"**{sym.ICON_PROVIDER} Provider**\n"]

    if available:
        lines.append("**Available:**")
        for p in available:
            mark = sym.OP_SAVE if p.name == current else "  "
            lines.append(f"  {mark} {sym.ICON_PROVIDER} {p.display_name}")
        lines.append("")
    else:
        lines.append("_No providers available._")
        lines.append("_Tap **Setup Guide** for instructions._")
        lines.append("")

    if invalid:
        lines.append("**Invalid Key:**")
        for p in invalid:
            lines.append(f"  ! {sym.ICON_PROVIDER} {p.display_name}")
        lines.append("")

    if available_capabilities:
        lines.append("**Capabilities:**")
        for p in available_capabilities:
            caps = ", ".join(p.capabilities) or p.capability_kind
            lines.append(f"  {sym.OP_SAVE} {sym.ICON_PROVIDER} {p.display_name} · {caps}")
        lines.append("")

    if invalid_capabilities:
        lines.append("**Capability Key Issues:**")
        for p in invalid_capabilities:
            lines.append(f"  ! {sym.ICON_PROVIDER} {p.display_name}")
        lines.append("")

    builder = InlinePanelBuilder()
    if available:
        for p in available:
            label = f"{sym.OP_SAVE if p.name == current else '  '} {sym.ICON_PROVIDER} {p.display_name}"
            builder.add_row(label, f"action:ai_select_provider:{p.name}")
    else:
        builder.add_row(sym.label(sym.OP_MANAGE, "Setup Guide"), "panel:ai_wizard")
    if available_capabilities or invalid_capabilities:
        builder.add_row(sym.label(sym.OP_SEARCH, "Search Capability"), "panel:ai_web_search")

    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh"), "action:ai_refresh_providers")
    builder.add_row("Model Maintenance", "panel:ai_model_maintenance")
    _nav_buttons(builder)
    return f"{sym.ICON_PROVIDER} Provider", "\n".join(lines), builder.build()


async def _ai_web_search_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    results = await _discover()
    search = next((p for p in results if p.capability_kind == "web_search"), None)
    builder = InlinePanelBuilder()
    _nav_buttons(builder)
    if search is None:
        return sym.label(sym.OP_SEARCH, "Web Search"), "Web-search capability is not registered.", builder.build()
    if search.status == "available":
        body = (
            f"**{search.display_name}**\n\n"
            f"Status: **Available**\n"
            f"Capability: `{', '.join(search.capabilities) or search.capability_kind}`\n\n"
            "It is used by the AI web-search tool and is not selectable as a chat model."
        )
    elif search.status == "invalid":
        body = (
            f"**{search.display_name}**\n\n"
            "Status: **Invalid key**\n"
            f"Environment: `{search.env_var}`"
        )
    else:
        body = (
            f"**{search.display_name}**\n\n"
            "Status: **Not configured**\n"
            f"Set `{search.env_var}` and restart the process, then refresh this panel."
        )
    return sym.label(sym.OP_SEARCH, "Web Search"), body, builder.build()


async def _ai_web_search_inline_builder(event, extra: str) -> list:
    result = await _ai_web_search_panel_handler(event, extra)
    if result is None:
        return [render("Web Search", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_provider_inline_builder(event, extra: str) -> list:
    result = await _ai_provider_panel_handler(event, extra)
    if result is None:
        return [render("Provider", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


_MODEL_PAGE_SIZE = 16  # two-column grid: 8 rows × 2 buttons


def _model_callback_hash(model_id: str) -> str:
    """Stable 8-char id fingerprint so a stale index can never mis-select."""
    import hashlib
    return hashlib.sha1((model_id or "").encode("utf-8")).hexdigest()[:8]


def _model_button_label(m, current_model: str) -> str:
    """Compact two-column button label: current mark, name, free/ctx tag."""
    name = m.name or m.id.split("/")[-1]
    mark = f"{sym.OP_SAVE} " if m.id == current_model else ""
    label = f"{mark}{name}"
    if m.is_free:
        label += " ·free"
    elif m.context_length > 0:
        ctx_k = m.context_length // 1000
        if ctx_k > 0:
            label += f" ({ctx_k}K)"
    return label[:34]


async def _ai_model_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    owner_id = await _get_owner_id()
    config = await _get_saved_config(owner_id)
    provider_name = config.get("provider", "")
    logger.info("[AI_TRACE] model_panel_handler provider_name='%s' extra='%s'", provider_name, extra)
    if not provider_name:
        logger.warning("[AI_TRACE] model_panel_handler NO PROVIDER — config=%s", config)
        return f"{sym.ICON_MODEL} Model", "! Select a provider first.", [
            [InlinePanelBuilder().add_row(sym.label(sym.OP_BACK, "Back"), "panel:ai").build()[0][0]],
        ]
    from backend.ai.model_discovery import (
        fetch_models,
        get_api_key_for_provider,
        get_base_url_for_provider,
        order_models_for_selector,
    )
    api_key = get_api_key_for_provider(provider_name)
    base_url = get_base_url_for_provider(provider_name)
    if not api_key:
        return f"{sym.ICON_MODEL} Model", "! No API key for this provider.", [
            [InlinePanelBuilder().add_row(sym.label(sym.OP_BACK, "Back"), "panel:ai").build()[0][0]],
        ]
    page = 0
    if extra.startswith("page:"):
        try:
            page = int(extra[5:])
        except ValueError:
            page = 0
    models = await fetch_models(provider_name, api_key, base_url)
    if not models:
        return f"{sym.ICON_MODEL} Model", "! Could not fetch models.\n\nTap **Refresh** to try again.", [
            [InlinePanelBuilder().add_row("↻ Refresh", "action:ai_refresh_models").build()[0][0]],
            [InlinePanelBuilder().add_row(sym.label(sym.OP_BACK, "Back"), "panel:ai").build()[0][0]],
        ]
    ordered = order_models_for_selector(models)
    total = len(ordered)
    total_pages = max(1, (total + _MODEL_PAGE_SIZE - 1) // _MODEL_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * _MODEL_PAGE_SIZE
    page_models = ordered[start:start + _MODEL_PAGE_SIZE]
    current_model = config.get("model", "")
    free_count = sum(1 for m in ordered if m.is_free)
    # One compact header line — vertical space belongs to the model grid,
    # not to repeated headings.
    header = f"_{total} models · page {page + 1}/{total_pages}"
    if free_count:
        header += f" · Free ({free_count}) first"
    lines = [header + "_"]
    builder = InlinePanelBuilder()
    # Two-column grid: pairs share one button row, so roughly twice as many
    # models fit per screen. Callbacks carry a stable list INDEX plus a short
    # id hash — never the raw id — so Telegram's 64-byte callback limit can't
    # truncate long ids into a wrong selection; a stale index/hash simply
    # re-renders instead of mis-selecting.
    for i in range(0, len(page_models), 2):
        pair = []
        for j in (i, i + 1):
            if j >= len(page_models):
                break
            m = page_models[j]
            data = (
                f"action:ai_model_pick_idx:{page}:{start + j}"
                f":{_model_callback_hash(m.id)}"
            )
            pair.append((_model_button_label(m, current_model), data))
        builder.add_buttons(*pair)
    nav = []
    if page > 0:
        nav.append((sym.label(sym.OP_PREV, "Prev"), f"panel:ai_model:page:{page - 1}"))
    nav.append((f"{page + 1}/{total_pages}", "panel:ai_model:noop"))
    if page < total_pages - 1:
        nav.append((sym.label(sym.OP_NEXT, "Next"), f"panel:ai_model:page:{page + 1}"))
    if nav:
        builder.add_buttons(*nav)
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh Models"), "action:ai_refresh_models")
    _nav_buttons(builder)
    return f"{sym.ICON_MODEL} Model", "\n".join(lines), builder.build()


async def _ai_model_inline_builder(event, extra: str) -> list:
    result = await _ai_model_panel_handler(event, extra)
    if result is None:
        return [render("Model", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_wizard_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    from backend.ai.discovery import get_wizard_info
    wizard_info = [p for p in get_wizard_info() if p.get("capability_kind", "chat") == "chat"]
    results = await _discover()
    invalid = [p for p in results if p.status == "invalid" and p.capability_kind == "chat"]
    lines = [
        f"**{sym.MEDIA_VOICE} AI Setup**\n",
        "No provider detected.\n",
        "To use AI, set one API key as an environment variable:\n",
    ]
    for p in wizard_info:
        lines.append(f"  {sym.ICON_PROVIDER} **{p['display_name']}**")
        for env_name in [p["env_var"], *p.get("extra_env", [])]:
            lines.append(f"     Set: `{env_name}`")
        lines.append("")
    if invalid:
        lines.append("! **Invalid keys detected:**")
        for p in invalid:
            lines.append(f"  {sym.ICON_PROVIDER} {p.display_name} — key may be expired or wrong")
        lines.append("")
    lines.append("_Set a key and tap **Refresh**._")
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh"), "action:ai_refresh_providers")
    _nav_buttons(builder)
    return f"{sym.MEDIA_VOICE} AI Setup", "\n".join(lines), builder.build()


async def _ai_wizard_inline_builder(event, extra: str) -> list:
    result = await _ai_wizard_panel_handler(event, extra)
    if result is None:
        return [render("Setup", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_settings_panel_handler(
    event, extra: str, notice: str = "",
) -> tuple[str, str, list] | None:
    """Personal settings: how you reach the assistant and what replies show.

    Informational state lives in the text; actions live in buttons; the
    technical knobs live behind Advanced so this surface stays readable.
    """
    from backend.ai import content_language as content_language_settings
    from backend.ai.config_store import DEGRADED_READ_KEY
    from backend.ai.engine.telemetry import telemetry

    owner_id = await _get_owner_id()
    try:
        await content_language_settings.ensure_loaded(owner_id)
    except Exception as exc:  # noqa: BLE001 — settings text never blocks the panel
        logger.warning("AI settings: content language load failed: %s", type(exc).__name__)
    config = await _get_saved_config(owner_id)
    reply_stats = telemetry.get_telemetry_pref(owner_id)
    show_question = bool(config.get("show_question", False))
    # A failed durable read means the stored preference is UNKNOWN — showing
    # "Off" there would claim a saved state the database never reported.
    read_failed = bool(config.get(DEGRADED_READ_KEY))

    en = (config.get("trigger_en", "") or "").strip()
    fa = (config.get("trigger_fa", "") or "").strip()

    lines = ["**Settings**", ""]
    if notice:
        lines.extend([notice, ""])
    if en and fa:
        lines.append(f'Say "{en}" (or "{fa}" in Persian) to talk to the assistant.')
    elif en:
        lines.append(f'Say "{en}" to talk to the assistant.')
    elif fa:
        lines.append(f'Say "{fa}" to talk to the assistant.')
    else:
        lines.append("! No wake word yet — set one to start chatting.")
    lines.append("")
    content_language = _content_language_state(owner_id)
    lines.append(
        f"AI content language · {content_language['label']}"
        + (" (global default)" if content_language["code"] == "" else "")
    )
    lines.append(
        "Content language is separate from the Glass UI language. "
        + content_language["storage_note"]
    )
    lines.append(f"Reply stats · {'On' if reply_stats else 'Off'}")
    if read_failed:
        lines.append("My message in replies · unavailable (database read failed)")
    else:
        lines.append(f"My message in replies · {'On' if show_question else 'Off'}")
    lines.append(
        "Interaction mode · automatic ("
        "auto-delete timer active → Default/Edit; disabled → Replace; "
        "unknown → Default/Edit)"
    )

    builder = InlinePanelBuilder()
    builder.add_row("English wake word", "input:ai_settings:trigger_en")
    builder.add_row("Persian wake word", "input:ai_settings:trigger_fa")
    builder.add_row(
        f"Turn reply stats {'off' if reply_stats else 'on'}",
        "action:ai_toggle_telemetry",
    )
    builder.add_row(
        f"Turn my message in replies {'off' if show_question else 'on'}",
        "action:ai_toggle_show_question",
    )
    builder.add_row(
        f"Output language: {content_language['label']} → next",
        "action:ai_content_language",
    )
    builder.add_row("Interaction mode", "action:ai_chat_modes_current")
    builder.add_row("Model fallback", "panel:ai_model_fallback")
    builder.add_row("Advanced", "panel:ai_settings_adv")
    _nav_buttons(builder)
    return "Settings", "\n".join(lines), builder.build()


def _content_language_state(owner_id: int) -> dict[str, str]:
    """The stored global content language, shown with its real store state."""
    from backend.ai import content_language as content_language_settings
    from backend.ai import language as language_ai
    from backend.ai.database.manager import get_repository_manager

    snapshot = content_language_settings.snapshot()
    if snapshot.get("loaded"):
        code = str(snapshot.get("language") or "")
        note = str(snapshot.get("storage_note") or "")
        if not snapshot.get("readable"):
            return {
                "code": "",
                "label": "Unavailable",
                "storage_note": note,
            }
    else:
        try:
            record = get_repository_manager().preferences.get_or_create(int(owner_id))
            code = language_ai.normalize(getattr(record, "language", ""))
        except Exception:  # noqa: BLE001 — a preferences read never breaks the panel
            code = ""
        note = str(snapshot.get("storage_note") or "")
    return {
        "code": code,
        "label": (
            "Auto" if code == language_ai.AUTO
            else language_ai.label(code or language_ai.DEFAULT_CODE)
        ),
        "storage_note": note,
    }


async def _ai_content_language_action(event, extra: str, chat_id: int):
    """Cycle the global content language through the durable bot_settings document."""
    from backend.ai import content_language as content_language_settings
    from backend.ai import language as language_ai

    owner_id = await _get_owner_id()
    snapshot = await content_language_settings.ensure_loaded(owner_id)
    current = str(snapshot.get("language") or "") if snapshot.get("readable") else ""
    choices = ["", *language_ai.TASK_CODES, language_ai.AUTO]
    try:
        index = choices.index(current)
    except ValueError:
        index = 0
    next_code = choices[(index + 1) % len(choices)]
    ok, detail = await content_language_settings.set_language(
        next_code or language_ai.DEFAULT_CODE, owner_id,
    )
    notice = (
        f"{sym.OP_SAVE} {detail}" if ok
        else f"{sym.STATE_FAILED} {detail}"
    )
    return await _ai_settings_panel_handler(event, "", notice=notice)


async def _ai_settings_inline_builder(event, extra: str) -> list:
    result = await _ai_settings_panel_handler(event, extra)
    if result is None:
        return [render("Settings", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_settings_adv_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    """Technical knobs in plain terms, kept out of the personal surface."""
    owner_id = await _get_owner_id()
    config = await _get_saved_config(owner_id)
    temp = config.get("temperature", 1.0)
    max_tokens = int(config.get("max_tokens", 4096) or 4096)
    budget = int(config.get("history_budget", 4000) or 4000)
    prompt = config.get("system_prompt", "")

    lines = [
        "**Advanced**",
        "",
        f"Creativity {temp}",
        f"Response length up to {max_tokens:,} tokens",
        f"Remembers about {budget:,} tokens of conversation",
        f"Personality prompt · {'Custom' if prompt else 'Default'}",
    ]

    builder = InlinePanelBuilder()
    builder.add_row("Creativity…", "input:ai_settings:temperature")
    builder.add_row("Response length…", "input:ai_settings:max_tokens")
    builder.add_row("Conversation memory…", "input:ai_settings:history_budget")
    builder.add_row("Personality prompt…", "input:ai_settings:system_prompt")
    _nav_buttons(builder)
    return "Advanced", "\n".join(lines), builder.build()


async def _ai_settings_adv_inline_builder(event, extra: str) -> list:
    result = await _ai_settings_adv_panel_handler(event, extra)
    if result is None:
        return [render("Advanced", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


def _format_quarantine_duration(seconds: int) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        minutes = seconds // 60
        return f"{seconds}s ({minutes} min)"
    return f"{seconds}s"


async def _ai_model_fallback_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    """Settings -> AI -> Model fallback: shared tested-model fallback policy."""
    from backend.ai import fallback_settings

    settings = await fallback_settings.ensure_loaded()
    enabled = bool(settings.get("enabled", True))
    threshold = int(settings.get("failure_threshold", 5))
    quarantine = int(settings.get("quarantine_seconds", 600))
    lines = [
        "**Model Fallback**",
        "",
        f"Automatic Fallback · {'On' if enabled else 'Off'}",
        f"Consecutive Failures Before Quarantine · {threshold}",
        f"Quarantine Duration · {_format_quarantine_duration(quarantine)}",
        "",
        "_The selected model is always tried first. If it fails, models that "
        "passed Model Testing are tried automatically._",
    ]
    builder = InlinePanelBuilder()
    builder.add_row(
        f"Turn automatic fallback {'off' if enabled else 'on'}",
        "action:ai_toggle_auto_fallback",
    )
    builder.add_row("Consecutive Failures Before Quarantine…", "input:ai_fallback:failure_threshold")
    builder.add_row("Quarantine Duration…", "input:ai_fallback:quarantine_seconds")
    _nav_buttons(builder)
    return "Model Fallback", "\n".join(lines), builder.build()


async def _ai_model_fallback_inline_builder(event, extra: str) -> list:
    result = await _ai_model_fallback_panel_handler(event, extra)
    if result is None:
        return [render("Model Fallback", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_toggle_auto_fallback_action(event, extra: str, chat_id: int):
    from backend.ai import fallback_settings

    current = await fallback_settings.ensure_loaded()
    ok, detail = await fallback_settings.update(enabled=not bool(current.get("enabled", True)))
    title, body, buttons = await _ai_model_fallback_panel_handler(event, "")
    if not ok:
        body = f"! {detail}\n\n{body}"
    return title, body, buttons


async def _ai_fallback_threshold_input(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    from backend.ai import fallback_settings

    try:
        value = int(text.strip())
    except ValueError:
        result = f"{sym.STATE_FAILED} Enter a whole number like 5"
    else:
        ok, detail = await fallback_settings.update(failure_threshold=value)
        result = (
            f"{sym.OP_SAVE} Failure threshold set to {value}"
            if ok else f"{sym.STATE_FAILED} {detail}"
        )
    await _finish_input(
        result, _ai_model_fallback_panel_handler,
        chat_id, msg_id, inline_chat_id, inline_msg_id,
    )


async def _ai_fallback_quarantine_input(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    from backend.ai import fallback_settings

    try:
        value = int(text.strip())
    except ValueError:
        result = f"{sym.STATE_FAILED} Enter a whole number of seconds like 600"
    else:
        ok, detail = await fallback_settings.update(quarantine_seconds=value)
        result = (
            f"{sym.OP_SAVE} Quarantine duration set to {_format_quarantine_duration(value)}"
            if ok else f"{sym.STATE_FAILED} {detail}"
        )
    await _finish_input(
        result, _ai_model_fallback_panel_handler,
        chat_id, msg_id, inline_chat_id, inline_msg_id,
    )


_USAGE_RANGES = (("today", "Today"), ("7d", "7 days"), ("30d", "30 days"))


def _parse_msg_id(extra: str) -> int | None:
    """Parse a positive Telegram message id from a panel extra; None if absent."""
    value = (extra or "").strip()
    if not value.isdigit():
        return None
    msg_id = int(value)
    return msg_id if msg_id > 0 else None


def _render_per_message_details(resolved) -> tuple[str, str, list]:
    """Details for ONE specific AI response (from the ReplyResolver entry).

    Only fields the resolver actually carries are shown; anything unknown
    renders as "Unavailable"/"—" — never a fabricated value.
    """
    from backend.ai.engine.telemetry import (
        format_latency_exact,
        format_time_of,
        format_tokens_exact,
    )

    source = resolved.token_source
    if source == "unavailable" or (not source and resolved.total_tokens == 0):
        tokens = "Unavailable"
    else:
        est = " ≈" if source == "estimated" else ""
        tokens = (
            f"{format_tokens_exact(resolved.input_tokens)} in · "
            f"{format_tokens_exact(resolved.output_tokens)} out{est}"
        )
    rows = [
        ("Model", resolved.model or "—"),
        ("Provider", _provider_display(resolved.provider)),
        ("Status", "Ready"),
        ("Tokens", tokens),
        ("Latency", format_latency_exact(resolved.latency_s) if resolved.latency_s > 0 else "—"),
        ("Retries", str(resolved.retry_count)),
        ("Backup", "Used" if resolved.fallback_used else "—"),
        ("When", format_time_of(resolved.timestamp)),
    ]
    width = max(len(label) for label, _ in rows)
    body = "\n".join(f"{label.ljust(width)}  {value}" for label, value in rows)
    builder = InlinePanelBuilder()
    builder.add_buttons((sym.label(sym.ICON_STATS, "Usage"), "panel:ai_usage"), (sym.label(sym.ICON_HEALTH, "Health"), "panel:ai_health"))
    _nav_buttons(builder)
    return "AI · Details", "**AI · Details**\n\n" + f"```\n{body}\n```", builder.build()


async def _ai_details_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    """LEVEL 2 — precise per-request facts from the execution record.

    With an ``extra`` Telegram message id (``panel:ai_details:<msg_id>``)
    it renders THAT AI response's facts from the ReplyResolver mapping;
    otherwise it renders the latest ``AIExecutionRecord``. Every value
    comes from the record/mapping — never from the persisted config — so
    a failed or engine-level execution can never display another
    request's identity or usage.
    """
    from backend.ai.engine.telemetry import (
        format_latency_exact,
        format_time_of,
        format_tokens_exact,
        remaining_context,
        telemetry,
    )

    msg_id = _parse_msg_id(extra)
    if msg_id is not None:
        from backend.ai.context.reply_resolver import get_resolver
        # Message ids are chat-scoped: resolve with the panel's chat so the
        # same id in a different chat can never show another chat's facts.
        panel_chat_id = int(getattr(event, "chat_id", 0) or 0) if event is not None else 0
        resolved = get_resolver().resolve(msg_id, chat_id=panel_chat_id)
        if resolved is not None:
            return _render_per_message_details(resolved)

    record = telemetry.last()

    if record is None:
        lines = ["**AI · Details**\n", "_No AI requests yet._"]
    else:
        if record.token_source == "unavailable":
            tokens = "Unavailable"
        elif record.input_tokens == 0 and record.output_tokens == 0:
            tokens = "Unavailable"
        else:
            est = " ≈" if record.token_source == "estimated" else ""
            tokens = (
                f"{format_tokens_exact(record.input_tokens)} in · "
                f"{format_tokens_exact(record.output_tokens)} out{est}"
            )
        limit = record.max_context
        if limit <= 0:
            limit = await _resolve_context_limit(record.provider, record.model)
        if record.context_tokens > 0:
            context = format_tokens_exact(record.context_tokens)
            if limit > 0:
                left = remaining_context(record.context_tokens, limit)
                context += (
                    f" / {format_tokens_exact(limit)}"
                    + (f" · {format_tokens_exact(left)} left" if left is not None else "")
                )
            else:
                context += " · limit unknown"
        else:
            context = "Unavailable"
        status = "Ready" if record.status == "success" else f"Failed — {record.error_reason}"
        # The deterministic fast path runs no model at all — show that
        # honestly instead of leaking internal names.
        model_value = record.model if record.model and record.model != "deterministic" else "—"
        rows = [
            ("Model", model_value),
            ("Provider", _provider_display(record.provider)),
            ("Status", status),
            ("Context", context),
            ("Tokens", tokens),
            ("Latency", format_latency_exact(record.latency)),
            ("Retries", str(record.retry_count)),
            ("Backup", "Used" if record.fallback_used else "—"),
            ("Tools", str(record.tool_call_count)),
            ("When", format_time_of(record.timestamp)),
        ]
        width = max(len(label) for label, _ in rows)
        body = "\n".join(f"{label.ljust(width)}  {value}" for label, value in rows)
        lines = ["**AI · Details**\n", f"```\n{body}\n```"]

    builder = InlinePanelBuilder()
    builder.add_buttons((sym.label(sym.ICON_STATS, "Usage"), "panel:ai_usage"), (sym.label(sym.ICON_HEALTH, "Health"), "panel:ai_health"))
    _nav_buttons(builder)
    return "AI · Details", "\n".join(lines), builder.build()


async def _ai_details_inline_builder(event, extra: str) -> list:
    result = await _ai_details_panel_handler(event, extra)
    if result is None:
        return [render("AI · Details", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_usage_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    """Compact usage summary over a selectable window.

    Session view from RAM telemetry; a persisted (Supabase) line is
    appended when saved usage exists for the same window. Persisted reads
    are additive only — empty or failed reads leave the panel unchanged.
    """
    from backend.ai.engine.telemetry import format_tokens, telemetry

    range_key = (extra or "").strip() or "today"
    if range_key not in dict(_USAGE_RANGES):
        range_key = "today"
    if range_key == "7d":
        summary = telemetry.summary(hours=24 * 7)
    elif range_key == "30d":
        summary = telemetry.summary(hours=24 * 30)
    else:
        summary = telemetry.summary(since_midnight_utc=True)
    label = dict(_USAGE_RANGES)[range_key]

    lines = ["**AI · Usage**\n", f"**{label}**", ""]
    if summary["requests"] == 0:
        lines.append("_No AI requests in this period._")
    else:
        lines.append(
            f"{summary['requests']} requests · {format_tokens(summary['total_tokens'])} tokens"
        )
        lines.append("")
        lines.append(
            f"{format_tokens(summary['input_tokens'])} in · "
            f"{format_tokens(summary['output_tokens'])} out"
        )
        lines.append("")
        issues = []
        if summary["failed"]:
            issues.append(f"{summary['failed']} failed")
        if summary["fallbacks"]:
            issues.append(f"{summary['fallbacks']} fallbacks")
        lines.append(" · ".join(issues) if issues else "No failures")

    persisted = await _read_persisted_usage(range_key)
    if persisted.requests:
        lines.append("")
        lines.append(_persisted_usage_line(persisted))

    builder = InlinePanelBuilder()
    builder.add_buttons(*[
        (f"{sym.OP_SAVE + ' ' if key == range_key else ''}{lbl}", f"panel:ai_usage:{key}")
        for key, lbl in _USAGE_RANGES
    ])
    _nav_buttons(builder)
    return "AI · Usage", "\n".join(lines), builder.build()


def _persisted_usage_line(summary) -> str:
    """One compact persisted-usage line with honest token-source labels."""
    from backend.ai.engine.telemetry import format_tokens

    ts = summary.token_source
    head = f"Saved · {summary.requests} requests"
    if not summary.total_tokens:
        if "unavailable" in summary.sources:
            return f"{head} · tokens unavailable"
        return f"{head} · 0 tokens"
    tokens = f"{format_tokens(ts.total)} tokens"
    if ts.actual and not ts.estimated and not ts.unavailable:
        return f"{head} · {tokens} · actual"
    detail = []
    if ts.actual:
        detail.append(f"{format_tokens(ts.actual)} actual")
    if ts.estimated:
        detail.append(f"{format_tokens(ts.estimated)} ≈")
    if ts.unavailable:
        detail.append(f"{format_tokens(ts.unavailable)} unavailable")
    if not detail:
        return f"{head} · {tokens}"
    return f"{head} · {tokens} · " + " + ".join(detail)


async def _read_persisted_usage(range_key: str):
    """Windowed persisted-usage summary; safe default on any failure."""
    from datetime import datetime, timedelta, timezone

    from backend.ai.database import usage_reader

    owner_id = await _get_owner_id()
    now = datetime.now(timezone.utc)
    if range_key == "7d":
        since = now - timedelta(days=7)
    elif range_key == "30d":
        since = now - timedelta(days=30)
    else:
        since = now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        return await usage_reader.summary(owner_id, since=since)
    except Exception:  # noqa: BLE001
        from backend.ai.database.usage_reader import UsageSummary
        return UsageSummary()


async def _ai_usage_inline_builder(event, extra: str) -> list:
    result = await _ai_usage_panel_handler(event, extra)
    if result is None:
        return [render("AI · Usage", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


def _format_cooldown(seconds: float) -> str:
    """Human cooldown, rounded UP so the wait is never understated:
    45 → "45s", 150 → "3m"."""
    from math import ceil

    total = max(1, ceil(float(seconds or 0)))
    if total >= 60:
        return f"{ceil(total / 60)}m"
    return f"{total}s"


def _get_provider_recovery(engine, provider: str) -> dict:
    """Read-only recovery info for the active provider; {} on any failure.

    Uses the manager's ``reset_state`` accessor (which never fabricates
    quota/reset times). Non-dict results — e.g. test stubs — are ignored
    so the panel never misbehaves on unknown engine shapes.
    """
    if engine is None or not provider or provider in ("—", ""):
        return {}
    try:
        mgr = engine.provider_manager
        result = mgr.reset_state(provider)
        return result if isinstance(result, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


async def _ai_health_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    """Answer one question: is my AI working correctly right now?

    Three honest states with a one-line cause when something is wrong —
    diagnostics stay behind Details, never here. When the active provider
    is actually cooling down, a compact recovery line states the proven
    reason and remaining time; no reset time is ever invented.
    """
    from backend.ai.engine.telemetry import compact_telemetry_line, telemetry

    owner_id = await _get_owner_id()
    config = await _get_saved_config(owner_id)
    engine = _get_engine()
    engine_info = _get_engine_info()
    record = telemetry.last()
    configured = bool(config.get("provider") or engine_info["provider"] not in ("", "—"))

    if engine is None or not configured:
        overall = "OFFLINE"
    elif engine_info["connected"]:
        overall = "HEALTHY"
    else:
        overall = "DEGRADED"
    cause = ""
    if overall == "OFFLINE":
        cause = "No provider configured" if not configured else "AI engine unavailable"
    elif overall == "DEGRADED":
        if record is not None and record.status == "failed" and engine_info["connected"]:
            cause = f"Last request failed — {record.error_reason}"
        else:
            cause = "Provider unreachable"
    if overall == "HEALTHY" and record is not None and record.status == "failed":
        overall = "DEGRADED"
        cause = f"Last request failed — {record.error_reason}"

    headline = {
        "HEALTHY": "AI is healthy",
        "DEGRADED": "AI is degraded",
        "OFFLINE": "AI is offline",
    }[overall]
    lines = [f"**{headline}**"]
    if configured:
        provider_name, model_name = _effective_pair(engine_info, config)
        lines.append(f"{model_name or '—'} · {_provider_display(provider_name)}")
    if cause:
        lines.append(cause)
    lines.append("")

    try:
        available = [p for p in await _discover() if p.status == "available"]
        fallback_state = "Available" if len(available) > 1 else "Single provider"
    except Exception:
        fallback_state = "—"

    if record is not None and record.status == "success":
        lines.append(f"Last response · {compact_telemetry_line(record)}")
    elif record is not None:
        lines.append(f"Last request failed — {record.error_reason}")
    else:
        lines.append("No requests yet")
    lines.append(f"Backup · {fallback_state}")

    active_provider = engine_info.get("provider") or config.get("provider", "")
    recovery = _get_provider_recovery(engine, active_provider)
    remaining = float(recovery.get("cooldown_remaining_s", 0) or 0) or \
        float(recovery.get("quarantine_remaining_s", 0) or 0)
    if not recovery.get("available", True) and remaining > 0:
        label = "Rate limited" if recovery.get("reason") == "rate_limited" else "Recovering"
        lines.append(f"{label} · retry in ~{_format_cooldown(remaining)}")

    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh"), "action:ai_health_refresh")
    _nav_buttons(builder)
    return "AI · Health", "\n".join(lines), builder.build()


async def _ai_health_inline_builder(event, extra: str) -> list:
    result = await _ai_health_panel_handler(event, extra)
    if result is None:
        return [render("AI · Health", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_health_refresh_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    return await _ai_health_panel_handler(event, extra)


async def _ai_toggle_telemetry_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Flip the compact per-request chat telemetry preference and re-render."""
    from backend.ai.engine.telemetry import telemetry

    owner_id = await _get_owner_id()
    telemetry.set_telemetry_pref(owner_id, not telemetry.get_telemetry_pref(owner_id))
    return await _ai_settings_panel_handler(event, extra)


async def _ai_toggle_show_question_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Flip the "show my message in replies" presentation preference.

    Presentation-only and DURABLE: stored on the owner's ``ai_config`` row via
    the existing config-store mechanism, so it survives restarts. Only the
    chat rendering reads it. The re-rendered panel reflects what the
    authoritative config now actually says — when the durable write failed
    the panel shows the failure notice instead of silently displaying the
    old state as if the toggle had succeeded.
    """
    from backend.ai import config_store

    owner_id = await _get_owner_id()
    current = bool((await config_store.get_config(owner_id)).get("show_question", False))
    persisted = await config_store.update_setting(owner_id, "show_question", not current)
    if persisted:
        # The activation handler caches the ai_config snapshot it read for the
        # trigger words; drop it so the next message renders the value the
        # owner just chose instead of the one cached up to _CACHE_TTL ago.
        from backend.bot.handlers.ai_unified import invalidate_config_cache
        invalidate_config_cache()
    result = await _ai_settings_panel_handler(event, extra)
    if not persisted and result is not None:
        title, body, buttons = result
        result = (title, f"{sym.STATE_FAILED} Couldn't save — the panel shows the saved state. Try again.\n\n" + body, buttons)
    return result


async def _ai_diagnostics_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    engine = _get_engine()
    lines = [f"**{sym.ICON_ORGANIZE} AI Diagnostics**\n"]
    if engine is None:
        lines.append(f"{sym.STATE_FAILED} Engine not available")
    else:
        try:
            health = engine.engine_health()
            lines.append(f"**Engine:** {health}")
            snap = engine.metrics_snapshot()
            lines.append(f"**Executions:** {snap.get('total_executions', 0)}")
            lines.append(f"**Avg Latency:** {snap.get('average_latency', 0):.3f}s")
            lines.append(f"**Providers:** {', '.join(engine.provider_manager.list_providers())}")
        except Exception as exc:
            lines.append(f"Error: {exc}")
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh"), "action:ai_diagnostics_refresh")
    _nav_buttons(builder)
    return sym.label(sym.ICON_ORGANIZE, "Diagnostics"), "\n".join(lines), builder.build()


async def _ai_diagnostics_inline_builder(event, extra: str) -> list:
    result = await _ai_diagnostics_panel_handler(event, extra)
    if result is None:
        return [render("Diagnostics", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_select_provider_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    provider_name = extra.strip()
    owner_id = await _get_owner_id()
    logger.info("[AI_TRACE] select_provider START provider_name='%s' owner_id=%s", provider_name, owner_id)
    from backend.ai.discovery import get_provider_info
    info = get_provider_info(provider_name)
    if not info:
        logger.warning("[AI_TRACE] select_provider UNKNOWN provider '%s'", provider_name)
        return "Provider", f"{sym.STATE_FAILED} Unknown provider.", []
    config = await _get_saved_config(owner_id)
    config["provider"] = provider_name
    config["model"] = info["default_model"]
    config["is_configured"] = True
    await _save_config(owner_id, config)
    logger.info("[AI_TRACE] select_provider SAVED provider='%s' model='%s'", provider_name, config["model"])
    _apply_runtime_selection(provider_name, config["model"])
    from backend.ai.model_discovery import fetch_models, get_api_key_for_provider, get_base_url_for_provider
    api_key = get_api_key_for_provider(provider_name)
    base_url = get_base_url_for_provider(provider_name)
    models = await fetch_models(provider_name, api_key, base_url)
    if models:
        first = models[0]
        config["model"] = first.id
        await _save_config(owner_id, config)
        _apply_runtime_selection(provider_name, first.id)
        logger.info("[AI_TRACE] select_provider MODEL_UPDATED model='%s'", first.id)
    logger.info("[AI_TRACE] select_provider → entering model panel")
    return await _ai_model_panel_handler(event, "")


async def _ai_select_model_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    model_id = extra.strip()
    owner_id = await _get_owner_id()
    logger.info("[AI_TRACE] select_model START model_id='%s' owner_id=%s", model_id, owner_id)
    config = await _get_saved_config(owner_id)
    config["model"] = model_id
    await _save_config(owner_id, config)
    _apply_runtime_selection(config.get("provider", ""), model_id)
    logger.info("[AI_TRACE] select_model SAVED provider='%s' model='%s'", config.get("provider", ""), model_id)
    return await _ai_main_panel_handler(event, "")


async def _ai_model_pick_idx_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Select a model from the two-column grid via a stable list position.

    Callback payload: ``<page>:<ordered-index>:<id-hash>``. The hash is
    verified against the freshly-resolved ordered list; on any mismatch
    (cache refreshed between render and tap) the panel re-renders instead
    of selecting the wrong model.
    """
    owner_id = await _get_owner_id()
    config = await _get_saved_config(owner_id)
    provider_name = config.get("provider", "")
    try:
        page_str, idx_str, received_hash = (extra.split(":") + [""])[:3]
        page = max(0, int(page_str))
        idx = int(idx_str)
    except ValueError:
        return await _ai_model_panel_handler(event, "")

    from backend.ai.model_discovery import (
        fetch_models,
        get_api_key_for_provider,
        get_base_url_for_provider,
        order_models_for_selector,
    )
    models = await fetch_models(
        provider_name,
        get_api_key_for_provider(provider_name),
        get_base_url_for_provider(provider_name),
    )
    ordered = order_models_for_selector(models)
    if not 0 <= idx < len(ordered):
        return await _ai_model_panel_handler(event, f"page:{page}")
    candidate = ordered[idx]
    if received_hash and _model_callback_hash(candidate.id) != received_hash:
        logger.info(
            "[AI_TRACE] pick_idx stale (idx=%d hash=%s) — re-rendering", idx, received_hash
        )
        return await _ai_model_panel_handler(event, f"page:{page}")

    config["model"] = candidate.id
    await _save_config(owner_id, config)
    _apply_runtime_selection(provider_name, candidate.id)
    logger.info(
        "[AI_TRACE] pick_idx SAVED provider='%s' model='%s'", provider_name, candidate.id
    )
    return await _ai_main_panel_handler(event, "")


async def _ai_pick_model_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Pick a tested-usable model — provider and model are selected TOGETHER.

    Callback data: ``ai_pick_model:<provider>:<model>``. Selecting a model
    this way also selects its provider automatically, persists both, and
    applies them to the runtime in one authoritative call — eliminating
    provider/model mismatches.
    """
    provider_name, _, model_id = extra.partition(":")
    provider_name = provider_name.strip()
    model_id = model_id.strip()
    owner_id = await _get_owner_id()
    logger.info("[AI_TRACE] pick_model START provider='%s' model='%s' owner_id=%s", provider_name, model_id, owner_id)
    if not provider_name or not model_id:
        return f"{sym.MEDIA_VOICE} AI", f"{sym.STATE_FAILED} Invalid model selection.", []
    from backend.ai.discovery import get_provider_info
    if not get_provider_info(provider_name):
        return f"{sym.MEDIA_VOICE} AI", f"{sym.STATE_FAILED} Unknown provider '{provider_name}'.", []

    config = await _get_saved_config(owner_id)
    config["provider"] = provider_name
    config["model"] = model_id
    config["is_configured"] = True
    await _save_config(owner_id, config)
    _apply_runtime_selection(provider_name, model_id)
    logger.info("[AI_TRACE] pick_model SAVED + APPLIED provider='%s' model='%s'", provider_name, model_id)

    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_NEXT, "Start Chat"), "action:ai_start_chat")
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh All Models"), "action:ai_test_refresh")
    builder.add_row("Overview", "panel:ai")
    _nav_buttons(builder)
    return (
        f"{sym.MEDIA_VOICE} AI",
        f"**Model selected**\n\nProvider: **{provider_name}**\nModel: `{model_id}`\n\n"
        f"This pair is saved and applied to the runtime. Start chat to use it.",
        builder.build(),
    )


async def _ai_refresh_providers_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    from backend.ai.discovery import discover_providers
    await discover_providers(force_refresh=True)
    return await _ai_provider_panel_handler(event, "")


async def _ai_refresh_models_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    owner_id = await _get_owner_id()
    config = await _get_saved_config(owner_id)
    provider_name = config.get("provider", "")
    if provider_name:
        from backend.ai.model_discovery import fetch_models, get_api_key_for_provider, get_base_url_for_provider
        api_key = get_api_key_for_provider(provider_name)
        base_url = get_base_url_for_provider(provider_name)
        await fetch_models(provider_name, api_key, base_url, force_refresh=True)
    return await _ai_model_panel_handler(event, "")


async def _ai_diagnostics_refresh_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    return await _ai_diagnostics_panel_handler(event, "")


async def _ai_start_chat_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    owner_id = await _get_owner_id()
    config = await _get_saved_config(owner_id)
    provider = config.get("provider", "")
    model = config.get("model", "")
    trigger_en = config.get("trigger_en", "") or ""
    trigger_fa = config.get("trigger_fa", "") or ""
    if not provider:
        return f"{sym.MEDIA_VOICE} AI", "! No provider configured.\n\nTap **Provider** to select one.", [
            [InlinePanelBuilder().add_row(sym.label(sym.ICON_PROVIDER, "Select Provider"), "panel:ai_provider").build()[0][0]],
            [InlinePanelBuilder().add_row(sym.label(sym.OP_BACK, "Back"), "panel:ai").build()[0][0]],
        ]
    if not model:
        return f"{sym.MEDIA_VOICE} AI", "! No model selected.\n\nTap **Model** to select one.", [
            [InlinePanelBuilder().add_row(sym.label(sym.ICON_MODEL, "Select Model"), "panel:ai_model").build()[0][0]],
            [InlinePanelBuilder().add_row(sym.label(sym.OP_BACK, "Back"), "panel:ai").build()[0][0]],
        ]
    if not trigger_en and not trigger_fa:
        return "AI", (
            "! No wake word set yet.\n\n"
            "Set one in Settings — you need it to start chatting."
        ), [
            [InlinePanelBuilder().add_row("Set wake word", "panel:ai_settings").build()[0][0]],
            [InlinePanelBuilder().add_row(sym.label(sym.OP_BACK, "Back"), "panel:ai").build()[0][0]],
        ]
    trigger_display = []
    if trigger_en:
        trigger_display.append(f"English: `{trigger_en}`")
    if trigger_fa:
        trigger_display.append(f"Persian: `{trigger_fa}`")
    triggers = "\n".join(trigger_display)
    return "AI", (
        f"**Ready to chat**\n\n"
        f"Model: {model}\n"
        f"Wake words:\n{triggers}\n\n"
        f"Start a message with a wake word.\n"
        f"Example: `{trigger_en or trigger_fa} Hello, how are you?`"
    ), []


# Test Modules status marks — plain Unicode symbols only (no colorful
# emoji) so the diagnostics view stays monochrome and compact.
_TEST_STATUS_ICONS: dict[str, str] = {
    "AVAILABLE": sym.OP_SAVE,
    "NOT_CONFIGURED": "·",
    # A catalog model with no stored result (cached reconciliation only): an
    # untested mark, never a failure mark.
    "NOT_TESTED": "·",
    # A target the run never reached: pending mark, never a failure mark, so
    # an unattempted model is not shown as a broken one.
    "NOT_ATTEMPTED": "…",
    "AUTH_ERROR": sym.STATE_FAILED,
    "RATE_LIMITED": sym.STATE_FAILED,
    "TIMEOUT": "…",
    "PROVIDER_ERROR": sym.STATE_FAILED,
    "INVALID_MODEL": sym.STATE_FAILED,
    "BLOCKED": sym.STATE_FAILED,
    "INSUFFICIENT_CREDITS": sym.STATE_FAILED,
    "UNKNOWN_ERROR": sym.STATE_FAILED,
    "ERROR": sym.STATE_FAILED,
}

# Most recent Test Models payload — powers the compact message and the
# one-tap "All Results" diagnostic view without re-running the tests.
_last_test_payload: dict = {}


def _short_model_name(model_id: str) -> str:
    """Compact model name for tight glass layouts."""
    if not model_id:
        return "?"
    return model_id.split("/")[-1]


# Test Modules grid geometry. The previous results view showed at most 12
# usable-model buttons in one view (a hard ``[:12]`` slice, no paging), so
# 12 is the normal single-view capacity. Keeping the panel at 6 rows and
# widening — 2 columns × 6 rows = 12 normally, 3 columns × 6 rows = 18 once
# the usable set no longer fits — means a larger result set earns a third
# column instead of a taller panel, and pagination only appears when even
# that does not fit.
_TEST_GRID_2COL_MAX = 12
_TEST_GRID_ROWS_PER_PAGE = 6

# Historical (removed-model) diagnostics are a bounded appendix; the current
# catalog is paged in full by the All Results view.
_TEST_HISTORICAL_LIMIT = 20


def _test_grid_columns(usable_count: int) -> int:
    """2 columns for a normal usable set, 3 once it exceeds a 2-column page."""
    return 3 if usable_count > _TEST_GRID_2COL_MAX else 2


def _test_grid_page_size(columns: int) -> int:
    """Buttons per page: a constant 6 rows, widening with the columns."""
    return columns * _TEST_GRID_ROWS_PER_PAGE


def _runtime_pair() -> tuple[str, str]:
    """Authoritative runtime (provider, model) — the ProviderManager pair.

    This is the same state the AI request path uses. It never falls back to
    the persisted config: a "current" display must show the pair the
    runtime would actually use, or nothing. Returns ``("", "")`` when the
    runtime reports no pair (so callers can render an honest unavailable
    state instead of inventing one).
    """
    info = _get_engine_info()
    provider = str(info.get("provider") or "").strip()
    model = str(info.get("model") or "").strip()
    if provider in ("", "—"):
        provider = ""
    if model in ("", "—"):
        model = ""
    return provider, model


def _current_model_line(provider: str, model: str) -> str:
    """Compact 'Current: <provider> · <model>' line (Unicode only)."""
    if not provider:
        return "Current: unavailable"
    return f"Current: {_provider_display(provider)} · {model or 'unavailable'}"


def _runtime_pair_line() -> str:
    """'Current: …' line resolved from the authoritative runtime state."""
    provider, model = _runtime_pair()
    return _current_model_line(provider, model)


def _usable_results(results: list[dict]) -> list[dict]:
    """AVAILABLE results in the deterministic Test Modules display order.

    Provider grouping first, then fastest first. Shared by the renderer and
    the pager so both always agree on the exact same ordered list.
    """
    usable = [r for r in results if r.get("status") == "AVAILABLE"]
    return sorted(
        usable,
        key=lambda x: (
            x.get("provider", ""),
            x.get("latency_s") if x.get("latency_s") is not None else 999,
        ),
    )


def _status_label(status: str, cached: bool) -> str:
    """A cached status is labelled as such — never as a fresh live test."""
    return f"{status} (CACHED)" if cached else status


def _snapshot_line(payload: dict) -> str:
    """One honest provenance line: cached, saved, partial or unsaved."""
    from backend.ai.test_snapshot import format_timestamp

    if payload.get("cached"):
        stamp = format_timestamp(payload.get("snapshot_last_completed_at"))
        state = "complete" if payload.get("snapshot_complete") else "partial"
        line = (
            f"_Cached snapshot · last full test {stamp} · "
            f"{payload.get('result_count', 0)} results · "
            f"catalog {payload.get('catalog_count', 0)} · {state}_"
        )
        if payload.get("refresh_running"):
            line += f"\n_{sym.MEDIA_UNKNOWN} Refresh in progress — these are the last saved results._"
        return line
    if payload.get("snapshot_saved"):
        stamp = format_timestamp(payload.get("snapshot_last_completed_at"))
        return f"_{sym.OP_SAVE} Saved as the persistent snapshot · {stamp}_"
    if payload.get("snapshot_skipped_partial"):
        return (
            f"_{sym.STATE_WARNING} Partial run — the previous saved snapshot is unchanged._"
        )
    if payload.get("snapshot_saved") is False:
        return (
            f"_{sym.STATE_WARNING} Results were not saved (storage write failed) — "
            f"they exist only in this panel._"
        )
    return ""


#: Title composed by the panel callback around the results body. The panel
#: message may be a PHOTO or VIDEO (Appearance preview), so this exact
#: composition is what Telegram accepts or rejects as a media caption.
_TEST_RESULTS_TITLE = "Test Modules"


def _results_body_fits_caption(body: str) -> bool:
    """Whether the composed results view fits a Telegram media caption.

    Reuses the ONE caption capability helper (``caption_for`` via
    ``fits_as_caption``) instead of defining a second limit here.
    """
    from backend.services import appearance_service

    return appearance_service.fits_as_caption(_TEST_RESULTS_TITLE, body)


def _render_test_results(
    results_payload: dict,
    page: int = 0,
    current: tuple[str, str] | None = None,
) -> tuple[str, list]:
    """Canonical Test Modules results view (body + buttons).

    Single render path shared by the batch action result and the streaming
    completion view — the two entry points can never drift apart.

    The body is a BOUNDED summary (result counts, the CURRENT runtime pair
    from the authoritative ProviderManager state, snapshot provenance and the
    usable-model total); model names live in their buttons, never in the body.
    The panel message can be a PHOTO or VIDEO, so the body is guaranteed to
    compose with the title into a valid Telegram media caption; a pathological
    identifier set falls back to the same summary without the optional hint.

    Buttons are an ADAPTIVE usable-model grid: two columns for a normal
    usable set, three once it exceeds one full two-column page. The active
    runtime model keeps its normal position and is marked in place (``◉``)
    rather than duplicated, and paging exposes every usable model exactly
    once.
    """
    results = results_payload.get("results", [])
    summary = results_payload.get("summary", {})

    def s(key: str, default: int = 0) -> int:
        return summary.get(key, default)

    active_provider, active_model = current if current is not None else _runtime_pair()

    counts = (
        f"_{sym.OP_SAVE} {s('available')} · {sym.STATE_FAILED} {s('failed')} · "
        f"{sym.STATE_FAILED} rate {s('rate_limited')} · · not configured {s('not_configured')} · "
        f"{sym.STATE_FAILED} invalid {s('invalid')} · {sym.STATE_FAILED} no credits "
        f"{s('insufficient_credits')}_"
    )
    lines = ["**Model Tests**\n", counts, ""]
    lines.append(_current_model_line(active_provider, active_model))
    lines.append("")

    snapshot_line = _snapshot_line(results_payload)
    if snapshot_line:
        lines.append(snapshot_line)
        lines.append("")

    # Bounded summary: only the CURRENT pair may name a model here. Every
    # usable model is listed exactly once by the paginated buttons, so no
    # content grows with the discovered-model count.
    usable_sorted = _usable_results(results)
    if usable_sorted:
        lines.append(f"**{sym.OP_SAVE} Usable Models: {len(usable_sorted)}**")
        lines.append("")
        lines.append(f"_{sym.BULLET} Every usable model is on the buttons below._")
    else:
        lines.append("_No usable chat models right now._")

    body = "\n".join(lines).rstrip()
    if not _results_body_fits_caption(body):
        # Unreachable with realistic identifiers; still bounded, never truncated.
        usable_total = (
            f"**{sym.OP_SAVE} Usable Models: {len(usable_sorted)}**"
            if usable_sorted else "_No usable chat models right now._"
        )
        body = "\n".join(
            [
                "**Model Tests**",
                "",
                counts,
                "",
                _current_model_line(active_provider, active_model),
                "",
                usable_total,
            ]
        ).rstrip()

    # Buttons: usable models select provider+model together in a grid whose
    # column count follows the usable set size; everything else is
    # navigation/diagnostics. All existing actions preserved. Pagination
    # only appears when the usable set spans more than one page, and every
    # usable model is reachable exactly once across the pages.
    columns = _test_grid_columns(len(usable_sorted))
    page_size = _test_grid_page_size(columns)
    total_pages = max(1, (len(usable_sorted) + page_size - 1) // page_size)
    try:
        page = max(0, min(int(page or 0), total_pages - 1))
    except (TypeError, ValueError):
        page = 0
    start = page * page_size
    page_models = usable_sorted[start:start + page_size]

    builder = InlinePanelBuilder()
    for i in range(0, len(page_models), columns):
        row: list[tuple[str, str]] = []
        for r in page_models[i:i + columns]:
            provider = r.get("provider", "?")
            is_active = bool(active_model) and provider == active_provider and r.get("model") == active_model
            mark = sym.MEDIA_VOICE if is_active else sym.OP_SAVE
            label = f"{mark} {r.get('display_name', provider)} — {_short_model_name(r.get('model', '?'))}"
            if r.get("is_free"):
                label += " ·free"
            if r.get("cached"):
                label += " ·cached"
            latency = r.get("latency_s")
            if latency is not None:
                label += f" ({latency}s)"
            row.append((label[:64], f"action:ai_pick_model:{provider}:{r['model']}"))
        builder.add_buttons(*row)
    if total_pages > 1:
        nav: list[tuple[str, str]] = []
        if page > 0:
            nav.append((sym.label(sym.OP_PREV, "Prev"), f"action:ai_test_page:{page - 1}"))
        nav.append((f"{page + 1}/{total_pages}", "panel:_nav:noop"))
        if page < total_pages - 1:
            nav.append((sym.label(sym.OP_NEXT, "Next"), f"action:ai_test_page:{page + 1}"))
        builder.add_buttons(*nav)
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh All Models"), "action:ai_test_refresh")
    builder.add_row(sym.label(sym.CONTENT_STATIC, "Saved Results"), "action:ai_test_models")
    builder.add_row("Model Maintenance", "panel:ai_model_maintenance")
    if results:
        builder.add_row("⌕ All Results", "action:ai_test_details")
    builder.add_row(sym.label(sym.CONTENT_STATIC, "Pick Model"), "panel:ai_model")
    builder.add_row("Overview", "panel:ai")
    _nav_buttons(builder)
    return body, builder.build()


_test_running = False


def _test_running_view() -> tuple[str, str, list]:
    """One run at a time: a tap during a run never starts a second pass."""
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_HOME, "Home"), "panel:_nav:home")
    return (
        "Test Modules",
        f"◌ Already running — this panel will update when done.\n\n{_runtime_pair_line()}",
        builder.build(),
    )


async def _launch_test_run(event) -> tuple[str, str, list]:
    """Start the existing complete diagnostic without blocking the panel.

    The run executes in a guarded background task against the SAME isolated
    tester the web dashboard uses (never conversation history, active config,
    or the DB). The panel is edited by the throttled progress renderer — at
    most one progress edit per segment window — and the final view reuses
    the canonical results renderer below, so both paths stay identical.
    The single-flight Model Maintenance model_testing claim also blocks an
    overlapping automatic/manual maintenance run.
    """
    global _test_running
    from backend.bot.handlers import ai_test_progress
    from backend.ai import model_maintenance

    service = model_maintenance.get_service()
    if not service.try_claim("model_testing"):
        return _test_running_view()
    owner_id = await _get_owner_id()
    _test_running = True

    async def _run_claimed():
        try:
            await ai_test_progress.run_streaming_test(owner_id, event, claimed=True)
        finally:
            # Usually already released by run_streaming_test; this also covers
            # a mocked/early-return runner so the single-flight never leaks.
            service.release("model_testing")

    try:
        guarded_create_task(_run_claimed(), name="ai_test_models:run")
    except Exception:
        service.release("model_testing")
        _test_running = False
        raise
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_HOME, "Home"), "panel:_nav:home")
    builder.add_row("Overview", "panel:ai")
    return (
        "Test Modules",
        f"… Starting the model test run\n\n{_runtime_pair_line()}\n\n"
        f"_This panel will update with progress and results — no spam._",
        builder.build(),
    )


def _snapshot_problem_view(state: str, detail: str) -> tuple[str, str, list]:
    """A storage problem never becomes a full diagnostic by itself."""
    from backend.ai import test_snapshot

    if state == test_snapshot.STATE_UNAVAILABLE:
        headline = f"{sym.STATE_WARNING} Saved results are unavailable right now."
        note = (
            "_The snapshot store could not be read — this is not the same as "
            "having no saved results._"
        )
    elif state == test_snapshot.STATE_UNSUPPORTED:
        headline = f"{sym.STATE_WARNING} Saved results use an unsupported format."
        note = f"_{detail or 'schema version not supported'}_"
    else:
        headline = f"{sym.STATE_WARNING} Saved results could not be read."
        note = f"_{detail or 'the stored snapshot is malformed'}_"

    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh All Models"), "action:ai_test_refresh")
    builder.add_row("Overview", "panel:ai")
    _nav_buttons(builder)
    body = (
        "**Test Modules**\n\n"
        f"{headline}\n\n"
        f"{note}\n\n"
        f"{_runtime_pair_line()}\n\n"
        "_Refresh All Models tests every eligible model again and replaces the saved snapshot._"
    )
    return "Test Modules", body, builder.build()


async def _ai_test_models_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Open Test Modules — the persisted snapshot, never a fresh live run.

    Only a visit with NO saved results performs the initial complete
    diagnostic. A refresh is always the explicit, separate action below, so
    opening this panel or paging through its results can never re-test models.
    """
    global _last_test_payload
    from backend.ai import test_snapshot

    from backend.ai import model_maintenance

    if _test_running or model_maintenance.get_service().is_running():
        return _test_running_view()

    # The in-memory payload is the authoritative cache for this process: a
    # completed run already replaced it, so reopening the panel (or paging)
    # must not poll the durable snapshot again. Only a cold process reads it.
    cached = _last_test_payload or {}
    if cached.get("results"):
        body, buttons = _render_test_results(cached)
        return "Test Modules", body, buttons

    loaded = await test_snapshot.load_snapshot()
    snapshot = loaded.snapshot or {}
    if loaded.ok and snapshot.get("results"):
        _last_test_payload = test_snapshot.snapshot_to_payload(snapshot)
        body, buttons = _render_test_results(_last_test_payload)
        return "Test Modules", body, buttons
    if loaded.missing or loaded.ok:
        # No saved result to show: the first visit runs the initial full test
        # exactly as it always did, and persists what it finds.
        return await _launch_test_run(event)
    return _snapshot_problem_view(loaded.state, loaded.detail)


async def _ai_test_refresh_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """The ONLY path that spends provider calls: a complete explicit refresh."""
    from backend.ai import model_maintenance

    if _test_running or model_maintenance.get_service().is_running():
        return _test_running_view()
    return await _launch_test_run(event)


async def _test_modules_page_dispatch(event, extra: str, chat_id: int):
    """Forward to the Test Modules grid pager handler defined below.

    The name lookup is deferred to call time so the pager implementation
    keeps its place beside the results renderer it pages.
    """
    return await _ai_test_page_action(event, extra, chat_id)


# Wired at import: the helper registry keys actions by id, so this is
# idempotent and the pager can never be missing while the Test Modules
# results grid that renders its page buttons is on screen.
if get_action("ai_test_page") is None:
    register_action("ai_test_page", _test_modules_page_dispatch)


def _diag_text(value, limit: int = 160) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _failure_diagnostic_lines(r: dict) -> list[str]:
    """'Why it failed' lines for one model in the All Results view.

    Renders only facts the result actually carries — HTTP status, the
    provider's own code/status, the failure origin, the exact operation and
    endpoint, retry-after, and one bounded sanitized message. Missing
    metadata renders nothing (no empty placeholders), and a code/type equal
    to the HTTP status is not repeated.
    """
    lines: list[str] = []
    http_status = r.get("http_status")
    provider_code = r.get("provider_code")
    provider_type = r.get("provider_error_type")
    origin = r.get("failure_origin")

    facts: list[str] = []
    if http_status:
        facts.append(f"HTTP {http_status}")
    if provider_code and str(provider_code) != str(http_status):
        facts.append(f"code {provider_code}")
    if provider_type and str(provider_type) != str(http_status):
        facts.append(str(provider_type))
    if origin:
        facts.append(str(origin))
    if facts:
        lines.append("      " + " · ".join(facts))

    target = r.get("endpoint") or r.get("operation")
    if target:
        version = r.get("api_version")
        suffix = f" ({version})" if version else ""
        lines.append(f"      _{_diag_text(target, 120)}{suffix}_")

    if r.get("retry_after"):
        lines.append(f"      _retry-after: {r['retry_after']}s_")

    reasons = r.get("provider_error_reasons") or []
    if reasons:
        joined = ", ".join(str(reason) for reason in reasons)
        lines.append(f"      _reason: {_diag_text(joined, 120)}_")

    message = r.get("provider_error_message") or r.get("error")
    if message:
        lines.append(f"      _{_diag_text(message)}_")
    return lines


# Telegram rejects any single message text longer than 4096 characters. The
# All Results view is built from the LAST run's COMPLETE result list — every
# model of every provider, each failing model with up to six diagnostic lines —
# and a run has no per-provider cap, so one body is routinely far longer than a
# message. Rendering it as one body made the edit fail with "Message is too
# long"; the click had already been acknowledged, so the tap ended with no
# change on screen, which is exactly the dead "All Results" button. The view
# therefore pages itself under this budget: complete diagnostics, every field
# preserved, and never a message the API rejects.
_TEST_DETAILS_BODY_BUDGET = 3500


def _test_detail_blocks(results: list[dict]) -> list[str]:
    """One diagnostic block per model, provider-grouped, deterministic.

    A block carries its provider header whenever the provider changes, so a
    page can never split an entry or lose a model's provider attribution.
    """
    blocks: list[str] = []
    current_provider = None
    for r in sorted(results, key=lambda x: (x.get("provider", ""), x.get("model", ""))):
        provider = r.get("provider", "?")
        lines: list[str] = []
        if provider != current_provider:
            current_provider = provider
            lines.append(f"**{r.get('display_name', provider)}**")
        status = r.get("status", "UNKNOWN_ERROR")
        icon = _TEST_STATUS_ICONS.get(status, "×")
        model = str(r.get("model", "?"))[:80]
        line = f"  {icon} `{model}` — {_status_label(status, bool(r.get('cached')))}"
        latency = r.get("latency_s")
        if latency is not None:
            line += f" · {latency}s"
        lines.append(line)
        if status != "AVAILABLE":
            lines.extend(_failure_diagnostic_lines(r))
        blocks.append("\n".join(lines))
    return blocks


def _detail_pages(
    blocks: list[str], budget: int = _TEST_DETAILS_BODY_BUDGET,
) -> list[list[str]]:
    """Greedily pack diagnostic blocks into pages that fit one message."""
    pages: list[list[str]] = []
    page: list[str] = []
    size = 0
    for block in blocks:
        cost = len(block) + 2
        if page and size + cost > budget:
            pages.append(page)
            page, size = [], 0
        page.append(block)
        size += cost
    if page:
        pages.append(page)
    return pages or [[]]


async def _ai_test_details_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Show the full per-model diagnostics from the last Test Models run.

    Keeps the main model-selection message compact while preserving the full
    failure evidence one tap away: HTTP status, the provider's own code and
    status, the attributed failure origin, the exact operation/endpoint, a
    bounded sanitized provider message and retry-after. Uses the cached
    payload — never re-runs the tests. ``extra`` is the page index: the body
    pages itself so a complete run's diagnostics always fit one Telegram
    message and the tap always produces a visible edit.
    """
    results = (_last_test_payload or {}).get("results", [])
    historical = (_last_test_payload or {}).get("historical_results", []) or []
    if not results and not historical:
        builder = InlinePanelBuilder()
        builder.add_row("Run Tests", "action:ai_test_models")
        _nav_buttons(builder)
        return "Test Modules", "**All Results**\n\n_◌ No results yet. Tap **Run Tests** first._", builder.build()

    pages = _detail_pages(_test_detail_blocks(results))
    try:
        page = max(0, int((extra or "0").strip()))
    except ValueError:
        page = 0
    page = min(page, len(pages) - 1)

    lines = ["**All Results**\n"]
    lines.extend(pages[page])
    if len(pages) > 1:
        lines.append(f"_Page {page + 1}/{len(pages)} · full diagnostics, nothing omitted_")

    if historical:
        lines.append(f"**Historical (not in the latest catalog): {len(historical)}**")
        for r in historical[:_TEST_HISTORICAL_LIMIT]:
            status = r.get("status", "UNKNOWN_ERROR")
            icon = _TEST_STATUS_ICONS.get(status, "×")
            lines.append(
                f"  {icon} `{r.get('model', '?')}` — "
                f"{_status_label(status, bool(r.get('cached')))} · historical"
            )
        if len(historical) > _TEST_HISTORICAL_LIMIT:
            lines.append(f"_…and {len(historical) - _TEST_HISTORICAL_LIMIT} more historical results_")
        lines.append("")

    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh All Models"), "action:ai_test_refresh")
    builder.add_row(sym.label(sym.CONTENT_STATIC, "Saved Results"), "action:ai_test_models")
    if len(pages) > 1:
        nav: list[tuple[str, str]] = []
        if page > 0:
            nav.append((sym.label(sym.OP_PREV, "Prev"), f"action:ai_test_details:{page - 1}"))
        nav.append((f"{page + 1}/{len(pages)}", "panel:_nav:noop"))
        if page < len(pages) - 1:
            nav.append((sym.label(sym.OP_NEXT, "Next"), f"action:ai_test_details:{page + 1}"))
        builder.add_buttons(*nav)
    builder.add_row(sym.label(sym.CONTENT_STATIC, "Pick Model"), "panel:ai_model")
    _nav_buttons(builder)
    return "Test Modules", "\n".join(lines).rstrip(), builder.build()


async def _ai_test_page_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Render a different page of the cached Test Modules usable-model grid.

    Pure presentation over the LAST run's payload — it never re-runs the
    tests and never mutates the cached results, so paging cannot change
    which models are displayed as usable or which pairs are eligible for
    production fallback.
    """
    try:
        page = max(0, int((extra or "0").strip()))
    except ValueError:
        page = 0

    payload = _last_test_payload or {}
    if not payload.get("results"):
        builder = InlinePanelBuilder()
        builder.add_row("Run Tests", "action:ai_test_models")
        _nav_buttons(builder)
        return "Test Modules", "**All Results**\n\n_◌ No results yet. Tap **Run Tests** first._", builder.build()

    body, buttons = _render_test_results(payload, page=page)
    return "Test Modules", body, buttons


def _maint_result_lines(job: str, result: dict | None, limit: int = 12) -> list[str]:
    """Compact, bounded maintenance result lines for the Glass panels."""
    from backend.ai import model_maintenance as mm

    if not isinstance(result, dict) or not result:
        return ["_Never run_"]
    if result.get("error"):
        return [f"{sym.STATE_FAILED} Failed · {result.get('error')}"]
    if result.get("skipped"):
        return [f"{sym.STATE_PAUSED} Skipped · {result.get('skipped')}"]
    if job == "combined" and isinstance(result.get("steps"), dict):
        lines = ["Workflow · Provider Update → Model Refresh → Model Testing → Pool update"]
        for step in ("provider_update", "model_refresh", "model_testing"):
            step_result = result["steps"].get(step) or {}
            lines.append(f"**{mm.JOB_LABELS[step]}**")
            lines.extend(_maint_result_lines(step, step_result, limit=6))
        lines.append(f"Recovery · {result.get('recovery_status', 'unknown')}")
        return lines[:limit]

    lines: list[str] = []
    if job == "provider_update":
        summary = result.get("summary") or {}
        lines.append(
            f"Providers {summary.get('providers_checked', 0)} · available {summary.get('available', 0)} · "
            f"invalid {summary.get('invalid', 0)} · skipped {summary.get('skipped', 0)}"
        )
        recovered = result.get("recovered") or []
        if recovered:
            lines.append("Recovered · " + ", ".join(str(x) for x in recovered[:5]))
        for entry in (result.get("providers") or [])[:6]:
            text = f"{entry.get('provider')}: {entry.get('status')}"
            if entry.get("validated"):
                text += " (validated)"
            if entry.get("recovered"):
                text += " · recovered"
            if entry.get("reason"):
                text += f" · {entry.get('reason')}"
            lines.append("  " + text)
    elif job == "model_refresh":
        summary = result.get("summary") or {}
        lines.append(
            f"Discovered {summary.get('discovered', 0)} · added {summary.get('added', 0)} · "
            f"removed {summary.get('removed', 0)} · returned {summary.get('returned', 0)} · "
            f"metadata changed {summary.get('metadata_changed', 0)}"
        )
        lines.append(
            f"Providers failed {summary.get('providers_failed', 0)} · "
            f"skipped {summary.get('providers_skipped', 0)}"
        )
        for key, label in (
            ("added", "Added"), ("removed", "Removed"),
            ("returned", "Returned"), ("metadata_changed", "Metadata changed"),
        ):
            values = result.get(key) or []
            if values:
                shown = ", ".join(str(item)[:42] for item in values[:4])
                lines.append(f"{label} · {shown}" + (" …" if len(values) > 4 else ""))
        for entry in (result.get("partial_failures") or [])[:4]:
            lines.append(
                f"  Partial · {entry.get('provider')}: "
                f"{entry.get('reason') or entry.get('status') or 'failed'}"
            )
    elif job == "model_testing":
        lines.append(
            f"Discovered {result.get('discovered', 0)} · tested {result.get('tested', 0)} · "
            f"passed {result.get('passed', 0)} · failed {result.get('failed', 0)} · "
            f"skipped {result.get('skipped', 0)}"
        )
        lines.append(
            f"Rate limited {result.get('rate_limited', 0)} · invalid {result.get('invalid', 0)} · "
            f"auth {result.get('auth_error', 0)} · no credits {result.get('insufficient_credits', 0)}"
        )
        lines.append(f"Recovery · {result.get('recovery_status', 'unknown')}")
        if result.get("partial"):
            if result.get("snapshot_saved") is False and "snapshot_saved" in result:
                lines.append(f"{sym.STATE_WARNING} Partial run — saved snapshot unchanged")
            else:
                lines.append(f"{sym.STATE_WARNING} Partial run")
        elif result.get("snapshot_saved"):
            lines.append(f"{sym.OP_SAVE} Snapshot saved")
        recovered = result.get("recovered") or []
        if recovered:
            lines.append(
                "Recovered · " + ", ".join(
                    f"{item.get('provider')}/{item.get('model')}" for item in recovered[:3]
                )
            )
        for entry in (result.get("partial_failures") or [])[:4]:
            reasons = ", ".join(str(x) for x in (entry.get("reasons") or [])) or "failed"
            lines.append(f"  Partial · {entry.get('provider')}: {reasons}")
    else:
        summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
        if summary:
            lines.append(" · ".join(f"{k} {v}" for k, v in list(summary.items())[:6]))
        else:
            lines.append("Completed.")
    waiting = result.get("waiting_for_cooldown") or []
    waiting_count = result.get("waiting_for_cooldown_count")
    if not isinstance(waiting_count, int) or isinstance(waiting_count, bool):
        waiting_count = len(waiting)
    if waiting_count:
        lines.append(f"Waiting for cooldown · {waiting_count}")
    return lines[:limit]


async def _ai_model_maintenance_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    from backend.ai import model_maintenance as mm

    service = mm.get_service()
    await service.ensure_loaded()
    state = service.snapshot()
    lines = [
        "**Model Maintenance**",
        "",
        "**Manual actions**",
        "Test Models · Refresh Models · Update Providers · Refresh Providers and Test Models",
        "Run any action below now.",
        "",
        "**Automatic schedules**",
    ]
    for job in mm.JOB_IDS:
        job_state = state["jobs"][job]
        schedule = job_state.get("schedule") or {}
        tz = schedule.get("timezone")
        enabled = bool(job_state.get("enabled"))
        lines.append(f"**{mm.JOB_LABELS[job]}** · {'On' if enabled else 'Off'}")
        lines.append(f"  {mm.format_schedule(schedule)}")
        lines.append(
            f"  Next · {mm.format_time(job_state.get('next_execution_at'), tz) if enabled else '—'} · "
            f"Last · {mm.format_time(job_state.get('last_execution_at'), tz)}"
        )
        result_lines = _maint_result_lines(job, job_state.get("last_result"), limit=2)
        if result_lines:
            lines.append("  " + result_lines[0])
    lines.extend(["", "**Provider discovery**"])
    provider_result = (state["jobs"]["provider_update"].get("last_result") or {})
    entries = provider_result.get("providers") if isinstance(provider_result, dict) else None
    if entries:
        for entry in entries[:8]:
            text = f"  {entry.get('provider')}: {entry.get('status')}"
            if entry.get("validated"):
                text += " (validated)"
            if entry.get("recovered"):
                text += " · recovered"
            if entry.get("reason"):
                text += f" · {entry.get('reason')}"
            lines.append(text)
    elif state.get("providers"):
        for name, info in sorted(state["providers"].items())[:8]:
            text = f"  {name}: {info.get('status', 'unknown')}"
            if info.get("validated"):
                text += " (validated)"
            if info.get("recovered"):
                text += " · recovered"
            lines.append(text)
    else:
        lines.append("_No provider update recorded yet._")
    lines.extend(["", "**Waiting for cooldown**"])
    waiting = service.waiting_snapshot()
    if waiting:
        tz_default = mm.default_timezone()
        for item in waiting[:5]:
            lines.append(
                f"  {item.get('provider')} · {item.get('model')} · "
                f"{mm.format_time(item.get('until'), tz_default)} · {item.get('reason')}"
            )
        if len(waiting) > 5:
            lines.append(f"  _…and {len(waiting) - 5} more_")
    else:
        lines.append("_None_")
    last_combined = state["jobs"]["combined"].get("last_result") or {}
    last_test = state["jobs"]["model_testing"].get("last_result") or {}
    test_view = last_combined if isinstance(last_combined, dict) and last_combined.get("steps") else last_test
    if isinstance(test_view, dict) and test_view.get("steps"):
        test_view = (test_view.get("steps") or {}).get("model_testing") or {}
    recovery_status = (test_view or {}).get("recovery_status")
    if recovery_status:
        lines.append(f"\nRecovery status · {recovery_status}")
    failures = (test_view or {}).get("partial_failures") or []
    refresh_failures = (state["jobs"]["model_refresh"].get("last_result") or {}).get("partial_failures") or []
    failed_names = []
    for entry in list(failures) + list(refresh_failures):
        name = entry.get("provider") or entry.get("reason")
        if name and str(name) not in failed_names:
            failed_names.append(str(name))
    if failed_names:
        lines.append("Partial failures · " + ", ".join(failed_names[:5]))
    if state.get("running_job"):
        lines.append(f"\nRunning · {state['running_job']}")

    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_REFRESH, "Test Models"), "action:ai_test_refresh")
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh Models"), "action:ai_maint_run:model_refresh")
    builder.add_row(sym.label(sym.OP_REFRESH, "Update Providers"), "action:ai_maint_run:provider_update")
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh Providers and Test Models"), "action:ai_maint_combined")
    for job in mm.JOB_IDS:
        job_state = state["jobs"][job]
        mark = sym.STATE_ACTIVE if job_state.get("enabled") else sym.STATE_PAUSED
        builder.add_row(f"{mark} {mm.JOB_LABELS[job]}", f"panel:ai_maint_job:{job}")
    _nav_buttons(builder)
    return "Model Maintenance", "\n".join(lines).rstrip(), builder.build()


async def _ai_model_maintenance_inline_builder(event, extra: str) -> list:
    result = await _ai_model_maintenance_panel_handler(event, extra)
    if result is None:
        return [render("Model Maintenance", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_maint_job_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    from backend.ai import model_maintenance as mm

    job = (extra or "").strip()
    if job not in mm.JOB_IDS:
        return await _ai_model_maintenance_panel_handler(event, "")
    service = mm.get_service()
    await service.ensure_loaded()
    state = service.snapshot()
    job_state = state["jobs"][job]
    schedule = job_state.get("schedule") or {}
    tz = schedule.get("timezone")
    enabled = bool(job_state.get("enabled"))
    lines = [
        f"**{mm.JOB_LABELS[job]}**",
        "",
        f"Status · {'On' if enabled else 'Off'}",
        f"Schedule · {mm.format_schedule(schedule)}",
        f"Timezone · {tz}",
        f"Next · {mm.format_time(job_state.get('next_execution_at'), tz) if enabled else '—'}",
        f"Last execution · {mm.format_time(job_state.get('last_execution_at'), tz)}",
        "",
        "**Last result**",
    ]
    lines.extend(_maint_result_lines(job, job_state.get("last_result"), limit=14))
    waiting = service.waiting_snapshot()
    if waiting:
        lines.extend(["", "**Waiting for cooldown**"])
        for item in waiting[:4]:
            lines.append(
                f"  {item.get('provider')} · {item.get('model')} · "
                f"{mm.format_time(item.get('until'), mm.default_timezone())} · {item.get('reason')}"
            )
    if state.get("running_job"):
        lines.append(f"\nRunning · {state['running_job']}")
    selected_days = set(schedule.get("weekdays") or []) if schedule.get("kind") == "weekly" else set()
    builder = InlinePanelBuilder()
    builder.add_row(
        sym.label(sym.OP_PAUSE if enabled else sym.OP_RESUME, f"Turn {'off' if enabled else 'on'}"),
        f"action:ai_maint_toggle:{job}",
    )
    builder.add_row(sym.label(sym.OP_REFRESH, "Run now"), f"action:ai_maint_run:{job}")
    builder.add_buttons(
        (sym.label(sym.SCHEDULE_INTERVAL, "Every N minutes"), f"action:ai_maint_mode:{job}:minutes"),
        (sym.label(sym.SCHEDULE_INTERVAL, "Every N hours"), f"action:ai_maint_mode:{job}:hours"),
    )
    builder.add_buttons(
        (sym.label(sym.SCHEDULE_DAILY, "Daily at time"), f"action:ai_maint_mode:{job}:daily"),
        (sym.label(sym.SCHEDULE_WEEKLY, "Weekly on weekdays"), f"action:ai_maint_mode:{job}:weekly"),
    )
    builder.add_buttons(
        ("Set minutes…", f"input:ai_maint:{job}_minutes"),
        ("Set hours…", f"input:ai_maint:{job}_hours"),
    )
    builder.add_buttons(
        ("Set daily time…", f"input:ai_maint:{job}_daily_time"),
        ("Set weekly time…", f"input:ai_maint:{job}_weekly_time"),
    )
    day_labels = []
    for day in range(7):
        mark = sym.SELECT_MARKED if day in selected_days else sym.SELECT_EMPTY
        day_labels.append((f"{mark} {mm.WEEKDAYS[day]}", f"action:ai_maint_weekday:{job}:{day}"))
    builder.add_buttons(*day_labels[:4])
    builder.add_buttons(*day_labels[4:])
    builder.add_row(sym.label(sym.OP_BACK, "Back"), "panel:ai_model_maintenance")
    _nav_buttons(builder)
    return mm.JOB_LABELS[job], "\n".join(lines).rstrip(), builder.build()


async def _ai_maint_job_inline_builder(event, extra: str) -> list:
    result = await _ai_maint_job_panel_handler(event, extra)
    if result is None:
        return [render("Model Maintenance", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


def _maint_notice(result: dict) -> str:
    if not isinstance(result, dict):
        return "Completed."
    if result.get("error"):
        return f"{sym.STATE_FAILED} {result.get('error')}"
    if result.get("partial"):
        notice = f"{sym.STATE_WARNING} Completed with partial failures."
    else:
        notice = f"{sym.OP_SAVE} Completed."
    if result.get("persisted") is False:
        notice += f" {sym.STATE_WARNING} Settings could not be saved."
    return notice


async def _run_maint_background(job: str) -> None:
    from backend.ai import model_maintenance as mm

    service = mm.get_service()
    try:
        await service.run_manual(job, preclaimed=True)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — background task never crashes loop
        logger.warning("Model maintenance background job failed (%s): %s", job, type(exc).__name__)
    finally:
        if service.is_running(job):
            service.release(job)


def _maint_with_notice(panel, notice: str):
    title, body, buttons = panel
    return title, (f"{notice}\n\n{body}" if notice else body), buttons


async def _ai_maint_run_action(event, extra: str, chat_id: int):
    from backend.ai import model_maintenance as mm

    service = mm.get_service()
    job = (extra or "").split(":", 1)[0].strip()
    if job not in mm.JOB_IDS:
        return await _ai_model_maintenance_panel_handler(event, "")
    await service.ensure_loaded()
    if job in ("provider_update", "model_refresh"):
        if service.is_running():
            notice = f"{sym.MEDIA_UNKNOWN} Already running — wait for the current run."
        else:
            result = await service.run_manual(job)
            notice = _maint_notice(result)
        panel = await _ai_maint_job_panel_handler(event, job)
        return _maint_with_notice(panel, notice)
    if not service.try_claim(job):
        panel = await _ai_maint_job_panel_handler(event, job)
        return _maint_with_notice(panel, f"{sym.MEDIA_UNKNOWN} Already running — wait for the current run.")
    guarded_create_task(_run_maint_background(job), name=f"ai_maint:{job}")
    panel = await _ai_maint_job_panel_handler(event, job)
    return _maint_with_notice(panel, "… Started — reopen this panel to see the result.")


async def _ai_maint_combined_action(event, extra: str, chat_id: int):
    from backend.ai import model_maintenance as mm

    service = mm.get_service()
    await service.ensure_loaded()
    if not service.try_claim("combined"):
        panel = await _ai_model_maintenance_panel_handler(event, "")
        return _maint_with_notice(panel, f"{sym.MEDIA_UNKNOWN} Already running — wait for the current run.")
    guarded_create_task(_run_maint_background("combined"), name="ai_maint:combined")
    panel = await _ai_model_maintenance_panel_handler(event, "")
    return _maint_with_notice(
        panel,
        "… Started Refresh Providers and Test Models — reopen this panel to see the result.",
    )


async def _ai_maint_toggle_action(event, extra: str, chat_id: int):
    from backend.ai import model_maintenance as mm

    job = (extra or "").strip()
    ok, message = await mm.get_service().toggle_job(job)
    panel = await _ai_maint_job_panel_handler(event, job)
    mark = sym.OP_SAVE if ok else sym.STATE_FAILED
    return _maint_with_notice(panel, f"{mark} {message}")


async def _ai_maint_mode_action(event, extra: str, chat_id: int):
    from backend.ai import model_maintenance as mm

    job, _, mode = (extra or "").partition(":")
    ok, message = await mm.get_service().set_mode(job.strip(), mode.strip())
    panel = await _ai_maint_job_panel_handler(event, job.strip())
    mark = sym.OP_SAVE if ok else sym.STATE_FAILED
    return _maint_with_notice(panel, f"{mark} {message}")


async def _ai_maint_weekday_action(event, extra: str, chat_id: int):
    from backend.ai import model_maintenance as mm

    job, _, day = (extra or "").partition(":")
    ok, message = await mm.get_service().set_weekday(job.strip(), day.strip())
    panel = await _ai_maint_job_panel_handler(event, job.strip())
    mark = sym.OP_SAVE if ok else sym.STATE_FAILED
    return _maint_with_notice(panel, f"{mark} {message}")


def _make_maint_input_handler(job: str, field: str):
    async def _handler(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
        from backend.ai import model_maintenance as mm

        service = mm.get_service()
        value = (text or "").strip()
        if field == "minutes":
            ok, message = await service.set_interval(job, "minutes", value)
        elif field == "hours":
            ok, message = await service.set_interval(job, "hours", value)
        elif field == "daily_time":
            ok, message = await service.set_clock(job, "daily", value)
        elif field == "weekly_time":
            ok, message = await service.set_clock(job, "weekly", value)
        else:
            ok, message = False, "Unknown schedule field."
        result = f"{sym.OP_SAVE} {message}" if ok else f"{sym.STATE_FAILED} {message}"

        async def _restore_panel(event, _extra):
            return await _ai_maint_job_panel_handler(event, job)

        await _finish_input(
            result, _restore_panel, chat_id, msg_id, inline_chat_id, inline_msg_id,
        )
    return _handler


async def _finish_input(
    notice: str,
    restore_panel,
    chat_id: int,
    msg_id: int,
    inline_chat_id: int,
    inline_msg_id: int,
) -> None:
    """Close an input flow with ONE edit: confirmation + refreshed panel.

    The reply that carried the value is deleted as before; the panel
    message is never replaced by a bare "✓" that strands the user —
    it becomes the updated panel with the notice on top.
    """
    from backend.helper.client import get_client
    from backend.helper.inline_engine import _self_client
    from backend.helper.panel_render import render_edit

    helper = get_client()
    if helper and inline_chat_id and inline_msg_id:
        text, buttons = notice, []
        try:
            _title, body, raw_buttons = await restore_panel(None, "")
            text, buttons = render_edit("", f"{notice}\n\n{body}", raw_buttons)
        except Exception:
            pass
        try:
            await helper.edit_message(inline_chat_id, inline_msg_id, text, buttons=buttons)
        except Exception:
            try:
                await helper.edit_message(inline_chat_id, inline_msg_id, notice)
            except Exception:
                pass
    if _self_client:
        try:
            await _self_client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


async def _ai_temperature_input(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    owner_id = await _get_owner_id()
    try:
        val = float(text.strip())
    except ValueError:
        result = "× Enter a number like 0.7"
    else:
        if 0.0 <= val <= 2.0:
            from backend.ai.config_store import update_setting
            await update_setting(owner_id, "temperature", val)
            result = f"{sym.OP_SAVE} Creativity set to {val}"
        else:
            result = f"{sym.STATE_FAILED} Creativity must be 0.0–2.0"
    await _finish_input(
        result, _ai_settings_adv_panel_handler,
        chat_id, msg_id, inline_chat_id, inline_msg_id,
    )


async def _ai_max_tokens_input(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    owner_id = await _get_owner_id()
    try:
        val = int(text.strip())
    except ValueError:
        result = f"{sym.STATE_FAILED} Enter a number like 4096"
    else:
        if val > 0:
            from backend.ai.config_store import update_setting
            await update_setting(owner_id, "max_tokens", val)
            result = f"{sym.OP_SAVE} Response length set to {val:,} tokens"
        else:
            result = f"{sym.STATE_FAILED} Must be positive."
    await _finish_input(
        result, _ai_settings_adv_panel_handler,
        chat_id, msg_id, inline_chat_id, inline_msg_id,
    )


async def _ai_history_budget_input(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    owner_id = await _get_owner_id()
    try:
        val = int(text.strip())
    except ValueError:
        result = f"{sym.STATE_FAILED} Enter a number like 4000"
    else:
        if val > 0:
            from backend.ai.config_store import update_setting
            await update_setting(owner_id, "history_budget", val)
            result = f"{sym.OP_SAVE} Memory set to {val:,} tokens"
        else:
            result = f"{sym.STATE_FAILED} Must be positive."
    await _finish_input(
        result, _ai_settings_adv_panel_handler,
        chat_id, msg_id, inline_chat_id, inline_msg_id,
    )


async def _ai_trigger_en_input(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    text_stripped = text.strip()
    if text_stripped.lower() == "clear":
        from backend.ai.config_store import update_setting
        await update_setting(await _get_owner_id(), "trigger_en", "")
        result = f"{sym.OP_SAVE} English wake word cleared."
    elif " " in text_stripped:
        result = f"{sym.STATE_FAILED} Wake word must be a single word."
    else:
        config = await _get_saved_config(await _get_owner_id())
        existing_fa = config.get("trigger_fa", "") or ""
        if text_stripped and existing_fa and text_stripped.lower() == existing_fa.lower():
            result = f"{sym.STATE_FAILED} English wake word must differ from the Persian one."
        else:
            from backend.ai.config_store import update_setting
            await update_setting(await _get_owner_id(), "trigger_en", text_stripped)
            result = (
                f"{sym.OP_SAVE} English wake word set to `{text_stripped}`"
                if text_stripped else f"{sym.OP_SAVE} English wake word cleared."
            )
    await _finish_input(
        result, _ai_settings_panel_handler,
        chat_id, msg_id, inline_chat_id, inline_msg_id,
    )


async def _ai_trigger_fa_input(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    text_stripped = text.strip()
    if text_stripped.lower() == "clear":
        from backend.ai.config_store import update_setting
        await update_setting(await _get_owner_id(), "trigger_fa", "")
        result = f"{sym.OP_SAVE} Persian wake word cleared."
    elif " " in text_stripped:
        result = f"{sym.STATE_FAILED} Wake word must be a single word."
    else:
        config = await _get_saved_config(await _get_owner_id())
        existing_en = config.get("trigger_en", "") or ""
        if text_stripped and existing_en and text_stripped.lower() == existing_en.lower():
            result = f"{sym.STATE_FAILED} Persian wake word must differ from the English one."
        else:
            from backend.ai.config_store import update_setting
            await update_setting(await _get_owner_id(), "trigger_fa", text_stripped)
            result = (
                f"{sym.OP_SAVE} Persian wake word set to `{text_stripped}`"
                if text_stripped else f"{sym.OP_SAVE} Persian wake word cleared."
            )
    await _finish_input(
        result, _ai_settings_panel_handler,
        chat_id, msg_id, inline_chat_id, inline_msg_id,
    )


async def _ai_system_prompt_input(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    owner_id = await _get_owner_id()
    from backend.ai.config_store import update_setting
    stripped = text.strip()
    if stripped.lower() == "reset":
        await update_setting(owner_id, "system_prompt", "")
        result = f"{sym.OP_SAVE} Personality prompt reset to default."
    else:
        await update_setting(owner_id, "system_prompt", stripped)
        result = f"{sym.OP_SAVE} Personality prompt updated."
    await _finish_input(
        result, _ai_settings_adv_panel_handler,
        chat_id, msg_id, inline_chat_id, inline_msg_id,
    )


def register(client, owner_id: int) -> None:
    try:
        register_panel("ai", _ai_main_panel_handler, parent="menu", title=f"{sym.MEDIA_VOICE} AI")
        register_inline_builder("ai", _ai_main_inline_builder)
        register_panel("ai_provider", _ai_provider_panel_handler, parent="ai", title="◈ Provider")
        register_inline_builder("ai_provider", _ai_provider_inline_builder)
        register_panel("ai_web_search", _ai_web_search_panel_handler, parent="ai_provider", title="⌕ Web Search")
        register_inline_builder("ai_web_search", _ai_web_search_inline_builder)
        register_panel("ai_model", _ai_model_panel_handler, parent="ai", title="◇ Model")
        register_inline_builder("ai_model", _ai_model_inline_builder)
        register_panel("ai_wizard", _ai_wizard_panel_handler, parent="ai", title="Setup")
        register_inline_builder("ai_wizard", _ai_wizard_inline_builder)
        register_panel("ai_settings", _ai_settings_panel_handler, parent="ai", title="Settings")
        register_inline_builder("ai_settings", _ai_settings_inline_builder)
        register_panel("ai_settings_adv", _ai_settings_adv_panel_handler, parent="ai_settings", title="Advanced")
        register_inline_builder("ai_settings_adv", _ai_settings_adv_inline_builder)
        register_panel("ai_model_fallback", _ai_model_fallback_panel_handler, parent="ai_settings", title="Model Fallback")
        register_inline_builder("ai_model_fallback", _ai_model_fallback_inline_builder)
        register_panel("ai_usage", _ai_usage_panel_handler, parent="ai", title="Usage")
        register_inline_builder("ai_usage", _ai_usage_inline_builder)
        register_panel("ai_health", _ai_health_panel_handler, parent="ai", title="Health")
        register_inline_builder("ai_health", _ai_health_inline_builder)
        register_panel("ai_details", _ai_details_panel_handler, parent="ai", title="Details")
        register_inline_builder("ai_details", _ai_details_inline_builder)
        register_panel("ai_diagnostics", _ai_diagnostics_panel_handler, parent="ai", title="⊞ Diagnostics")
        register_inline_builder("ai_diagnostics", _ai_diagnostics_inline_builder)
        register_panel("ai_model_maintenance", _ai_model_maintenance_panel_handler, parent="ai", title="Model Maintenance")
        register_inline_builder("ai_model_maintenance", _ai_model_maintenance_inline_builder)
        register_panel("ai_maint_job", _ai_maint_job_panel_handler, parent="ai_model_maintenance", title="Automatic Maintenance")
        register_inline_builder("ai_maint_job", _ai_maint_job_inline_builder)
        register_action("ai_select_provider", _ai_select_provider_action)
        register_action("ai_select_model", _ai_select_model_action)
        register_action("ai_model_pick_idx", _ai_model_pick_idx_action)
        register_action("ai_pick_model", _ai_pick_model_action)
        register_action("ai_refresh_providers", _ai_refresh_providers_action)
        register_action("ai_refresh_models", _ai_refresh_models_action)
        register_action("ai_start_chat", _ai_start_chat_action)
        register_action("ai_test_models", _ai_test_models_action)
        register_action("ai_test_refresh", _ai_test_refresh_action)
        register_action("ai_test_details", _ai_test_details_action)
        register_action("ai_diagnostics_refresh", _ai_diagnostics_refresh_action)
        register_action("ai_health_refresh", _ai_health_refresh_action)
        register_action("ai_toggle_telemetry", _ai_toggle_telemetry_action)
        register_action("ai_toggle_show_question", _ai_toggle_show_question_action)
        register_action("ai_content_language", _ai_content_language_action)
        register_action("ai_toggle_auto_fallback", _ai_toggle_auto_fallback_action)
        register_action("ai_maint_run", _ai_maint_run_action)
        register_action("ai_maint_combined", _ai_maint_combined_action)
        register_action("ai_maint_toggle", _ai_maint_toggle_action)
        register_action("ai_maint_mode", _ai_maint_mode_action)
        register_action("ai_maint_weekday", _ai_maint_weekday_action)
        from backend.ai import model_maintenance as _mm
        for _maint_job in _mm.JOB_IDS:
            _job_label = _mm.JOB_LABELS[_maint_job]
            register_input("ai_maint", f"{_maint_job}_minutes", {
                "handler": _make_maint_input_handler(_maint_job, "minutes"),
                "prompt": f"**{_job_label}**\n\nRun every N minutes.\nEnter a whole number from 1 to 1440.\n\n_Reply below._",
                "back": f"panel:ai_maint_job:{_maint_job}",
            })
            register_input("ai_maint", f"{_maint_job}_hours", {
                "handler": _make_maint_input_handler(_maint_job, "hours"),
                "prompt": f"**{_job_label}**\n\nRun every N hours.\nEnter a whole number from 1 to 168.\n\n_Reply below._",
                "back": f"panel:ai_maint_job:{_maint_job}",
            })
            register_input("ai_maint", f"{_maint_job}_daily_time", {
                "handler": _make_maint_input_handler(_maint_job, "daily_time"),
                "prompt": f"**{_job_label}**\n\nRun daily at HH:MM (24-hour time).\nExample: 03:00\n\n_Reply below._",
                "back": f"panel:ai_maint_job:{_maint_job}",
            })
            register_input("ai_maint", f"{_maint_job}_weekly_time", {
                "handler": _make_maint_input_handler(_maint_job, "weekly_time"),
                "prompt": f"**{_job_label}**\n\nRun weekly on the selected weekdays at HH:MM (24-hour time).\nExample: 04:30\n\n_Reply below._",
                "back": f"panel:ai_maint_job:{_maint_job}",
            })
        register_input("ai_settings", "trigger_en", {
            "handler": _ai_trigger_en_input,
            "prompt": "**English wake word**\n\nOne word, said before your message.\nSend 'clear' to remove.\n\n_Reply below._",
        })
        register_input("ai_settings", "trigger_fa", {
            "handler": _ai_trigger_fa_input,
            "prompt": "**Persian wake word**\n\nOne word, exact match.\nSend 'clear' to remove.\n\n_Reply below._",
        })
        register_input("ai_settings", "temperature", {
            "handler": _ai_temperature_input,
            "prompt": "**Creativity**\n\nEnter 0.0 – 2.0.\nLower = focused, higher = creative.\n\n_Reply below._",
        })
        register_input("ai_settings", "max_tokens", {
            "handler": _ai_max_tokens_input,
            "prompt": "**Response length**\n\nMaximum tokens per reply.\nEnter a positive number.\n\n_Reply below._",
        })
        register_input("ai_settings", "history_budget", {
            "handler": _ai_history_budget_input,
            "prompt": "**Conversation memory**\n\nHow many recent tokens to keep in mind.\nEnter a positive number.\n\n_Reply below._",
        })
        register_input("ai_settings", "system_prompt", {
            "handler": _ai_system_prompt_input,
            "prompt": "**Personality prompt**\n\nDescribe how the assistant should talk.\nSend 'reset' to go back to default.\n\n_Reply below._",
        })
        register_input("ai_fallback", "failure_threshold", {
            "handler": _ai_fallback_threshold_input,
            "prompt": "**Consecutive failures before quarantine**\n\nEnter a whole number from 1 to 20.\n\n_Reply below._",
            "back": "panel:ai_model_fallback",
        })
        register_input("ai_fallback", "quarantine_seconds", {
            "handler": _ai_fallback_quarantine_input,
            "prompt": "**Quarantine duration**\n\nEnter seconds from 1 to 86400 (for example 600 = 10 minutes).\n\n_Reply below._",
            "back": "panel:ai_model_fallback",
        })
        logger.info("AI panels registered OK (simplified UX)")
    except Exception as exc:
        logger.error("AI panel registration FAILED: %s", exc)
