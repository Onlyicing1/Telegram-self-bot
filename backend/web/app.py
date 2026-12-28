"""
FastAPI micro web server — keeps Render's HTTP health check satisfied
and exposes read-only API endpoints for the dashboard UI.
"""
import asyncio
import logging
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse,
)

from backend.db import client as db_client
from backend.health import snapshot as health_snapshot
from backend.observability import egress_attribution as egress
from backend.services import settings_service

logger = logging.getLogger(__name__)

app = FastAPI(title="LifeOS", docs_url=None, redoc_url=None)
# Measurement only, and a pass-through unless RENDER_EGRESS_ATTRIBUTION=1.
# Counting here covers every response this process serves (API, health,
# static assets, SPA fallback) including streamed bodies.
app.add_middleware(egress.AppResponseMiddleware)

_DIST = Path(__file__).parent.parent / "dist"
# The public guide website: a standalone static site, served read-only. It is
# deliberately outside `dist/` so the docs never depend on a frontend build.
_GUIDE = Path(__file__).parent.parent.parent / "guide"

_owner_id: int = 0


def set_owner_id(owner_id: int) -> None:
    global _owner_id
    _owner_id = owner_id


def _optional_off(key: str) -> bool:
    """Whether an optional traffic control is OFF (unreadable means OFF)."""
    from backend.services import optional_traffic_service

    try:
        return not optional_traffic_service.is_enabled(key)
    except Exception:  # noqa: BLE001
        return True


def _off_payload(key: str) -> dict:
    return {
        "disabled": True,
        "reason": f"optional traffic control '{key}' is OFF",
    }


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/status")
async def api_status():
    from backend.observability.runtime_status import runtime_status
    return runtime_status()


@app.get("/api/ai/stats")
async def api_ai_stats():
    from backend.observability.ai_stats import ai_statistics
    return ai_statistics()


@app.get("/api/db/stats")
async def api_db_stats():
    from backend.observability.db_stats import database_statistics
    return database_statistics(owner_id=_owner_id)


@app.get("/api/health/snapshot")
async def api_health_snapshot():
    from backend.observability.health_snapshot import health_snapshot
    return health_snapshot()


@app.get("/api/performance")
async def api_performance():
    from backend.observability.performance import performance_report
    return performance_report(owner_id=_owner_id)


@app.get("/api/diagnostics/events")
async def api_diagnostics_events(limit: int = 50, module: str | None = None, errors_only: bool = False):
    from backend.diagnostics import filter_events
    events = filter_events(limit=limit, module=module, errors_only=errors_only)
    return {"events": events, "count": len(events)}


@app.get("/api/maintenance")
async def api_maintenance_report():
    from backend.observability.maintenance import run_all_maintenance
    return run_all_maintenance()


@app.get("/api/saves")
async def list_saves(limit: int = 50, offset: int = 0):
    if _optional_off("dashboard_reads"):
        return {**_off_payload("dashboard_reads"), "items": [], "total": 0}
    try:
        items, total = await db_client.list_saves(_owner_id, limit=limit, offset=offset)
        return {"items": items, "total": total}
    except Exception as exc:
        logger.error("api/saves error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/saves/{save_code}")
