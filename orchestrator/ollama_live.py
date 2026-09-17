"""Local Ollama discovery for the provider-neutral OpenAI-compatible lane.

Ollama itself is not a separate worker implementation: its OpenAI-compatible
``/v1/chat/completions`` endpoint obeys the same builder/reviewer contract as
other HTTP providers.  This module only owns discovery, health reporting, and
the built-in roster configuration.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse


DEFAULT_BASE = os.environ.get(
    "AGENT_TRACKER_OLLAMA_BASE", "http://127.0.0.1:11434"
).rstrip("/")

_health_lock = threading.Lock()
_health_cache: tuple[float, dict] | None = None


def openai_base(base: str | None = None) -> str:
    """Return an Ollama base suitable for ``/v1/chat/completions``."""
    value = (base or DEFAULT_BASE).rstrip("/")
    if value.endswith("/v1"):
        return value
    if value.endswith("/api"):
        value = value[:-4]
    return value + "/v1"


def api_base(base: str | None = None) -> str:
    """Return the unversioned host used by Ollama's native ``/api`` routes."""
    value = (base or DEFAULT_BASE).rstrip("/")
    if value.endswith("/v1") or value.endswith("/api"):
        value = value.rsplit("/", 1)[0]
    return value


def split_model(model: str | None) -> str | None:
    """Strip the roster-only ``ollama/`` provider marker before an API call."""
    if model and model.startswith("ollama/"):
        return model.split("/", 1)[1]
    return model


def _model_names(payload: dict) -> list[str]:
    names = []
    for item in payload.get("models") or []:
        name = item.get("model") or item.get("name")
        if name and name not in names:
            names.append(str(name))
    return names


def choose_model(models: list[str]) -> str | None:
    """Choose a locally installed coding-capable model deterministically."""
    configured = os.environ.get("AGENT_TRACKER_OLLAMA_MODEL", "").strip()
    if configured:
        configured = split_model(configured) or ""
        return configured if configured in models else None
    if not models:
        return None

    def score(name: str) -> tuple[int, str]:
        lower = name.lower()
        priorities = ("gpt-oss", "qwen3-coder", "qwen2.5-coder", "coder", "code", "qwen")
        rank = next((i for i, marker in enumerate(priorities) if marker in lower),
                    len(priorities))
        return rank, lower

    return min(models, key=score)


def _unloadable(model: str) -> str | None:
    """Listed is not usable: a corrupt or incompatible download appears in
    /api/tags yet fails every request. /api/show reads the model's metadata
    without loading its weights, so it catches that cheaply."""
    req = urllib.request.Request(api_base() + "/api/show", method="POST",
                                 data=json.dumps({"model": model}).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
            detail = json.loads(body).get("error") or body
        except (OSError, ValueError, AttributeError):
            detail = exc.reason
        return (f"model '{model}' is installed but cannot be loaded ({detail}); "
                f"re-download it with `ollama pull {model}`")
    except (OSError, ValueError):
        return None   # reachability is the tags probe's call; don't flag a slow show
    return None


def health(force: bool = False, ttl: int = 60) -> dict:
    """Probe Ollama and report the installed models without loading one."""
    global _health_cache
    now = time.monotonic()
    with _health_lock:
        if not force and _health_cache and now - _health_cache[0] < ttl:
            return dict(_health_cache[1])
        endpoint = api_base() + "/api/tags"
        try:
            req = urllib.request.Request(endpoint, method="GET")
            with urllib.request.urlopen(req, timeout=3) as response:
                payload = json.loads(response.read().decode("utf-8"))
            models = _model_names(payload)
            selected = choose_model(models)
            configured = os.environ.get("AGENT_TRACKER_OLLAMA_MODEL", "").strip()
            if configured and selected is None:
                error = (
                    f"configured model '{split_model(configured)}' is not installed; "
                    "run ollama pull for that model"
                )
            elif not models:
                error = "Ollama is running, but no models are installed"
            else:
                error = _unloadable(selected) if selected else None
            result = {
                "ok": error is None,
                "base_url": openai_base(),
                "models": models,
                "model": selected,
                "error": error,
            }
        except (OSError, ValueError, json.JSONDecodeError,
                urllib.error.URLError) as exc:
            host = urlparse(DEFAULT_BASE).netloc or DEFAULT_BASE
            result = {
                "ok": False,
                "base_url": openai_base(),
                "models": [],
                "model": None,
                "error": f"Ollama is unavailable at {host}: {exc}",
            }
        _health_cache = (now, result)
        return dict(result)


def agent_values(info: dict | None = None) -> dict:
    """Return the safe built-in roster values, or raise with a useful diagnosis."""
    state = info or health(force=True)
    if not state.get("ok") or not state.get("model"):
        raise ValueError(state.get("error") or "no usable Ollama model was detected")
    return {
        "id": "ollama",
        "model": "ollama/" + state["model"],
        "base_url": state["base_url"],
        "optimism": 1.0,
        "easy": 0.05,
        "medium": 0.10,
        "hard": 0.15,
    }
