"""Runtime UI layout checks (deterministic geometry, no LLM judgment).

Geometry is the hard gate; vision is not used here.
Checks: overlap, text clipping, container escape, degenerate boxes, horizontal overflow,
icon/glyph centering in compact controls, plus the UI laws: touch targets >=44x44 on
coarse/narrow viewports, text >=10px, WCAG contrast (>=4.5:1 body, >=3:1 large), and
prose measure >80 chars/line. Findings carry a "viewport" key; opt out per element with
data-ui-ignore="<kind>".
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import tempfile
from typing import Any

GEOMETRY_JS = r"""
() => {
  const visible = (el) => {
    if (!el || !(el instanceof Element)) return false;
    const st = getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const textBearing = (el) => {
    const t = (el.innerText || el.textContent || '').trim();
    return t.length > 0;
  };
  const interactive = (el) => {
    const tag = el.tagName.toLowerCase();
    if (['button','a','input','select','textarea','label','summary'].includes(tag)) return true;
    if (el.getAttribute('role') in {button:'1',link:'1',checkbox:'1',textbox:'1',tab:'1',menuitem:'1'}) return true;
    return el.tabIndex >= 0;
  };
  const rect = (el) => {
    const r = el.getBoundingClientRect();
    return {x:r.x,y:r.y,w:r.width,h:r.height,right:r.right,bottom:r.bottom};
  };
  const area = (r) => Math.max(0,r.w) * Math.max(0,r.h);
  const inter = (a,b) => {
    const x1=Math.max(a.x,b.x), y1=Math.max(a.y,b.y), x2=Math.min(a.right,b.right), y2=Math.min(a.bottom,b.bottom);
    const w=Math.max(0,x2-x1), h=Math.max(0,y2-y1); return {w,h,area:w*h};
  };
  const esc = (s) => (s||'').trim().replace(/\s+/g,' ').slice(0,80);
  const sel = (el) => {
    const id = el.id ? '#'+el.id : '';
    const cls = (typeof el.className==='string' && el.className.trim()) ? '.'+el.className.trim().split(/\s+/).slice(0,2).join('.') : '';
    return el.tagName.toLowerCase()+id+cls;
  };
  const findings = [];
  const all = Array.from(document.querySelectorAll('body *')).filter(visible);
  const vp = {w: window.innerWidth, h: window.innerHeight};

  for (const el of all) {
    const r = rect(el);
    const st = getComputedStyle(el);
    // degenerate interactive
    if (interactive(el) && (r.w < 1 || r.h < 1)) {
      findings.push({kind:'degenerate-box', selector: sel(el), rect:r, message:'visible interactive element has zero/near-zero size'});
    }
    // off-viewport interactive
    if (interactive(el) && (r.right < 0 || r.bottom < 0 || r.x > vp.w || r.y > vp.h)) {
      findings.push({kind:'off-viewport', selector: sel(el), rect:r, message:'interactive element is fully off viewport'});
    }
    // horizontal overflow / clipped text
    if (textBearing(el)) {
      const ow = el.scrollWidth - el.clientWidth;
      const clip = (st.overflowX === 'hidden' || st.overflowX === 'clip' || st.overflow === 'hidden' || st.overflow === 'clip');
      const textOverflow = st.textOverflow;
      if (ow > 2 && clip && textOverflow === 'clip') {
        findings.push({kind:'text-clipped', selector: sel(el), rect:r, overflowPx: ow, message:`text overflows container by ${ow}px and is clipped`});
      }
    }
    // container escape: child escapes overflow hidden ancestor
    let anc = el.parentElement;
    while (anc && anc !== document.body) {
      const ast = getComputedStyle(anc);
      if ((ast.overflow === 'hidden' || ast.overflow === 'clip' || ast.overflowX === 'hidden' || ast.overflowY === 'hidden')) {
        const a = rect(anc);
        const pad = 2;
        if (r.x < a.x-pad || r.y < a.y-pad || r.right > a.right+pad || r.bottom > a.bottom+pad) {
          // skip if ancestor is scroll container by design
          if (anc.scrollHeight <= anc.clientHeight + 2 && anc.scrollWidth <= anc.clientWidth + 2) {
            findings.push({kind:'container-escape', selector: sel(el), ancestor: sel(anc), rect:r, ancestorRect:a, message:'element extends past overflow-hidden ancestor'});
            break;
          }
        }
      }
      anc = anc.parentElement;
    }
  }

  // overlap among sibling/nearby text-bearing or interactive elements (deterministic bounding boxes)
  const candidates = all.filter(el => textBearing(el) || interactive(el));
  const max = Math.min(candidates.length, 350);
  for (let i=0;i<max;i++) {
    const a = candidates[i], ra = rect(a);
    for (let j=i+1;j<max;j++) {
      const b = candidates[j], rb = rect(b);
      if (a.contains(b) || b.contains(a)) continue;
      const is = inter(ra,rb);
      if (is.area <= 4) continue;
      const smaller = Math.min(area(ra), area(rb));
      if (smaller <= 0) continue;
      const ratio = is.area / smaller;
      // ignore tiny accidental seam overlaps; flag meaningful overlap
      if (ratio < 0.15 && is.w < 6 && is.h < 6) continue;
      if (ratio >= 0.15 || (is.w > 8 && is.h > 8)) {
        findings.push({kind:'overlap', a: sel(a), b: sel(b), intersection:{w:is.w,h:is.h}, ratio:+ratio.toFixed(3), message:`elements overlap (${is.w.toFixed(0)}x${is.h.toFixed(0)}px)`});
      }
    }
  }

  // page-level horizontal overflow
  const doc = document.documentElement;
  const overflowX = Math.max(0, doc.scrollWidth - doc.clientWidth);
  if (overflowX > 2) {
    findings.push({kind:'horizontal-overflow', overflowPx: overflowX, viewport: vp, message:`page has horizontal overflow of ${overflowX}px`});
  }

  const ignored = (el, kind) => {
    const host = el.closest ? el.closest('[data-ui-ignore]') : null;
    if (!host) return false;
    const toks = (host.getAttribute('data-ui-ignore') || '').trim().split(/[\s,]+/).filter(Boolean);
    return toks.length === 0 || toks.includes(kind);
  };
  const parseColor = (s) => {
    if (!s) return null;
    s = s.trim();
    let m = s.match(/rgba?\(([^)]+)\)/);
    if (m) {
      const p = m[1].split(/[,/\s]+/).filter(Boolean).map(Number);
      if (p.length >= 3 && p.every((n) => !Number.isNaN(n))) return { r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1 };
    }
    m = s.match(/^#([0-9a-f]{3,8})$/i);
    if (m) {
      let h = m[1];
      if (h.length === 3 || h.length === 4) h = h.split('').map((c) => c + c).join('');
      if (h.length < 6) return null;
      return { r: parseInt(h.slice(0, 2), 16), g: parseInt(h.slice(2, 4), 16), b: parseInt(h.slice(4, 6), 16), a: h.length === 8 ? parseInt(h.slice(6, 8), 16) / 255 : 1 };
    }
    return null;
  };
  const effectiveBg = (el) => {
    const chain = [];
    let n = el;
    while (n && n.nodeType === 1) { chain.push(n); n = n.parentElement; }
    let R = 255, G = 255, B = 255, unknown = false;
    for (let i = chain.length - 1; i >= 0; i--) {
      const st = getComputedStyle(chain[i]);
      const c = parseColor(st.backgroundColor);
      if (c) {
        R = c.r * c.a + R * (1 - c.a);
        G = c.g * c.a + G * (1 - c.a);
        B = c.b * c.a + B * (1 - c.a);
        if (c.a >= 1) unknown = false;
      }
      if (st.backgroundImage && st.backgroundImage !== 'none') unknown = true;
    }
    return unknown ? null : { r: R, g: G, b: B };
  };
  const lum = (c) => {
    const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
  };
  const contrastRatio = (fg, bg) => {
    const a = lum(fg), b = lum(bg);
    const hi = Math.max(a, b), lo = Math.min(a, b);
    return (hi + 0.05) / (lo + 0.05);
  };
  const directText = all.filter((el) => Array.from(el.childNodes).some((n) => n.nodeType === 3 && n.textContent.trim().length > 0));
  for (const el of directText) {
    const st = getComputedStyle(el);
    const fs = parseFloat(st.fontSize) || 0;
    if (fs > 0 && fs < 10 && !ignored(el, 'font-too-small')) {
      findings.push({ kind: 'font-too-small', selector: sel(el), fontSize: fs, message: `text is ${fs.toFixed(1)}px; never below 10px` });
    }
    if (!ignored(el, 'low-contrast') && !el.closest('[disabled], [aria-disabled="true"]')) {
      const fg = parseColor(st.color);
      const bg = effectiveBg(el);
      if (fg && bg && fg.a > 0.5) {
        const ratio = contrastRatio(fg, bg);
        const wraw = st.fontWeight;
        const weight = (wraw === 'bold' || wraw === 'bolder') ? 700 : (parseInt(wraw, 10) || 400);
        const large = fs >= 18 || (fs >= 14 && weight >= 700);
        const need = large ? 3 : 4.5;
        if (ratio + 0.05 < need) {
          findings.push({ kind: 'low-contrast', selector: sel(el), ratio: +ratio.toFixed(2), required: need, message: `contrast ${ratio.toFixed(2)}:1 below ${need}:1 (${large ? 'large' : 'body'} text)` });
        }
      }
    }
  }
  const coarse = (window.matchMedia && window.matchMedia('(pointer: coarse)').matches) || vp.w <= 820;
  if (coarse) {
    const touchEls = Array.from(document.querySelectorAll('button, [role="button"], input, select, textarea, summary, a'));
    for (const el of touchEls) {
      if (!visible(el)) continue;
      const tag = el.tagName.toLowerCase();
      const type = (el.getAttribute('type') || '').toLowerCase();
      if (tag === 'input' && ['hidden', 'checkbox', 'radio', 'range', 'color', 'file'].includes(type)) continue;
      if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
      if (ignored(el, 'touch-target-small')) continue;
      const r = rect(el);
      if (tag === 'a' && (el.innerText || '').trim().length >= 3 && r.h < 44) continue;
      if (r.w < 44 || r.h < 44) {
        findings.push({ kind: 'touch-target-small', selector: sel(el), width: Math.round(r.w), height: Math.round(r.h), message: `touch target ${Math.round(r.w)}x${Math.round(r.h)}px below 44x44 (48 recommended); add padding or min-size` });
      }
    }
  }
  const measureTags = ['P', 'LI', 'BLOCKQUOTE', 'DD', 'ARTICLE'];
  for (const el of all) {
    if (!measureTags.includes(el.tagName)) continue;
    if (ignored(el, 'line-too-long')) continue;
    const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    if (t.length < 80) continue;
    let constrained = false;
    let anc = el;
    for (let i = 0; i < 3 && anc; i++) {
      const mw = parseFloat(getComputedStyle(anc).maxWidth);
      if (Number.isFinite(mw) && mw > 0 && mw <= 760) { constrained = true; break; }
      anc = anc.parentElement;
    }
    if (constrained) continue;
    let lines = 1;
    try {
      const range = document.createRange();
      range.selectNodeContents(el);
      const rects = Array.from(range.getClientRects()).filter((rc) => rc.width > 1 && rc.height > 1);
      const tops = new Set(rects.map((rc) => Math.round(rc.top)));
      lines = Math.max(1, tops.size);
    } catch (e) { lines = 1; }
    const cpl = t.length / lines;
    if (cpl > 80) {
      findings.push({ kind: 'line-too-long', selector: sel(el), charsPerLine: Math.round(cpl), lines: lines, message: `~${Math.round(cpl)} chars/line across ${lines} line(s); constrain prose max-width to 640-720px (50-75 chars)` });
    }
  }
  const alignSel = 'button,a[href],summary,[role="button"],[role="link"],[role="checkbox"],[role="tab"],[role="menuitem"],[tabindex],input[type="button"],input[type="submit"],[class*="close" i],[class*="dismiss" i],[class*="icon-btn" i],[class*="icon-button" i],[class*="chip-x" i]';
  const alignCands = Array.from(document.querySelectorAll(alignSel)).filter((el) => {
    if (!visible(el)) return false;
    const rr = rect(el);
    return rr.right >= 0 && rr.bottom >= 0 && rr.x <= window.innerWidth && rr.y <= window.innerHeight;
  });
  for (const el of alignCands) {
    const r = rect(el);
    if (r.w < 14 || r.h < 14 || r.w > 120 || r.h > 120) continue;
    if (Math.max(r.w, r.h) / Math.min(r.w, r.h) > 2.2) continue;
    let text = "";
    const boxes = [];
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      const raw = node.textContent || "";
      if (!raw.trim()) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const rects = Array.from(range.getClientRects()).filter((rc) => rc.width > 1 && rc.height > 1);
      if (!rects.length) continue;
      text += raw;
      rects.forEach((rc) => boxes.push(rc));
    }
    let hasIcon = false;
    el.querySelectorAll("svg,img,canvas,i").forEach((ic) => {
      if (!visible(ic)) return;
      const ir = ic.getBoundingClientRect();
      if (ir.width > 0 && ir.height > 0) { hasIcon = true; boxes.push(ir); }
    });
    text = text.replace(/\s+/g, "");
    if (text.length > 2) continue;
    if (!text && !hasIcon) continue;
    if (!boxes.length) continue;
    let big = 0;
    for (const b of boxes) big = Math.max(big, b.width * b.height);
    const kept = boxes.length === 1 ? boxes : boxes.filter((b) => b.width * b.height >= big * 0.2);
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const b of kept) {
      minX = Math.min(minX, b.x); minY = Math.min(minY, b.y);
      maxX = Math.max(maxX, b.right); maxY = Math.max(maxY, b.bottom);
    }
    const dx = Math.round(((minX + maxX) / 2 - (r.x + r.w / 2)) * 10) / 10;
    const dy = Math.round(((minY + maxY) / 2 - (r.y + r.h / 2)) * 10) / 10;
    const tol = Math.max(2, Math.min(r.w, r.h) * 0.08);
    if (Math.abs(dx) > tol || Math.abs(dy) > tol) {
      findings.push({
        kind: "icon-control-offcenter",
        selector: sel(el),
        rect: r,
        dx,
        dy,
        message: `icon-only control content off-center by ${dx}px horizontally, ${dy}px vertically in a ${Math.round(r.w)}x${Math.round(r.h)}px control; center it (inline-flex + items-center + justify-center, or grid + place-items-center) and avoid asymmetric padding/margins`,
      });
    }
  }

  // dedupe
  const seen = new Set();
  return findings.filter(f => { const k = JSON.stringify(f); if (seen.has(k)) return false; seen.add(k); return true; }).slice(0, 200);
}
"""


def _run(cmd, cwd=None, timeout=120):
    try:
        p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return (p.stdout or "") + (("\n" + p.stderr) if p.stderr else ""), p.returncode
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or "") + "\n" + (e.stderr or "")).strip()
        return out + f"\n[ui-layout] timed out after {timeout}s", 124
    except Exception as e:
        return f"[ui-layout] {e}", 1


def playwright_scan(url: str, viewports: list[dict[str, int]] | None = None, settle_ms: int = 500, timeout: int = 120) -> dict[str, Any]:
    """Run geometry checks in Playwright (Chromium). Returns structured findings.

    Requires playwright (python) or npx playwright. Skips if unavailable.
    """
    viewports = viewports or [{"width": 390, "height": 844, "name": "phone"}, {"width": 1440, "height": 900, "name": "desktop"}]
    if not url:
        return {"ok": True, "skipped": ["no url provided"], "findings": []}
    # Prefer python playwright
    py = shutil.which("python3") or "python3"
    has_py_pw = subprocess.run([py, "-c", "import playwright"], capture_output=True, text=True).returncode == 0
    if not has_py_pw:
        return {"ok": True, "skipped": ["playwright not installed (python package missing); install playwright to enable runtime UI geometry gate"], "findings": []}

    script = r'''
import json, sys, asyncio
from playwright.async_api import async_playwright
url = sys.argv[1]
viewports = json.loads(sys.argv[2])
settle_ms = int(sys.argv[3])
js = sys.argv[4]
async def main():
    out = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        for vp in viewports:
            context = await browser.new_context(viewport={"width": vp["width"], "height": vp["height"]})
            page = await context.new_page()
            try:
                await page.goto(url, wait_until="networkidle", timeout=30000)
            except Exception:
                try:
                    await page.goto(url, wait_until="load", timeout=30000)
                except Exception as e:
                    out.append({"viewport": vp.get("name"), "kind":"navigation-error", "message": str(e)})
                    await context.close()
                    continue
            await page.wait_for_timeout(settle_ms)
            findings = await page.evaluate("(" + js + ")()")
            for f in findings:
                f["viewport"] = vp.get("name")
                f["viewport_size"] = {"width": vp["width"], "height": vp["height"]}
                out.append(f)
            await context.close()
        await browser.close()
    print(json.dumps(out))
asyncio.run(main())
'''
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
        f.write(script)
        tmp = f.name
    try:
        out, code = _run([py, tmp, url, json.dumps(viewports), str(settle_ms), GEOMETRY_JS], timeout=timeout)
        if code != 0:
            # try to parse json anyway
            pass
        # last json line/object
        findings = []
        for raw_line in reversed(out.splitlines()):
            candidate = raw_line.strip()
            if not candidate.startswith("["):
                continue
            try:
                findings = json.loads(candidate)
                break
            except Exception as e:
                print(f"[ui_layout] json parse skipped: {e}", flush=True)
        if code != 0 and not findings:
            return {"ok": False, "skipped": [], "findings": [{"kind": "scanner-error", "message": out[-1000:]}]}
        hard = [f for f in findings if f.get("kind") in {"overlap", "text-clipped", "container-escape", "degenerate-box", "horizontal-overflow", "off-viewport", "icon-control-offcenter", "touch-target-small", "font-too-small", "low-contrast", "line-too-long"}]
        return {"ok": len(hard) == 0, "skipped": [], "findings": findings, "hard_count": len(hard)}
    finally:
        try:
            pathlib.Path(tmp).unlink()
        except Exception as e:
            print(f"[ui_layout] temp cleanup failed: {e}", flush=True)


def format_findings(result: dict[str, Any], limit: int = 40) -> str:
    findings = result.get("findings") or []
    if not findings:
        return "no layout findings"
    lines = []
    for f in findings[:limit]:
        kind = f.get("kind", "finding")
        vp = f.get("viewport", "")
        where = f.get("selector") or f.get("a") or ""
        extra = f.get("b") and f" intersects {f.get('b')}" or ""
        msg = f.get("message") or ""
        lines.append(f"[{kind}] {vp} {where}{extra} — {msg}".strip())
    if len(findings) > limit:
        lines.append(f"... ({len(findings)-limit} more)")
    return "\n".join(lines)
