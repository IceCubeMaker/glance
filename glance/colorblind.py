"""Deterministic color-vision-deficiency (CVD) guard.

Simulates semantic color pairs under protanopia/deuteranopia/tritanopia (Machado 2009
dichromacy matrices) and fails when a pair collapses below a perceptual-distance threshold.
No LLM judgment.
"""
from __future__ import annotations

import math
import re
from typing import Any

# Machado 2009 matrices (severity 1.0) in linear RGB.
MATRICES: dict[str, tuple[tuple[float, ...], ...]] = {
    "protanopia": (
        (0.152286, 1.052583, -0.204868),
        (0.114503, 0.786281, 0.099216),
        (-0.003882, -0.048116, 1.051998),
    ),
    "deuteranopia": (
        (0.367322, 0.860646, -0.227968),
        (0.280085, 0.672501, 0.047413),
        (-0.011820, 0.042940, 0.968881),
    ),
    "tritanopia": (
        (1.255528, -0.076749, -0.178779),
        (-0.078411, 0.930809, 0.147602),
        (0.004733, 0.691367, 0.303900),
    ),
}


def _clamp01(x: float) -> float:
    return 0.0 if x < 0.0 else 1.0 if x > 1.0 else x


def parse_hex(color: str) -> tuple[float, float, float]:
    s = (color or "").strip().lower()
    if s.startswith("#"):
        s = s[1:]
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) != 6 or not re.fullmatch(r"[0-9a-f]{6}", s):
        raise ValueError(f"invalid hex color: {color!r}")
    return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)


def to_hex(rgb: tuple[float, float, float]) -> str:
    return "#%02x%02x%02x" % tuple(int(round(_clamp01(v) * 255)) for v in rgb)


def srgb_to_linear(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def linear_to_srgb(c: float) -> float:
    c = _clamp01(c)
    return 12.92 * c if c <= 0.0031308 else 1.055 * (c ** (1 / 2.4)) - 0.055


def simulate(rgb: tuple[float, float, float], deficiency: str) -> tuple[float, float, float]:
    m = MATRICES.get(deficiency)
    if not m:
        raise ValueError(f"unknown deficiency: {deficiency}")
    lin = [srgb_to_linear(v) for v in rgb]
    out = [sum(m[i][j] * lin[j] for j in range(3)) for i in range(3)]
    return tuple(linear_to_srgb(v) for v in out)


def redmean_distance(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    # Redmean distance in 0..255 space (simple, deterministic).
    ar, ag, ab = [v * 255.0 for v in a]
    br, bg, bb = [v * 255.0 for v in b]
    rmean = (ar + br) / 2.0
    dr, dg, db = ar - br, ag - bg, ab - bb
    return math.sqrt((2 + rmean / 256.0) * dr * dr + 4 * dg * dg + (2 + (255 - rmean) / 256.0) * db * db)


def relative_luminance(rgb: tuple[float, float, float]) -> float:
    r, g, b = [srgb_to_linear(v) for v in rgb]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def lightness_distance(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    # Simple lightness separation (0..100 scale-like)
    return abs(relative_luminance(a) - relative_luminance(b)) * 100.0


def check_pair(a: str, b: str, *, name: str = "", threshold: float = 25.0, lightness_threshold: float = 5.0,
               deficiencies: list[str] | None = None) -> list[dict[str, Any]]:
    deficiencies = deficiencies or list(MATRICES.keys())
    ca, cb = parse_hex(a), parse_hex(b)
    normal = redmean_distance(ca, cb)
    problems = []
    for d in deficiencies:
        sa, sb = simulate(ca, d), simulate(cb, d)
        dist = redmean_distance(sa, sb)
        ld = lightness_distance(sa, sb)
        collapsed = dist < threshold
        low_lightness = ld < lightness_threshold
        if collapsed or (low_lightness and dist < threshold * 2):
            problems.append({
                "kind": "cvd-collision" if collapsed else "cvd-low-lightness",
                "name": name or f"{a} vs {b}",
                "deficiency": d,
                "a": to_hex(ca), "b": to_hex(cb),
                "simulated_a": to_hex(sa), "simulated_b": to_hex(sb),
                "normal_distance": round(normal, 2),
                "simulated_distance": round(dist, 2),
                "simulated_lightness_distance": round(ld, 2),
                "threshold": threshold,
                "lightness_threshold": lightness_threshold,
                "what": f"{name or a+' vs '+b} is hard to distinguish under {d} (distance {dist:.1f}, threshold {threshold}, lightness Δ {ld:.1f}); add a second channel (icon/label/shape/pattern) or choose a safer pair",
                "tool": "colorblind",
            })
    return problems


def check_pairs(pairs: list[dict[str, Any]], *, threshold: float = 25.0, lightness_threshold: float = 5.0,
                deficiencies: list[str] | None = None) -> dict[str, Any]:
    """pairs: [{name, a, b, threshold?, lightness_threshold?}]"""
    problems: list[dict[str, Any]] = []
    for p in pairs:
        a, b = p.get("a"), p.get("b")
        if not isinstance(a, str) or not isinstance(b, str):
            continue
        name = p.get("name") or f"{a} vs {b}"
        th = float(p.get("threshold", threshold))
        lth = float(p.get("lightness_threshold", lightness_threshold))
        defs = p.get("deficiencies") or deficiencies
        try:
            problems.extend(check_pair(a, b, name=name, threshold=th, lightness_threshold=lth, deficiencies=defs))
        except Exception as e:
            problems.append({"kind": "cvd-invalid-color", "name": name, "what": str(e), "tool": "colorblind"})
    return {"ok": len(problems) == 0, "problems": problems, "checked": len(pairs)}
