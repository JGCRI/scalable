"""Pluggable AI/LLM backend protocol and registry.

The backend system supports:

* ``none`` — heuristic-only mode (no LLM calls)
* ``openai`` — OpenAI-compatible API (requires ``openai`` package)
* ``anthropic`` — Anthropic Claude models (requires ``anthropic`` package)
* ``google`` — Google Gemini models (requires ``google-generativeai`` package)
* ``xai`` — xAI Grok models (OpenAI-compatible, requires ``openai`` package)
* ``groq`` — Groq inference (requires ``groq`` package)
* ``ollama`` — local Ollama server (requires running Ollama instance)

Backend selection is controlled by ``SCALABLE_AI_BACKEND`` or ``AI_PROVIDER`` env var.

.. note::
    The PydanticAI-based agent system in :mod:`scalable.ai.agents` is the
    recommended approach for new code. This legacy backend module is maintained
    for backward compatibility and as a fallback for simple completion tasks.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Protocol, runtime_checkable

import scalable.common as _common

logger = logging.getLogger(__name__)

__all__ = [
    "AIBackend",
    "NoOpBackend",
    "get_ai_backend",
]


@runtime_checkable
class AIBackend(Protocol):
    """Protocol for pluggable LLM/AI backends."""

    name: str

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        """Generate a completion from the given prompt."""
        ...

    def available(self) -> bool:
        """Check whether this backend is currently usable."""
        ...


class NoOpBackend:
    """Fallback backend that signals no LLM is available.

    All assistants detect this and use their heuristic code path instead.
    """

    name: str = "none"

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        raise RuntimeError(
            "No AI backend configured. Set SCALABLE_AI_BACKEND to enable LLM features, "
            "or use --no-ai for heuristic-only mode."
        )

    def available(self) -> bool:
        return False


class OpenAIBackend:
    """OpenAI-compatible backend (requires ``openai`` package)."""

    name: str = "openai"

    def __init__(
        self,
        *,
        model: str | None = None,
        endpoint: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self._model = model or getattr(_common.settings, "ai_model", None) or "gpt-4o"
        self._endpoint = endpoint or getattr(_common.settings, "ai_endpoint", None)
        self._api_key = api_key or getattr(_common.settings, "ai_api_key", None)

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        try:
            import openai  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ImportError(
                "OpenAI backend requires the 'openai' package. "
                "Install with: pip install openai"
            ) from exc

        kwargs: dict[str, Any] = {}
        if self._endpoint:
            kwargs["base_url"] = self._endpoint
        if self._api_key:
            kwargs["api_key"] = self._api_key

        client = openai.OpenAI(**kwargs)
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        # GPT-5 / o-series and some Azure deployments reject ``temperature``
        # and ``max_tokens`` outright (the latter must be sent as
        # ``max_completion_tokens``). Retry the request with each
        # offending field stripped, in priority order, instead of letting
        # the BadRequest bubble up and hide what the AI assistant was
        # actually doing.
        request_kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        def _is_unsupported_param(exc: Exception, param: str) -> bool:
            # Provider error messages quote the parameter name with a
            # mix of straight quotes, escaped quotes, or no quotes at
            # all (e.g. ``param: "temperature"``). Normalise both sides
            # by stripping all quote-like characters before comparing.
            text = str(exc).lower()
            stripped = text.replace("\\'", "").replace("'", "").replace('"', "")
            return (
                ("unsupported parameter" in stripped or "unsupported value" in stripped)
                and param.lower() in stripped
            )

        attempt_log: list[str] = []
        while True:
            try:
                response = client.chat.completions.create(**request_kwargs)
                break
            except openai.BadRequestError as exc:  # type: ignore[attr-defined]
                if "temperature" in request_kwargs and _is_unsupported_param(exc, "temperature"):
                    attempt_log.append("dropped temperature (model rejected default 0.0)")
                    request_kwargs.pop("temperature")
                    continue
                if "max_tokens" in request_kwargs and _is_unsupported_param(exc, "max_tokens"):
                    attempt_log.append(
                        "renamed max_tokens -> max_completion_tokens (GPT-5 / o-series)"
                    )
                    request_kwargs["max_completion_tokens"] = request_kwargs.pop("max_tokens")
                    continue
                raise
        if attempt_log:
            # Surface the auto-adjustment so callers can see why their
            # config was massaged when they investigate logs.
            import logging

            logging.getLogger("scalable.ai.backend").info(
                "OpenAIBackend auto-adjusted request for model %r: %s",
                self._model,
                "; ".join(attempt_log),
            )
        return response.choices[0].message.content or ""

    def available(self) -> bool:
        try:
            import openai  # type: ignore[import-untyped] # noqa: F401
            return bool(
                os.environ.get("OPENAI_API_KEY")
                or self._api_key
                or getattr(_common.settings, "ai_api_key", None)
            )
        except ImportError:
            return False


class OllamaBackend:
    """Local Ollama backend for offline/HPC environments."""

    name: str = "ollama"

    def __init__(
        self,
        *,
        model: str | None = None,
        endpoint: str | None = None,
    ) -> None:
        self._model = model or getattr(_common.settings, "ai_model", None) or "llama3"
        self._endpoint = endpoint or getattr(_common.settings, "ai_endpoint", None) or "http://localhost:11434"

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        import json
        import urllib.request

        url = f"{self._endpoint.rstrip('/')}/api/generate"
        payload: dict[str, Any] = {
            "model": self._model,
            "prompt": prompt,
            "stream": False,
            "options": {
                "temperature": temperature,
                "num_predict": max_tokens,
            },
        }
        if system:
            payload["system"] = system

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                return str(result.get("response", ""))
        except Exception as exc:
            raise RuntimeError(f"Ollama backend error: {exc}") from exc

    def available(self) -> bool:
        import urllib.request

        try:
            url = f"{self._endpoint.rstrip('/')}/api/tags"
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=5):
                return True
        except Exception:
            return False


class AnthropicBackend:
    """Anthropic Claude backend (requires ``anthropic`` package)."""

    name: str = "anthropic"

    def __init__(
        self,
        *,
        model: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self._model = model or getattr(_common.settings, "ai_model", None) or "claude-sonnet-4-20250514"
        self._api_key = api_key or getattr(_common.settings, "ai_api_key", None)

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        try:
            import anthropic  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ImportError(
                "Anthropic backend requires the 'anthropic' package. "
                "Install with: pip install anthropic"
            ) from exc

        kwargs: dict[str, Any] = {}
        if self._api_key:
            kwargs["api_key"] = self._api_key

        client = anthropic.Anthropic(**kwargs)
        messages: list[dict[str, str]] = [{"role": "user", "content": prompt}]

        create_kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system:
            create_kwargs["system"] = system

        response = client.messages.create(**create_kwargs)
        return response.content[0].text if response.content else ""

    def available(self) -> bool:
        try:
            import anthropic  # type: ignore[import-untyped]  # noqa: F401
            return bool(
                os.environ.get("ANTHROPIC_API_KEY")
                or self._api_key
                or getattr(_common.settings, "ai_api_key", None)
            )
        except ImportError:
            return False


class GoogleBackend:
    """Google Gemini backend (requires ``google-generativeai`` package)."""

    name: str = "google"

    def __init__(
        self,
        *,
        model: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self._model = model or getattr(_common.settings, "ai_model", None) or "gemini-2.0-flash"
        self._api_key = api_key or getattr(_common.settings, "ai_api_key", None)

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        try:
            import google.generativeai as genai  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ImportError(
                "Google backend requires the 'google-generativeai' package. "
                "Install with: pip install google-generativeai"
            ) from exc

        import os
        api_key = self._api_key or os.environ.get("GOOGLE_API_KEY")
        if api_key:
            genai.configure(api_key=api_key)

        model = genai.GenerativeModel(
            self._model,
            system_instruction=system,
        )
        response = model.generate_content(
            prompt,
            generation_config=genai.GenerationConfig(
                temperature=temperature,
                max_output_tokens=max_tokens,
            ),
        )
        return response.text if response.text else ""

    def available(self) -> bool:
        try:
            import google.generativeai  # type: ignore[import-untyped]  # noqa: F401
            return bool(
                os.environ.get("GOOGLE_API_KEY")
                or self._api_key
                or getattr(_common.settings, "ai_api_key", None)
            )
        except ImportError:
            return False


class XAIBackend:
    """xAI Grok backend (OpenAI-compatible, requires ``openai`` package)."""

    name: str = "xai"

    _DEFAULT_ENDPOINT: str = "https://api.x.ai/v1"

    def __init__(
        self,
        *,
        model: str | None = None,
        endpoint: str | None = None,
        api_key: str | None = None,
    ) -> None:
        self._model = model or getattr(_common.settings, "ai_model", None) or "grok-3"
        self._endpoint = endpoint or getattr(_common.settings, "ai_endpoint", None) or self._DEFAULT_ENDPOINT
        self._api_key = api_key or getattr(_common.settings, "ai_api_key", None)

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> str:
        try:
            import openai  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ImportError(
                "xAI backend requires the 'openai' package (OpenAI-compatible). "
                "Install with: pip install openai"
            ) from exc

        kwargs: dict[str, Any] = {"base_url": self._endpoint}
        api_key = self._api_key or os.environ.get("XAI_API_KEY")
        if api_key:
            kwargs["api_key"] = api_key

        client = openai.OpenAI(**kwargs)
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        response = client.chat.completions.create(
            model=self._model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return response.choices[0].message.content or ""

    def available(self) -> bool:
        try:
            import openai  # type: ignore[import-untyped]  # noqa: F401
            return bool(
                os.environ.get("XAI_API_KEY")
                or self._api_key
                or getattr(_common.settings, "ai_api_key", None)
            )
        except ImportError:
            return False


_BACKEND_REGISTRY: dict[str, type] = {
    "none": NoOpBackend,
    "openai": OpenAIBackend,
    "anthropic": AnthropicBackend,
    "google": GoogleBackend,
    "xai": XAIBackend,
    "ollama": OllamaBackend,
}

_cached_backend: AIBackend | None = None


def get_ai_backend(*, force_name: str | None = None) -> AIBackend:
    """Get the configured AI backend instance.

    Parameters
    ----------
    force_name : str | None
        Override the backend name (bypasses SCALABLE_AI_BACKEND setting).

    Returns
    -------
    AIBackend
        The configured backend instance.
    """
    global _cached_backend

    name = force_name or getattr(_common.settings, "ai_backend", "none") or "none"

    if _cached_backend is not None and getattr(_cached_backend, "name", None) == name:
        return _cached_backend

    backend_cls = _BACKEND_REGISTRY.get(name)
    if backend_cls is None:
        logger.warning("Unknown AI backend %r; falling back to 'none'", name)
        backend_cls = NoOpBackend

    backend = backend_cls()
    _cached_backend = backend
    return backend


def reset_backend_cache() -> None:
    """Reset the cached backend (for testing)."""
    global _cached_backend
    _cached_backend = None
