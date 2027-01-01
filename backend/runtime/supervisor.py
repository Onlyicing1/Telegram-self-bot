"""
RuntimeSupervisor — self-healing watchdog with layered recovery.

Recovery layers (least invasive first):
  1. Reconnect  — disconnect + connect the existing client (no rebuild)
  2. Rebuild    — dispose dead client, build new one, re-register handlers
  3. Full       — rebuild + restart helper + resume cron engines

The supervisor guarantees:
  - Exactly ONE active self client at all times
  - Generation number increases on every rebuild
  - Runtime state stays READY during reconnect/rebuild
  - Bio/Username engines are NOT restarted on rebuild (client is swapped)
  - Hard timeouts on every network operation
  - Exponential backoff on Telegram errors
  - Dead task detection and automatic recreation
  - Stalled loop detection (alive but not progressing)
  - Event-loop starvation detection
  - No callback exception poisons the dispatcher
  - Every forever-loop is wrapped in immortal_create_task (never dies)
  - Recovery never enters a dead state — infinite retry with backoff

Mandatory log tags:
  KEEPALIVE_TIMEOUT
  CLIENT_RECONNECT
  CLIENT_REBUILD
  WATCHDOG_RECOVERY
  TASK_RESTART
  LOOP_STALLED
  EVENT_LOOP_STARVATION
  EVENT_DISPATCH_STALLED
  RECOVERY_SUCCESS
  RECOVERY_FAILED
"""
import asyncio
import logging
import random
import time

from telethon import TelegramClient

from backend.runtime.states import RuntimeState
from backend.runtime.tracer import trace, trace_exception
from backend.runtime.task_guard import immortal_create_task, set_runtime_state_ref
from backend.runtime.heartbeat import start_heartbeat, stop_heartbeat, update_state as update_heartbeat_state, configure as configure_heartbeat
from backend.runtime.keepalive import start_keepalive, stop_keepalive, configure as configure_keepalive
from backend.runtime.failsafe import start_failsafe, stop_failsafe, configure as configure_failsafe
from backend.bio import engine as bio_engine
from backend.username import engine as username_engine
from backend.bot.client import build_client
from backend.bot.router import register_all
from backend.helper.client import build_helper, disconnect_helper, register_helper_hooks
from backend.helper.inline_engine import set_self_client, set_helper_username, set_helper_id, set_owner_id
from backend.helper.lifecycle import get_lifecycle, configure_lifecycle
from backend.helper.target_context import clear_all as clear_all_targets
from backend.helper.callback_trace import configure as configure_callback_trace
from backend.helper.inline_sender import register_input_listener
from backend.diagnostics import record_event
from backend.health import (
    set_runtime_state, set_telethon_connected, set_supervisor_ok,
    set_bio_cron_ok, set_username_cron_ok, set_helper_connected, set_last_update,
    set_last_telethon_event, set_last_event_dispatch,
    set_restart_count, increment_restart,
    set_client_generation, set_last_rebuild_reason, set_task_state,
    mark_started,
)
from backend.services import settings_service

logger = logging.getLogger(__name__)

#: Bounded startup read of the durable AI candidate feed. It must never delay
#: boot indefinitely; an unreadable store is logged and routing continues with
#: each provider's configured model.
CANDIDATE_RESTORE_TIMEOUT_S = 10.0

_RPC_TIMEOUT = 15
_REBUILD_TIMEOUT = 60
_REGISTER_TIMEOUT = 30
_RECOVERY_COOLDOWN = 180
_RECONNECT_COOLDOWN = 60
_MAX_RECOVERY_ATTEMPTS = 5


def _backoff(attempt: int) -> float:
    base = min(60, 2 ** attempt)
    jitter = random.uniform(-0.3, 0.3) * base
    return max(1.0, base + jitter)


