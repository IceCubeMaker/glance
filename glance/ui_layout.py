"""Runtime UI layout checks (deterministic geometry, no LLM judgment).

Geometry is the hard gate; vision is not used here.
Checks: overlap, text clipping, container escape, degenerate boxes, horizontal overflow.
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
            findings = await page.evaluate(js)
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
            if candidate.startswith("["):
                try:
                    findings = json.loads(candidate)
                    break
                except Exception as e:
                    msg = str(e)
                    print(f"[ui_layout] json parse skipped: {msg}", flush=True)
                    continue
        if code != 0 and not findings:
            return {"ok": False, "skipped": [], "findings": [{"kind": "scanner-error", "message": out[-1000:]}]}
        hard = [f for f in findings if f.get("kind") in {"overlap", "text-clipped", "container-escape", "degenerate-box", "horizontal-overflow", "off-viewport"}]
        return {"ok": len(hard) == 0, "skipped": [], "findings": findings, "hard_count": len(hard)}
    finally:
        try:
            pathlib.Path(tmp).unlink()
        except Exception as e:
            msg = f"[ui_layout] temp cleanup failed: {e}"
            print(msg, flush=True)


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
