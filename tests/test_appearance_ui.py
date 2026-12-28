"""Appearance personalization — navigation, text composition and the preview.

Source-backed: the eligible pages are exactly the main menu's own ``panel:*``
destinations plus the menu itself, and the canonical defaults below are the
handlers' real home-view text (asserted against them here).
"""
from __future__ import annotations

import asyncio

import pytest

from backend.bot.handlers import appearance, misc
from backend.helper import panels, symbols as sym
from backend.helper.panel_registry import get_panel_def
from backend.services import (
    appearance_service,
    panel_settings_repository,
    settings_service,
)

OWNER = 7770001
CHAT = -1001234567890
PANEL_MSG = 500


# ── fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch):
    settings_service._cache = dict(settings_service._DEFAULTS)
    settings_service._cache["appearance_page_overrides"] = {}
    settings_service._loaded = True
    for name in (
        "PUBLIC_BASE_URL",
        "RENDER_EXTERNAL_URL",
        "ARCHIVE_MEDIA_BUCKET",
    ):
        monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture
def persisted(monkeypatch):
    """A repository whose write succeeds and whose row survives a reload."""
    row: dict = {}

    def _update(field, value):
        row[field] = value
        return True

    monkeypatch.setattr(panel_settings_repository, "update_field", _update)
    monkeypatch.setattr(
        panel_settings_repository, "load", lambda: dict(row) if row else None
    )
    return row


def _buttons_of(row):
    return getattr(row, "buttons", row)


def _data(rows) -> list[str]:
    out: list[str] = []
    for row in rows:
        for button in _buttons_of(row):
            value = getattr(button, "data", None)
            out.append(value.decode() if isinstance(value, bytes) else str(value))
    return out


def _labels(rows) -> list[str]:
    out: list[str] = []
    for row in rows:
        for button in _buttons_of(row):
            out.append(getattr(button, "text", ""))
    return out


# ── navigation ──────────────────────────────────────────────────────────────

def test_main_menu_gains_exactly_one_category():
    data = _data(misc._build_menu_buttons())
    assert "panel:appearance" in data
    assert "panel:history" in data
    # The pre-existing categories plus Appearance and History & Intelligence.
    assert len(data) == 11
    for expected in (
        "panel:save",
        "panel:del",
        "panel:profile",
        "panel:db",
        "panel:general",
        "panel:settings",
        "panel:cipher",
        "panel:todo",
        "panel:ai",
    ):
        assert expected in data


def test_eligible_pages_are_the_actual_menu_destinations():
    menu_pages = {
        value[6:]
        for value in _data(misc._build_menu_buttons())
        if value.startswith("panel:")
    }
    assert menu_pages | {"menu"} == set(appearance_service.MAIN_PAGE_IDS)
    assert "appearance" in menu_pages


def test_appearance_sections_are_registered_sub_panels():
    class _NoListeners:
        def on(self, *args, **kwargs):  # pragma: no cover - asserted below
            raise AssertionError("Appearance must not register a listener")

    client = _NoListeners()
    appearance.register(client, OWNER)

    assert get_panel_def("appearance").parent_panel == "menu"
    assert get_panel_def("appearance").title == "Appearance"
    for panel_id in ("appearance_header", "appearance_pages", "appearance_video"):
        assert get_panel_def(panel_id).parent_panel == "appearance"
    assert get_panel_def("appearance_preview") is None
    assert get_panel_def("appearance_page").parent_panel == "appearance_pages"


def test_appearance_video_routes_are_registered_not_legacy_image_routes():
    from backend.web.app import app

    paths = {getattr(route, "path", "") for route in app.routes}
    appearance_paths = {str(path) for path in paths if str(path).startswith("/appearance/")}
    assert "/appearance/video/{version}/file.mp4" in appearance_paths
    assert "/appearance/video/{version}/thumb.jpg" in appearance_paths
    assert not any("image" in path or "preview" in path for path in appearance_paths)


