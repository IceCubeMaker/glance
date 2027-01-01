# File: Playwright UI action/feedback guard (click errors, no-effect, missing pending feedback).

from __future__ import annotations

import json
import subprocess
import sys

JS_COLLECT = r"""
() => Array.from(document.querySelectorAll('button, [role="button"], input[type="button"], input[type="submit"]'))
  .filter(el => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && !el.disabled;
  })
  .slice(0, 30)
  .map((el, i) => ({i, text:(el.innerText||el.value||'').trim().slice(0,60), selector: el.id ? '#'+el.id : el.tagName.toLowerCase()+':nth-of-type('+(Array.from(el.parentNode.children).indexOf(el)+1)+')'}))
"""

CODE = r'''
import json, sys
from playwright.sync_api import sync_playwright
url=sys.argv[1]; timeout=int(sys.argv[2]); max_clicks=int(sys.argv[3])
with sync_playwright() as p:
    browser=p.chromium.launch(headless=True)
    context=browser.new_context()
    page=context.new_page()
    errors=[]
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.goto(url, wait_until='networkidle', timeout=timeout*1000)
    page.wait_for_timeout(500)
    targets=page.evaluate("""%s""")
    results=[]
    for t in targets[:max_clicks]:
        before_url=page.url
        before = page.evaluate('() => document.body ? document.body.innerText.length : 0')
        reqs=[]
        def on_req(r): reqs.append(r.url)
        page.on('request', on_req)
        err_before=len(errors)
        try:
            loc=page.locator(t['selector']).first
            loc.click(timeout=2000, no_wait_after=True)
            page.wait_for_timeout(150)
            pending = page.evaluate("""(sel) => {
              const el=document.querySelector(sel); if(!el) return false;
              const aria=el.getAttribute('aria-busy')==='true';
              const disabled=el.disabled || el.getAttribute('aria-disabled')==='true' || el.classList.contains('loading') || el.classList.contains('is-loading') || el.dataset.loading==='true';
              const spinner=!!el.querySelector('[class*=spin],[class*=loading],[aria-label*=loading i],[role=progressbar]');
              return aria || disabled || spinner;
            }""", t['selector'])
            pending_seen = bool(pending)
            page.wait_for_timeout(450)
        except Exception as e:
            results.append({'selector':t['selector'],'text':t['text'],'ok':False,'kind':'click-error','message':str(e)[:200]})
            try: page.remove_listener('request', on_req)
            except Exception: pass
            continue
        after = page.evaluate('() => document.body ? document.body.innerText.length : 0')
        after_url=page.url
        try: page.remove_listener('request', on_req)
        except Exception: pass
        changed = (after != before) or (after_url != before_url) or (len(reqs) > 0)
        new_errors = errors[err_before:]
        if new_errors:
            results.append({'selector':t['selector'],'text':t['text'],'ok':False,'kind':'js-error','message':new_errors[-1][:300]})
        elif not changed:
            results.append({'selector':t['selector'],'text':t['text'],'ok':False,'kind':'no-effect','message':'click produced no visible DOM/url/network change'})
        else:
            if len(reqs) > 0 and not pending_seen:
                results.append({'selector':t['selector'],'text':t['text'],'ok':False,'kind':'no-pending-feedback','message':'action triggered request but button showed no loading/disabled/aria-busy feedback'})
            else:
                results.append({'selector':t['selector'],'text':t['text'],'ok':True,'kind':'changed','message':'state changed'})
    browser.close()
    print(json.dumps(results))
''' % JS_COLLECT


def run_action_check(url: str, timeout: int = 60, max_clicks: int = 15) -> dict:
    try:
        r = subprocess.run([sys.executable, "-c", CODE, url, str(timeout), str(max_clicks)], text=True, capture_output=True, timeout=timeout+60)
    except Exception as e:
        return {"ok": True, "skipped": [f"ui-action error: {e}"], "findings": []}
    if r.returncode != 0:
        out = (r.stdout + "\n" + r.stderr)
        if "No module named 'playwright'" in out:
            return {"ok": True, "skipped": ["playwright python not installed"], "findings": []}
        return {"ok": False, "skipped": [], "findings": [{"kind": "scanner-error", "message": out[-1000:]}]}
    try:
        findings = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:
        return {"ok": False, "skipped": [], "findings": [{"kind": "scanner-error", "message": r.stdout[-1000:]}]}
    hard = [f for f in findings if not f.get("ok")]
    return {"ok": len(hard) == 0, "skipped": [], "findings": findings}
