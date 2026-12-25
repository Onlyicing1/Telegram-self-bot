# AGENTS.md — LifeOS Telegram Self-Bot

> **This file is the single source of truth for the LifeOS repository.**
> Future AI sessions must read this document first before inspecting source
> files. If the code and this document disagree, the code is authoritative
> and this document must be updated.

---

## 1. Project Overview

LifeOS is a **headless Telegram self-bot** (userbot) that runs as a single
Python `asyncio` process. It uses **Telethon** with a `StringSession`
(never file-based, never interactive) to operate the owner's own Telegram
account. A **FastAPI** micro-server runs in the same process to serve
`/health` (Render/health checks) and a read-only React dashboard.

The user interface is **Glass UI first**: an inline panel system opened via
`Menu` and rendered through an optional helper bot. There is exactly ONE
text command (`Menu`, literal word — no dot prefix); everything else is a
panel/action/input or a natural-language AI request addressed to the
assistant (default trigger `Nova`).

Core subsystems:

1. **RuntimeSupervisor** — the single recovery authority. Owns the self-client
   run loop, heartbeat, keepalive, failsafe, helper bot, profile scheduler,
   web server, and all reconnect/rebuild/full recovery layers.
2. **Save Engine** — Deep Save only (download → re-upload as a NEW Saved
   Messages message) with structured metadata persisted in Supabase (or an
   in-memory fallback).
3. **Profile Engines** — Bio (`about`) and Username (`first_name`), sharing a
   single parameterized `ProfileEngine` and one shared minute-boundary
   scheduler.
4. **AI Runtime** — provider abstraction (OpenAI, Gemini, OpenRouter, Groq,
   Cerebras, Mistral, Dummy), trigger/reply activation, and a tool layer that
   wraps the service layer.
5. **Utility panels** — Retrieve, Delete, Discover (list/find), Database,
   Settings, Health, and Context panels, all reached through `.menu`.

**Tech stack:** Python 3.11 · Telethon · FastAPI · Uvicorn · Supabase
(optional) · React 18 + Vite 5 + Tailwind CSS 3 (dashboard).

---

## 2. Repository Layout (backend)

```
backend/
├── main.py                          # asyncio entry point + crash diagnostics
├── config.py                        # env loader (hard-fail required, default optional)
├── requirements.txt
│
├── runtime/                         # recovery + supervision (see §4)
│   ├── supervisor.py                # RuntimeSupervisor — single recovery authority
│   ├── heartbeat.py                 # 30s snapshot + invariant checks
│   ├── keepalive.py                 # RPC keepalive pings
│   ├── failsafe.py                  # last-resort all-signals-frozen hard reset
│   ├── task_guard.py                # immortal_create_task / guarded_create_task
│   ├── operation_watchdog.py        # guarded_await — operation-level timeout utility
│   ├── tg_retry.py                  # tg_rpc helper (dormant in prod, tested)
│   ├── startup_check.py             # run_startup_checks (dormant in prod, tested)
│   ├── crash_diagnostics.py         # exit-reason + crash snapshot capture
│   ├── save_trace.py                # opt-in [SAVE_TRACE] stage + line tracing
│   ├── diagnostics.py, health_check.py, memory_cleanup.py, states.py, tracer.py
│
├── bot/
│   ├── client.py                    # Telethon self-client factory (StringSession)
│   ├── router.py                    # register_all() wires every handler
│   └── handlers/
│       ├── guard.py                 # is_owner() — single permission gate
│       ├── misc.py                  # Menu (mother panel) + settings/health/context panels
│       ├── save.py                  # Deep Save panels/actions/inputs (no forward)
│       ├── retrieve.py              # saved-items browser panels (under Save)
│       ├── delete.py                # delete panels/actions/inputs
│       ├── discover.py              # list + find panels
│       ├── database.py              # database maintenance panel
│       ├── bio.py                   # Bio profile panels
│       ├── username.py              # Username profile panels
│       ├── ai.py                    # AI config/status panels + AI trigger config inputs
│       └── ai_unified.py            # canonical trigger/reply AI activation
│
├── profile/                         # shared Bio/Username engine
│   ├── engine.py                    # ProfileEngine (parameterized about/first_name)
│   └── scheduler.py                 # ONE shared minute-boundary scheduler
├── bio/engine.py                    # thin Bio wrapper over ProfileEngine
├── username/engine.py               # thin Username wrapper over ProfileEngine
│
├── services/                        # business logic (handlers/tools delegate here)
│   ├── save_service.py              # execute_save (Deep Save pipeline) + link save
│   ├── retrieve_service.py, delete_service.py, discover_service.py,
│   ├── database_service.py, settings_service.py, organize_service.py
│   ├── bio_service.py, username_service.py
│
├── ai/                              # AI runtime (providers, tools, conversation, memory)
│   ├── providers/                   # factory + registry + per-provider modules
│   ├── engine/                      # engine, dispatcher, hooks, metrics
│   ├── tools/                       # Tool base, registry, executor, per-domain tools
│   ├── conversation/                # session, history, context builder
│   ├── memory/                      # short/long/permanent memory
│   ├── persistence.py, diagnostics.py, config_store.py
│
├── helper/                          # Glass UI machinery
│   ├── client.py                    # optional helper bot factory
│   ├── inline_engine.py             # inline panel dispatch + self/helper refs
│   ├── inline_sender.py             # send_inline_panel + input listener
│   ├── input_state.py               # per-owner pending-input state
│   ├── panel_registry.py, panels.py, panel_render.py, lifecycle.py,
│   ├── session_manager.py, rpc_timeout.py,
│   ├── progress.py (shared five-segment bar), save_progress.py (Save reporter)
│
├── telegram_api/                    # typed RPC wrappers over the self client
├── db/client.py                     # Supabase singleton + in-memory fallback
├── health.py                        # runtime health timestamps/telemetry
├── diagnostics.py                   # runtime diagnostics helpers
├── observability/                   # stats, health snapshot, crash report, maintenance
└── web/app.py                       # FastAPI: /health, /api/*, static SPA, /guide
```

`guide/` (repository root) is the **public guide website** — a standalone
static site (`index.html`, `styles.css`, `search.js`, `guide.js`) that renders
with no build step, no credential and no backend call. It is documentation
only and is deliberately outside the runtime: nothing in `backend/` depends on
it beyond the read-only `/guide` static mount in `backend/web/app.py`.

---

## 3. Entry Point & Lifecycle (`backend/main.py`)

`python -m backend.main` does:

1. `config.load()` — hard-exits on missing required vars.
2. Install crash diagnostics (signal handlers, exception hooks, `atexit`).
3. Create `RuntimeSupervisor(cfg)` and call `await supervisor.start()` with up
   to 5 retries (exponential backoff) before `sys.exit(1)`.
4. Wait on `supervisor.shutdown_event`; on signal, `supervisor.stop()` runs the
   deterministic shutdown of all tasks, profile scheduler, helper, and self-client.

`RuntimeSupervisor.start()` is the real startup authority: it connects and
authorizes the self client, registers handlers via `router.register_all()`,
starts the optional helper bot, resumes the profile scheduler, starts the web
server, heartbeat, keepalive, and the immortal self-client run loop.

---

## 4. Runtime Stability & Recovery

`RuntimeSupervisor` (`backend/runtime/supervisor.py`) is the **single recovery
authority**. No other module owns connection lifecycle or recovery decisions.

Key facts:

- **Single connection ownership** — `_run_loop()` runs
  `client.run_until_disconnected()`; `_trigger_reconnect()` first stops the run
  loop, then disconnects/connects, then restarts it. `_run_loop` yields (breaks)
  when it detects `_recovery_lock.locked()`, so an intentional recovery
  disconnect is never fought as an unexpected permanent death.
- **Recovery lock** — all reconnect/rebuild/full recovery transitions serialize
  through `self._recovery_lock` (`asyncio.Lock`).
