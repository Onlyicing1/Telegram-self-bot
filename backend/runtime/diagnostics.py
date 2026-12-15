"""
Asyncio task diagnostics — dumps all running tasks with stack traces
every 60 seconds to detect event-loop stalls and blocked coroutines.

Detects:
  - Tasks that make no progress (same stack trace across dumps)
  - Event-loop stalls (sleep drift > threshold)
  - Blocked coroutine stacks (tasks waiting on locks, queues, I/O)
  - Deadlocks (tasks blocked on Future/Event/Lock with no progress)
  - Starvation (tasks unchanged across 3+ consecutive dumps)
  - Slow callbacks / slow event handlers
  - Queue sizes and queue processing latency
  - RPC timings and update/handler/event timestamps

When TASK_NO_PROGRESS is reported, prints:
  - full coroutine name
  - current await point (file:line)
  - full stack trace
  - awaited object type
  - elapsed waiting time

This module is read-only: it logs diagnostics but never interferes
with task execution or triggers recovery.
"""
import asyncio
import logging
import time
import traceback

from backend.runtime.tracer import trace
from backend.runtime.task_guard import immortal_create_task
from backend.runtime.telethon_traffic import maybe_emit as _emit_telethon_traffic

logger = logging.getLogger("backend.diagnostics_loop")

_INTERVAL = 60.0
_STALL_THRESHOLD_MS = 500.0
_STARVATION_THRESHOLD = 3
_SLOW_HANDLER_PATTERNS = (
    "_callback_router", "_handle_panel", "_handle_action",
    "_handle_input", "_handle_navigation", "_inline_router",
    "_input_listener", "panel_cmd", "save_cmd", "del_cmd",
    "health_cmd", "kill_cmd", "logs_cmd", "help_cmd",
)
# The runtime's own forever-loops, keyed by the task NAME the supervisor /
# scheduler actually assigns (verified against backend/runtime/*.py,
# backend/ai/task_scheduler.py and backend/profile/scheduler.py). A task that
# deliberately parks on its own timer or event has an unchanged stack BY
# DESIGN, so it is never a stall and never starvation.
_PERMANENT_TASK_NAMES = frozenset({
    "lifeos-heartbeat", "lifeos-keepalive", "lifeos-failsafe",
    "lifeos-diagnostics", "lifeos-memory-cleanup", "lifeos-run",
    "lifeos-web", "lifeos-web-server", "lifeos-helper",
    "lifeos-task-scheduler", "lifeos-profile-scheduler",
})
_PERMANENT_CORO_PATTERNS = (
    "run_until_disconnected", "run_until_connected",
    "_heartbeat_loop", "_keepalive_loop", "_failsafe_loop",
    "_diagnostics_loop", "_cleanup_loop", "_run_loop",
    "uvicorn",
    # Long-lived Telethon transport/update loops. The library creates them with
    # auto-generated task names ("Task-N"), so only the coroutine name can
    # identify them: _update_loop / _recv_loop / _send_loop / _keepalive_loop
    # never complete while the client is connected — their stack IS the await.
    "_update_loop", "_recv_loop", "_send_loop",
)
# Library coroutine names that are long-lived only when they are EXACTLY that
# name. "serve" used to be a substring pattern, which also matched every
# application coroutine whose name merely CONTAINS it (_observe_durable_ceiling,
# any _preserve_*), hiding a genuine stall there. Uvicorn's own serve loop is
# the only intended match.
_PERMANENT_CORO_EXACT = frozenset({"serve"})
# A task whose OWN coroutine is suspended inside one of these packages is
# library machinery that is long-lived by construction, whatever name it was
# given. ``_get_await_location`` reads the coroutine's own frame, so an
# application coroutine awaiting a Telethon RPC or a uvicorn lifespan call
# still reports an application file and stays correctly bounded.
_PERMANENT_SOURCE_MARKERS = (
    "telethon/",
    # uvicorn's lifespan supervisor is a detached library task (auto-named
    # "Task-N", coroutine ``main``) that parks on its receive queue until the
    # server shuts down. Its own frame lives in this package and nowhere else.
    "uvicorn/lifespan/",
)
# The process entrypoint's own coroutine: ``backend/main.py::main`` is the
# process lifecycle wait. ``asyncio.run()`` names its task "Task-N" and its
# coroutine literally ``main``, so the coroutine's OWN source file is the only
# signal that identifies it. By the time this dump runs, ``supervisor.start()``
# has returned (diagnostics starts inside it) and main can only be parked on
# ``supervisor.shutdown_event.wait()`` until shutdown — a deliberate indefinite
# wait, not a stall. The rule is deliberately narrow: a bounded application
# coroutine awaiting a lifecycle/shutdown function keeps its OWN frame and its
# OWN file, so it stays BOUNDED and is still reported.
_PROCESS_LIFECYCLE_CORO = "main"
_PROCESS_LIFECYCLE_SOURCE = "backend/main.py"

