"""
Pytest configuration and shared fixtures for the LifeOS integration test suite.

Provides reusable fixtures that construct in-memory (no-network) instances
of every subsystem, so tests run deterministically without Supabase,
Telegram, or external AI providers.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from datetime import datetime, timezone

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pytest_configure(config):
    """Register custom markers (no pytest.ini/setup.cfg/pyproject.toml exists)."""
    config.addinivalue_line(
        "markers",
        "live_supabase: opt-in live integration test against a real Supabase "
        "database (requires SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY; skips otherwise)",
    )
    config.addinivalue_line(
        "markers",
        "live_telegram: opt-in live integration test against the real owner "
        "account (requires LIFEOS_LIVE_PREMIUM_EMOJI_SELF_SEND=1 plus API_ID, "
        "API_HASH, SESSION_STRING and BOT_OWNER_ID; skips otherwise)",
    )


@pytest.fixture
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def owner_id() -> int:
    return 7770001


@pytest.fixture
def chat_id() -> int:
    return -1001234567890


@pytest.fixture
def session_id(owner_id: int) -> str:
    return f"test-session-{owner_id}"


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _reset_stt_fallback_state():
    """STT provider health and the fallback rotation are process-local RUNTIME
    posture, never configuration, so nothing may leak from one test to the next:
    a suite that applies an STT config arms a rotation for the whole process, and
    a provider left in cooldown would silently change a later test's attempts.
    The credential pool is the same kind of state one level down — a loaded pool
    and a credential left in cooldown would change a later test's attempts the
    same way — so it is reset with it."""
    from backend.services import credential_service, stt_credential_pool, stt_fallback

    stt_fallback.clear_registration()
    stt_fallback.reset_health()
    stt_credential_pool.reset()
    credential_service.clear_tests()
    yield
    stt_fallback.clear_registration()
    stt_fallback.reset_health()
    stt_credential_pool.reset()
    credential_service.clear_tests()


@pytest.fixture(autouse=True)
def _reset_supabase_restriction_state():
    """The quota-restriction breaker is process-global runtime posture.

    A test that confirms a restriction must never change a later test's
    requests, so the state is cleared around every test exactly like the
    credential/STT posture above.
    """
    from backend.db import restriction

    restriction.reset_for_tests()
    yield
    restriction.reset_for_tests()


@pytest.fixture
def memory_manager():
    from backend.ai.memory.manager import MemoryManager
    return MemoryManager()


@pytest.fixture
def conversation_manager():
    from backend.ai.conversation.conversation import ConversationManager
    return ConversationManager()


@pytest.fixture
def runtime_manager():
    from backend.ai.runtime.manager import ConversationManager as RuntimeCM
    return RuntimeCM(idle_timeout_seconds=60, token_budget=4000)


@pytest.fixture
def prompt_builder():
    from backend.ai.prompt.builder import PromptBuilder
    return PromptBuilder()


@pytest.fixture
def provider_manager():
    from backend.ai.providers.manager.manager import ProviderManager
    return ProviderManager()


@pytest.fixture
def tool_registry(owner_id):
    from backend.ai.tools.registry import create_default_registry
    from backend.ai.tools.context import ToolContext
    ctx = ToolContext(telegram=None, owner_id=owner_id, tz_str="UTC")
    return create_default_registry(ctx)


@pytest.fixture
def engine():
    from backend.ai.engine.engine import Engine
    return Engine()


@pytest.fixture(autouse=True)
def _policy_snapshot_for_synchronous_tests(monkeypatch):
    """Give direct synchronous provider tests a fresh, trusted low snapshot.

    Production populates this snapshot through the async media boundary; these
    tests exercise provider serialization, not the policy's own unavailable
    path. Policy-focused tests replace or clear it explicitly.
    """
    from datetime import datetime, timezone

    from backend.services import outbound_bandwidth_service as bw

    current = datetime.now(timezone.utc).isoformat()
    monkeypatch.setattr(bw, "_policy_snapshot", {
        "trusted": True,
        "state": "available",
        "detail": "",
        "tier": 0,
        "effective_monthly_bytes": 0,
        "monthly_limit_bytes": bw.MONTHLY_LIMIT_BYTES,
        "render_monthly_bytes": 0,
        "governor_monthly_bytes": 0,
        "policy_floor_bytes": 0,
        "monthly_period": current[:7],
        "latest_data_at": current,
        "checked_at": current,
        "render_partial": False,
        "measurement_status": "trusted",
        "measurement_detail": "",
    })


@pytest.fixture(autouse=True)
def _outbound_bandwidth_test_accounting(monkeypatch):
    """Give the outbound bandwidth governor a per-test persistence double.

    The suite runs without Supabase, and production accounting is deliberately
    durable-only: with no database the governor DENIES every reservation. A test
    that merely exercises an upload path would then fail for a reason it is not
    testing, so this fixture supplies ONLY the persistence boundary
    (``_db_configured`` and the repository).

    Nothing else is faked: the fail-closed contract itself — no database, an
    unreadable row, a malformed state, a refused or lost write, an exceeded
    limit, and concurrent reservation serialization — is exercised against
    explicit fakes in ``tests/test_outbound_bandwidth_governor.py``.
    """
    from datetime import datetime, timezone

    from backend.services import outbound_bandwidth_service as bw

    store: dict[str, object] = {"state": {}}

    async def _fresh_render_observation(now=None):
        current = now or datetime.now(timezone.utc)
        return {
            "available": True,
            "state": "available",
            "daily_period": current.strftime("%Y-%m-%d"),
            "monthly_period": current.strftime("%Y-%m"),
            "daily_used_bytes": 0,
            "monthly_used_bytes": 0,
            "latest_data_at": current.isoformat(),
            "data_points": 1,
            "unit": "bytes",
            "detail": "",
        }

    monkeypatch.setattr(bw, "_render_usage_reader", _fresh_render_observation)
    bw._policy_snapshot = None

    class _Repo:
        def load(self):
            return {
                "outbound_bandwidth_state": json.loads(json.dumps(store["state"]))
            }

        def update_field(self, field, value):
            if field != "outbound_bandwidth_state":
                return False
            store["state"] = json.loads(json.dumps(value))
            return True

    monkeypatch.setattr(bw, "_db_configured", lambda: True)
    monkeypatch.setattr(bw, "repo", _Repo())
    yield store
    bw._policy_snapshot = None
