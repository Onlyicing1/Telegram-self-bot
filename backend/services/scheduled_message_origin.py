"""
Scheduled Task message provenance — the trusted, exact-identity registry.

A Telegram message emitted by a claimed Taskloom occurrence (a task's
``send_message``, its question, its result delivery, its outcome notification)
must never be evaluated by Intelligent Reaction.

Why a registry exists at all: ``TaskExecutionCoordinator`` writes the trusted
marker ``SCHEDULED_OCCURRENCE_EXTRA`` into the tool context, and that context is
gone by the time an outgoing Telegram update reaches the reaction handler. The
send side, however, knows both the marker and the message Telegram actually
created, so it records that exact identity here — and the engine refuses it
before any cost.

Telethon 1.43 behaviour this builds on (verified in the installed package, not
assumed): updates produced by the client's own RPC are flagged ``_self_outgoing``
in ``telethon/network/mtprotosender.py`` and filtered out of handler dispatch in
``telethon/_updates/messagebox.py`` ("v1 has never sent updates produced by the
client itself to the handlers" — Telethon's own words, an implementation
workaround, not a contract). So a scheduled send normally never reaches
``events.NewMessage``; this registry makes the exclusion explicit, testable and
independent of that internal filter, so any path that DOES deliver the message
(a ``updates.getDifference`` replay, a second session or worker, a client
upgrade) is still excluded.

Contract:

* **Exact identity, never a pattern.** Only the ``(chat_id, message_id)`` pair
  Telegram assigned to the message this process sent is recorded — never the
  text, the destination alone, a time window, a length, a cadence or a word. A
  manual message with identical text, or a manual message in the same chat, has
  a different message id and stays eligible.
* **Trusted origin only.** The recording call is made by the tool from
  ``ToolContext.extra`` (written by the coordinator from runtime state), never
  from model output: a task argument, the message text and any user-controlled
  metadata can neither set the marker nor choose what is recorded.
* **Bounded and lifetime-safe.** At most ``MAX_ENTRIES`` pairs are kept for at
  most ``TTL_S`` seconds, pruned on every access. An expired pair simply stops
  suppressing — it is never resurrected.
* **Honest failure.** A send that raised records nothing; a send Telegram
  accepted but returned without a usable identity records nothing and says so,
  rather than inventing an association.
* **Process-local, no new infrastructure.** One bounded mapping on the loop that
  sends and evaluates: no table, no client, no task, no timer, no polling.
"""
from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Any

logger = logging.getLogger(__name__)

#: How long a recorded identity keeps suppressing. Long enough to cover a
#: difference replay or a retried delivery, short enough that the mapping stays
#: a recent-history window rather than an unbounded log.
TTL_S = 1800.0

#: Hard bound on recorded identities (the engine's own dedup guard is 512).
MAX_ENTRIES = 512

_registry: "OrderedDict[tuple[int, int], float]" = OrderedDict()


def reset_scheduled_sends() -> None:
    """Clear the registry (tests and process recovery)."""
    _registry.clear()


def _valid_chat_id(value: Any) -> bool:
    """A chat id Telegram can address: a non-zero integer, never a bool."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value != 0
    )


def _valid_message_id(value: Any) -> bool:
    """A message id: a strictly positive integer, never a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _prune(now: float) -> None:
    for key in [k for k, stamp in _registry.items() if now - stamp > TTL_S]:
        _registry.pop(key, None)
    while len(_registry) > MAX_ENTRIES:
        _registry.popitem(last=False)


def note_scheduled_send(sent: Any) -> bool:
    """Record the identity of a message a scheduled occurrence just sent.

    ``sent`` is the plain dict the Telegram facade returns for a send
    (``{"id": ..., "chat_id": ..., ...}``). Returns ``True`` only when an exact
    identity was recorded; anything unusable is reported and dropped, so a
    failed or unidentifiable send can never leave suppression state behind.
    """
    if not isinstance(sent, dict):
        logger.info("[SCHEDULED_ORIGIN] send result carried no message identity")
        return False
    chat_id = sent.get("chat_id")
    msg_id = sent.get("id")
    if not _valid_chat_id(chat_id) or not _valid_message_id(msg_id):
        logger.info("[SCHEDULED_ORIGIN] send result had no usable chat/message identity")
        return False
    now = time.monotonic()
    _prune(now)
    key = (chat_id, msg_id)
    _registry[key] = now
    _registry.move_to_end(key)
    _prune(now)
    return True


def is_scheduled_message(chat_id: Any, msg_id: Any) -> bool:
    """Whether this exact message was emitted by a scheduled occurrence.

    Read-only and idempotent: a duplicate or reordered delivery of the same
    message is still refused, and a different message is never affected.
    """
    if not _valid_chat_id(chat_id) or not _valid_message_id(msg_id):
        return False
    _prune(time.monotonic())
    return (chat_id, msg_id) in _registry