_task: asyncio.Task | None = None
# Per-task state is keyed by the PENDING TASK OBJECT, never by its name. A name
# is reusable: the runtime re-creates bounded tasks under a stable name (a
# recovery attempt, a state preload, a panel timer), so keyed by name a
# finished task's unchanged-stack counter and first-seen instant were inherited
# by the NEXT task created with that name — a task that had just started was
# therefore reported as TASK_NO_PROGRESS within one dump, as TASK_STARVATION
# with fewer dumps than the threshold, and with an elapsed time that belonged to
# the earlier task. Keyed by the task itself, "unchanged" means the same task
# unchanged. The keys hold PENDING tasks for at most one dump (state for a task
# that is no longer pending is pruned on the next dump), so the registry can
# never grow beyond the live task set.
_prev_stacks: dict[asyncio.Task, str] = {}
_stack_unchanged_count: dict[asyncio.Task, int] = {}
_task_first_seen: dict[asyncio.Task, float] = {}


def _get_awaited_object(coro) -> str:
    """Try to identify what the coroutine is currently awaiting."""
    try:
        frame = coro.cr_frame if hasattr(coro, "cr_frame") else None
        if frame is None:
            return "unknown"
        code = frame.f_code
        if code.co_name == "wait_for":
            arg_info = frame.f_locals
            inner = arg_info.get("fut") or arg_info.get("awaitable") or arg_info.get("f")
            if inner is not None:
                return f"wait_for({type(inner).__name__})"
            return "wait_for(?)"
        if code.co_name == "wait":
            arg_info = frame.f_locals
            inner = arg_info.get("fut")
            if inner is not None:
                return f"wait({type(inner).__name__})"
            return "wait(?)"
        return code.co_name
    except Exception:
        return "unknown"


def _get_await_location(coro) -> str:
    """Get the current file:line where the coroutine is suspended."""
    try:
        frame = coro.cr_frame if hasattr(coro, "cr_frame") else None
        if frame is None:
            return ""
        code = frame.f_code
        return f"{code.co_filename}:{frame.f_lineno}"
    except Exception:
        return ""


def _get_coro_name(coro) -> str:
    if coro is None:
        return "unknown"
    return getattr(coro, "__name__", getattr(coro, "__qualname__", "unknown"))


def _is_blocked_on_sync_primitive(awaited: str) -> bool:
    return any(
        marker in awaited
        for marker in ("Future", "Event", "Lock", "Semaphore", "Queue", "Condition")
    )


def _source_file(await_loc: str) -> str:
    """The source path of an await location ("file:line"), normalized."""
    loc = (await_loc or "").replace("\\", "/")
    head, sep, tail = loc.rpartition(":")
    return (head if sep and tail.isdigit() else loc).lower()