def test_appearance_home_offers_text_sections_and_video_preview():
    title, body, buttons = asyncio.run(appearance._home(None, ""))
    data = _data(buttons)
    assert title == "Appearance"
    assert "panel:appearance_header" in data
    assert "panel:appearance_pages" in data
    assert "panel:appearance_video" in data
    assert "panel:appearance_preview" not in data
    assert "Header" in body and "Pages" in body
    assert "Preview video" in body
    assert "image" not in body.lower()


def test_appearance_labels_use_registry_symbols_only():
    glyphs = {spec.glyph for spec in sym.ALL_SYMBOLS.values()}
    views = [
        asyncio.run(appearance._home(None, "")),
        appearance._header_view(),
        appearance._pages_view(),
    ]
    for _title, _body, buttons in views:
        for label in _labels(buttons):
            assert label.split(" ")[0] in glyphs, label
            assert "\ufe0f" not in label
            assert not any(ord(ch) >= 0x1F000 for ch in label), label


# ── global header ───────────────────────────────────────────────────────────

def test_header_defaults_leave_panels_untouched():
    assert settings_service.appearance_header_title() == ""
    assert settings_service.appearance_header_body() == ""
    assert appearance_service.compose_text(
        "menu", "", "LifeOS", "Choose a category:"
    ) == ("LifeOS", "Choose a category:")


def test_header_title_and_body_are_independent(persisted):
    ok, _notice = appearance_service.set_header("title", "My LifeOS")
    assert ok is True
    # The header becomes the panel title; the page's own title is preserved
    # beneath it so the page stays identifiable (never duplicated).
    title, body = appearance_service.compose_text(
        "menu", "", "LifeOS", "Choose a category:"
    )
    assert title == "My LifeOS"
    assert body == "**LifeOS**\n\nChoose a category:"

    ok, _notice = appearance_service.set_header("body", "Shared header line.")
    assert ok is True
    title, body = appearance_service.compose_text(
        "menu", "", "LifeOS", "Choose a category:"
    )
    assert title == "My LifeOS"
    assert body.index("**LifeOS**") < body.index("Shared header line.")
    assert body.index("Shared header line.") < body.index("Choose a category:")


def test_header_values_reset_to_real_defaults(persisted):
    appearance_service.set_header("title", "Custom")
    appearance_service.set_header("body", "Custom description")

    ok, _ = appearance_service.reset_header("title")
    assert ok is True and settings_service.appearance_header_title() == ""
    assert settings_service.appearance_header_body() == "Custom description"

    ok, _ = appearance_service.reset_header("both")
    assert ok is True
    assert settings_service.appearance_header_body() == ""
    assert appearance_service.compose_text(
        "menu", "", "LifeOS", "Choose a category:"
    ) == ("LifeOS", "Choose a category:")


def test_header_rejects_empty_and_oversized_without_corruption(persisted):
    appearance_service.set_header("title", "Kept")

    ok, notice = appearance_service.set_header("title", "   ")
    assert ok is False and "empty" in notice
    assert settings_service.appearance_header_title() == "Kept"

    ok, notice = appearance_service.set_header(
        "title", "x" * (appearance_service.TITLE_LIMIT + 1)
    )
    assert ok is False and "Too long" in notice
    assert settings_service.appearance_header_title() == "Kept"

    ok, _ = appearance_service.set_header(
        "body", "y" * (appearance_service.BODY_LIMIT + 1)
    )
    assert ok is False
    assert settings_service.appearance_header_body() == ""


def test_header_title_is_single_line(persisted):
    appearance_service.set_header("title", "Line one\nLine   two")
    assert settings_service.appearance_header_title() == "Line one Line two"


# ── per-page text ───────────────────────────────────────────────────────────

def test_page_title_and_body_overrides_are_independent(persisted):
    default_title, default_body = appearance_service.PAGE_DEFAULTS["del"]

    ok, _ = appearance_service.set_page_text("del", "title", "Erase")
    assert ok is True
    composed = appearance_service.compose_text("del", "", default_title, default_body)
    assert composed == ("Erase", default_body)

    ok, _ = appearance_service.set_page_text("del", "body", "Pick how much to erase.")
    assert ok is True
    composed = appearance_service.compose_text("del", "", default_title, default_body)
    assert composed == ("Erase", "Pick how much to erase.")