- **Reconnect cooldown** — successful lightweight reconnects set a monotonic
  `_reconnect_cooldown_until` (`_RECONNECT_COOLDOWN` seconds); subsequent
  `_trigger_reconnect()` calls no-op during cooldown. This prevents reconnect
  storms.
- **Heartbeat** (`backend/runtime/heartbeat.py`) — every 30s logs a structured
  snapshot. It triggers recovery ONLY on real invariants:
  - `READY_BUT_DISCONNECTED` when the self client is down, or when the helper
    is down **and** `helper_enabled=True`. A disabled helper
    (`helper_connected=False`, `helper_enabled=False`) is a valid state and
    never triggers reconnect.
  - `EVENT_DISPATCH_STALLED` only when updates ARE arriving but no event was
    dispatched for the threshold. A quiet/idle account (no updates, no
    callbacks) is **normal** and is never treated as a stall.
- **Keepalive** pings Telegram RPCs so a healthy-idle account still proves the
  connection is alive.
- **Failsafe** (`backend/runtime/failsafe.py`) — independent last-resort
  monitor; if all four signals (loop progress, heartbeat, update, RPC) stay
  frozen past the threshold, it schedules `_hard_reset_runtime()` via
  `guarded_create_task`.

Dormant paths (source-verified, left in place because they contain useful
logic or are under test — see INVESTIGATION.md):
- `backend/runtime/startup_check.run_startup_checks` (tested, not called in prod).
- `backend/runtime/tg_retry.tg_rpc` (tested, not called in prod).

---

## 5. Command & Activation Reference

All handlers fire on `events.NewMessage(outgoing=True)`. Every handler calls
`is_owner(event, owner_id)` first; non-owners are silently ignored.

### Text command (exactly one)

| Command | Pattern | Behavior |
|---|---|---|
| `Menu` | exact equality (`raw_text == "Menu"`, no regex) | Opens the Glass UI mother panel (inline via helper bot; falls back to edit-in-place text if the helper is unavailable). Matching is exact equality on the raw outgoing text — the decorative Glass UI font never affects the command. |

The legacy dot command `.menu` has been removed (no hidden alias).
Legacy text commands (`.ping`, `.help`, `.save`, `.del`, `.bio`,
`.username`, `.ai`, ...) have been removed.

### AI activation (no dot command required)

`backend/bot/handlers/ai_unified.py` is the **single canonical** AI activation
handler. It fires on every outgoing non-dot message and supports:

1. **Trigger mode** — message starts with the configured trigger word
   (default English trigger `Nova`, e.g. `Nova <text>`); the trigger is
   stripped and the rest is the prompt.
2. **Reply-aware trigger** — a reply to a message using the trigger word; the
   replied-to content is injected as context.
3. **Reply-to-AI** — replying to a known AI message with plain text activates
   the AI with that text (continuation).

The AI is the **only** component that interprets natural-language intent.
The model decides whether a request is immediate or durable, whether it is a
save / search / tagging / task request, and which tool applies; it emits a
**native tool call** (or a JSON action object). Local code never reads the
owner's message to choose a capability: there is no command parser, no
recurrence/cadence detector, and no provider-free fast path. Deterministic code
validates that proposal (`validate_action` / `resolve_tool_calls`), bounds it,
and executes it through `ToolRegistry` → `ToolExecutor` → the shared service
layer — an execution interface, never just a text response.

### Glass UI (primary interface)

`Menu` opens the mother panel. Registered top-level panels:

- **Save** (`📥`) → **Deep Save** → **Reply Mode** or **link**; plus **Stash**
  (the saved-items browser; its panel and callback are still named `retrieve`).
  Stash keeps its single-item preview path and adds a bounded **multi-select**
  view: every listed row toggles the EXACT save code it presented, the
  per-owner selection survives pagination and is capped/expiring
  (`backend/helper/selection_state.py`), and the selected items can be sent to
  the chat or deleted together through the SAME single-item service operations
  (`retrieve_service.do_bulk_send` / `do_bulk_delete`), each behind an explicit
  confirmation panel with an honest per-item report.
- **Delete** (`🗑`) → reply-from / recent / manual-id modes.
- **List** (`📋`) and **Find** (`🔍`) — browse/search saved items.
- **Database** (`🗄`) — DB maintenance.
- **AI** (`🧠`) — provider/model/settings/status/diagnostics + trigger-word config;
  its Settings surface links to Model fallback (automatic fallback on/off,
  consecutive-failure threshold, quarantine duration).
- **Taskloom** (under AI) — the task list keeps its detail view and adds a
  bounded multi-select view: each row toggles the exact task id at the version
  rendered on that page, selection survives pagination, and Pause / Resume /
  Complete / Delete appear only when at least one selected task can accept that
  operation. Every bulk action re-reads each target through
  `TaskManagementService` and uses its CAS version; Delete has a dedicated
  confirmation and reports per-item outcomes. The same
  `backend/helper/selection_state.py` store serves Stash and Taskloom with
  separate owner/feature scopes.
- **Profile** → **Bio** (`🧬`) and **Username** (`👤`).
- **Cipher** — *Private Communications*: **Private Messages**, **Ghost Seen**, and
  **Anti-Edit / Anti-Delete**. Each keeps its own `panel:*` callback family and is
  reached only through this category; the grouping is navigation only, so
  Anti-Edit / Anti-Delete keeps its existing private-chat capture scope.
- **Settings / General**, **Context Panel**, **Health Dashboard**.
- **Appearance** — the owner's personalization, kept out of Settings: a
  shared static header and per-main-page title/body overrides for exactly the
  top-level pages. Values are three `panel_settings` columns owned by
  `settings_service` (`appearance_*`) and composed centrally by
  `backend/services/appearance_service.py` at the panel render boundary, so
  dynamic results, pickers and confirmations are never rewritten. Panels are
  text-and-buttons only: no image, photo result, uploaded media, Storage
  object, URL or web-page card is ever part of a panel, and there is no
  image endpoint or preview route. The Helper Bot is the only editor of this
  panel. See §31.3 part 15 of `DATABASE_ARCHITECTURE.md` and
  `IMPLEMENTATION_REPORT.md`.

Actions (`action:*`), panels (`panel:*`), and inputs (`input:*`) are registered
through `backend/helper` registries and dispatched by `panels._callback_router`.

**Panel ordering rule (G1-A).** Every panel composes in this order:

1. Its primary action first.
2. Related controls grouped together.
3. Item-specific controls next to their item where Telegram's keyboard layout
   permits (a separate control row when it does not).
4. Contextual bulk actions after the items they affect and before navigation.
5. Navigation and pagination last, using the shared registry glyphs.
6. No competing or redundant buttons; stay compact without hiding a necessary
   operation.

This is an ordering rule, not a second panel API: `InlinePanelBuilder`,
`panel_registry`, callback namespaces and the Appearance render boundary stay
unchanged.

**Callback admission contract** (`backend/helper/callback_gate.py`):

- **Acknowledge first.** A delivered `CallbackQuery` is answered before any
  session lookup, database read, render or edit, so the client's progress state
  never waits on handler work. A refused answer is recorded and the click still
  runs.