def _is_permanent_task(name: str, coro_name: str = "", await_loc: str = "") -> bool:
    """Classify a task as permanent (long-lived) or bounded (should complete).

    Permanent tasks are expected to wait indefinitely — an unchanged
    stack trace across dumps is NORMAL for them.  Bounded tasks should
    complete within a reasonable period; an unchanged stack is a stall.

    Four independent signals, in order: the runtime's own assigned task
    names, exact library coroutine names, coroutine-name patterns (covers
    Telethon's auto-named loops), and the file the suspended frame lives in —
    any Telethon/uvicorn-lifespan machinery is long-lived by construction, and
    the process entrypoint's own ``main`` (``backend/main.py``) is the process
    lifecycle wait.
    """
    if name in _PERMANENT_TASK_NAMES:
        return True
    if coro_name in _PERMANENT_CORO_EXACT:
        return True
    if any(pat in coro_name for pat in _PERMANENT_CORO_PATTERNS):
        return True
    source = _source_file(await_loc)
    if (
        coro_name == _PROCESS_LIFECYCLE_CORO
        and source.endswith(_PROCESS_LIFECYCLE_SOURCE)
    ):
        return True
    return any(marker in source for marker in _PERMANENT_SOURCE_MARKERS)


def _detect_deadlocks(pending_tasks: list, task_info: dict, elapsed: dict) -> list[str]:
    """Detect tasks blocked on sync primitives with no progress."""
    deadlocks = []
    for t in pending_tasks:
        awaited = task_info.get(t, {}).get("awaited", "")
        if _is_blocked_on_sync_primitive(awaited):
            wait_time = elapsed.get(t, 0.0)
            if wait_time > _INTERVAL * 2:
                deadlocks.append(
                    f"  DEADLOCK: {t.get_name()} blocked on {awaited} for {wait_time:.0f}s"
                )
    return deadlocks


def _detect_starvation(
    pending: frozenset = frozenset(),
    permanent: frozenset = frozenset(),
) -> list[str]:
    """Detect bounded tasks that are STILL PENDING and unchanged across dumps.

    A task qualifies only while THAT SAME TASK is pending right now: a counter
    left behind by an already-finished task must never be inherited by a later
    task that happens to reuse its name (the runtime re-creates bounded tasks
    under stable names), and a counter left behind by a task that no longer
    exists must not be reported at all. Both were false positives that made
    the dump claim starvation for ordinary long-lived runtime work and for
    tasks that had only just started.
    """
    starved = []
    for task, count in _stack_unchanged_count.items():
        if task not in pending or task in permanent:
            continue
        if count >= _STARVATION_THRESHOLD:
            elapsed = time.time() - _task_first_seen.get(task, time.time())
            starved.append(
                f"  STARVATION: {task.get_name()} unchanged for {count} dumps ({elapsed:.0f}s)"
            )
    return starved


def _detect_slow_handlers(pending_tasks: list, task_info: dict, elapsed: dict) -> list[str]:
    """Detect slow event handlers — coroutines matching handler patterns that are stalled."""
    slow = []
    for t in pending_tasks:
        info = task_info.get(t, {})
        coro_name = info.get("coro_name", "")
        if any(pattern in coro_name for pattern in _SLOW_HANDLER_PATTERNS):
            wait_time = elapsed.get(t, 0.0)
            name = t.get_name()
            if wait_time > _INTERVAL:
                slow.append(
                    f"  SLOW_HANDLER: {name} ({coro_name}) stuck for {wait_time:.0f}s"
                )
    return slow


def _collect_telethon_queue_info() -> list[str]:
    """Try to collect Telethon update queue sizes and processing latency."""
    lines = []
    try:
        from backend.helper.inline_engine import _self_client
        client = _self_client
        if client is not None and hasattr(client, "_updates"):
            upd = client._updates
            if hasattr(upd, "_pending"):
                pending_size = len(upd._pending)
                lines.append(f"  Update queue size: {pending_size}")
            if hasattr(upd, "_handlers"):
                lines.append(f"  Registered handlers: {len(upd._handlers)}")
            if hasattr(upd, "_last_update_ts"):
                last_ts = upd._last_update_ts
                if last_ts:
                    age = time.time() - last_ts
                    lines.append(f"  Last update processed: {age:.1f}s ago")
    except Exception:
        pass
    return lines


