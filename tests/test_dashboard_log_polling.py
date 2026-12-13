"""Dashboard logs polling — the Logs request is bound to the Logs view.

The dashboard is a React SPA outside the Python test runtime, so this is a
SOURCE guard on ``src/App.tsx``, not a browser test: it pins that the logs
request has its own loader, that the loader is called only from an effect
which returns early unless the Logs tab is active, and that the same 30-second
cadence is kept there. The backend ``dashboard_reads`` gate is untouched.
"""
from __future__ import annotations

import re
from pathlib import Path

SOURCE = Path("src/App.tsx").read_text(encoding="utf-8")
COMPACT = re.sub(r"\s+", " ", SOURCE)


def _loader(name: str) -> str:
    start = SOURCE.index(f"const {name} = useCallback(")
    end = SOURCE.index("}, [", start)
    return SOURCE[start:end]


def test_the_logs_request_exists_in_exactly_one_loader():
    assert SOURCE.count("api.logs()") == 1
    assert "api.logs()" in _loader("loadLogs")


def test_the_overview_loader_never_fetches_logs():
    overview = _loader("loadOverview")
    assert "api.saves()" in overview
    assert "api.bio()" in overview
    assert "api.logs()" not in overview
    assert "loadLogs" not in overview


def test_logs_are_polled_only_while_the_logs_view_is_active():
    assert (
        "useEffect(() => { if (tab !== 'logs') return; loadLogs(); "
        "const interval = setInterval(loadLogs, 30_000); "
        "return () => clearInterval(interval); }, [tab, loadLogs]);"
    ) in COMPACT
    # The overview keeps its own 30-second poll, independent of the tab.
    assert "setInterval(loadOverview, 30_000)" in COMPACT


def test_refresh_fetches_logs_only_on_the_logs_view():
    refresh = _loader("refresh")
    assert "loadOverview()" in refresh
    assert "if (tab === 'logs') loadLogs();" in refresh