def test_page_override_never_leaks_to_another_page(persisted):
    appearance_service.set_page_text("del", "title", "Erase")
    assert appearance_service.compose_text(
        "menu", "", "LifeOS", "Choose a category:"
    ) == ("LifeOS", "Choose a category:")
    assert appearance_service.compose_text(
        "save", "", "Save", appearance_service.default_body("save")
    ) == ("Save", appearance_service.default_body("save"))


def test_page_reset_restores_the_handler_default(persisted):
    appearance_service.set_page_text("profile", "title", "People")
    appearance_service.set_page_text("profile", "body", "Choose.")

    ok, _ = appearance_service.reset_page_text("profile", "title")
    assert ok is True
    state = appearance_service.page_state("profile")
    assert state["title"] == "Profile"
    assert state["body"] == "Choose."  # body override untouched

    ok, _ = appearance_service.reset_page_text("profile", "all")
    assert ok is True
    assert appearance_service.page_state("profile")["custom_body"] is False
    assert appearance_service.page_state("profile")["body"] == "Choose a section:"


def test_dynamic_body_keeps_live_content(persisted):
    appearance_service.set_page_text("settings", "body", "My own introduction.")
    live = "**Auto-close:** ON (120s)\n**Delete batch:** 100"
    title, body = appearance_service.compose_text("settings", "", "Settings", live)
    assert title == "Settings"
    assert body.startswith("My own introduction.")
    assert "Auto-close" in body and "Delete batch" in body


# ── composition-layer duplication ──────────────────────────────────────────

def _count(text: str, fragment: str) -> int:
    return text.count(fragment)


def test_identical_header_and_page_body_are_rendered_once(persisted):
    appearance_service.set_header("body", "One shared line.")
    appearance_service.set_page_text("menu", "body", "One shared line.")

    title, body = appearance_service.compose_text(
        "menu", "", "LifeOS", "Choose a category:"
    )
    assert title == "LifeOS"
    assert _count(body, "One shared line.") == 1
    assert body.startswith("One shared line.")


def test_identical_header_and_page_body_with_header_title_are_rendered_once(persisted):
    appearance_service.set_header("title", "My LifeOS")
    appearance_service.set_header("body", "One shared line.")
    appearance_service.set_page_text("menu", "body", "One shared line.")

    title, body = appearance_service.compose_text(
        "menu", "", "LifeOS", "Choose a category:"
    )
    assert title == "My LifeOS"
    assert _count(body, "One shared line.") == 1
    # The page remains identifiable beneath the header title, exactly once.
    assert _count(body, "**LifeOS**") == 1
    assert body.index("**LifeOS**") < body.index("One shared line.")


def test_identical_page_override_and_live_body_are_rendered_once(persisted):
    live = "**Auto-close:** ON (120s)\n**Delete batch:** 100"
    appearance_service.set_page_text("settings", "body", live)

    title, body = appearance_service.compose_text("settings", "", "Settings", live)
    assert title == "Settings"
    assert _count(body, "Auto-close") == 1
    assert _count(body, "Delete batch") == 1


def test_header_body_matching_page_override_keeps_live_content_once(persisted):
    appearance_service.set_header("body", "My own introduction.")
    appearance_service.set_page_text("settings", "body", "My own introduction.")
    live = "**Auto-close:** ON (120s)\n**Delete batch:** 100"

    title, body = appearance_service.compose_text("settings", "", "Settings", live)
    assert title == "Settings"
    assert _count(body, "My own introduction.") == 1
    assert "Auto-close" in body and "Delete batch" in body
    assert body.index("My own introduction.") < body.index("Auto-close")


def test_different_header_and_page_text_both_appear_once_in_order(persisted):
    appearance_service.set_header("body", "Shared header line.")
    appearance_service.set_page_text("menu", "body", "Home-specific line.")

    _title, body = appearance_service.compose_text(
        "menu", "", "LifeOS", "Choose a category:"
    )
    assert _count(body, "Shared header line.") == 1
    assert _count(body, "Home-specific line.") == 1
    assert "Choose a category:" not in body
    assert body.index("Shared header line.") < body.index("Home-specific line.")


