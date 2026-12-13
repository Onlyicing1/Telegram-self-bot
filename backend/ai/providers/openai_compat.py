"""
OpenAI-compatible async provider base.

All providers that follow the OpenAI chat completions API format
inherit from this class. Handles async HTTP, retry, rate limits, timeouts.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.base.defaults import get_provider_default
from backend.observability import egress_attribution as egress

logger = logging.getLogger(__name__)


def _openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Messages safe for an OpenAI-compatible request.

    A continuation assembled from ANOTHER provider's answer can carry that
    provider's private per-call fields (Gemini's ``thought_signature``). This
    endpoint does not understand them, so they are dropped here rather than
    sent — including when a fallback provider continues a Gemini-started turn.
    Everything else in the message is passed through untouched.
    """
    clean: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            clean.append(msg)
            continue
        message = {key: value for key, value in msg.items() if key != "thought_signature"}
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            message["tool_calls"] = [
                {key: value for key, value in tc.items() if key != "thought_signature"}
                if isinstance(tc, dict)
                else tc
                for tc in tool_calls
            ]
        clean.append(message)
    return clean


class OpenAICompatProvider(BaseProvider):
    """Async base for OpenAI-compatible API providers."""

    PROVIDER_NAME = "openai_compat"
    PROVIDER_VERSION = "1.0.0"

    def __init__(self, config: ProviderConfig | None = None) -> None:
        if config is None:
            config = get_provider_default(self.PROVIDER_NAME)
        super().__init__(config)
        self._http_client: httpx.AsyncClient | None = None

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_streaming=True,
            supports_images=True,
            supports_tools=True,
            supports_json=True,
            supports_function_call=True,
            supports_long_context=True,
        )

    def initialize(self) -> None:
        pass

    def shutdown(self) -> None:
        self._http_client = None

    def health(self) -> dict[str, Any]:
        if not self._config.api_key:
            return {"healthy": False, "provider": self.name, "reason": "no API key"}
        if not self._config.enabled:
            return {"healthy": False, "provider": self.name, "reason": "disabled"}
        return {
            "healthy": True,
            "provider": self.name,
            "version": self.PROVIDER_VERSION,
            "enabled": True,
        }

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> ProviderResponse:
        if not self._config.api_key or not self._config.enabled:
            return self._disabled_response()

        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=self._config.timeout,
                headers={
                    "Authorization": f"Bearer {self._config.api_key}",
                    "Content-Type": "application/json",
                },
                **egress.async_client_kwargs("ai_provider", self.name),
            )

        url = f"{self._config.base_url}/chat/completions"
        # The selected id is sent VERBATIM — same rule as every provider above.
        model = str(kwargs.get("model") or self._config.default_model or "").strip()
        payload: dict[str, Any] = {
            "model": model,
            "messages": _openai_messages(messages),
            "temperature": kwargs.get("temperature", self._config.temperature),
            "max_tokens": kwargs.get("max_tokens", self._config.max_tokens),
        }
        if "top_p" in kwargs:
            payload["top_p"] = kwargs["top_p"]
        # Structured output (JSON mode): when a caller requests it and the
        # provider declares the capability, serialize OpenAI-compatible
        # ``response_format`` into the request. A provider without the
        # capability is sent WITHOUT the field — a request it may reject —
        # and capability-aware routing (``_skip_reason``) prefers providers
        # that can honor the contract.
        response_format = kwargs.get("response_format")
        if response_format and self.capabilities.supports_json:
            payload["response_format"] = response_format
        tools = kwargs.get("tools")
        if tools:
            payload["tools"] = tools
            # Tool-required requests must allow tool calling. Never force
            # ``tool_choice=none`` alongside tools — that is the contradictory
            # request Groq rejects with "Tool choice is none, but model called
            # a tool". Default to auto; callers may override.
            payload["tool_choice"] = kwargs.get("tool_choice", "auto")

        # Single attempt — retries, cooldown, and fallback are owned by the
        # ProviderManager so a rate-limited provider is never retried in a loop.
        try:
            t0 = time.perf_counter()
            resp = await self._http_client.post(url, json=payload)
            latency = time.perf_counter() - t0

            if resp.status_code == 429:
                try:
                    retry_after = float(resp.headers.get("retry-after", "5"))
                except (TypeError, ValueError):
                    retry_after = 5.0
                provider_request_id = ""
                provider_error_code = ""
                provider_error_type = ""
                provider_error_message = ""
                try:
                    error_data = resp.json()
                    err_obj = error_data.get("error", {}) if isinstance(error_data, dict) else {}
                    provider_request_id = str(err_obj.get("request_id") or "")
                    provider_error_code = str(err_obj.get("code") or "")
                    provider_error_type = str(err_obj.get("type") or "")
                    provider_error_message = str(err_obj.get("message") or "")
                except Exception:
                    pass
                logger.warning("%s rate limited (retry_after=%ss)", self.name, retry_after)
                return ProviderResponse(
                    text=f"Rate limited. Try again in {int(retry_after)}s.",
                    provider_name=self.name,
                    success=False,
                    metadata={
                        "http_status": 429,
                        "retry_after": retry_after,
                        "failure_type": "rate_limited",
                        "provider_request_id": provider_request_id,
                        "provider_error_code": provider_error_code,
                        "provider_error_type": provider_error_type,
                        "provider_error_message": provider_error_message,
                        "model": model,
                    },
                )

            if resp.status_code >= 400:
                fields = self._error_fields(resp)
                error_msg = fields["message"]
                provider_error_code = fields["code"]
                provider_error_type = fields["type"]
                provider_request_id = fields["request_id"]
                failure_type = self._failure_type_for(resp.status_code, fields)
                logger.warning("%s API error %d: %s", self.name, resp.status_code, error_msg)
                return ProviderResponse(
                    text=f"API error ({resp.status_code}): {error_msg}",
                    provider_name=self.name,
                    success=False,
                    metadata={
                        "http_status": resp.status_code,
                        "provider_error_code": provider_error_code,
                        "provider_error_type": provider_error_type,
                        "provider_request_id": provider_request_id,
                        "failure_type": failure_type,
                        "model": model,
                    },
                )

            data = resp.json()
            choices = data.get("choices", [])
            message = choices[0].get("message", {}) if choices else {}
            text = message.get("content", "") if choices else ""
            finish_reason = choices[0].get("finish_reason", "") if choices else ""
            usage = data.get("usage", {})

            tool_calls: list[dict[str, Any]] = []
            raw_tool_calls = message.get("tool_calls", []) if choices else []
            for tc in raw_tool_calls:
                fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                args_raw = fn.get("arguments", "{}")
                malformed = False
                arguments_error = ""
                if isinstance(args_raw, str):
                    try:
                        arguments = json.loads(args_raw) if args_raw.strip() else {}
                    except (json.JSONDecodeError, TypeError) as exc:
                        # Malformed JSON must NOT silently become a valid
                        # empty argument object — the executor receives a
                        # structured failure instead of executing with {}.
                        arguments = {}
                        malformed = True
                        arguments_error = f"malformed JSON arguments: {exc}"
                elif isinstance(args_raw, dict):
                    arguments = args_raw
                else:
                    arguments = {}
                    malformed = True
                    arguments_error = f"unexpected arguments type: {type(args_raw).__name__}"
                entry: dict[str, Any] = {
                    "id": tc.get("id", ""),
                    "name": fn.get("name", ""),
                    "arguments": arguments,
                }
                if malformed:
                    entry["malformed_arguments"] = True
                    entry["arguments_error"] = arguments_error
                tool_calls.append(entry)

            if not text and finish_reason:
                if finish_reason == "length":
                    text = "Response truncated due to token limit."
                elif finish_reason == "content_filter":
                    text = "Response blocked by content filter."

            return ProviderResponse(
                text=text,
                provider_name=self.name,
                success=True,
                tool_calls=tool_calls,
                usage={
                    "prompt_tokens": usage.get("prompt_tokens", 0),
                    "completion_tokens": usage.get("completion_tokens", 0),
                    "total_tokens": usage.get("total_tokens", 0),
                },
                metadata={"latency": latency, "model": model, "finish_reason": finish_reason},
            )

        except httpx.TimeoutException:
            logger.warning("%s timeout", self.name)
            return ProviderResponse(
                text=f"Request timed out after {self._config.timeout}s.",
                provider_name=self.name,
                success=False,
                metadata={"failure_type": "timeout"},
            )
        except Exception as exc:
            logger.warning("%s error: %s", self.name, exc)
            return ProviderResponse(
                text=f"Request failed: {exc}",
                provider_name=self.name,
                success=False,
                metadata={"failure_type": "network", "error": f"{type(exc).__name__}: {exc}"},
            )

    def _error_fields(self, response: Any) -> dict[str, str]:
        """Extract the provider's error fields from a failed response.

        The OpenAI envelope (``{"error": {"message", "code", "type",
        "request_id"}}``) is the default. A provider whose documented error
        body differs overrides THIS hook (and ``_failure_type_for`` when its
        codes carry their own meaning) instead of duplicating ``chat()`` —
        request construction, retries, cooldowns and fallback stay unchanged.
        """
        fields = {"message": "Unknown error", "code": "", "type": "", "request_id": ""}
        try:
            error_data = response.json()
            err_obj = error_data.get("error", {})
            fields["message"] = err_obj.get("message", fields["message"])
            fields["code"] = str(err_obj.get("code", ""))
            fields["type"] = err_obj.get("type", "")
            fields["request_id"] = str(
                err_obj.get("request_id") or error_data.get("request_id") or ""
            )
        except Exception:
            fields["message"] = response.text[:200]
        return fields

    #: What a provider's own error text says when the requested MODEL does not
    #: exist any more. Several providers answer a retired id with 400/422, not
    #: 404, so the status alone cannot carry this.
    _MODEL_LOOKUP_MARKERS: tuple[str, ...] = (
        "not found",
        "not_found",
        "does not exist",
        "no such model",
        "unknown",
        "unsupported",
        "invalid",
        "not a valid",
        "is not available",
        "unavailable",
        "has been deprecated",
        "is deprecated",
        "has been retired",
        "decommissioned",
        "no longer available",
    )

    def _failure_type_for(self, status_code: int, fields: dict[str, str]) -> str:
        """Classify an HTTP failure into the manager's existing taxonomy."""
        if status_code in (401, 403):
            return "auth"
        if status_code == 404:
            return "model_not_found"
        if status_code >= 500:
            return "server"
        if self._is_model_lookup_error(fields):
            # A retired/unavailable model id is a permanent configuration
            # error for THAT model: the manager marks the pair unavailable
            # instead of sending every later request to it again.
            return "model_not_found"
        return "request"

    def _is_model_lookup_error(self, fields: dict[str, str]) -> bool:
        """True when the provider's own text names a missing/retired model."""
        text = " ".join(
            str(fields.get(key) or "") for key in ("message", "code", "type")
        ).lower()
        if "model" not in text:
            return False
        return any(marker in text for marker in self._MODEL_LOOKUP_MARKERS)

    async def vision(self, messages: list[dict[str, Any]], images: list[bytes], **kwargs: Any) -> ProviderResponse:
        return ProviderResponse(
            text="NOT_IMPLEMENTED",
            provider_name=self.name,
            success=False,
            metadata={"reason": "vision not implemented"},
        )

    async def list_models(self) -> list[dict[str, Any]]:
        if not self._config.api_key or not self._config.enabled:
            return []
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=self._config.timeout,
                headers={"Authorization": f"Bearer {self._config.api_key}", "Content-Type": "application/json"},
                **egress.async_client_kwargs("ai_discovery", self.name),
            )
        url = f"{self._config.base_url}/models"
        try:
            resp = await self._http_client.get(
                url, **egress.request_category("ai_discovery", self.name)
            )
            if resp.status_code != 200:
                return []
            data = resp.json()
            return data.get("data", [])
        except Exception:
            return []

    def count_tokens(self, text: str) -> int:
        if not text:
            return 0
        return max(1, len(text) // 4)