async def get_save(save_code: str):
    try:
        row = await db_client.query_save(save_code)
        if not row:
            raise HTTPException(status_code=404, detail="Not found")
        return row
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("api/saves/%s error: %s", save_code, exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/bio")
async def get_bio():
    if _optional_off("dashboard_reads"):
        return _off_payload("dashboard_reads")
    try:
        state = await db_client.get_bio_state(_owner_id)
        return state or {}
    except Exception as exc:
        logger.error("api/bio error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/settings")
async def get_settings():
    try:
        return settings_service.get_all()
    except Exception as exc:
        logger.error("api/settings error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.patch("/api/settings")
async def update_setting(body: dict):
    """Update one panel setting (e.g. dashboard_font). Validates through
    settings_service; returns the full settings map on success."""
    key = (body.get("key") or "").strip()
    value = body.get("value")
    if not key:
        raise HTTPException(status_code=400, detail="key is required")
    ok = settings_service.set_setting(key, value)
    if not ok:
        raise HTTPException(status_code=400, detail=f"Invalid value for '{key}'")
    return settings_service.get_all()


@app.get("/api/logs")
async def get_logs(limit: int = 100):
    if _optional_off("dashboard_reads"):
        return {**_off_payload("dashboard_reads"), "logs": []}
    try:
        logs = await db_client.list_logs(_owner_id, limit=limit)
        return {"logs": logs}
    except Exception as exc:
        logger.error("api/logs error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/ai/providers")
async def api_ai_providers():
    from backend.ai.discovery import discover_providers
    results = await discover_providers()
    return {"providers": [r.__dict__ for r in results]}


@app.get("/api/ai/models")
async def api_ai_models_all():
    """Discovered models for every configured (has-key) provider, concurrently."""
    if _optional_off("provider_catalog_requests"):
        raise HTTPException(status_code=503, detail=_off_payload("provider_catalog_requests"))
    from backend.ai.discovery import discover_providers
    from backend.ai.model_discovery import (
        fetch_models,
        get_api_key_for_provider,
        get_base_url_for_provider,
        get_last_fetch_source,
        get_last_fetch_status,
    )

    results = await discover_providers()
    configured = [
        r for r in results
        if r.has_key and r.capability_kind == "chat"
    ]

    async def _load(p):
        api_key = get_api_key_for_provider(p.name)
        base_url = get_base_url_for_provider(p.name)
        models = await fetch_models(p.name, api_key, base_url)
        return {
            "provider": p.name,
            "display_name": p.display_name,
            "icon": p.icon,
            "status": p.status,
            "source": get_last_fetch_source(p.name) or "",
            "discovery_status": get_last_fetch_status(p.name) or "unknown",
            # The complete catalog: a display cap here silently hides every
            # model past it (Gemini's alphabetically-later ids were cut off),
            # and the selector would offer a partial provider catalog.
            "models": [m.__dict__ for m in models],
        }

    if not configured:
        return {"providers": []}

    loaded = await asyncio.gather(*[_load(p) for p in configured], return_exceptions=True)
    providers = [p for p in loaded if isinstance(p, dict)]
    return {"providers": providers}


@app.get("/api/ai/models/{provider_name}")
async def api_ai_models(provider_name: str):
    if _optional_off("provider_catalog_requests"):
        raise HTTPException(status_code=503, detail=_off_payload("provider_catalog_requests"))
    from backend.ai.discovery import get_provider_info
    from backend.ai.model_discovery import (
        fetch_models,
        get_api_key_for_provider,
        get_base_url_for_provider,
        get_last_fetch_source,
        get_last_fetch_status,
    )
    info = get_provider_info(provider_name)
    if info and info.get("capability_kind", "chat") != "chat":
        raise HTTPException(
            status_code=400,
            detail=f"Provider '{provider_name}' does not expose chat models",
        )
    api_key = get_api_key_for_provider(provider_name)
    base_url = get_base_url_for_provider(provider_name)
    if not api_key:
        raise HTTPException(status_code=400, detail="No API key configured for this provider")
    models = await fetch_models(provider_name, api_key, base_url)
    return {
        "provider": provider_name,
        "source": get_last_fetch_source(provider_name) or "api",
        "discovery_status": get_last_fetch_status(provider_name) or "unknown",
        "models": [m.__dict__ for m in models],
    }


@app.get("/api/ai/config")
async def api_ai_config():
    from backend.ai.config_store import get_config
    config = await get_config(_owner_id)
    return config


@app.post("/api/ai/provider")
async def api_ai_set_provider(body: dict):
    from backend.ai.config_store import update_provider
    from backend.ai.discovery import get_provider_info

    provider = (body.get("provider") or "").strip()
    if not provider:
        raise HTTPException(status_code=400, detail="provider is required")
    info = get_provider_info(provider)
    if not info:
        raise HTTPException(status_code=400, detail=f"Unknown provider '{provider}'")
    if info.get("capability_kind", "chat") != "chat":
        raise HTTPException(
            status_code=400,
            detail=f"Provider '{provider}' is a {info['capability_kind']} capability, not a chat provider",
        )
    # Discovery metadata knows every supported provider by name, but only
    # providers whose API key exists in this process's ENV are registered
    # with the runtime ProviderManager. Persisting an unregistered provider
    # would create a phantom config the AI menu and settings_get display
    # while the runtime keeps serving the previous provider — reject it
    # before persisting.
    from backend.ai.engine.engine import get_engine
    if provider not in get_engine().provider_manager.list_providers():
        raise HTTPException(
            status_code=400,
            detail=f"Provider '{provider}' is not available on this server (no API key configured)",
        )
    default_model = info.get("default_model", "") or ""
    ok = await update_provider(_owner_id, provider, default_model)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to save provider")
    # Persistence alone is not enough — the runtime provider instance must
    # switch immediately so chat uses the same (provider, model) pair. The
    # DEFAULT model is persisted together with the provider (mirroring
    # settings_set and the glass provider action): otherwise the old
    # provider's model stays in ai_config and the next per-request restore
    # flips the runtime back to a model the new provider may not serve.
    _apply_runtime_selection(provider, default_model)
    return {"success": True, "provider": provider, "model": default_model}


@app.post("/api/ai/model")
async def api_ai_set_model(body: dict):
    from backend.ai.config_store import get_config, update_model

    model = (body.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="model is required")
    ok = await update_model(_owner_id, model)
    if not ok:
        raise HTTPException(status_code=500, detail="Failed to save model")
    # Apply the model to the runtime provider instance (same authoritative path).
    config = await get_config(_owner_id)
    _apply_runtime_selection(config.get("provider", ""), model)
    return {"success": True, "model": model}


@app.post("/api/ai/triggers")
async def api_ai_update_triggers(body: dict):
    from backend.ai.config_store import update_triggers
    trigger_en = body.get("trigger_en", "")
    trigger_fa = body.get("trigger_fa", "")
    success, message = await update_triggers(_owner_id, trigger_en, trigger_fa)
    if not success:
        raise HTTPException(status_code=400, detail=message)
    return {"success": success, "message": message}


@app.post("/api/ai/test-models")
async def api_ai_test_models():
    if _optional_off("provider_catalog_requests"):
        raise HTTPException(status_code=503, detail=_off_payload("provider_catalog_requests"))
    from backend.ai.model_tester import test_all_models
    try:
        results = await test_all_models(owner_id=_owner_id, source="http")
        return results
    except Exception as exc:
        logger.error("api/ai/test-models error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


def _apply_runtime_selection(provider: str, model: str) -> None:
    """Push a (provider, model) selection into the runtime engine.

    Uses the same authoritative path as the glass actions and the chat
    entry points — never a parallel config store. Failures are logged,
    never raised (the persisted config_store remains the source of truth
    and the chat entry point re-applies it on the next request).
    """
    try:
        from backend.ai.engine.engine import apply_runtime_selection
        apply_runtime_selection(provider, model)
    except Exception as exc:
        logger.warning("api/ai: runtime selection apply failed: %s", exc)


# ── Appearance preview ───────────────────────────────────────────────────────
#
# These two routes are registered BEFORE the SPA fallback (added in
# mount_static below), so they are never shadowed by it and the existing
# /guide mount is untouched.
#
#   /appearance/preview/<version> — the public page Telegram fetches for its
#     web-page preview: Open Graph tags + an immediate continue to /guide/.
#   /appearance/image/<version>   — the stored image itself, versioned per
#     upload so a replacement is never served from Telegram's preview cache.

@app.get("/appearance/preview/{version}")
async def appearance_preview(version: str):
    from backend.services import appearance_service

    meta = appearance_service.preview_meta(version)
    if meta is None:
        raise HTTPException(status_code=404, detail="Not found")
    return HTMLResponse(appearance_service.preview_html(meta))


@app.get("/appearance/image/{version}")
async def appearance_image(version: str, fmt: str = "", thumb: int = 0):
    from backend.services import appearance_service

    # Telegram fetches an inline photo as a JPEG web document, so the panel's
    # media points here with ``?fmt=jpeg``, and its required THUMBNAIL document
    # points here with ``?fmt=jpeg&thumb=1``. The stored object is untouched:
    # both renditions are encoded on demand from the same bytes.
    if (fmt or "").strip().lower() in ("jpeg", "jpg"):
        encoded = await (
            appearance_service.telegram_thumb(version)
            if thumb
            else appearance_service.telegram_photo(version)
        )
        if encoded is None:
            raise HTTPException(status_code=404, detail="Not found")
        return Response(
            content=encoded,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    payload = await appearance_service.image_payload(version)
    if payload is None:
        raise HTTPException(status_code=404, detail="Not found")
    data, media_type = payload
    return Response(
        content=data,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


# ── Appearance preview video (HTTP inline media) ─────────────────────────────
#
# Telegram fetches these public, versioned URLs itself when the Helper Bot
# sends an inline video result. They are registered BEFORE the SPA fallback,
# serve ONLY the currently selected MP4 version, and never proxy arbitrary
# Storage keys. Traffic uses the existing outbound governor and emergency
# admission; the selected bytes are served from a bounded RAM cache.

_APPEARANCE_CHUNK = 64 * 1024


async def _admit_appearance_egress(byte_count: int):
    """Enforce the existing outbound policy before serving media bytes."""
    from backend.services import egress_emergency, outbound_bandwidth_service as bw

    size = int(byte_count or 0)
    if size <= 0:
        return None
    # The Appearance preview scope bypasses only staged percentage tiers; the
    # independent hard monthly/daily limits and trusted measurement still run.
    with bw.appearance_preview_scope():
        await bw.ensure_action_allowed(bw.ACTION_SINGLE_MEDIA, size)
        admission = await egress_emergency.admit_transfer(
            size, label="appearance_download",
        )
        try:
            await bw.reserve_outbound_bytes("telegram_media", size)
        except BaseException:
            admission.release()
            raise
    return admission


async def _stream_appearance_bytes(data: bytes, start: int, end: int, admission):
    try:
        position = start
        while position <= end:
            stop = min(position + _APPEARANCE_CHUNK, end + 1)
            yield data[position:stop]
            position = stop
    finally:
        if admission is not None:
            admission.release()


def _appearance_media_headers(total: int, length: int, *, thumb: bool) -> dict:
    return {
        "Content-Type": "image/jpeg" if thumb else "video/mp4",
        "Content-Length": str(length),
        "Accept-Ranges": "bytes" if not thumb else "none",
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
    }


@app.api_route("/appearance/video/{version}/file.mp4", methods=["GET", "HEAD"])
async def appearance_video_file(version: str, request: Request):
    from backend.services import appearance_service

    try:
        entry = await appearance_service.video_delivery_data(version)
    except appearance_service.VideoDeliveryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))

    data: bytes = entry["data"]
    total = len(data)
    try:
        parsed = appearance_service.parse_byte_range(
            request.headers.get("range"), total,
        )
    except ValueError:
        return Response(
            status_code=416,
            headers={
                "Content-Range": f"bytes */{total}",
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store",
            },
        )
    if parsed is None:
        start, end, status_code = 0, total - 1, 200
    else:
        start, end = parsed
        status_code = 206
    length = end - start + 1
    headers = _appearance_media_headers(total, length, thumb=False)
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{total}"
    if request.method == "HEAD":
        return Response(content=b"", status_code=status_code, headers=headers)
    try:
        admission = await _admit_appearance_egress(length)
    except Exception:  # noqa: BLE001 — fail closed before any video byte
        logger.warning("appearance video transfer refused by outbound policy")
        raise HTTPException(
            status_code=503,
            detail="Outbound bandwidth policy refused this media transfer.",
        )
    return StreamingResponse(
        _stream_appearance_bytes(data, start, end, admission),
        status_code=status_code,
        headers=headers,
    )


@app.api_route("/appearance/video/{version}/thumb.jpg", methods=["GET", "HEAD"])
async def appearance_video_thumb(version: str, request: Request):
    from backend.services import appearance_service

    try:
        entry = await appearance_service.video_delivery_data(version)
    except appearance_service.VideoDeliveryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))

    data: bytes = entry["thumb"]
    headers = _appearance_media_headers(len(data), len(data), thumb=True)
    if request.method == "HEAD":
        return Response(content=b"", status_code=200, headers=headers)
    try:
        admission = await _admit_appearance_egress(len(data))
    except Exception:  # noqa: BLE001 — fail closed before any thumbnail byte
        logger.warning("appearance thumbnail refused by outbound policy")
        raise HTTPException(
            status_code=503,
            detail="Outbound bandwidth policy refused this media transfer.",
        )
    return StreamingResponse(
        _stream_appearance_bytes(data, 0, len(data) - 1, admission),
        status_code=200,
        headers=headers,
    )


def mount_static():
    if _GUIDE.exists():
        app.mount("/guide", StaticFiles(directory=str(_GUIDE), html=True), name="guide")

    if _DIST.exists():
        app.mount("/assets", StaticFiles(directory=str(_DIST / "assets")), name="assets")

        @app.get("/{full_path:path}")
        async def spa_fallback(full_path: str):
            index = _DIST / "index.html"
            if index.exists():
                return FileResponse(str(index))
            return JSONResponse({"status": "LifeOS API running"})
    else:
        @app.get("/")
        async def root():
            return {"status": "LifeOS API running — no UI build found"}


mount_static()
