"""Resolve a model context window cap from the most authoritative source.

Precedence (per DeepSeek harness idea): configured > detected > fallback.
The source is recorded so "128K, detected" is not confused with a guess.
"""
from __future__ import annotations

import json
import urllib.request
from typing import Any

FALLBACK_WINDOW = 32768
MIN_WINDOW = 8192
UTILIZATION = 0.875


def _get_json(url: str, timeout: float = 2.0) -> dict[str, Any] | None:
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        obj = json.loads(data.decode("utf-8", errors="ignore"))
        return obj if isinstance(obj, dict) else None
    except Exception as e:
        print(f"[context_cap] props probe failed: {e}", flush=True)
        return None


def detect_llama_cpp(base_url: str) -> int | None:
    """llama.cpp exposes actual loaded n_ctx at GET /props."""
    base = (base_url or "").rstrip("/")
    if not base:
        return None
    obj = _get_json(base + "/props")
    if not obj:
        return None
    dgs = obj.get("default_generation_settings")
    if isinstance(dgs, dict):
        n_ctx = dgs.get("n_ctx")
        if isinstance(n_ctx, int) and n_ctx > 0:
            return n_ctx
    n_ctx = obj.get("n_ctx")
    if isinstance(n_ctx, int) and n_ctx > 0:
        return n_ctx
    return None


def configured_window(provider: dict[str, Any] | None) -> int | None:
    p = provider or {}
    limit = p.get("limit")
    if isinstance(limit, dict):
        vals = []
        for k in ("context", "output"):
            v = limit.get(k)
            if isinstance(v, int) and v > 0:
                vals.append(v)
        if vals:
            return min(vals)
    for k in ("context_window", "num_ctx", "n_ctx", "max_context"):
        v = p.get(k)
        if isinstance(v, int) and v > 0:
            return v
    return None


def resolve_context_window(provider: dict[str, Any] | None = None, base_url: str | None = None) -> dict[str, Any]:
    """Return {window, cap, source}.

    source is one of: configured, detected, fallback.
    """
    p = provider or {}
    cfg = configured_window(p)
    if cfg:
        window = cfg
        source = "configured"
    else:
        detected = detect_llama_cpp(base_url or p.get("base_url") or p.get("url") or "")
        if detected:
            window = detected
            source = "detected"
        else:
            window = FALLBACK_WINDOW
            source = "fallback"

    if window < MIN_WINDOW:
        cap = window
    else:
        cap = int(window * UTILIZATION)
    cap = max(1, min(cap, window))
    return {"window": window, "cap": cap, "source": source}
