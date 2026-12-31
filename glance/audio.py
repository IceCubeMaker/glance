"""Deterministic SFX/audio guardrails (stdlib-only for WAV).

Checks asset sanity: clipping, edge clicks, silence, DC offset, loop seam jump,
fake stereo, format sanity. Emits structured findings.
"""
from __future__ import annotations

import math
import struct
import wave
from pathlib import Path
from typing import Any


def _dbfs(rms: float, peak: float = 1.0) -> float:
    if rms <= 0:
        return -120.0
    return 20 * math.log10(rms / peak)


def _samples(data: bytes, sw: int, nch: int) -> list[int]:
    fmt = {1: 'b', 2: 'h', 4: 'i'}.get(sw)
    if not fmt:
        return []
    total = (len(data) // sw)
    return list(struct.unpack('<' + fmt * total, data[:total * sw]))


def _audio_stats(samps: list[int], max_amp: float) -> tuple[float, float, float]:
    peak = max(abs(s) for s in samps) if samps else 0
    peak_ratio = float(peak) / float(max_amp) if max_amp else 0.0
    rms = math.sqrt(sum((float(s) / float(max_amp)) ** 2 for s in samps) / float(len(samps))) if samps and max_amp else 0.0
    dc = (float(sum(s for s in samps)) / float(len(samps))) / float(max_amp) if samps and max_amp else 0.0
    return peak_ratio, rms, dc


def _audio_clipping_problem(p: Path, samps: list[int], max_amp: float) -> dict[str, Any] | None:
    maxv = int(max_amp)
    minv = -maxv - 1
    run = max_run = clip_count = 0
    for s in samps:
        if s >= maxv - 1 or s <= minv + 1:
            run += 1
            clip_count += 1
            if run > max_run:
                max_run = run
        else:
            run = 0
    if max_run < 3:
        return None
    return {"kind": "audio-clipping", "file": str(p), "what": f"clipping detected ({clip_count} peak samples, max run {max_run}); reduce gain/limit peaks", "tool": "audio", "max_run": max_run}


def _frame_amp(frame_samples: list[int], max_amp: float) -> float:
    if not frame_samples:
        return 0.0
    return float(max(abs(s) for s in frame_samples)) / float(max_amp) if max_amp else 0.0


def _silence_ms(samps: list[int], frame_size: int, rate: int, n: int, max_amp: float, *, from_end: bool = False) -> float:
    threshold = 0.001 * max_amp
    frames = 0
    rng = range(n - 1, max(-1, n - rate - 1), -1) if from_end else range(min(n, rate))
    for i in rng:
        fr = samps[i * frame_size:(i + 1) * frame_size]
        if not fr:
            break
        if max(abs(s) for s in fr) > threshold:
            break
        frames += 1
    return (float(frames) / float(rate)) * 1000.0


def analyze_wav(path: str | Path, *, loop: bool = False, max_leading_silence_ms: float = 10.0) -> dict[str, Any]:
    p = Path(path)
    problems: list[dict[str, Any]] = []
    try:
        with wave.open(str(p), 'rb') as wf:
            nch = wf.getnchannels()
            sw = wf.getsampwidth()
            rate = wf.getframerate()
            n = wf.getnframes()
            data = wf.readframes(n)
    except Exception as e:
        return {"ok": False, "problems": [{"kind": "audio-read-error", "file": str(p), "what": str(e), "tool": "audio"}], "meta": {}}

    if rate <= 0 or n <= 0:
        return {"ok": False, "problems": [{"kind": "audio-empty", "file": str(p), "what": "empty or invalid audio", "tool": "audio"}], "meta": {"rate": rate, "channels": nch}}

    samps = _samples(data, sw, nch)
    if not samps:
        return {"ok": True, "skipped": [f"unsupported sample width {sw}"], "problems": [], "meta": {"file": str(p)}}
    max_amp = float(2 ** (8 * sw - 1) - 1)
    peak_ratio, rms, dc = _audio_stats(samps, max_amp)
    meta = {"channels": nch, "sample_width": sw, "rate": rate, "frames": n, "duration_s": round(float(n) / float(rate), 4), "peak_ratio": round(peak_ratio, 5), "rms_dbfs": round(_dbfs(rms), 2), "dc_offset": round(dc, 6)}

    if abs(dc) > 0.002:
        problems.append({"kind": "audio-dc-offset", "file": str(p), "what": f"DC offset {dc:.5f} exceeds 0.002; remove DC bias", "tool": "audio"})
    if peak_ratio >= 0.999:
        clip = _audio_clipping_problem(p, samps, max_amp)
        if clip:
            problems.append(clip)

    frame_size = nch
    first = _frame_amp(samps[:frame_size], max_amp)
    last = _frame_amp(samps[-frame_size:], max_amp) if len(samps) >= frame_size else 0.0
    if first > 0.02:
        problems.append({"kind": "audio-edge-click", "file": str(p), "what": f"start sample amplitude {first:.4f} is not near zero; add fade-in to avoid click", "tool": "audio"})
    if last > 0.02:
        problems.append({"kind": "audio-edge-click", "file": str(p), "what": f"end sample amplitude {last:.4f} is not near zero; add fade-out to avoid click", "tool": "audio"})

    leading_ms = _silence_ms(samps, frame_size, rate, n, max_amp, from_end=False)
    meta["leading_silence_ms"] = round(leading_ms, 2)
    if leading_ms > max_leading_silence_ms:
        problems.append({"kind": "audio-leading-silence", "file": str(p), "what": f"leading silence {leading_ms:.1f}ms > {max_leading_silence_ms}ms; trim start for responsive SFX", "tool": "audio"})
    trailing_ms = _silence_ms(samps, frame_size, rate, n, max_amp, from_end=True)
    meta["trailing_silence_ms"] = round(trailing_ms, 2)
    if trailing_ms > 500:
        problems.append({"kind": "audio-trailing-silence", "file": str(p), "what": f"trailing silence {trailing_ms:.1f}ms is excessive; trim end", "tool": "audio"})

    if nch == 2:
        left = samps[0::2]
        right = samps[1::2]
        if left == right and left:
            problems.append({"kind": "audio-fake-stereo", "file": str(p), "what": "left and right channels are identical; use mono to save memory", "tool": "audio"})
    if loop and n >= 2:
        first_s = samps[:frame_size]
        last_s = samps[-frame_size:]
        jump = max(abs((float(a) - float(b)) / float(max_amp)) for a, b in zip(first_s, last_s)) if max_amp else 0.0
        meta["loop_seam_jump"] = round(jump, 5)
        if jump > 0.05:
            problems.append({"kind": "audio-loop-seam-click", "file": str(p), "what": f"loop seam jump {jump:.4f} is large; crossfade/align seam to avoid click", "tool": "audio"})
    if rate not in (22050, 32000, 44100, 48000):
        problems.append({"kind": "audio-unusual-sample-rate", "file": str(p), "what": f"sample rate {rate}Hz is unusual; confirm project standard", "tool": "audio"})
    if sw not in (1, 2, 3, 4):
        problems.append({"kind": "audio-unusual-bit-depth", "file": str(p), "what": f"sample width {sw * 8} bits is unusual", "tool": "audio"})
    return {"ok": len(problems) == 0, "problems": problems, "meta": meta}


def analyze_audio_file(path: str | Path, **kwargs: Any) -> dict[str, Any]:
    p = Path(path)
    suf = p.suffix.lower()
    if suf == '.wav':
        return analyze_wav(p, **kwargs)
    return {"ok": True, "skipped": [f"unsupported audio format for static analysis: {suf}"], "problems": [], "meta": {"file": str(p)}}