- **One FIFO turn per panel.** Clicks on the same `(chat_id, msg_id)` run one at
  a time in arrival order; clicks on different panels never wait for each
  other. A click that queued behind a close is dropped (`dropped:panel-closed`),
  and one that cannot take its turn is dropped with `dropped:panel-busy` and a
  log line — never executed later against a panel it no longer matches. The
  wait is `DEFAULT_TURN_WAIT_S` (20s) plus `PER_PENDING_WAIT_S` per click already
  queued, capped at `MAX_TURN_WAIT_S` (120s, Telegram's own callback lifetime),
  so the tail of a burst is never dropped for being queued behind clicks that
  are themselves progressing.
- **Duplicate suppression by Telegram's `query_id`** — a re-delivered query runs
  once and is still answered; two genuine clicks are two queries and both run.
  No debounce window, no rate limit, no silent discards.
- **The turn covers the handler, never the paint.** The per-panel turn is
  released as soon as the handler has applied its state change and built its
  view; the Telegram edit happens afterwards. A queued click therefore never
  waits for an edit it is about to supersede (this was the remaining burst
  cost: N clicks used to mean N serialised edit round trips on one message).
- **One writer per message, newest view wins.** `callback_gate.PanelPainter`
  (`painter` / `forget_painter`) keeps at most ONE pending view per
  `(chat_id, msg_id)`, paints the newest, never runs two edits on one message
  at once, and lets the first click's task paint the latest view the queue
  produced. A view superseded before it was painted is recorded (`coalesced`)
  — the click itself is still applied exactly once, and only a *paint* can be
  dropped. `panel:_nav:close` forgets the writer so nothing paints a closed
  message afterwards.
- **Every accepted click is accounted for** by one `[CALLBACK] timing` line and
  one outcome (`completed` / `failed` / `cancelled` / `rejected:*` /
  `dropped:*`). The line reports `ack_ms` (receipt → answer), `ack_rpc_ms` (the
  answer RPC itself), `wait_ms` (answer → dispatch), `work_ms` (dispatch →
  handler done), `paint_ms` (handler done → paint done, 0 when superseded),
  `total_ms`, plus what the click actually cost: `db`/`db_ms` (observed at
  `db.client.run_sync_db`), `edits`/`edit_ms` (observed at
  `panels._safe_edit`), `state_ms` and `coalesced`. Callback data is logged
  truncated to 64 characters; no message content or credentials.
- **The lifecycle lock never spans a Telegram round trip.**
  `PanelLifecycleManager.close_panel` / `timeout_panel` release every resource
  under the lock (`_cleanup_state_locked`, synchronous) and then perform the
  closing edit outside it (`_close_message`). Holding it across the edit
  serialised unrelated panel create/close operations process-wide.
- **The Stash selection view is snapshot-backed.** `retrieve.py` keeps a bounded
  (8 pages, 60s, per owner) snapshot of the pages it rendered, so a tick is
  validated and labelled from the rows its own button came from instead of
  re-reading the database (`load_saved_item` + `list_saves` = 4 round trips). A
  snapshot is invalidated on a new selection session, on cancel, after a bulk
  delete, and whenever a verified lookup contradicts it; `retrieve_service`
  still re-verifies owner + existence for every code before any bulk side
  effect, so a stale entry can only cost an honest "no longer in your saved
  items" report.

---

## 6. Save System (Deep Save only)

There is **no Forward Save**. The Save path must never call
`client.forward_messages(...)` and must never import/emit a
`ForwardMessagesRequest`. Forwarding exists only inside retrieval
(`retrieve_service.do_retrieve` re-sends a saved asset to a chat).

Deep Save pipeline (`backend/services/save_service.py::execute_save`):

```
source message
  → download media to a safe local/temp buffer
  → validate the download (non-empty, within limits)
  → upload as a NEW message to Saved Messages
  → extract the new message metadata (saved chat/msg id)
  → persist the record in the DB (after upload)
  → return an honest result string
```

- **Glass UI flow**: `Menu` → Save → Deep Save → Reply Mode → reply to the
  target message. The handler reads `reply_to_msg_id` from the owner's reply,
  then **deletes that trigger message immediately** — before the target lookup,
  the transfer and persistence (`_delete_trigger_message`) — and passes the
  target object to `execute_save`; never the user's reply, never a message
  inferred from chat history. Deletion is attempted exactly once, only that id,
  and a refused deletion is logged and swallowed so it cannot cancel the save.
- **Reply-mode timeout**: the pending-input listener uses `timeout=None` for
  Deep Save reply mode, so large transfers are not cancelled by a blanket
  timeout. The separate 120s pending-input **state expiry** is unchanged.
- **AI Save tool**: `SaveTool` marks `long_running=True`; the
  `ToolExecutor` skips the generic 10s tool timeout for long-running tools.
- **Albums are ONE saved item**: a source carrying `grouped_id` is resolved to
  its FULL, bounded member set by `resolve_album_messages` (the selected id ±
  the 10-item album cap, keeping only messages whose `grouped_id` and chat
  match, deduped by id and ordered by id). `_deep_save_album` then downloads,
  validates and uploads each member (`client.upload_file`) and sends the
  uploaded members as ONE real Telegram album (a single grouped `send_file` of
  `InputMedia` items — never N independent messages). The album gets ONE save
  code, ONE `saved_items` row and ONE caption (the metadata block on the
  album's first message only); the row's `media_type` is `Album`, `file_size`
  is the album total, and `saved_msg_id` is the album's FIRST destination
  message — its `grouped_id` identifies the rest (see
  `resolve_saved_album_messages`). The album's own text policy: member captions
  in album order, each distinct caption once, blank-line separated, bounded
  with an explicit `…`. A failure before the album is sent leaves nothing in
  Saved Messages and no row; a partial album Telegram creates is removed
  again; an over-limit member refuses the WHOLE album before any transfer.
  Progress is per member (`File i/N`) from that member's own bytes.
  Retrieval forwards every member, and deletion resolves and deletes every
  member (never the anchor alone), refusing instead of leaving orphans.
- **View-once / expiring media**: Telegram's `ttl_seconds` value (the
  `0x7FFFFFFF` view-once sentinel or any other positive TTL) is CLASSIFIED by
  `media_ttl_seconds` / `ephemeral_media_kind` but never decides anything: such
  media is downloaded, uploaded and persisted exactly like media without a
  TTL, in `_deep_save_one` and in every album member. The classification is
  kept only as safe `[SAVE_TRACE]` evidence (`ephemeral_guard`,
  `member_N_ephemeral`); there is no refusal branch and no bypass to maintain.
- **Transfer progress**: `execute_save` / `execute_link_save` accept an optional
  `progress` observer (`SaveProgressEvent`, real Telethon byte counts). Both
  Glass inputs bind
  `backend/helper/save_progress.py::SaveProgressReporter` to ONE existing-to-the-
  owner message and edit it in place; no update is ever a new message. **Reply
  Mode** reuses the panel it armed: `_panel_coords` captures its exact chat id +
  message id, `inline_engine`/the callback carries Telegram's inline-message
  identifier when the click was an inline one, both ride the pending input, and
  the same message shows target resolution, every milestone and the terminal
  result. Editing goes through
  `backend/helper/panel_edit.py::ExistingPanelEditor`: the panel was sent by the
  owner's own account (an inline panel result is sent by the requesting client)
  with the Helper Bot as its `via_bot`, so the Helper Bot edits its own panel
  with `messages.editInlineBotMessage` (`edit_message(inline_id, text=…)`) and
  the self client edits the same message through `(chat_id, msg_id)` when no
  identifier reached the handler or the inline edit was refused. A status line
  passes no `buttons` on either path, so the keyboard is preserved; neither
  ever sends a message, and a panel that cannot be addressed runs the save
  without UI rather than adding one. A per-panel generation makes the newest
  Save operation its only writer, and any click on the panel supersedes a
  background writer.
  **Finished panel**: a successful Reply Mode save replaces the progress bar
  with the item's real details (code, type, filename) and, once, the next
  actions in this order — **Edit this item** (`panel:retrieve_item:id:<code>`,
  the item's own detail/edit panel resolved by the code that was just issued),
  **Save another item** (`panel:save:type:d`, the existing Save selection
  flow), **Show the saved items** (`panel:retrieve_saved`), **Home** and
  **Close** (`panel:_nav:home` / `panel:_nav:close`). Labels are registry glyphs
  + plain text (`backend/helper/symbols.py`), never emoji. Every row is
  `PRIMARY`: Telegram has exactly three styles and `backend/helper/styles.py`
  reserves green for confirmation and red for cancellation, so navigation is
  not (and cannot be) coloured apart from an action. The reporter is closed
  without an edit of its own (so a late byte callback cannot overwrite the
  finished panel) and then the details AND the actions are written in ONE
  edit — there is no text-only result that the buttons later catch up with.
  Only the Helper Bot's inline edit can replace a bot keyboard: on the
  self-client fallback the panel gets one text-only edit with the details and
  keeps the keyboard it found, with no actions. A refused terminal inline edit
  therefore degrades to the same message's details. A failed save renders its
  honest error and no actions.
  **Save by Link** has no panel to keep, so it first creates ONE dedicated
  Loading/status message with the SELF client (`_start_status`, in the chat the
  owner typed in) immediately after the link arrives and BEFORE it is parsed or
  resolved, then edits that message. Rendering is the shared five-segment bar
  (`backend/helper/progress.py::render_progress_bar`, also used by the model
  tester); cadence is `50/100` at or below 10 MiB and `20/40/60/80/100` above
  it, independently per download/upload phase and per album member
  (`File i/N`), after a truthful phase-start line (0%, or no percentage when
  the size is unknown). An unknown size gets a truthful 100% at the boundary;
  repeated renders are skipped, an edit failure never aborts the transfer, and
  the terminal result closes the reporter first, so a late event can never
  overwrite it. A caller with no progress surface (the AI tools, missing panel
  coordinates, or a failed send) passes no reporter.
- **Save by Link**: `parse_link_target` is the ONE link parser —
  `https://t.me/<username>/<id>`, `https://t.me/c/<chat>/<id>` and the app's
  own `tg://openmessage?user_id=<id>&message_id=<id>` URI (also
  `chat_id`/`channel_id` with `message_id` or `post`). `tg://` is parsed as a
  URI, never fed to the HTTP regex. Resolution is the ordinary authenticated
  path only (`_fetch_linked_message`): the peer is resolved from the session
  cache, then explicitly, then from the account's OWN bounded dialog list (a
  `StringSession` persists no entities, which is why an id that parsed still
  failed to resolve); when the peer stays unknown the message is read with
  Telegram's peer-less lookup and accepted ONLY if its peer is the requested
  one. The resolved message is validated against the requested id AND peer.
  Unknown peer, missing message, lookup failure and id/peer mismatch are
  reported distinctly (`LinkResolutionError` kinds); nothing is guessed and no
  access rule is bypassed. A linked album goes through the same album pipeline
  (its window is read through the message's own peer).
- **Diagnostics (opt-in, OFF by default)**: `SAVE_TRACE` enables
  `backend/runtime/save_trace.py` for one save attempt — structured
  `[SAVE_TRACE]` stage events plus real line events for the whitelisted Save
  functions of the SAME asyncio task only. Bounded by
  `DEFAULT_MAX_EVENTS`/`DEFAULT_MAX_DURATION_S` (a bound writes one
  `TRUNCATED` record and restores the previous tracer); the tracer is also
  restored on success, exception, cancellation and timeout, and a trace
  failure can never change a save result. Records carry `id`, `seq`,
  `elapsed_ms`, `stage`, `kind`, `mod`/`func`/`line`, `outcome` and safe
  evidence only: the link, chat/user/message ids and any content are never
  logged (ids appear as `fp:<hex>` process-local fingerprints). This is
  instrumentation — it never classifies or decides anything.

**Save code format:** short, human-readable codes — `S` + 4 characters
(e.g. `S0001`, or a random `SXXXX` on collision). No `SV-NNNNNN` format.

---

## 7. Profile Engines (Bio + Username)

Bio and Username are thin wrappers over a shared, parameterized
`ProfileEngine` (`backend/profile/engine.py`):

- **Bio** updates the Telegram `about` field; state table `bio_state`; state
  key `last_bio`. Default template: `🕒 {time} | 💭 {mood}`.
- **Username** updates `first_name`; state table `username_state`; state key
  `last_name`.

`backend/profile/scheduler.py` runs **one shared minute-boundary scheduler**.
Each engine registers its active flag via `set_engine_active`; the scheduler
stops only via `stop_if_idle()` when **no** engine is active. Turning Bio OFF
does not stop Username, and vice versa.

Public wrappers (`bio/engine.py`, `username/engine.py`) preserve the
`about`/`first_name` field distinction, default templates, and public
`start/stop/is_running` interfaces.

---

## 8. Database Layer (`backend/db/client.py`)

Singleton Supabase client with an automatic in-memory fallback. Every public
function wraps its Supabase call in `try/except`; on any failure it logs a
warning and uses the in-memory fallback. The bot never crashes due to a DB
error.

- Writes go through the **service-role key** (bypasses RLS). The anon key is
  read-only and only used by the dashboard (via the backend API).
- Tables: `saved_items`, `bio_state`, `username_state`, `bot_logs` (and AI
  tables). See `DATABASE_ARCHITECTURE.md` and `supabase/migrations/`.
- `get_next_save_code()` is atomic (`asyncio.Lock`) and returns the short
  `S####` format.
- Heavy Supabase calls run via `asyncio.to_thread` with a bounded timeout so
  they cannot block the event loop.
- A confirmed provider restriction (`exceed_egress_quota`) is handled by ONE
  process-wide breaker (`backend/db/restriction.py`) at the shared PostgREST
  transport and at `run_sync_db`: requests fail fast with `SupabaseRestricted`
  inside a bounded window (60 s, doubling to a 900 s cap) with exactly ONE
  recovery probe when it expires. A verified response clears it; a straggler
  success never does. Repositories keep their existing fallback, and
  `FALLBACK_REASON_RESTRICTED` keeps a quota refusal distinct from an outage in
  the task surfaces.

---

## 9. AI System

- **Entry point**: trigger/reply activation (via `ai_unified.py`), which
  delegates to `_execute_ai`. Default English trigger word is `Nova`.
- **Conversation scope**: one runtime session per `(owner, chat)`, persisted
  as `owner-<id>-chat-<chat_id>`. Two chats of one owner never share history.
  The reply resolver keys on `(chat_id, message_id)` for the same reason:
  Telegram message ids are unique only inside one chat. A reply to a non-AI
  message carries the actual bounded text (2000 chars) plus its `reply_to`
  chain: at most 15 messages TOTAL (the replied-to one included), read one
  bounded `get_messages(chat_id, ids=…)` per hop inside the same chat (3 s per
  hop, 6 s whole walk, no history scan), rendered oldest → newest. The walk
  stops at no parent, the limit, an unavailable message, a hop that belongs to
  another chat or another id, a repeated/cyclic id, a failed read, or the
  deadline. History written before this scope under `owner-<id>` has no
  chat attribution, so it stays in the database and is never restored or
  misattributed to a chat.
- **Native tools**: the dispatcher passes OpenAI-format tool definitions to
  providers (Gemini translates them to `functionDeclarations`), so the model
  emits real function calls that the `ToolExecutor` runs.
- **Providers**: `dummy`, `gemini`, `openai`, `openrouter`, `groq`,
  `cerebras`, `mistral`, `zai`, `sambanova`, `nvidia`, `cohere`,
  `siliconflow`, `fireworks`, `nararouter` (OpenAI-compatible gateway,
  base URL `https://router.bynara.id/v1`), `cloudflare` (Cloudflare
  Workers AI, OpenAI-compatible and ACCOUNT-SCOPED: the endpoint is
  `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1`, so
  both `AI_CLOUDFLARE_API_TOKEN` and `AI_CLOUDFLARE_ACCOUNT_ID` are
  required before the factory registers it), and `you` (web-search
  capability, never a chat engine). Provider selection and fallback live
  in `backend/ai/providers/`.
- **Shared automatic model fallback**: `ProviderManager` remains the single
  owner of selection, retry, cooldown and quarantine. A manual Task model route
  stores only one primary `(provider, model)` plus the Automatic Fallback
  on/off boolean (`{mode:'manual', provider, model, fallback}`). Task creation,
  Task editing and the Update Bio flow expose only that on/off toggle (plus
  primary model selection) — never fallback-model selectors, lists, ordering,
  scope controls or extra fallback questions. Legacy stored
  `fallback_scope`/`fallbacks` fields are tolerated on read, ignored by
  runtime, and stripped by validated writes; they never restrict the shared
  pool and no database migration is needed. The selected primary model is
  always tried first. When Automatic Fallback is enabled (both the task toggle
  and the global Automatic Fallback switch are on), the manager automatically
  appends eligible candidates proven `AVAILABLE` by Model Testing
  (`model_tester._feed_production_candidates` → `set_model_candidates`,
  persisted in the existing `ai_model_candidates:v1` `bot_settings` document
  and restored at boot). The pool is discovered dynamically on each request,
  ordered with the primary provider first, deduplicated, excludes the primary,
  and is bounded to at most 3 shared candidates per request. When either the
  task toggle or the global Automatic Fallback switch is off, a manual route
  is primary-only and never switches models; auto routing (`{}`) is governed
  by the global switch. Untested, failed, disabled, unconfigured (missing
  credentials), unavailable, cooling, quarantined, tool/JSON-incompatible and
  already-attempted-in-this-execution models are never selected, and provider
  capabilities/tools are checked per request. Existing retry, cooldown,
  quarantine and failure diagnostics are preserved. Each candidate decision is
  logged with `TASK_MODEL_ROUTING_CANDIDATE` and the pool summary with
  `TASK_MODEL_ROUTING_POOL` (provider/model ids, decisions and reasons only —
  never prompts, content or credentials). Exhaustion metadata keeps the
  distinct skip reasons (`cooling_down`, `quarantined`, `disabled`,
  `unhealthy`, `credentials_missing`, model-scoped reasons) and
  `exhaustion_reasons`. Routing evidence records the configured primary,
  `fallback_enabled`, `automatic_fallback_enabled`, the actual provider/model,
  `fallback_occurred`/`fallback_reason` and bounded attempts; legacy
  `configured_fallbacks`/`fallback_scope` fields are not emitted. Prepare-ahead
  execution stores its bounded routing record in mutable
  `result_metadata.model_routing` together with the prepared action; the
  occurrence's top-level `model_routing` snapshot stays immutable. The health
  tracker keeps per-provider state AND per-model failure streaks/quarantine:
  repeated consecutive failures quarantine that `(provider, model)` for the
  configured duration; success resets the streak; expiry makes the primary
  eligible again. Model-scoped rate limits/timeouts cool or quarantine only the
  pair, while auth, account quota and multi-model provider outages keep
  provider-wide scope. The owner sets Automatic Fallback, Consecutive Failures
  Before Quarantine and Quarantine Duration in Settings → AI → Model Fallback;
  values persist in the existing `ai_automatic_fallback:v1` `bot_settings`
  document (`backend/ai/fallback_settings.py`), apply to the live manager
  immediately and load at boot — no schema change, env change or redeploy.
- **Per-model fallback evidence**: capability flags are provider-wide, but a
  discovery-fed pool is per model. `ProviderManager` therefore remembers two
  pieces of per-pair evidence, both bounded and both about ONE model: a model
  that rejected tool/function calling leaves only tool-requiring pools for 1 h
  (plain chat keeps it), and a model whose id is missing/retired (404, or a
  400/422 whose own message names it) is unavailable for 1 h. When a 429 proves
  the REQUEST itself is above the provider's own token-per-minute limit
  (`Requested > Limit`), that pair is marked and the remaining models of the
  SAME provider are skipped for that one `chat()` call only — never a
  provider-wide cooldown, so a later request still reaches its other models. An
  HTTP 413 (context window) marks only the pair and keeps siblings eligible: a
  token budget and a context window are separate categories. Retry, cooldown,
  quarantine and fallback order stay owned by `ProviderManager`.
- **Web search capability**: the `exa` provider (Exa Search API,
  `POST https://api.exa.ai/search`, env `EXA_API_KEY`) is a retrieval
  capability, not a chat LLM — it is never selected as a reasoning engine
  and serves results only through the `web_search` tool
  (`backend/ai/tools/websearch.py`). A confirmed billing (402) or
  authentication (401/403) failure disables it through the shared health
  tracker and is latched in the adapter, so it is never retried.
- **Web fetch capability**: the READ_ONLY `web_fetch` tool
  (`backend/ai/tools/webfetch.py` → `backend/services/web_fetch_service.py`)
  reads one public http(s) URL supplied by the owner. Every URL and redirect
  target is validated (http/https only, standard port only, no embedded
  credentials, no localhost/metadata hostnames, DNS answers and IP literals
  must be globally routable). Each connection is pinned to the validated IP
  while the Host header and TLS SNI/hostname verification stay the real
  hostname, so DNS rebinding and redirect bypasses fail closed. No cookies,
  Authorization header, proxy environment or referer are sent. URL length,
  response bytes, parser work, timeout, redirect count and content types
  (`text/html`, `application/xhtml+xml`, `text/plain`, identity encoding)
  are bounded; errors carry fixed bounded text only. Extracted title, main
  readable text, final URL and source metadata return to the model as
  clearly marked UNTRUSTED data — page content never becomes system
  instructions, permissions, or commands. No login, forms, browser
  automation, database change or new dependency.
- **Per-chat AI interaction modes**: the effective mode is resolved per chat from one global default plus independent per-chat overrides (with Inherit / Default), stored in the existing `ai_chat_interaction_mode:v1` `bot_settings` document (`backend/ai/chat_modes.py`). No new table or schema change is used; configured chats have no fixed count cap and are managed from Settings → AI → Interaction mode (paginated list, plus the current chat's control). Modes: **Edit / Standard** keeps existing in-place edit behavior; **Replace / Helper Panel** registers the request (`ai_chat_interaction_requests:v1` `bot_settings` document) BEFORE the original self-bot message is removed, sends ONE Working inline message through the existing inline-query flow (registered `ai_replace` inline builder using `inline_engine.trigger`; the initial inline result already carries the final keyboard; no lifecycle panel creation), persists the handoff, then deletes the exact `(chat_id, message_id)` original through the self client (`backend/ai/chat_interaction.py`). The SAME inline message is edited in place for status and final text by the **Helper Bot** through `messages.editInlineBotMessage` (`helper.edit_message(InputBotInlineMessageID, text=…, buttons=…)`); every edit sends an explicit `reply_markup` because Telegram removes the inline keyboard when an inline-message edit carries no markup (Telethon sends none for `buttons=None`). Tool-progress, search-result, summarization and final/failure edits all resend the compact 3+2 keyboard; callback views send their own intentional keyboard and Dismiss still deletes. Replace inline edits disable link previews (`link_preview=False` → Telegram `no_webpage=True`). The self client cannot edit a via-bot inline message with chat/message ids (`403 INLINE_BOT_REQUIRED`). The Helper Bot receives the required `InputBotInlineMessageID` in Telegram's `updateBotInlineSend.msg_id` (sent when the owner's client sends the inline result carrying an inline keyboard; Helper Bot inline feedback must be enabled with `/setinlinefeedback` in BotFather) or in a callback query's `msg_id`. `inline_engine` registers the waiter for the exact `ai_replace:<request_id>` query and owner BEFORE the click, validates the update's user id and query, checks that the inline identifier's message id equals the sent inline message id, and the packed identifier is persisted on the request record with the request/owner/chat/message association. A callback query also refreshes/persists the same identifier when it names the exact response message. If the inline identifier is missing or mismatched, the Working inline result is removed, the original is kept and Replace safely falls back to Edit; the log records the actual failure (Telegram RPC code/error for RPCError) and the inline-feedback hint. No separate final response is ever sent on the normal or failed edit path: if the Helper inline edit itself fails, the answer stays stored in the request registry and the Working inline message keeps its keyboard, so its Helper inline callbacks remain a recovery path. Final content includes the answer only in ONE message using the exact Replace quoted-question connector layout (directional elbow + ZWNJ/RLM/PDI isolation, shared normalization and durable provenance): status uses `format_replace_status`; final text uses `render_answer_message(..., replace=True)`. Replace never renders a Sources section, raw source URLs or “more in Sources” text in the message body, including on initial answers and both follow-up actions; trailing model-generated duplicate source sections (Sources, منبع, منابع, منابع برای جزئیات بیشتر, including inline source paragraphs such as `منبع: [title](url)` and malformed trailing Markdown links) are stripped from the answer while inline answer URLs and citations are kept. The stored source records stay in the request registry for the Sources button, Continue Search and Answer Is Wrong. Oversized answers are summarized to fit `delivery.SAFE_LIMIT` (active provider summarization first via `engine.provider_manager.chat`, deterministic whole-line/sentence extractive fallback second) while keeping the main answer and important findings; Replace never splits into extra messages or blindly truncates. The main response keyboard is two compact rows: `[Sources] [Continue Search] [Answer Is Wrong]` on row 1 and `[Chat mode] [Dismiss]` on row 2; source URL buttons live in the paginated Sources view and come only from real web tool records stored on the request. Callback views (Sources / Chat mode / answer) edit the exact final message through the existing inline callback edit (`event.edit`); **Continue Search** and **Answer Is Wrong** run the existing `engine.execute` pipeline (same Dispatcher, ToolRegistry, ToolExecutor, config restore and concurrency limiter) in a guarded background task with the original question, previous answer and stored source context, edit progress and the final answer into the same message with the compact 3+2 keyboard, and accept only actual callback payloads without a trailing value separator; duplicate in-flight clicks are ignored and expired/closed requests show a safe notice without running AI. All callbacks keep owner/click-chat/request/message-id validation and exact payload parsing; idempotent Dismiss uses the same actual payload form. Dismiss and failed-handoff cleanup use the owner principal matching the message (self client for inline Replace, Helper Bot for Hybrid companion). If inline delivery or registration fails, the original is kept and the request safely falls back to Edit; handoff write failure deletes the Working inline message and keeps the original. **Edit / Standard** has no Sources button, so default Edit delivery strips any trailing model-generated duplicate source section, extracts the real web source records, and appends one compact Sources list of short titles or domain names as Telegram text-link entities (`MessageEntityTextUrl`, UTF-16 offsets, no raw URLs shown), separated from the answer by a visible horizontal line (`─────────`), suppresses link previews, and preserves the existing answer normalization and message-length handling (the compact block follows the last answer message, or forms one additional compact message when a near-limit answer needs it). When there are no stored source records, neither the separator nor the section is added. **Hybrid / Companion Panel** preserves the original and normal reply (delivered as a new reply message unchanged), then adds a Helper-Bot companion with the same compact two-row keyboard and stores the actual delivered answer message id as `answer_message_id`; Hybrid sources stay available through the companion Sources button; Helper failure never affects the answer. The mode is snapshotted at request start, changes affect later requests only. Helper response callbacks (`ai_reply_*`) and mode callbacks (`ai_chat_*`, in `backend/bot/handlers/ai_chat_mode.py`) go through the existing helper callback router/panel/action registries, are bound to the actual click chat plus owner/request id, and are idempotent; source buttons are built only from real web tool result records stored on the request. Helper Bot messages are its own; it cannot edit/delete self-bot messages, so the self client removes the original and only Helper-owned messages are edited/deleted by the Helper Bot. No extra executor, scheduler, Telegram client or update loop was added.
- **Intent boundary**: natural-language intent is decided by the AI alone.
  Immediate workflow vs durable task is a prompt-contract distinction
  (`backend/ai/prompt/template.py`), not a keyword detector — `weekly`,
  `monthly`, `هر`, `هفتگی` and similar words carry no routing power on their
  own. What remains deterministic is validation, authorization, bounds and
  execution (`ToolRegistry`, `ToolExecutor`, `validate_action`, the task
  candidate contract, the content policy).
- **Intelligent Reaction (AI-driven)**: `backend/services/intelligent_reaction_service.py`
  is a second, independent reaction mode for the owner's own outgoing messages
  (`panel_settings.intelligent_reaction_enabled`, OFF by default) and an
  owner-set percentage (`panel_settings.intelligent_reaction_probability`,
  0–100, default 25, read per message). The `ProviderManager` returns ONLY a
  reaction from Telegram's available-reaction catalog (or null); deterministic
  code owns the probability (0% never reacts, 100% always does, anything else
  performs exactly one independent draw per message), validates the reaction
  against the same catalog snapshot and executes ONE reaction through
  `reaction_service.react_to_message`. There is no fixed ratio, quota or
  rolling window, nothing falls back to the fixed Auto-Reaction emoji, and the
  model receives only the message text, at most one replied-to text and a
  coarse chat type (never ids, sender identity or history). An eligible
  message starts its AI request immediately; messages arriving while one
  request is in flight wait in a per-owner queue and share the next request
  (one request in flight, no timer, no fixed window), each keeping its own id,
  context and send. The two reaction modes are mutually exclusive in
  `settings_service`.
- **Tools**: stateless wrappers over services (`save`, `retrieve`, `delete`,
  `bio_*`, `username_*`, `organize_*`, `settings_*`, …). The `ToolExecutor`
  is the sole component that calls `tool.execute()`. The owner's message IS
  the authorization in this single-owner self-bot, so deterministic
  destructive tools (delete with an explicit count) execute directly;
  `ADMIN_ONLY`/`CONFIRMATION_REQUIRED` still require confirmation. Tools
  with `long_running=True` (Deep Save) are exempt from the generic tool
  timeout.
- **HTTP**: providers use `httpx.AsyncClient` (async) — no sync HTTP in the
  loop. The handler wraps the AI request in a bounded `wait_for`.
- **Durable scheduled tasks (Taskloom)**: `backend/ai/task_scheduler.py` is
  the single scheduler; it hands claimed occurrences to the
  `TaskExecutionCoordinator` (`backend/ai/task_execution.py`), which executes
  them through the `ToolExecutor` — never a second executor. Occurrences are
  idempotent (deterministic `occurrence_key`), claimed via CAS, and retries
  are bounded (`MAX_ATTEMPTS = 3`). **Prepare-ahead**: recurring AI-assisted
  tasks prepare (generate + validate, NO side effects) their next action
  within a 120s horizon before the boundary and persist it in the
  occurrence's `preparation_metadata`; the boundary re-proves it (same task
  version, same tool, policy-valid) and executes exactly once. Generated
  content is enforced by the deterministic policy in
  `backend/ai/preparation_policy.py` (language/length derived from the
  instruction; fail-closed, never truncated). Recovery exempts only future
  `claimed` occurrences (pre-created, never started); anything past-due
  resolves through the interrupted → retry/failed contract, so restart can
  never duplicate or spam executions.
- **Durable action chains**: a task's ordered `actions` execute
  SEQUENTIALLY through the same single `ToolExecutor`; a failure stops the
  chain (later actions are never run). One argument value may reference a
  declared, bounded output field of an EARLIER action of the same occurrence —
  `{"$ref": {"action": 1, "field": "save_code"}}` — validated at creation
  against the tool's `consumable_output_fields` declaration
  (`backend/ai/tools/base.py`), re-proved before execution, and resolved
  deterministically by the coordinator from the occurrence's own bounded
  per-action run record (`backend/ai/task_contract.py`; no schema change, no
  cross-task/cross-occurrence visibility, everything unknown fails closed).
  An action already recorded `succeeded` is never replayed on a retry: the
  chain resumes at the action that did not succeed. **Durable wait**: one
  action may carry `not_before` — a bounded ISO-8601 instant (a naive value is
  the TASK's local time; it may not precede a previous action's boundary nor
  sit more than 10 years ahead), validated at creation against the task
  timezone and re-proved before execution. When the chain reaches it early the
  SAME occurrence parks on that instant as the existing eligibility pair
  (`retry_pending` + `retry_at` — no new status, table or migration) with the
  waiting action left `pending` and no attempt consumed; the single scheduler
  claims it when due and the chain resumes at that action. A restart leaves a
  parked wait untouched (it is excluded from recovery), and a running
  occurrence keeps its `restart_side_effect_uncertain` contract. The SAME
  action may instead carry `not_before_seconds` (1–86400) for a RELATIVE wait:
  the absolute instant is resolved once when the chain reaches it — after the
  preceding action completed, never from the occurrence's start time — and
  stored on that action's run record (`wait_until`), so a restart serves the
  remainder of the SAME wait instead of starting a new one. **Uncertain side effects**: a
  `send_message` or `ask_owner` action is non-idempotent; a Telegram
  timeout, an interrupted `running` action, or a lost progress write for such
  an action is recorded `uncertain` and the occurrence fails as
  `action_side_effect_uncertain` — it is NEVER retried, so a message cannot be
  delivered twice. A proven refusal keeps the ordinary terminal-failure path.
  **Bounded conditional branching**: at most ONE action of a chain may be a
  condition — `{"condition": {"source": {"action": <earlier action>,
  "field": <a field that action's tool declares chainable>}, "operator":
  "equals"|"not_equals", "value": <text|boolean|number|null>}}` — the ONE
  action entry that declares no tool call, and every action AFTER it declares
  `branch` (`"true"`/`"false"`, one contiguous run each, true run first, both
  non-empty; no nesting, no loops, no parallel branches). Exactly one branch
  runs; the condition's own bounded run record carries the durable result
  (`{"matched": …, "selected_branch": "true"|"false"}`) and is persisted
  BEFORE either branch runs, so a restart resumes the SAME branch, never
  re-evaluates the condition and never starts the other one — which is marked
  `skipped` at every durable write. Gating precedes the wait check, a
  condition failure runs NEITHER branch, and a failed action in the selected
  branch never falls back to the other branch. Conditions and per-occurrence
  generated content (`ai_instruction`) are mutually exclusive. Everything
  unknown or malformed fails closed (no schema change).
  **Durable question/answer continuation**: SEVERAL actions of a chain may be
  questions (Phase 3E; at most ONE is ever waiting — the walk stops at the
  first, so a later question cannot be sent before an earlier one is
  answered) — each a REGISTERED `ask_owner` tool call with a single bounded
  plain-text `question` argument (≤512 chars), sent to the owner's own chat
  through the existing `ToolExecutor` → Telegram boundary
  (`backend/ai/tools/question.py`). When the chain reaches it the occurrence
  parks on the ONE new status `waiting_answer` (additive migration
  `supabase/migrations/20260927020000_add_waiting_answer_status.sql`) with a
  durable `pending_question` record in BOTH metadata channels and the
  question's run record left `pending` — no attempt consumed, no wait boundary
  may precede the FIRST question, and a question may live only inside a
  SELECTED conditional branch (Phase 3E). The scheduler, retry query, recovery query, claim CAS and event
  duplicate guard all leave `waiting_answer` untouched by construction, so a
  parked question survives restarts. The ONLY edge out is the owner's reply to
  the EXACT question message: `backend/ai/task_answers.py` (`TaskAnswerResolver`,
  wired into the existing task-events handler — no second update loop) gates on
  sender identity, correlates `chat_id + reply_to_msg_id` against the stored
  ACTIVE checkpoint's record, normalizes the bounded answer (plain text ≤128
  chars), and performs ONE CAS (`resume_waiting_for_answer`:
  `waiting_answer → retry_pending(now)`, real wall clock) that persists the
  answer, flips THAT question run to `succeeded` with output `{"answer": …}`,
  and lets the EXISTING scheduler wake resume the SAME occurrence. Each
  answer lives in its OWN question action's run record, so downstream
  actions consume a SPECIFIC question's answer through the existing 3A
  reference (`{"$ref": {"action": N, "field": "answer"}}`) or a 3C condition
  source; the park write replaces the stored record when the chain reaches
  the next question, a duplicate/racing reply loses the CAS and mutates
  nothing, a late reply to an already-answered checkpoint matches no parked
  row, and one message consumes at most one parked occurrence. A question
  may live inside a selected conditional branch (the non-selected branch
  never asks; its actions are marked `skipped` in the park write). No
  schema change beyond the `waiting_answer` status. Registered actions and
  questions interleave freely in one chain (Phase 3F): the answer of each
  question resumes the SAME occurrence into the next ALREADY-DEFINED action
  and reaches it only as structured data through the 3A reference/3C
  condition mechanisms — it never invents new actions (no dynamic
  replanning, no chat history ever enters the execution context).
- **Persistence**: `backend/ai/persistence.py` + `backend/ai/database/`
  record config, sessions, usage, tool history, and provider stats with the
  same Supabase-or-fallback pattern. Message-history restoration reads a
  bounded window of a session's NEWEST messages (descending `created_at`,
  then reversed to chronological order), so a restart or the idle reap
  restores the recent turns instead of the oldest page.
  **Scheduled History state is the one
  durable-only exception** (Phase 3B): `history_schedules` is written through
  owner-scoped CAS repository primitives that raise `HistoryStorageUnavailable`
  when Supabase is unavailable or the migration is unapplied. There is no
  runtime in-memory History fallback — a checkpoint is never reported committed
  from process memory. The migration is applied to the connected project
  (recorded remote version `20261114180758`); the repository filename matches
  that version. The Phase 4 owner wizard creates the History task and its state
  row through the existing TaskCreationService (with compensating task deletion
  on state failure), and the registered `scheduled_history` action advances the
  row using only the coordinator-injected trusted task id. The model task-creation
  path must never create or mutate a History schedule.

---

## 10. Helper Bot (optional)

The Glass UI's inline panels are rendered through an optional helper bot
(`BOT_TOKEN` → `HELPER_BOT_ENABLED`). If no `BOT_TOKEN` is set, the helper is
disabled (`helper_enabled=False`) and the self-bot falls back to edit-in-place
text panels. A disabled helper is a **valid** runtime state — it must never be
treated as a disconnect or trigger recovery.

---

## 11. Environment Variables

### Required (hard-fail)

| Variable | Description |
|---|---|
| `API_ID` | Telegram API ID |
| `API_HASH` | Telegram API hash |
| `SESSION_STRING` | Telethon StringSession (generated offline; never logged/committed) |
| `BOT_OWNER_ID` | Numeric owner user ID |

### Optional (defaults)

| Variable | Default | Description |
|---|---|---|
| `SUPABASE_URL` | `""` | Supabase URL (empty → in-memory fallback) |
| `SUPABASE_SERVICE_ROLE_KEY` | `""` | Supabase service-role key |
| `BOT_TOKEN` | `""` | Helper bot token (empty → helper disabled) |
| `HELPER_BOT_ENABLED` | derived | Helper enablement is derived from `BOT_TOKEN` presence; an explicit env override is not read |
| `TZ` | `Asia/Tehran` | Timezone for profile engines + timestamps |
| `PORT` | `8000` | Web server port |
| `BIO_UPDATE_ENABLED` | `false` | Auto-start Bio engine on boot |
| `USERNAME_UPDATE_ENABLED` | `false` | Auto-start Username engine on boot |
| `LOG_LEVEL` | `INFO` | Logging level |
| `AI_PROVIDER` / AI keys | varies | AI provider selection + credentials (see `backend/ai/config/`) |
| `AI_CLOUDFLARE_API_TOKEN` / `CLOUDFLARE_API_TOKEN` | `""` | Cloudflare API token (Workers AI Read). Empty → provider unregistered |
| `AI_CLOUDFLARE_ACCOUNT_ID` / `CLOUDFLARE_ACCOUNT_ID` | `""` | Cloudflare account id for the account-scoped Workers AI endpoint. Empty → provider unregistered (or set `AI_CLOUDFLARE_BASE_URL` explicitly) |
| `AI_CLOUDFLARE_MODEL` | `@cf/meta/llama-3.3-70b-instruct-fp8-fast` | Workers AI model override (full `@cf/...` id) |
| `EXA_API_KEY` | `""` | Exa Search API key (`POST https://api.exa.ai/search`); empty → search capability unregistered |
| `RENDER_API_KEY` | `""` | Workspace-scoped, read-only Render API key for this service outbound-bandwidth metrics; empty → Render metrics unavailable |
| `SAVE_TRACE` | `""` | `1/true/yes/on` enables bounded `[SAVE_TRACE]` instrumentation of one Save attempt; empty → tracing fully off |
| `RENDER_EGRESS_ATTRIBUTION` | `""` | Exactly `1` enables bounded `[RENDER_EGRESS]` payload attribution (process-local counters, a summary at most every 5 minutes) plus FastAPI/ASGI response-body bytes per fixed route class, fixed-vocabulary Supabase call-site labels, HTTP method counts and Telegram new-message/update-constructor counts; any other value → measurement fully off |

RENDER_SERVICE_ID is injected automatically by Render at runtime. Do not hardcode it or copy it between accounts.

Frontend-only: `VITE_SUPABASE_URL`, `VITE_SUPABASE_ANON_KEY` (unused by the
React app; the dashboard reads through the backend API).

---

## 12. API Endpoints (`backend/web/app.py`)

| Method | Path | Behavior |
|---|---|---|
| GET | `/health` | `{"status": "ok"}` |
| GET | `/api/saves` | Paginated saved items (`limit`, `offset`) |
| GET | `/api/saves/{save_code}` | Single item or 404 |
| GET | `/api/bio` | Bio state (plus username state where present) |
| GET | `/api/logs` | Recent logs |
| GET | `/guide/*` | LifeOS guide website (static, no build step; mounted before the SPA fallback) |
| GET | `/` | React SPA (if `dist/` exists) or API status |
| GET | `/{path}` / `/assets/*` | SPA fallback + static assets |

Docs (`/docs`, `/redoc`) are disabled.

**Optional-traffic controls** (`backend/services/optional_traffic_service.py`)
gate optional outbound work and default to OFF: the panel's Render metric read,
the Render bandwidth-sources diagnostic (also needs
`RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1`), dashboard data reads (`/api/saves`,
`/api/bio`, `/api/logs` then return a bounded `disabled` payload without a
DB read) and provider catalog requests (`/api/ai/models*`,
`/api/ai/test-models` then return 503). State is one durable `bot_settings`
JSON document (`optional_traffic_controls`), loaded at startup and written
through on toggle; a missing/unreadable document fails closed to OFF. Essential
traffic is never gated: Telegram sessions, keepalive, heartbeat, failsafe,
RuntimeSupervisor, the dispatcher, the governor ledger/hard limits, the
`egress_emergency` admission layer and the governor's own Render policy read
(gating it would fail admission closed and block every governed upload).

---

## 13. Coding Rules

1. **Match existing conventions** — read neighboring files first.
2. **No comments unless necessary** — comment the "why", never the "what".
3. **Single responsibility** — one handler per feature; services hold business
   logic; tools/handlers are thin wrappers.
4. **Edit-first / zero-spam** — command responses edit in place; the Glass UI
   edits its panel message; no new-message spam.
5. **Async everything** — no blocking calls, no threads (DB sync helpers use
   `asyncio.to_thread`).
6. **try/except at boundaries** — wrap external I/O (Telegram, DB, AI HTTP).
   `asyncio.CancelledError` must always be re-raised.
7. **No premature abstraction** — two concrete use cases before abstracting.
8. **Reuse before adding** — check existing services/utilities first.
9. **Leave the tree clean** — no orphaned files, dead exports, or commented-out
   blocks.
10. **Single recovery authority** — never add a second supervisor; route
    reconnect/rebuild through `RuntimeSupervisor`.
11. **One symbol registry** — every panel/task symbol and button-label glyph
    comes from `backend/helper/symbols.py`; compose labels with `sym.label`.
    Never hard-code a glyph literal in a handler. Glyphs are functional
    abstract marks (geometric shapes, arrows, math signs), never emoji; see
    §16.

---

## 14. Security Rules

1. **Owner-only access** — every handler calls `is_owner`; non-owners are
   silently ignored.
2. **No hardcoded secrets** — all credentials come from `os.getenv()`.
3. **StringSession only** — never file-based, never logged.
4. **No secrets in logs**.
5. **Service-role key** for all Supabase writes; RLS enabled on tables.
6. **`.env` gitignored** — never committed.
7. **Docs endpoints disabled** in production.
8. **Outgoing-only commands** — all handlers fire on outgoing messages from the
   owner's own account.

---

## 15. Git Workflow Rules

1. **Commit format:** `type: description`. All changes for one request in ONE
   commit; then push.
2. **One concern per commit.**
3. **Never commit secrets.**
4. **Never force-push** unless explicitly authorized and explained.
5. **Verify before pushing** — compile checks + tests pass.
6. **Remote:** always push to the repository already connected to the current
   workspace; never hardcode a URL or owner name.
7. **Push status is verified against the remote — never assumed, never
   remembered.** Before stating whether a commit is pushed: `git fetch origin`
   → `git rev-parse origin/main` → `git merge-base --is-ancestor <sha>
   origin/main`. **Current GitHub remote/main verification is authoritative for
   push status. Historical statements that a commit was not pushed must not
   override a later verified remote state.** Old conversational wording such as
   "it wasn't pushed" is not evidence; only a fresh remote check is. Repository
   state (tree, HEAD) and delivery state (push status) are tracked as distinct
   facts.

### Verified delivery state (canonical, 2026-10-01)

| Item | Value |
|---|---|
| Repository | `Onlyicing1/Telegram-self-bot` |
| Branch | `main` |
| Local HEAD | `6bec69488d4da873b0e05694c05ef426c250063f` (`fix: remove regex based tool command routing`) |
| `origin/main` | `6bec69488d4da873b0e05694c05ef426c250063f` (verified with `git fetch origin` + `git rev-parse origin/main` + `git merge-base --is-ancestor` — exit 0) |
| Delivery state | **PUSHED / ALREADY PRESENT** — the regex routing fix and its full ancestry (incl. `c402284`, `96cf965`, `cd2eb3b`) are on `origin/main`; no push was required |
| Working tree | clean except the pre-existing untracked `telegram-self-bot/` (never touched) |

This table records a verified snapshot, not a permanent assumption: re-verify
with the commands above before any future push-related claim, and if a fresh
check disagrees, the fresh remote state wins.

---

## 16. Unicode Symbol System (Glass UI + Taskloom)

One central registry, `backend/helper/symbols.py`, is the single source of
truth for every functional symbol the panels and the Taskloom task system
render. Handlers import it as `from backend.helper import symbols as sym` and
compose labels with `sym.label(glyph, text)`; a glyph literal is never
hard-coded in a handler.

- **Functional, not decorative** — glyphs are abstract marks (geometric shapes,
  arrows, math signs), never emoji, and never carry a variation selector
  (`U+FE0F`). This keeps panels compact/monochrome, survives the display-font
  pipeline untouched (it transforms only Latin letters + standalone digit
  runs), and keeps callback data byte-identical.
- **Categories** — task states (`TASK_STATE_SYMBOLS`), schedule types
  (`SCHEDULE_SYMBOLS`), destination + content (`CONTENT_SYMBOLS`), common
  operations (`OPERATION_SYMBOLS`), and panel/wizard structure
  (`STRUCTURE_SYMBOLS`). Lookups `status_glyph` / `schedule_glyph` /
  `content_glyph` fail safe on an unknown value.
- **Uniqueness** — within a category no two members share a glyph; the only
  cross-category reuses are documented in `DOCUMENTED_REUSE` (e.g. `OP_SAVE` =
  `✓` = `STATE_COMPLETED`, because saving *is* completing). `tests/test_symbols.py`
  enforces both invariants.
- **Labels** — a button label is `"<glyph> <text>"` describing its action;
  shared nav (`_add_nav_buttons`, `_add_close_button`, `_progress_buttons`) and
  pagination rows use the registry, and callback/action data is never touched.

---

## Document Version

This document reflects the current Glass-UI-first architecture. If code changes
invalidate any section, update this document in the same commit.