def test_identical_text_on_two_pages_stays_isolated(persisted):
    appearance_service.set_page_text("menu", "body", "Same text.")
    appearance_service.set_page_text("del", "body", "Same text.")

    assert appearance_service.compose_text(
        "menu", "", "LifeOS", "Choose a category:"
    ) == ("LifeOS", "Same text.")
    assert appearance_service.compose_text(
        "del", "", "Delete", "Choose a deletion scope:"
    ) == ("Delete", "Same text.")
    assert appearance_service.compose_text(
        "save", "", "Save", appearance_service.default_body("save")
    ) == ("Save", appearance_service.default_body("save"))


def test_defaults_are_unchanged_for_every_eligible_page():
    for page_id in appearance_service.MAIN_PAGE_IDS:
        expected = (
            appearance_service.default_title(page_id),
            appearance_service.default_body(page_id),
        )
        assert appearance_service.compose_text(page_id, "", *expected) == expected


def test_repeated_rendering_does_not_accumulate_text(persisted):
    appearance_service.set_header("body", "One shared line.")
    appearance_service.set_page_text("menu", "body", "One shared line.")
    live = "Choose a category:"

    rendered = [
        appearance_service.compose_text("menu", "", "LifeOS", live)
        for _ in range(5)
    ]
    assert all(item == rendered[0] for item in rendered)
    assert _count(rendered[0][1], "One shared line.") == 1


def test_inline_and_callback_composition_agree(persisted):
    from backend.helper.panel_render import render

    appearance_service.set_header("body", "One shared line.")
    appearance_service.set_page_text("menu", "body", "One shared line.")

    built = asyncio.run(
        appearance_service.apply_to_inline_results(
            "menu", "", [render("LifeOS", "Choose a category:", [])]
        )
    )
    inline_text = built[0].send_message.message

    callback = panels._apply_appearance(
        "menu", "", ("LifeOS", "Choose a category:", [])
    )
    assert inline_text == appearance_service._compose_rendered(
        callback[0], callback[1]
    )
    assert _count(inline_text, "One shared line.") == 1


def test_operational_results_and_subviews_are_untouched_by_composition(persisted):
    appearance_service.set_header("body", "One shared line.")
    appearance_service.set_page_text("del", "body", "One shared line.")

    confirmation = (
        "Delete",
        "Delete the last 25 of your messages?",
        [],
    )
    assert panels._apply_appearance("del", "q:25", confirmation) == confirmation
    assert appearance_service.compose_text(
        "del", "q:25", confirmation[0], confirmation[1]
    ) == confirmation[:2]

    sub_panel = ("Delete From", "Pick a message", [])
    assert panels._apply_appearance("delfrom", "", sub_panel) == sub_panel


def test_subviews_and_results_are_never_customized(persisted):
    appearance_service.set_page_text("del", "title", "Erase")
    appearance_service.set_page_text("del", "body", "Pick one.")
    assert appearance_service.compose_text(
        "del", "q:25", "Delete", "Delete the last 25 of your messages?"
    ) == ("Delete", "Delete the last 25 of your messages?")
    assert appearance_service.compose_text(
        "delfrom", "", "Delete From", "Pick a message"
    ) == ("Delete From", "Pick a message")


def test_unknown_page_ids_and_fields_are_rejected(persisted):
    for page_id in ("delfrom", "font", "appearance_header", "", "MENU"):
        ok, notice = appearance_service.set_page_text(page_id, "title", "x")
        assert ok is False and "not a customizable main page" in notice
    ok, _ = appearance_service.set_page_text("del", "footer", "x")
    assert ok is False
    assert settings_service.appearance_page_overrides() == {}


def test_page_override_survives_a_reload(persisted):
    appearance_service.set_page_text("ai", "title", "Assistant")
    appearance_service.set_header("body", "Header text")

    settings_service._loaded = False
    settings_service.load_all()

    assert appearance_service.page_state("ai")["title"] == "Assistant"
    assert settings_service.appearance_header_body() == "Header text"