def _collect_health_timestamps() -> list[str]:
    """Collect timing info from the health module."""
    lines = []
    try:
        from backend import health
        snap = health.snapshot()
        if snap.get("last_rpc_s") is not None:
            lines.append(f"  Last RPC: {snap['last_rpc_s']}s ago")
        if snap.get("rpc_latency_ms") is not None:
            lines.append(f"  RPC latency: {snap['rpc_latency_ms']}ms")
        if snap.get("last_command_s") is not None:
            lines.append(f"  Last command: {snap['last_command_s']}s ago")
        if snap.get("last_update_s") is not None:
            lines.append(f"  Last update: {snap['last_update_s']}s ago")
        if snap.get("last_telethon_event_s") is not None:
            lines.append(f"  Last Telethon event: {snap['last_telethon_event_s']}s ago")
        if snap.get("last_callback_s") is not None:
            lines.append(f"  Last callback: {snap['last_callback_s']}s ago")
        if snap.get("last_event_dispatch_s") is not None:
            lines.append(f"  Last event dispatch: {snap['last_event_dispatch_s']}s ago")
    except Exception:
        pass
    return lines


async def _dump_tasks() -> None:
    """Dump all asyncio tasks with their full diagnostic info."""
    global _prev_stacks, _stack_unchanged_count, _task_first_seen

    t0 = time.monotonic()
    await asyncio.sleep(0)
    loop_latency_ms = (time.monotonic() - t0) * 1000

    tasks = asyncio.all_tasks()
    current = asyncio.current_task()
    pending = []
    for t in tasks:
        if t is current:
            continue
        if t.done():
            continue
        pending.append(t)

    now = time.time()
    stacks: dict[asyncio.Task, str] = {}
    stalled: list[asyncio.Task] = []
    task_info: dict[asyncio.Task, dict] = {}
    elapsed: dict[asyncio.Task, float] = {}

    for t in pending:
        name = t.get_name()
        try:
            coro = t.get_coro()
            if coro is None:
                continue
            frame = coro.cr_frame if hasattr(coro, "cr_frame") else None
            if frame is None:
                continue

            stack_lines = traceback.extract_stack(frame, limit=12)
            stack_str = "".join(traceback.format_list(stack_lines))
            stacks[t] = stack_str

            coro_name = _get_coro_name(coro)
            await_loc = _get_await_location(coro)
            awaited_obj = _get_awaited_object(coro)
            is_permanent = _is_permanent_task(name, coro_name, await_loc)

            if t not in _task_first_seen:
                _task_first_seen[t] = now
            elapsed[t] = now - _task_first_seen[t]

            task_info[t] = {
                "coro_name": coro_name,
                "await_loc": await_loc,
                "awaited": awaited_obj,
                "stack": stack_str,
                "permanent": is_permanent,
            }

            prev = _prev_stacks.get(t)
            if prev is not None and prev == stack_str:
                _stack_unchanged_count[t] = _stack_unchanged_count.get(t, 0) + 1
                if not is_permanent:
                    stalled.append(t)
            else:
                _stack_unchanged_count[t] = 0

        except Exception:
            pass

    _prev_stacks = stacks

    # Drop per-task state for tasks that are no longer pending, so a finished
    # task's counters can be neither reported as starvation forever nor
    # inherited by a later task that reuses its name.
    pending_set = frozenset(pending)
    for stale in [t for t in _stack_unchanged_count if t not in pending_set] + [
        t for t in _task_first_seen if t not in pending_set
    ]:
        _stack_unchanged_count.pop(stale, None)
        _task_first_seen.pop(stale, None)

    permanent_tasks = frozenset(
        t for t, info in task_info.items() if info.get("permanent", False)
    )
    permanent_count = len(permanent_tasks)
    bounded_count = len(pending) - permanent_count
    bounded_tasks = [t for t in pending if t not in permanent_tasks]

    trace(
        "ASYNC_TASK_DUMP",
        pending_count=len(pending),
        permanent_count=permanent_count,
        bounded_count=bounded_count,
        loop_latency_ms=f"{loop_latency_ms:.1f}",
        stalled_count=len(stalled),
        stalled_tasks=",".join(t.get_name() for t in stalled) if stalled else "",
    )

    if loop_latency_ms > _STALL_THRESHOLD_MS:
        logger.warning(
            "EVENT_LOOP_STALL — %.1fms latency (threshold=%.0fms), "
            "%d pending tasks (%d permanent, %d bounded), %d stalled",
            loop_latency_ms, _STALL_THRESHOLD_MS,
            len(pending), permanent_count, bounded_count, len(stalled),
        )

    deadlocks = _detect_deadlocks(bounded_tasks, task_info, elapsed)
    starved = _detect_starvation(frozenset(task_info), permanent_tasks)
    slow_handlers = _detect_slow_handlers(bounded_tasks, task_info, elapsed)

    if stalled:
        lines = [
            f"TASK_NO_PROGRESS — {len(stalled)} bounded tasks unchanged since last dump "
            f"(permanent tasks excluded):",
        ]
        for task in stalled:
            name = task.get_name()
            info = task_info.get(task, {})
            wait_time = elapsed.get(task, 0.0)
            lines.append(f"")
            lines.append(f"  Task: {name}")
            lines.append(f"  Coroutine: {info.get('coro_name', 'unknown')}")
            lines.append(f"  Await point: {info.get('await_loc', 'unknown')}")
            lines.append(f"  Awaited object: {info.get('awaited', 'unknown')}")
            lines.append(f"  Elapsed waiting: {wait_time:.0f}s")
            lines.append(f"  Unchanged dumps: {_stack_unchanged_count.get(task, 0)}")
            lines.append(f"  Stack trace:")
            stack = info.get("stack", "")
            for stack_line in stack.rstrip().splitlines():
                lines.append(f"    {stack_line}")
        logger.warning("\n".join(lines))

    if deadlocks:
        logger.warning("DEADLOCK_DETECTED — %d tasks blocked on sync primitives:\n%s", len(deadlocks), "\n".join(deadlocks))

    if starved:
        logger.warning("TASK_STARVATION — %d tasks unchanged across %d+ dumps:\n%s", len(starved), _STARVATION_THRESHOLD, "\n".join(starved))

    if slow_handlers:
        logger.warning("SLOW_EVENT_HANDLER — %d handlers stuck beyond threshold:\n%s", len(slow_handlers), "\n".join(slow_handlers))

    if pending:
        task_summary = []
        for t in pending:
            name = t.get_name()
            info = task_info.get(t, {})
            coro_name = info.get("coro_name", "unknown")
            await_loc = info.get("await_loc", "")
            awaited = info.get("awaited", "")
            wait_time = elapsed.get(t, 0.0)
            classification = "PERMANENT" if info.get("permanent", False) else "BOUNDED"
            task_summary.append(
                f"  [{classification}] {name}: {coro_name} awaiting={awaited} "
                f"elapsed={wait_time:.0f}s"
            )
            if await_loc:
                task_summary.append(f"    at {await_loc}")

        queue_info = _collect_telethon_queue_info()
        health_ts = _collect_health_timestamps()

        extra_sections = []
        if queue_info:
            extra_sections.append("TELETHON_QUEUE:")
            extra_sections.extend(queue_info)
        if health_ts:
            extra_sections.append("HEALTH_TIMESTAMPS:")
            extra_sections.extend(health_ts)

        logger.info(
            "ASYNC_TASK_DUMP — %d pending tasks (loop_latency=%.1fms):\n%s%s",
            len(pending), loop_latency_ms,
            "\n".join(task_summary),
            ("\n" + "\n".join(extra_sections)) if extra_sections else "",
        )


async def _diagnostics_loop() -> None:
    logger.info("Asyncio diagnostics started (interval=%ds)", int(_INTERVAL))
    while True:
        await asyncio.sleep(_INTERVAL)
        try:
            await _dump_tasks()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Diagnostics dump error: %s", exc)
        try:
            _emit_telethon_traffic()
        except Exception:
            pass


def start_diagnostics() -> None:
    global _task
    if _task and not _task.done():
        return
    _task = immortal_create_task(
        _diagnostics_loop, name="lifeos-diagnostics"
    )


async def stop_diagnostics() -> None:
    global _task
    if _task and not _task.done():
        _task.cancel()
        try:
            await asyncio.wait_for(_task, timeout=5.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
    _task = None
