"""Focused tests for the application-response (ASGI) egress seam.

Every request here is served in-process: no real socket, Telegram, Supabase or
provider call is made.
"""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.testclient import TestClient

from backend.observability import egress_attribution as egress


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.delenv(egress.ENV_FLAG, raising=False)
    egress.reset()
    yield
    egress.reset()


def _enable(monkeypatch) -> None:
    monkeypatch.setenv(egress.ENV_FLAG, "1")


def _build_app(middlewares: int = 1) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None)
    for _ in range(middlewares):
        app.add_middleware(egress.AppResponseMiddleware)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/items")
    async def items():
        return {"items": list(range(10))}

    @app.get("/api/empty")
    async def empty():
        return Response(status_code=204)

    @app.get("/stream")
    async def stream():
        async def body():
            yield b"a" * 10
            yield b"b" * 20
            yield b"c" * 30

        return StreamingResponse(body(), media_type="text/plain")

    return app


def _bucket(category: str = egress.APP_HTTP_RESPONSE, label: str = "api") -> dict:
    return egress.snapshot()["categories"].get(category, {}).get(label, {})


async def _receive() -> dict:
    return {"type": "http.disconnect"}


def test_disabled_adds_no_counter(monkeypatch):
    app = _build_app()
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert egress.snapshot()["totals"]["operation_count"] == 0
    assert egress.snapshot()["categories"] == {}


def test_a_json_response_is_counted_once_with_its_route_label(monkeypatch):
    _enable(monkeypatch)
    app = _build_app()
    with TestClient(app) as client:
        response = client.get("/health")

    bucket = _bucket(label="health")
    assert bucket["exact_payload_bytes"] == len(response.content)
    assert bucket["operation_count"] == 1
    assert bucket["failed_operation_count"] == 0


def test_a_streamed_response_counts_every_emitted_chunk(monkeypatch):
    _enable(monkeypatch)
    app = _build_app()
    with TestClient(app) as client:
        response = client.get("/stream")

    assert response.content == b"a" * 10 + b"b" * 20 + b"c" * 30
    bucket = _bucket(label="spa")
    assert bucket["exact_payload_bytes"] == 60
    assert bucket["operation_count"] == 1
    assert bucket["incomplete_inbound_streams"] == 0


def test_an_empty_body_still_counts_one_operation(monkeypatch):
    _enable(monkeypatch)
    app = _build_app()
    with TestClient(app) as client:
        response = client.get("/api/empty")

    assert response.status_code == 204
    bucket = _bucket(label="api")
    assert bucket["exact_payload_bytes"] == 0
    assert bucket["operation_count"] == 1
    assert bucket["failed_operation_count"] == 0


@pytest.mark.asyncio
async def test_a_disconnect_mid_stream_keeps_only_the_emitted_bytes(monkeypatch):
    _enable(monkeypatch)

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {"type": "http.response.body", "body": b"x" * 7, "more_body": True}
        )
        raise RuntimeError("client disconnected")

    middleware = egress.AppResponseMiddleware(app)
    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    with pytest.raises(RuntimeError):
        await middleware(
            {"type": "http", "path": "/api/stream", "method": "GET"},
            _receive,
            send,
        )

    bucket = _bucket(label="api")
    assert bucket["exact_payload_bytes"] == 7
    assert bucket["operation_count"] == 1
    assert bucket["failed_operation_count"] == 1
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_a_handler_that_never_starts_a_response_is_unmeasured(monkeypatch):
    _enable(monkeypatch)

    async def app(scope, receive, send):
        raise RuntimeError("failed before the response started")

    middleware = egress.AppResponseMiddleware(app)

    async def send(message):
        raise AssertionError("nothing should be sent")

    with pytest.raises(RuntimeError):
        await middleware(
            {"type": "http", "path": "/api/boom", "method": "GET"},
            _receive,
            send,
        )

    bucket = _bucket(label="api")
    assert bucket["exact_payload_bytes"] == 0
    assert bucket["unmeasured_operations"] == 1
    assert bucket["failed_operation_count"] == 1


@pytest.mark.asyncio
async def test_concurrent_requests_are_counted_exactly_once_each(monkeypatch):
    _enable(monkeypatch)
    app = _build_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.gather(
            *[client.get("/api/items") for _ in range(25)]
        )

    expected = sum(len(response.content) for response in responses)
    bucket = _bucket(label="api")
    assert bucket["exact_payload_bytes"] == expected
    assert bucket["operation_count"] == 25


def test_two_nested_copies_do_not_double_count(monkeypatch):
    _enable(monkeypatch)
    app = _build_app(middlewares=2)
    with TestClient(app) as client:
        response = client.get("/api/items")

    bucket = _bucket(label="api")
    assert bucket["exact_payload_bytes"] == len(response.content)
    assert bucket["operation_count"] == 1


def test_every_label_is_a_bounded_route_class():
    assert egress.app_response_label("/health") == "health"
    assert egress.app_response_label("/api/saves/S0001") == "api"
    assert egress.app_response_label("/assets/app.js") == "assets"
    assert egress.app_response_label("/guide/styles.css") == "guide"
    assert egress.app_response_label("/") == "spa"
    assert egress.app_response_label("/private/path?token=abc") == "spa"
    for path in ("/health", "/api/x", "/assets/x", "/guide/x", "/nope", None):
        assert "/" not in egress.app_response_label(path)


def test_response_body_never_reaches_the_log(monkeypatch, caplog):
    _enable(monkeypatch)
    caplog.set_level(logging.INFO, logger=egress.__name__)
    secret = "SECRET-APP-PAYLOAD-7f31c9"

    app = FastAPI(docs_url=None, redoc_url=None)
    app.add_middleware(egress.AppResponseMiddleware)

    @app.get("/api/secret")
    async def secret_route():
        return JSONResponse({"value": secret})

    with TestClient(app) as client:
        response = client.get("/api/secret")

    measured = _bucket(label="api")["exact_payload_bytes"]
    egress._last_flush = 0.0
    egress.flush()

    assert secret not in caplog.text
    assert measured == len(response.content)
    assert f"process_exact_payload_bytes={len(response.content)}" in caplog.text


def test_window_flush_keeps_the_process_totals(monkeypatch):
    _enable(monkeypatch)
    egress.record_exact("ai_provider", 100, label="openai")
    egress.record_inbound("supabase_rest", 40, label="postgrest")

    assert egress.flush() is True
    snapshot = egress.snapshot()

    assert snapshot["totals"]["exact_payload_bytes"] == 0
    assert snapshot["process_totals"]["exact_payload_bytes"] == 100
    assert snapshot["process_totals"]["exact_inbound_bytes"] == 40
    # Outbound and inbound operations are separate counters by design.
    assert snapshot["process_totals"]["operation_count"] == 1
    assert snapshot["process_totals"]["inbound_operation_count"] == 1


def test_process_transport_totals_accumulate(monkeypatch):
    _enable(monkeypatch)
    egress._add_transport(egress.TELEGRAM_SELF_TRANSPORT, "out", 120)
    egress._add_transport(egress.TELEGRAM_SELF_TRANSPORT, "in", 30)
    egress.flush()

    totals = egress.snapshot()["process_transport_totals"]
    assert totals["outbound_bytes"] == 120
    assert totals["inbound_bytes"] == 30
    assert totals["send_operations"] == 1
    assert totals["recv_operations"] == 1
    assert egress.snapshot()["transport_totals"]["outbound_bytes"] == 0