def test_buttons_and_callbacks_are_unchanged_by_customization(persisted):
    appearance_service.set_page_text("menu", "title", "Custom")
    _t, _b, buttons = asyncio.run(misc._menu_panel_handler(None, ""))
    assert _data(buttons) == _data(misc._build_menu_buttons())
    assert panels._apply_appearance("menu", "", ("LifeOS", "Choose a category:", buttons)) == (
        "Custom",
        "Choose a category:",
        buttons,
    )


# ── persistence contract ────────────────────────────────────────────────────

def test_rejected_database_write_is_reported_honestly(monkeypatch):
    monkeypatch.setattr(panel_settings_repository, "update_field", lambda *a: False)
    monkeypatch.setattr(settings_service, "_db_configured", lambda: True)

    ok, notice = appearance_service.set_header("title", "Not saved")
    assert ok is False and "refused" in notice
    assert settings_service.appearance_header_title() == ""


def test_no_database_uses_the_documented_memory_fallback():
    assert settings_service.set_appearance_header_title("Memory") is True
    assert settings_service.appearance_header_title() == "Memory"


# ── inline rendering ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_inline_result_is_text_only_by_default():
    from backend.helper.panel_render import render

    from telethon.tl import types

    result = render("LifeOS", "Choose a category:", [])
    built = await appearance_service.apply_to_inline_results("menu", "", [result])
    assert built[0] is result
    assert result.type == "article"
    assert isinstance(result.send_message, types.InputBotInlineMessageText)
    assert getattr(result, "content", None) is None
    assert getattr(result, "thumb", None) is None
    assert result.send_message.no_webpage is True
    assert "appearance/preview" not in result.send_message.message
    assert "https://" not in result.send_message.message


# ── Helper-Bot-only editing ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_panel_repaint_uses_the_helper_bot_only(monkeypatch, persisted):
    recorded: dict = {}

    class _Editor:
        def __init__(self, **kwargs):
            recorded.update(kwargs)
            self.available = True

        async def edit(self, text, buttons=None):
            recorded["text"] = text
            recorded["buttons"] = buttons
            return True

    monkeypatch.setattr("backend.helper.panel_edit.ExistingPanelEditor", _Editor)
    helper = object()
    monkeypatch.setattr("backend.helper.client.get_client", lambda: helper)

    ok = await appearance._paint_input("inline-handle", appearance._header_view())

    assert ok is True
    assert recorded["inline_id"] == "inline-handle"
    assert recorded["helper"] is helper
    assert recorded.get("self_client") is None
    assert "**Header Customization**" in recorded["text"]


@pytest.mark.asyncio
async def test_unavailable_helper_reports_and_never_falls_back(monkeypatch, persisted):
    calls: list = []

    class _Editor:
        def __init__(self, **kwargs):
            self.available = False
            calls.append(kwargs)

        async def edit(self, text, buttons=None):  # pragma: no cover
            raise AssertionError("no editor may be used when unavailable")

    monkeypatch.setattr("backend.helper.panel_edit.ExistingPanelEditor", _Editor)
    monkeypatch.setattr("backend.helper.client.get_client", lambda: None)

    ok = await appearance._paint_input(None, appearance._header_view())

    assert ok is False
    assert calls and calls[0].get("self_client") is None


@pytest.mark.asyncio
async def test_input_listener_ignores_non_owner(monkeypatch, persisted):
    from backend.helper import inline_sender, input_state

    captured: dict = {}

    class _Client:
        def on(self, _event):
            def _register(fn):
                captured["handler"] = fn
                return fn
            return _register

    inline_sender.register_input_listener(_Client(), OWNER)

    async def _handler(text, *args, **kwargs):  # pragma: no cover - not called
        raise AssertionError("a non-owner input must never reach the handler")

    input_state.set_pending(OWNER, "appearance", _handler, CHAT, "prompt")

    class _Incoming:
        sender_id = OWNER + 1
        chat_id = CHAT
        raw_text = "hacked"
        message = type("M", (), {"id": 9})()

    await captured["handler"](_Incoming())

    assert settings_service.appearance_header_title() == ""
    assert input_state.has_pending(OWNER) is True