class RuntimeSupervisor:
    __slots__ = (
        "cfg", "api_id", "api_hash", "session_string", "owner_id", "tz_str",
        "bot_token", "helper_enabled", "state", "client", "helper_client",
        "client_generation", "shutdown_event", "_run_task", "_web_task",
        "_helper_task", "_task_scheduler", "_recovery_attempts", "_recovery_lock",
        "_recovery_cooldown_until", "_reconnect_cooldown_until", "_client_alive",
    )

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.api_id = cfg["API_ID"]
        self.api_hash = cfg["API_HASH"]
        self.session_string = cfg["SESSION_STRING"]
        self.owner_id = cfg["OWNER_ID"]
        self.tz_str = cfg["TZ"]
        self.bot_token = cfg.get("BOT_TOKEN", "")
        self.helper_enabled = cfg.get("HELPER_BOT_ENABLED", False)
        self.state = RuntimeState.STARTING
        self.client: TelegramClient | None = None
        self.helper_client: TelegramClient | None = None
        self.client_generation = 0
        self.shutdown_event = asyncio.Event()
        self._run_task: asyncio.Task | None = None
        self._web_task: asyncio.Task | None = None
        self._helper_task: asyncio.Task | None = None
        self._task_scheduler = None
        self._recovery_attempts = 0
        self._recovery_lock = asyncio.Lock()
        self._recovery_cooldown_until = 0.0
        self._reconnect_cooldown_until = 0.0
        self._client_alive = False

    def _transition(self, new_state: RuntimeState) -> None:
        if self.state == new_state:
            return
        old = self.state
        logger.info("Runtime: %s -> %s", old, new_state)
        self.state = new_state
        set_runtime_state(str(new_state))
        set_runtime_state_ref(str(new_state))
        update_heartbeat_state(runtime_state=str(new_state))
        trace("RUNTIME_STATE_TRANSITION", old=old, new=new_state)
        try:
            from backend.runtime.crash_diagnostics import record_runtime_event
            record_runtime_event("STATE_TRANSITION", f"{old} -> {new_state}")
        except Exception:
            pass

    def _trace_telethon_disconnect(self, reason: str) -> None:
        trace("SELF_DISCONNECTED", gen=self.client_generation, reason=reason)
        logger.warning("Self-client disconnected — recovery system will detect and reconnect")

        try:
            from backend.runtime.crash_diagnostics import record_runtime_event, record_exception
            from backend.health import (
                get_last_telethon_event,
                get_last_rpc,
                get_last_event_dispatch,
            )

            details = []
            client = self.client
            if client is not None:
                try:
                    details.append(f"connected={client.is_connected()}")
                    details.append(f"authorized={client.is_user_authorized() if client.is_connected() else False}")
                    details.append(f"dc_id={getattr(client.session, 'dc_id', 'unknown')}")
                    details.append(f"server={getattr(client.session, 'server_address', 'unknown')}")
                    details.append(f"reconnect_attempts={getattr(client, '_reconnect_attempts', 0)}")
                except Exception:
                    details.append("client_state_unavailable")
            else:
                details.append("client=None")

            details.append(f"gen={self.client_generation}")
            details.append(f"last_rpc={get_last_rpc()}")
            details.append(f"last_telethon_event={get_last_telethon_event()}")
            details.append(f"last_dispatch={get_last_event_dispatch()}")
            details.append(f"reason={reason}")

            record_runtime_event("TELETHON_DISCONNECT", ", ".join(details))
        except Exception:
            pass

    async def start(self) -> None:
        trace("SUPERVISOR_START")
        logger.info("RuntimeSupervisor starting")

        # Health lifecycle start marker — gives the failsafe heartbeat-age
        # signal a real timestamp so its all-signals-frozen check can fire.
        mark_started()

        # Bandwidth observability is installed before the first settings read
        # or provider client.  This operation is idempotent and never raises.
        try:
            from backend.observability import egress_attribution as egress

            egress.log_startup()
        except Exception:  # noqa: BLE001
            pass

        settings_service.load_all()

        # The selected Appearance video is restored into Self-Bot RAM ONCE here
        # from the settings cache just loaded. Menu/category/Appearance opens
        # read this RAM state and never re-query the database.
        try:
            from backend.services import appearance_service

            appearance_service.restore_video_selection_at_startup()
        except Exception as exc:  # noqa: BLE001 — startup restore is never fatal
            logger.warning("Appearance selection restore failed: %s", exc)

        # Optional outbound-traffic controls: one durable read at startup. A
        # missing or unreadable document resolves to OFF, never to enabled.
        try:
            from backend.services import optional_traffic_service

            await optional_traffic_service.refresh()
        except Exception:  # noqa: BLE001 — fail closed, never block startup
            pass

        await self._provision_media_engines()

        self._transition(RuntimeState.CONNECTING)
        await self._build_and_register()

        if self.helper_enabled:
            self._transition(RuntimeState.REGISTERING)
            await self._start_helper()

        await self._resume_bio_cron()
        await self._resume_username_cron()
        await self._start_task_scheduler()

        self._transition(RuntimeState.READY)
        set_supervisor_ok(True)
        set_restart_count(0)

        self._start_web_server()

        start_heartbeat()
        start_keepalive()
        start_failsafe()
        from backend.runtime.diagnostics import start_diagnostics
        start_diagnostics()

        configure_heartbeat(self)
        configure_keepalive(self)
        configure_failsafe(self)

        self._run_task = immortal_create_task(self._run_loop, name="lifeos-run")

        from backend.runtime.memory_cleanup import start_memory_cleanup
        start_memory_cleanup()

        trace("SUPERVISOR_READY", gen=self.client_generation)
        logger.info("RuntimeSupervisor READY (gen=%d)", self.client_generation)

    async def _build_and_register(self) -> None:
        trace("SELF_CONNECTING")
        self.client = await build_client(self.api_id, self.api_hash, self.session_string)
        self.client_generation += 1
        set_client_generation(self.client_generation)
        set_telethon_connected(True)
        self._client_alive = True
        update_heartbeat_state(
            self_connected=True,
            client_generation=self.client_generation,
            _client_ref=self.client,
        )

        trace("SELF_CONNECTED", gen=self.client_generation)
        set_last_update()
        set_last_telethon_event()
        set_last_event_dispatch()

        set_self_client(self.client)
        set_owner_id(self.owner_id)

        register_all(self.client, self.owner_id, self.tz_str)

        if self.helper_enabled:
            configure_lifecycle(self.client, self.owner_id)
            configure_callback_trace(self.client, self.owner_id)
            register_input_listener(self.client, self.owner_id)

        self._wire_ai_tools()
        await self._apply_ai_config_at_boot()
        await self._restore_ai_fallback_settings()
        await self._restore_ai_chat_modes()
        await self._restore_ai_content_language()
        await self._restore_ai_model_candidates()
        await self._restore_ai_model_maintenance()

    async def _apply_ai_config_at_boot(self) -> None:
        """Apply the persisted AI config to the live runtime once at startup.

        Without this the engine's active provider stays at the ENV-selected
        default (``AI_PROVIDER`` or ``dummy``) until the first chat request
        restores the config, so every engine-read surface (AI menu state,
        health) can disagree with the persisted config. Re-runs on every
        reconnect/rebuild so recovery keeps the runtime in sync. Failures
        are logged, never fatal.
        """
        try:
            from backend.ai.engine.engine import apply_persisted_config
            ok = await apply_persisted_config(self.owner_id)
            trace("AI_CONFIG_APPLIED_AT_BOOT", ok=ok)
            logger.info("AI config applied at boot (ok=%s)", ok)
        except Exception as exc:
            trace_exception("AI_CONFIG_APPLY_BOOT_FAILED", exc)
            logger.warning("AI config boot restore failed: %s", exc)

    async def _restore_ai_fallback_settings(self) -> None:
        """Load the owner's persisted automatic-fallback policy at boot.

        The live provider manager owns routing and applies the policy through
        ``apply_fallback_settings``; a missing or unreadable document keeps
        the documented defaults. Never blocks startup.
        """
        try:
            from backend.ai import fallback_settings

            result = await asyncio.wait_for(
                fallback_settings.load(), timeout=CANDIDATE_RESTORE_TIMEOUT_S,
            )
            logger.info(
                "AI fallback settings restore at boot: enabled=%s threshold=%s quarantine_s=%s",
                result.get("enabled"), result.get("failure_threshold"),
                result.get("quarantine_seconds"),
            )
        except asyncio.TimeoutError:
            logger.warning("AI fallback settings restore at boot: status=timeout")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — restore is never fatal
            logger.warning("AI fallback settings restore failed: %s", type(exc).__name__)

    async def _restore_ai_chat_modes(self) -> None:
        """Load the persisted per-chat AI interaction mode document at boot."""
        try:
            from backend.ai import chat_modes

            await asyncio.wait_for(
                chat_modes.load(), timeout=CANDIDATE_RESTORE_TIMEOUT_S,
            )
            snapshot = chat_modes.current()
            logger.info(
                "AI chat interaction modes restore at boot: default=%s chats=%d",
                snapshot.get("default"), len(snapshot.get("chats") or {}),
            )
        except asyncio.TimeoutError:
            logger.warning("AI chat interaction modes restore at boot: status=timeout")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — restore is never fatal
            logger.warning(
                "AI chat interaction modes restore failed: %s", type(exc).__name__
            )

    async def _restore_ai_content_language(self) -> None:
        """Load the persisted global content/summary language at boot."""
        try:
            from backend.ai import content_language

            snapshot = await asyncio.wait_for(
                content_language.load(self.owner_id),
                timeout=CANDIDATE_RESTORE_TIMEOUT_S,
            )
            logger.info(
                "AI content language restore at boot: readable=%s language=%s",
                snapshot.get("readable"), snapshot.get("language") or "(default)",
            )
        except asyncio.TimeoutError:
            logger.warning("AI content language restore at boot: status=timeout")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — restore is never fatal
            logger.warning(
                "AI content language restore failed: %s", type(exc).__name__
            )

    async def _restore_ai_model_candidates(self) -> None:
        """Restore the last COMPLETE Test Modules feed before updates can run.

        The live pool is memory-only by design, so a restart would otherwise
        leave every provider with only its configured default model. The
        durable feed is bounded and freshness-checked (see
        ``backend.ai.candidate_pool``); routing still re-proves each candidate
        with a real attempt. A missing/stale/unreadable document is logged as
        an explicit status and never blocks startup.
        """
        try:
            from backend.ai import candidate_pool
            from backend.ai.engine.engine import get_engine

            manager = get_engine().provider_manager
            result = await asyncio.wait_for(
                candidate_pool.restore(manager), timeout=CANDIDATE_RESTORE_TIMEOUT_S,
            )
            logger.info(
                "AI model candidate restore at boot: status=%s providers=%s models=%s",
                result.get("status"), result.get("providers"), result.get("models"),
            )
        except asyncio.TimeoutError:
            logger.warning("AI model candidate restore at boot: status=timeout")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — candidate restore is never fatal
            logger.warning("AI model candidate restore failed: %s", type(exc).__name__)

    async def _restore_ai_model_maintenance(self) -> None:
        """Load persisted Model Maintenance schedules/catalogs at boot."""
        try:
            from backend.ai import model_maintenance

            result = await asyncio.wait_for(
                model_maintenance.load(), timeout=CANDIDATE_RESTORE_TIMEOUT_S,
            )
            logger.info(
                "AI model maintenance restore at boot: jobs_enabled=%s",
                sum(1 for job in result.get("jobs", {}).values() if job.get("enabled")),
            )
        except asyncio.TimeoutError:
            logger.warning("AI model maintenance restore at boot: status=timeout")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — restore is never fatal
            logger.warning("AI model maintenance restore failed: %s", type(exc).__name__)

    async def _provision_media_engines(self) -> None:
        """Provision the OPTIONAL OCR/STT engines behind the media boundary.

        The media boundary (``backend/services/media_service.py``) ships with no
        engine: images and audio fail closed until one is provisioned. The Gemini
        engines are built here from the same ENV configuration the provider layer
        already uses, so the supervisor stays the single startup authority for
        engine wiring and no media path can construct its own engine. A missing
        credential is an expected, harmless state (the boundary keeps failing
        closed), and nothing here can fail startup.

        The three BEHAVIORAL STT settings (model, language, recognition passes)
        are owner settings, not deployment configuration: they live on the
        owner's persisted ``ai_config`` row and are edited from Telegram. They are
        read once here — through the existing config store, the same path the AI
        engine uses at boot — and handed to the engine as plain values, so the
        engine keeps knowing nothing about Telegram and a Telegram change still
        needs no redeploy (the AI Settings handler re-applies them immediately
        after a save). A read that FAILED is not treated as "no settings": the
        engine keeps whatever the deployment bootstrap provisioned rather than
        silently dropping a configured model because the database blinked.
        """
        try:
            from backend.services.gemini_media_engine import provision_gemini_media_engines
            status = provision_gemini_media_engines()
            trace(
                "MEDIA_ENGINES_PROVISIONED",
                configured=status.get("configured"),
                model=status.get("model") or "-",
            )
            logger.info(
                "Media engines provisioned (configured=%s, model=%s)",
                status.get("configured"), status.get("model") or "-",
            )
            # One config snapshot for both startup applies: STT and TTS read
            # the SAME ai_config row, so the second read added no authority
            # and only repeated the same request. A failed read stays None so
            # each helper keeps its existing read/degradation path.
            config = None
            if self.owner_id:
                try:
                    from backend.ai import config_store

                    config = await config_store.get_config(self.owner_id)
                except Exception:  # noqa: BLE001 — helpers keep their own path
                    config = None
            await self._apply_persisted_stt_settings(config=config)
            await self._apply_persisted_tts_settings(config=config)
        except Exception as exc:  # noqa: BLE001 — engine wiring is never fatal
            trace_exception("MEDIA_ENGINES_PROVISION_FAILED", exc)
            logger.warning("Media engine provisioning failed: %s", exc)

    async def _apply_persisted_stt_settings(self, config: dict | None = None) -> None:
        """Install the owner's persisted STT settings onto the live STT engine.

        The owner's stored selection is resolved by the STT CONTROL PLANE
        (``backend/ai/stt_control_plane.parse_stt_config``) and built by the ONE
        candidate → engine seam
        (``backend/services/stt_engine_factory.apply_stt_config_async``) — this is
        the ONLY conversion site, so the engine still never reads the store and
        never learns an owner id. The credential pools are loaded through the same
        call, BEFORE the engine is provisioned, so the first transcription already
        runs against the credentials the rotation will use. Failures (and an
        unknown durable state) are logged, never fatal: the engine then simply
        keeps the bootstrap configuration it was provisioned with, which is the
        documented degradation for an unreadable store.
        """
        try:
            if not self.owner_id:
                return
            from backend.ai import config_store
            from backend.services.stt_engine_factory import apply_stt_config_async
            if config is None:
                config = await config_store.get_config(self.owner_id)
            if config.get(config_store.DEGRADED_READ_KEY):
                logger.warning(
                    "STT settings: durable AI config unreadable — keeping the "
                    "provisioned bootstrap settings",
                )
                return
            status = await apply_stt_config_async(config)
            trace(
                "STT_SETTINGS_APPLIED",
                configured=status.get("configured"),
                provider=status.get("provider") or "-",
                stt_model=status.get("stt_model") or "-",
                stt_passes=status.get("stt_passes", "-"),
                reason=status.get("reason") or "-",
            )
        except Exception as exc:  # noqa: BLE001 — a settings apply is never fatal
            trace_exception("STT_SETTINGS_APPLY_FAILED", exc)
            logger.warning("STT settings apply failed: %s", exc)

    async def _apply_persisted_tts_settings(self, config: dict | None = None) -> None:
        """Install the owner's persisted Text-to-Speech selection at startup.

        The owner's stored provider/model/voice triple is resolved by the TTS
        control plane (``backend/ai/tts_control_plane.parse_tts_config``) and the
        credential pools are loaded through the SAME call
        (``backend/services/tts_service.apply_tts_settings_async``) — this is the
        ONLY conversion site, so the boundary still never reads the store and
        never learns an owner id. A failed (or unknown) durable read is not
        treated as "no settings": the boundary simply keeps the default selection
        rather than having a configured provider dropped because the database
        blinked. Failures are logged, never fatal.
        """
        try:
            if not self.owner_id:
                return
            from backend.ai import config_store
            from backend.services.tts_service import apply_tts_settings_async
            if config is None:
                config = await config_store.get_config(self.owner_id)
            if config.get(config_store.DEGRADED_READ_KEY):
                logger.warning(
                    "TTS settings: durable AI config unreadable — keeping the "
                    "default selection",
                )
                return
            status = await apply_tts_settings_async(config)
            trace(
                "TTS_SETTINGS_APPLIED",
                configured=status.get("configured"),
                provider=status.get("provider") or "-",
                tts_model=status.get("tts_model") or "-",
                tts_voice=status.get("tts_voice") or "-",
                reason=status.get("reason") or "-",
            )
        except Exception as exc:  # noqa: BLE001 — a settings apply is never fatal
            trace_exception("TTS_SETTINGS_APPLY_FAILED", exc)
            logger.warning("TTS settings apply failed: %s", exc)

    def _wire_ai_tools(self) -> None:
        try:
            from backend.ai.engine.engine import get_engine
            from backend.ai.tools.registry import create_default_registry
            from backend.ai.tools.context import ToolContext
            from backend.telegram_api import TelegramAPI

            engine = get_engine()
            tool_ctx = ToolContext(
                telegram=TelegramAPI(self.client),
                owner_id=self.owner_id,
                tz_str=self.tz_str,
                client=self.client,
            )
            registry = create_default_registry(tool_ctx)
            engine.attach_tools(registry, tool_ctx, owner_id=self.owner_id, tz_str=self.tz_str)
            trace("AI_TOOLS_WIRED", gen=self.client_generation)
            logger.info("AI tool runtime wired (gen=%d)", self.client_generation)
        except Exception as exc:
            trace_exception("AI_TOOLS_WIRE_FAILED", exc)
            logger.warning("AI tool runtime wiring failed: %s", exc)

    async def _start_helper(self) -> None:
        if not self.helper_enabled:
            return
        try:
            helper = await build_helper(self.bot_token)
            if helper is not None:
                self.helper_client = helper
                set_helper_connected(True)
                update_heartbeat_state(helper_connected=True)
                register_helper_hooks(helper)

                from backend.helper.client import get_bot_username, get_bot_id
                bot_username = get_bot_username()
                bot_id = get_bot_id()
                set_helper_username(bot_username)
                set_helper_id(bot_id)
                if not bot_username:
                    logger.warning(
                        "Helper bot has no public @username (id=%s) — "
                        "inline panels will fail until a username is set "
                        "via BotFather or Telegram settings",
                        bot_id,
                    )

                from backend.helper.inline_engine import register_inline_handler
                register_inline_handler(helper, self.owner_id)
                from backend.helper.panels import register_callback_handlers
                register_callback_handlers(helper, self.owner_id)

                self._start_helper_loop(helper)

                trace("HELPER_STARTED", username=bot_username, bot_id=bot_id)
        except Exception as exc:
            trace_exception("HELPER_START_FAILED", exc)
            logger.error("Helper bot start failed: %s", exc)
            set_helper_connected(False)
            update_heartbeat_state(helper_connected=False)

    def _start_helper_loop(self, helper) -> None:
        if self._helper_task is not None and not self._helper_task.done():
            trace("HELPER_LOOP_ALREADY_RUNNING")
            return
        self._helper_task = immortal_create_task(
            helper.run_until_disconnected,
            name="lifeos-helper",
        )
        trace("HELPER_LOOP_STARTED", gen=self.client_generation)

    async def _stop_helper_loop(self) -> None:
        task = self._helper_task
        self._helper_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

    async def _start_task_scheduler(self) -> None:
        if self._task_scheduler is None:
            from backend.ai.database.task_repository import get_task_repository
            from backend.ai.task_scheduler import TaskScheduler
            from backend.ai.task_execution import TaskExecutionCoordinator
            from backend.ai.tools.context import ToolContext
            from backend.ai.tools.executor import ToolExecutor
            from backend.ai.tools.registry import create_default_registry
            from backend.telegram_api import TelegramAPI
            context = ToolContext(
                telegram=TelegramAPI(self.client),
                owner_id=self.owner_id,
                tz_str=self.tz_str,
                client=self.client,
            )
            registry = create_default_registry(context)
            executor = ToolExecutor(registry, context)
            coordinator = TaskExecutionCoordinator(
                get_task_repository(), executor, self.owner_id, context,
                # Scheduled actions must always run against the CURRENT self
                # client: recovery/hard-reset rebuilds the client, so a
                # coordinator that captured one client at startup would fail
                # every scheduled Telegram action after a rebuild.
                client_provider=lambda: self.client,
            )

            # Notification transport: resolve the CURRENT self client at call
            # time so a rebuilt client (recovery/hard reset) never leaves the
            # notifier pointing at a stale connection.
            from backend.ai.notifications import TaskNotificationService
            from backend.ai.task_notifications import TaskOutcomeNotifier

            async def _notify_sender(owner: int, message: str) -> object:
                if not self.client or owner != self.owner_id:
                    raise RuntimeError("notification sender unavailable")
                sent = await TelegramAPI(self.client).send_message(owner, message)
                # An outcome notification is also a message emitted by task
                # execution: record its exact identity so Intelligent Reaction
                # never evaluates it.
                from backend.services.scheduled_message_origin import note_scheduled_send

                note_scheduled_send(sent)
                return sent

            notification_service = TaskNotificationService(_notify_sender, self.owner_id)
            outcome_notifier = TaskOutcomeNotifier(
                get_task_repository(), notification_service, self.owner_id
            )

            from backend.ai import model_maintenance

            self._task_scheduler = TaskScheduler(
                get_task_repository(), self.owner_id, coordinator, outcome_notifier,
                maintenance=model_maintenance.get_service(),
            )

            # Event-driven automation shares the same repository, execution
            # coordinator, and outcome notifier as the time scheduler — no
            # parallel authorities. The handler is a no-op until configured.
            from backend.ai.task_answers import TaskAnswerResolver
            from backend.ai.task_event_dispatcher import TaskEventDispatcher
            from backend.bot.handlers import task_events
            task_events.configure(TaskEventDispatcher(
                get_task_repository(), self.owner_id, coordinator, outcome_notifier
            ))
            # Durable question/answer correlation (Part 3D): the SAME event
            # handler also feeds the resolver, so the owner's explicit reply
            # to a sent question resumes the parked occurrence through the
            # existing scheduler path. No second loop, no second authority.
            task_events.configure_answer_resolver(TaskAnswerResolver(
                get_task_repository(), self.owner_id
            ))
        await self._task_scheduler.start()

    async def _stop_task_scheduler(self) -> None:
        scheduler = self._task_scheduler
        self._task_scheduler = None
        if scheduler is not None:
            await scheduler.stop()

    async def _resume_bio_cron(self) -> None:
        from backend.db import client as db_client
        try:
            state = await db_client.get_bio_state(self.owner_id)
            if state and state.get("is_active"):
                bio_engine.start_cron(self.client, self.owner_id, self.tz_str)
                set_bio_cron_ok(True)
                trace("BIO_CRON_RESUMED")
            elif self.cfg.get("BIO_UPDATE_ENABLED"):
                bio_engine.start_cron(self.client, self.owner_id, self.tz_str)
                set_bio_cron_ok(True)
                trace("BIO_CRON_AUTO_STARTED")
        except Exception as exc:
            trace_exception("BIO_CRON_RESUME_FAILED", exc)

    async def _resume_username_cron(self) -> None:
        from backend.db import client as db_client
        try:
            state = await db_client.get_username_state(self.owner_id)
            if state and state.get("is_active"):
                username_engine.start_cron(self.client, self.owner_id, self.tz_str)
                set_username_cron_ok(True)
                trace("USERNAME_CRON_RESUMED")
            elif self.cfg.get("USERNAME_UPDATE_ENABLED"):
                username_engine.start_cron(self.client, self.owner_id, self.tz_str)
                set_username_cron_ok(True)
                trace("USERNAME_CRON_AUTO_STARTED")
        except Exception as exc:
            trace_exception("USERNAME_CRON_RESUME_FAILED", exc)

    async def _stop_run_loop(self) -> None:
        task = self._run_task
        self._run_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

    def _start_run_loop(self) -> None:
        if self._run_task is not None and not self._run_task.done():
            return
        self._run_task = immortal_create_task(self._run_loop, name="lifeos-run")

    async def _run_loop(self) -> None:
        while not self.shutdown_event.is_set():
            try:
                await self.client.run_until_disconnected()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                trace_exception("SELF_RUN_LOOP_ERROR", exc, gen=self.client_generation)
                logger.exception("Run loop error: %s", exc)

            if self.shutdown_event.is_set():
                break

            # An intentional recovery disconnect is in progress. The recovery
            # path owns the connection lifecycle and will recreate this run
            # task — do NOT interpret the disconnect as permanent death and
            # fight the recovery by re-entering run_until_disconnected().
            if self._recovery_lock.locked():
                trace("SELF_RUN_LOOP_YIELDS_TO_RECOVERY", gen=self.client_generation)
                break

            self._client_alive = False
            set_telethon_connected(False)
            update_heartbeat_state(self_connected=False)
            self._trace_telethon_disconnect("run_until_disconnected_returned")
            await asyncio.sleep(2)
            continue

        trace("SELF_RUN_LOOP_EXITED", gen=self.client_generation)

    async def _trigger_reconnect(self) -> None:
        if self._recovery_lock.locked():
            return
        if self._in_reconnect_cooldown():
            trace("RECONNECT_COOLDOWN", remaining=f"{self._reconnect_cooldown_until - time.monotonic():.0f}s")
            return

        escalate = False
        async with self._recovery_lock:
            # Re-check after acquiring the lock — a queued reconnect must not
            # run again immediately after another reconnect just succeeded.
            if self._in_reconnect_cooldown():
                return

            trace("WATCHDOG_RECOVERY", reason="reconnect")
            logger.warning("WATCHDOG_RECOVERY — reconnect triggered")

            try:
                # Single connection ownership: stop the run loop before touching
                # the client so run_until_disconnected() cannot fight the
                # intentional disconnect.
                await self._stop_run_loop()

                self._client_alive = False
                set_telethon_connected(False)
                update_heartbeat_state(self_connected=False)

                if self.client:
                    await asyncio.wait_for(self.client.disconnect(), timeout=10.0)
                await asyncio.sleep(1)
                await asyncio.wait_for(self.client.connect(), timeout=30.0)

                authorized = await asyncio.wait_for(
                    self.client.is_user_authorized(), timeout=15.0
                )
                if not authorized:
                    raise RuntimeError("Session not authorized after reconnect")

                self._client_alive = True
                self._reconnect_cooldown_until = time.monotonic() + _RECONNECT_COOLDOWN
                set_telethon_connected(True)
                update_heartbeat_state(self_connected=True)
                set_last_update()
                set_last_telethon_event()

                self._start_run_loop()

                # A lightweight reconnect only heals the self client — if the
                # helper bot is enabled but dead, restart it in place so the
                # READY_BUT_DISCONNECTED invariant can resolve.
                if self.helper_enabled and (
                    self.helper_client is None
                    or not self.helper_client.is_connected()
                ):
                    logger.warning(
                        "SELF_RECONNECTED — helper %s, restarting helper bot",
                        "missing" if self.helper_client is None else "disconnected",
                    )
                    await self._stop_helper_loop()
                    await self._stop_helper()
                    set_helper_connected(False)
                    update_heartbeat_state(helper_connected=False)
                    try:
                        await self._start_helper()
                    except Exception as exc:
                        trace_exception("HELPER_RESTART_FAILED", exc)
                        logger.error("HELPER_RESTART_FAILED: %s", exc)

                trace("SELF_RECONNECTED", gen=self.client_generation)
                logger.info("SELF_RECONNECTED (gen=%d)", self.client_generation)
                return

            except Exception as exc:
                trace_exception("RECONNECT_FAILED", exc, gen=self.client_generation)
                logger.warning("RECONNECT_FAILED: %s — escalating to rebuild", exc)
                set_last_rebuild_reason(f"reconnect_failed: {exc}")
                escalate = True

        if escalate:
            await self._trigger_full_recovery()

    async def _trigger_full_recovery(self) -> None:
        if self._in_recovery_cooldown():
            return

        async with self._recovery_lock:
            self._recovery_attempts += 1
            attempt = self._recovery_attempts
            trace("WATCHDOG_RECOVERY", reason="full", attempt=attempt)
            logger.warning("WATCHDOG_RECOVERY — full recovery attempt %d/%d",
                          attempt, _MAX_RECOVERY_ATTEMPTS)

            try:
                await self._do_recovery(attempt)
            except Exception as exc:
                trace_exception("RECOVERY_FAILED", exc, attempt=attempt)
                logger.error(
                    "RECOVERY_FAILED — attempt %d: %s",
                    attempt, exc,
                )
                record_event("runtime", "recovery", 0, "ERROR", str(exc))
                set_last_rebuild_reason(f"recovery_error: {exc}")
                set_task_state("lifeos-recovery", "FAILED")
                try:
                    from backend.runtime.crash_diagnostics import record_exception, record_runtime_event
                    record_exception(exc, source=f"recovery_attempt_{attempt}")
                    record_runtime_event("RECOVERY_FAILED", f"attempt={attempt}: {exc}")
                except Exception:
                    pass
                if attempt >= _MAX_RECOVERY_ATTEMPTS:
                    from backend.runtime.crash_diagnostics import record_exit_reason, dump_crash_snapshot
                    record_exit_reason("TELETHON_FATAL", f"recovery exhausted after {attempt} attempts: {exc}")
                    dump_crash_snapshot(reason=f"recovery_exhausted:{type(exc).__name__}")
                    logger.error("Recovery exhausted after %d attempts — exiting so Render restarts", attempt)
                    self._transition(RuntimeState.FAILED)
                    import sys as _sys
                    _sys.exit(1)
                immortal_create_task(self._retry_full_recovery, name="lifeos-recovery-retry")
                return

    async def _do_recovery(self, attempt: int) -> None:
        delay = _backoff(attempt)
        trace("RECOVERY_STARTED", attempt=attempt, backoff=f"{delay:.1f}s")
        logger.info("RECOVERY_STARTED — attempt %d, backoff %.1fs", attempt, delay)

        set_task_state("lifeos-recovery", "RUNNING")

        logger.info("Recovery: stopping helper bot")
        await self._stop_helper_loop()
        await self._stop_helper()
        set_helper_connected(False)
        update_heartbeat_state(helper_connected=False)

        logger.info("Recovery: clearing inline panel state")
        await get_lifecycle().shutdown_all()
        clear_all_targets()

        logger.info("Recovery: cancelling run task")
        if self._run_task and not self._run_task.done():
            self._run_task.cancel()
            try:
                await asyncio.wait_for(self._run_task, timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            self._run_task = None

        logger.info("Recovery: cancelling orphan tasks")
        await self._cancel_orphan_tasks()

        logger.info("Recovery: disposing dead client")
        old_client = self.client
        self.client = None
        self._client_alive = False
        set_telethon_connected(False)
        if old_client is not None:
            try:
                await asyncio.wait_for(old_client.disconnect(), timeout=10.0)
            except (asyncio.TimeoutError, Exception):
                logger.warning("Recovery: old client disconnect timed out")

        await asyncio.sleep(delay)

        if self.shutdown_event.is_set():
            return

        try:
            trace("SELF_REBUILDING", gen=self.client_generation + 1)
            logger.info("Recovery: building new client")
            await self._build_and_register()
            self._start_run_loop()
            trace("SELF_RECONNECTED", gen=self.client_generation)
            logger.info("Recovery: new client ready (gen=%d)", self.client_generation)

            if self.helper_enabled:
                set_self_client(self.client)

            if self.helper_enabled:
                logger.info("Recovery: restarting helper bot")
                await self._start_helper()

            logger.info("Recovery: resuming cron engines")
            await self._resume_bio_cron()
            await self._resume_username_cron()

            self._recovery_attempts = 0
            self._recovery_cooldown_until = time.time() + _RECOVERY_COOLDOWN
            self._transition(RuntimeState.READY)
            set_supervisor_ok(True)
            set_task_state("lifeos-recovery", "DONE")
            increment_restart()
            trace("RECOVERY_SUCCESS", gen=self.client_generation)
            logger.info("RUNTIME_RECOVERED (gen=%d)", self.client_generation)
            record_event("runtime", "recovery", 0, "SUCCESS",
                         f"gen={self.client_generation}")

        except Exception as exc:
            trace_exception("RECOVERY_BUILD_FAILED", exc, gen=self.client_generation)
            logger.error("RECOVERY_BUILD_FAILED: %s", exc)
            raise

    async def _retry_full_recovery(self) -> None:
        await asyncio.sleep(30.0)
        if self.shutdown_event.is_set():
            return
        await self._trigger_full_recovery()

    async def _hard_reset_runtime(self) -> None:
        if self.shutdown_event.is_set():
            return
        if self._in_recovery_cooldown():
            return

        try:
            acquired = await asyncio.wait_for(
                self._recovery_lock.acquire(), timeout=10.0,
            )
            if not acquired:
                return
        except asyncio.TimeoutError:
            return

        try:
            trace("RECOVERY_START", reason="failsafe_hard_reset")
            logger.error("RECOVERY_START — failsafe hard reset triggered")

            trace("CLIENT_REBUILD", gen=self.client_generation + 1, reason="failsafe")
            logger.warning("CLIENT_REBUILD — failsafe destroying all Telethon tasks")

            await self._stop_helper_loop()
            await self._stop_helper()
            set_helper_connected(False)
            update_heartbeat_state(helper_connected=False)

            await get_lifecycle().shutdown_all()
            clear_all_targets()

            if self._run_task and not self._run_task.done():
                self._run_task.cancel()
                try:
                    await asyncio.wait_for(self._run_task, timeout=5.0)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                    pass
                self._run_task = None

            await self._cancel_orphan_tasks()

            old_client = self.client
            self.client = None
            self._client_alive = False
            set_telethon_connected(False)
            update_heartbeat_state(self_connected=False)
            if old_client is not None:
                try:
                    await asyncio.wait_for(old_client.disconnect(), timeout=10.0)
                except (asyncio.TimeoutError, Exception):
                    logger.warning("Failsafe: old client disconnect timed out")

            await asyncio.sleep(2)

            if self.shutdown_event.is_set():
                return

            try:
                new_client = await asyncio.wait_for(
                    build_client(self.api_id, self.api_hash, self.session_string),
                    timeout=_REBUILD_TIMEOUT,
                )
                self.client = new_client
                self.client_generation += 1
                set_client_generation(self.client_generation)
                set_telethon_connected(True)
                self._client_alive = True
                update_heartbeat_state(
                    self_connected=True,
                    client_generation=self.client_generation,
                    _client_ref=self.client,
                )
                trace("CLIENT_REBUILD_OK", gen=self.client_generation, reason="failsafe")
                logger.info("CLIENT_REBUILD_OK — failsafe new client ready (gen=%d)", self.client_generation)
            except asyncio.TimeoutError:
                trace("CLIENT_REBUILD_FAILED", gen=self.client_generation, reason="failsafe_timeout")
                logger.error("CLIENT_REBUILD_FAILED — failsafe build timed out")
                self._recovery_lock.release()
                immortal_create_task(self._retry_full_recovery, name="lifeos-failsafe-retry")
                return
            except Exception as exc:
                trace_exception("CLIENT_REBUILD_FAILED", exc, gen=self.client_generation, reason="failsafe")
                logger.error("CLIENT_REBUILD_FAILED — failsafe: %s", exc)
                immortal_create_task(self._retry_full_recovery, name="lifeos-failsafe-retry")
                return

            try:
                await asyncio.wait_for(
                    asyncio.get_event_loop().run_in_executor(
                        None, register_all, self.client, self.owner_id, self.tz_str
                    ),
                    timeout=_REGISTER_TIMEOUT,
                )
            except asyncio.TimeoutError:
                trace("CLIENT_REBUILD_FAILED", gen=self.client_generation, reason="failsafe_register_timeout")
                logger.error("CLIENT_REBUILD_FAILED — failsafe registration timed out")
                self._recovery_lock.release()
                immortal_create_task(self._retry_full_recovery, name="lifeos-failsafe-retry")
                return
            except Exception as exc:
                trace_exception("CLIENT_REBUILD_FAILED", exc, gen=self.client_generation, reason="failsafe_register")
                logger.error("CLIENT_REBUILD_FAILED — failsafe registration error: %s", exc)
                immortal_create_task(self._retry_full_recovery, name="lifeos-failsafe-retry")
                return

            set_last_update()
            set_last_telethon_event()

            if self.helper_enabled:
                set_self_client(self.client)
                configure_lifecycle(self.client, self.owner_id)
                configure_callback_trace(self.client, self.owner_id)
                register_input_listener(self.client, self.owner_id)

            bio_engine.update_client(self.client)
            username_engine.update_client(self.client)

            self._run_task = immortal_create_task(
                self._run_loop, name="lifeos-run"
            )

            await self._resume_bio_cron()
            await self._resume_username_cron()

            try:
                await self._verify_heartbeat()
            except Exception:
                pass

            if self.helper_enabled:
                await self._start_helper()

            self._recovery_attempts = 0
            self._recovery_cooldown_until = time.time() + _RECOVERY_COOLDOWN
            self._transition(RuntimeState.READY)
            set_supervisor_ok(True)
            set_task_state("lifeos-recovery", "DONE")
            increment_restart()
            trace("RECOVERY_SUCCESS", action="failsafe", gen=self.client_generation)
            logger.info("RUNTIME_RECOVERED — failsafe recovery complete (gen=%d)",
                        self.client_generation)
            record_event("runtime", "recovery", 0, "SUCCESS",
                         f"gen={self.client_generation},reason=failsafe")
        except Exception as exc:
            trace_exception("RECOVERY_FAILED", exc, reason="failsafe")
            logger.error("RECOVERY_FAILED — failsafe: %s", exc)
            immortal_create_task(self._retry_full_recovery, name="lifeos-failsafe-retry")
            return
        finally:
            if self._recovery_lock.locked():
                self._recovery_lock.release()

    async def _verify_heartbeat(self) -> None:
        client = self.client
        if client is None:
            raise RuntimeError("No client after build")
        try:
            await asyncio.wait_for(client.get_me(), timeout=_RPC_TIMEOUT)
            logger.info(
                "WATCHDOG_HEARTBEAT_OK — verification passed (gen=%d)",
                self.client_generation,
            )
        except Exception as exc:
            raise RuntimeError(f"Heartbeat verification failed: {exc}") from exc

    async def _cancel_orphan_tasks(self) -> None:
        current = asyncio.current_task()
        protected_names = {
            "lifeos-web", "lifeos-web-server", "lifeos-heartbeat",
            "lifeos-keepalive", "lifeos-task-supervisor",
            "lifeos-task-scheduler",
            "lifeos-profile-scheduler", "lifeos-tg-supervisor",
            "lifeos-diagnostics", "lifeos-failsafe",
            "lifeos-helper-supervisor", "lifeos-helper",
            "lifeos-run",
        }
        to_cancel = []
        for task in asyncio.all_tasks():
            if task is current:
                continue
            name = task.get_name()
            if name in protected_names:
                continue
            if name.startswith("lifeos-panel-timer-"):
                continue
            if task.done():
                continue
            to_cancel.append(task)
        for task in to_cancel:
            task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)

    def _start_web_server(self) -> None:
        if self._web_task is not None and not self._web_task.done():
            return
        import os
        import uvicorn
        from backend.web.app import app, set_owner_id

        set_owner_id(self.owner_id)
        port = int(os.environ.get("PORT", self.cfg.get("PORT", 8000)))
        config = uvicorn.Config(
            app,
            host="0.0.0.0",
            port=port,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        self._web_task = immortal_create_task(
            lambda: server.serve(),
            name="lifeos-web-server",
        )
        trace("WEB_SERVER_STARTING", host="0.0.0.0", port=port)
        logger.info("Web server starting on 0.0.0.0:%d", port)

    async def _stop_web_server(self) -> None:
        if self._web_task is None:
            return
        if not self._web_task.done():
            self._web_task.cancel()
            try:
                await asyncio.wait_for(self._web_task, timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        self._web_task = None

    async def _stop_helper(self) -> None:
        helper = self.helper_client
        self.helper_client = None
        set_helper_username("")
        set_helper_id(0)
        if helper is not None:
            try:
                await asyncio.wait_for(helper.disconnect(), timeout=10.0)
            except (asyncio.TimeoutError, Exception):
                pass
        try:
            await disconnect_helper()
        except Exception:
            pass

    def _in_recovery_cooldown(self) -> bool:
        return time.time() < self._recovery_cooldown_until

    def _in_reconnect_cooldown(self) -> bool:
        return time.monotonic() < self._reconnect_cooldown_until

    async def stop(self) -> None:
        trace("SHUTDOWN_INITIATED")
        logger.info("Shutdown initiated")
        self._transition(RuntimeState.STOPPING)
        self.shutdown_event.set()
        try:
            from backend.runtime.crash_diagnostics import record_runtime_event
            record_runtime_event("SHUTDOWN_INITIATED", f"gen={self.client_generation}")
        except Exception:
            pass

        from backend.bio import engine as bio_engine
        from backend.username import engine as username_engine
        await bio_engine.stop_cron()
        await username_engine.stop_cron()
        await self._stop_task_scheduler()

        from backend.runtime.heartbeat import stop_heartbeat
        from backend.runtime.keepalive import stop_keepalive
        from backend.runtime.failsafe import stop_failsafe
        from backend.runtime.diagnostics import stop_diagnostics
        from backend.runtime.memory_cleanup import stop_memory_cleanup
        await stop_heartbeat()
        await stop_keepalive()
        await stop_failsafe()
        await stop_diagnostics()
        await stop_memory_cleanup()

        # Flush the aggregate attribution record while the DB pool is still
        # available; the policy snapshot is read-only and never raises.
        try:
            from backend.observability import egress_attribution as egress
            from backend.services import outbound_bandwidth_service as governor

            egress.shutdown(policy=governor.get_policy_snapshot())
        except Exception:  # noqa: BLE001
            pass

        # Release the bounded Supabase pool that every DB, task and audit
        # dispatch runs on. A later caller re-creates it lazily, so no
        # in-flight persistence path can observe a shut-down executor.
        from backend.db.client import shutdown_db_executor
        shutdown_db_executor()

        if self._run_task and not self._run_task.done():
            self._run_task.cancel()
            try:
                await asyncio.wait_for(self._run_task, timeout=10.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        await self._stop_web_server()

        await self._stop_helper_loop()
        await self._stop_helper()

        if self.client is not None:
            try:
                trace("SELF_DISCONNECTED", reason="shutdown")
                await asyncio.wait_for(self.client.disconnect(), timeout=10.0)
            except (asyncio.TimeoutError, Exception):
                logger.warning("Self-client disconnect timed out during shutdown")

        from backend.helper.lifecycle import get_lifecycle
        await get_lifecycle().shutdown_all()

        await self._cancel_orphan_tasks()

        set_supervisor_ok(False)
        set_telethon_connected(False)
        set_helper_connected(False)
        update_heartbeat_state(helper_connected=False)
        trace("SHUTDOWN_COMPLETE")
        logger.info("LifeOS stopped cleanly.")
        try:
            from backend.runtime.crash_diagnostics import record_runtime_event
            record_runtime_event("SHUTDOWN_COMPLETE", "stop() finished")
        except Exception:
            pass
