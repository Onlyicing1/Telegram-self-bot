"""Taskloom's Telegram model selector reads the COMPLETE live catalog.

The previous catalog fix corrected discovery and the HTTP endpoints, but the
Telegram selector called ``catalog_models`` only: it read the process cache
(normally empty, because catalog requests are optional traffic) and else the
curated two-model offline list, then cut the result to eight. These tests drive
the real wizard callback path (``_wizard_action`` -> provider page -> model
page), with the real ``fetch_models`` pagination over a fake HTTP boundary, and
assert which model buttons the editor actually renders.
"""
from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.ai import model_discovery
from backend.ai import task_model_routing as routing
from backend.ai import task_wizard
from backend.bot.handlers import taskloom as handler
from backend.helper import inline_engine

OWNER = 9101
CHAT = -1009
GEMINI = "gemini"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"

CATALOG = [
    "gemini-2.0-flash",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
    "gemini-2.5-pro-preview-06-05",
    "gemini-3-flash-preview",
    "gemini-3-pro-preview",
] + [f"gemini-3-preview-{index:02d}" for index in range(1, 34)]


def _resp(status_code: int, payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    return resp


def _client(*responses) -> AsyncMock:
    client = AsyncMock()
    client.get = AsyncMock(side_effect=list(responses))
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    return client


def _gemini_page(names: list[str], token: str = "") -> dict:
    payload: dict[str, Any] = {
        "models": [
            {
                "name": f"models/{name}",
                "supportedGenerationMethods": ["generateContent"],
            }
            for name in names
        ]
    }
    if token:
        payload["nextPageToken"] = token
    return payload


def _pages(names: list[str], size: int = 15) -> list[dict]:
    chunks = [names[index:index + size] for index in range(0, len(names), size)]
    return [
        _gemini_page(chunk, f"page-{number + 1}" if number + 1 < len(chunks) else "")
        for number, chunk in enumerate(chunks)
    ]


def _gemini_index() -> int:
    return next(
        index
        for index, item in enumerate(routing.chat_provider_choices())
        if item["name"] == GEMINI
    )


async def _open_gemini(client: AsyncMock) -> tuple[str, str, list]:
    handler._store(
        handler.TaskDraft(
            timezone="UTC",
            step=handler.STEP_MODEL,
            content_mode=handler.AI_MODE,
        ),
        OWNER,
    )
    with patch(
        "backend.ai.model_discovery.get_api_key_for_provider",
        return_value="fake-key",
    ), patch(
        "backend.ai.model_discovery.get_base_url_for_provider",
        return_value=GEMINI_BASE,
    ), patch(
        "backend.ai.model_discovery.httpx.AsyncClient", return_value=client
    ):
        await handler._wizard_action(None, "set:model_mode:manual", CHAT)
        return await handler._wizard_action(
            None, f"set:model_provider:{_gemini_index()}", CHAT
        )


async def _page(page: int) -> tuple[str, str, list]:
    return await handler._wizard_action(None, f"set:model_page:{page}", CHAT)


def _rows(buttons: list) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for row in buttons:
        for button in row:
            if isinstance(button, tuple) and len(button) == 2:
                rows.append((str(button[0]), str(button[1])))
            else:
                text = str(getattr(button, "text", button))
                data = getattr(button, "data", "")
                if isinstance(data, bytes):
                    data = data.decode("utf-8", "replace")
                rows.append((text, str(data)))
    return rows


def _model_labels(buttons: list) -> list[str]:
    return [
        label
        for label, data in _rows(buttons)
        if data.startswith("action:taskloom_wizard:set:model_name:")
    ]


def _all_labels(buttons: list) -> list[str]:
    return [label for label, _data in _rows(buttons)]


class _Event:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def edit(self, text: str, **_kwargs: Any) -> None:
        self.texts.append(text)


@pytest.fixture(autouse=True)
def _isolated_catalog():
    model_discovery.clear_cache()
    model_discovery._locks.clear()
    handler.reset_model_catalog_cache()
    handler._drafts.clear()
    inline_engine.set_owner_id(OWNER)
    handler.register(client=None, owner_id=OWNER, tz_str="UTC")
    yield
    model_discovery.clear_cache()
    model_discovery._locks.clear()
    handler.reset_model_catalog_cache()
    handler._drafts.clear()


def test_telegram_selector_renders_the_complete_gemini_catalog():
    """Every eligible 2.x/3.x model is reachable from the real model page."""

    async def scenario() -> None:
        first_page = _pages(CATALOG)[0]
        # Not chat targets: an image model, an embedding model, and a model
        # that does not declare generateContent.
        first_page["models"].append({
            "name": "models/gemini-2.5-flash-image",
            "supportedGenerationMethods": ["generateContent"],
        })
        first_page["models"].append({
            "name": "models/text-embedding-004",
            "supportedGenerationMethods": ["embedContent"],
        })
        first_page["models"].append({
            "name": "models/gemini-1.0-pro",
            "supportedGenerationMethods": ["countTokens"],
        })
        pages = _pages(CATALOG)
        pages[0] = first_page
        client = _client(*[_resp(200, page) for page in pages])

        _title, body, buttons = await _open_gemini(client)
        assert "40 models" in body
        seen = _model_labels(buttons)
        page_number = 0
        while any("More models" in label for label in _all_labels(buttons)):
            page_number += 1
            _title, body, buttons = await _page(page_number)
            seen.extend(_model_labels(buttons))

        # No truncation: the page rows together are exactly the full catalog.
        assert seen == sorted(CATALOG)
        assert len(seen) == len(set(seen)) == 40
        assert "gemini-3-flash-preview" in seen
        assert "gemini-3-preview-33" in seen
        assert client.get.call_count == len(_pages(CATALOG))

        # Unsupported families never become selectable buttons.
        assert "gemini-2.5-flash-image" not in seen
        assert "text-embedding-004" not in seen
        assert "gemini-1.0-pro" not in seen

        # The displayed list is the SAME validated catalog the router checks.
        assert routing.catalog_models(GEMINI) == sorted(CATALOG)
        assert routing.valid_pair(GEMINI, "gemini-3-flash-preview") is True

    asyncio.run(scenario())


def test_partial_discovery_is_reported_and_never_shown_as_complete():
    async def scenario() -> None:
        first_page = _gemini_page(
            ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-3-flash-preview"],
            "page-2",
        )
        client = _client(_resp(200, first_page), _resp(500, {}))

        _title, body, buttons = await _open_gemini(client)

        assert "did not finish" in body
        assert "partial result was discarded" in body
        labels = _model_labels(buttons)
        assert labels == ["gemini-2.5-flash", "gemini-2.5-pro"]
        assert "gemini-3-flash-preview" not in labels
        assert model_discovery.get_last_fetch_status(GEMINI) == "incomplete"

    asyncio.run(scenario())


def test_refresh_recovers_from_failure_and_replaces_a_stale_catalog():
    async def scenario() -> None:
        failing = _client(_resp(403, {}))
        _title, body, buttons = await _open_gemini(failing)
        assert "Live discovery failed" in body
        assert "gemini-2.5-flash" in _model_labels(buttons)

        # A newer successful discovery must replace the failed/offline view.
        refreshed = _client(_resp(200, _gemini_page(
            ["gemini-2.5-pro", "gemini-3.1-pro-preview", "gemini-3.5-flash"]
        )))
        event = _Event()
        with patch(
            "backend.ai.model_discovery.get_api_key_for_provider",
            return_value="fake-key",
        ), patch(
            "backend.ai.model_discovery.get_base_url_for_provider",
            return_value=GEMINI_BASE,
        ), patch(
            "backend.ai.model_discovery.httpx.AsyncClient", return_value=refreshed
        ):
            _title, body, buttons = await handler._wizard_action(
                event, "refresh_models:model_name", CHAT
            )

        assert event.texts and "Refreshing" in event.texts[0]
        assert "gemini-3.1-pro-preview" in _model_labels(buttons)
        assert "gemini-3.5-flash" in _model_labels(buttons)
        assert "Live discovery failed" not in body
        assert model_discovery.get_last_fetch_status(GEMINI) == "ok"

    asyncio.run(scenario())


def test_a_stale_complete_snapshot_cannot_override_a_newer_success():
    async def scenario() -> None:
        first = _client(_resp(200, _gemini_page(
            ["gemini-2.5-flash", "gemini-3-flash-preview"]
        )))
        _title, _body, buttons = await _open_gemini(first)
        assert "gemini-3-flash-preview" in _model_labels(buttons)

        newer = _client(_resp(200, _gemini_page(
            ["gemini-2.5-pro", "gemini-3-pro-preview"]
        )))
        with patch(
            "backend.ai.model_discovery.get_api_key_for_provider",
            return_value="fake-key",
        ), patch(
            "backend.ai.model_discovery.get_base_url_for_provider",
            return_value=GEMINI_BASE,
        ), patch(
            "backend.ai.model_discovery.httpx.AsyncClient", return_value=newer
        ):
            _title, _body, buttons = await handler._wizard_action(
                None, "refresh_models:model_name", CHAT
            )

        labels = _model_labels(buttons)
        assert "gemini-3-pro-preview" in labels
        assert "gemini-3-flash-preview" not in labels
        assert routing.catalog_models(GEMINI) == ["gemini-2.5-pro", "gemini-3-pro-preview"]

    asyncio.run(scenario())


def test_selection_keeps_the_exact_provider_model_pair():
    async def scenario() -> None:
        client = _client(*[_resp(200, page) for page in _pages(CATALOG)])
        _title, _body, _buttons = await _open_gemini(client)

        target = "gemini-3-pro-preview"
        index = sorted(CATALOG).index(target)
        page_number = index // routing.MAX_MODEL_CHOICES
        _title, _body, buttons = await _page(page_number)
        matching = [
            data
            for label, data in _rows(buttons)
            if label == target
            and data.startswith("action:taskloom_wizard:set:model_name:")
        ]
        assert matching, "the model button is rendered with its exact index"
        callback_index = matching[0].rsplit(":", 1)[-1]

        await handler._wizard_action(
            None, f"set:model_name:{callback_index}", CHAT
        )
        draft = handler._draft(OWNER)
        assert (draft.model_provider, draft.model_name) == (GEMINI, target)
        payload = task_wizard.draft_routing(draft)
        assert (payload["provider"], payload["model"]) == (GEMINI, target)
        assert task_wizard.routing_problem(draft) is None

    asyncio.run(scenario())


def test_selector_and_router_share_one_validated_catalog():
    """The buttons and the routing validation use the same discovered set."""

    async def scenario() -> None:
        client = _client(*[_resp(200, page) for page in _pages(CATALOG)])
        _title, _body, buttons = await _open_gemini(client)
        seen = _model_labels(buttons)
        page_number = 0
        while any("More models" in label for label in _all_labels(buttons)):
            page_number += 1
            _title, _body, buttons = await _page(page_number)
            seen.extend(_model_labels(buttons))

        cached = [item.id for item in model_discovery.get_cached_models(GEMINI)]
        assert cached == seen
        assert routing.catalog_models(GEMINI) == seen
        assert all(routing.valid_pair(GEMINI, model) for model in seen)

    asyncio.run(scenario())
