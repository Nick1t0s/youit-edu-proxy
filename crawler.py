#!/usr/bin/env python3
"""Reverse-engineer youit-edu.ru SPA: crawl pages in Chromium via Selenium,
capture every XHR/fetch/WebSocket exchange, write per-page JSON + CONTR.md.

Cookies are read from the user's Firefox profile (flow_profile) and injected
through CDP before the app boots.
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By

ROOT = Path(__file__).resolve().parent
ART = ROOT / "artifacts"
CRAWL = ART / "crawl"
PAGES = CRAWL / "pages"
SHOTS = CRAWL / "shots"
CONTR = ROOT / "CONTR.md"
BASE = "https://youit-edu.ru"
FIREFOX_COOKIE_DB = Path.home() / "snap/firefox/common/flow_profile/cookies.sqlite"
PROFILE_DIR = Path.home() / "snap/chromium/common/youit-sel-profile"

for d in (CRAWL, PAGES, SHOTS):
    d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------- capture JS
CAPTURE_JS = r"""
(() => {
  if (window.__apilog) return;
  const MAX = 400000;
  const log = [];
  window.__apilog = log;
  const clean = (h) => {
    const out = {};
    try {
      if (h instanceof Headers) h.forEach((v, k) => out[k] = v);
      else if (Array.isArray(h)) h.forEach(([k, v]) => out[k] = v);
      else if (h && typeof h === 'object') Object.assign(out, h);
    } catch (e) {}
    return out;
  };
  const trunc = (s) => {
    if (s == null) return null;
    s = String(s);
    return s.length > MAX ? s.slice(0, MAX) + '...[truncated]' : s;
  };
  const rec = (o) => { o.ts = Date.now(); log.push(o); if (log.length > 800) log.shift(); };
  const shouldSkip = (u) => !u || /\/assets\/|\.(png|jpe?g|webp|svg|woff2?|css|map)(\?|$)/.test(u);

  // fetch
  const origFetch = window.fetch;
  window.fetch = async function(input, init) {
    const t0 = performance.now();
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    const method = ((init && init.method) || (input && input.method) || 'GET').toUpperCase();
    let reqBody = init && init.body;
    if (reqBody instanceof FormData) {
      const fd = {}; reqBody.forEach((v, k) => fd[k] = (v && v.name) ? `[File ${v.name} ${v.size}b]` : String(v));
      reqBody = JSON.stringify(fd);
    }
    const reqHeaders = clean(init && init.headers);
    try {
      const res = await origFetch.apply(this, arguments);
      if (!shouldSkip(url)) {
        const respHeaders = clean(res.headers);
        const ct = String(respHeaders['content-type'] || '').toLowerCase();
        if (ct.includes('text/event-stream')) {
          rec({
            kind: 'fetch-sse', method, url, reqHeaders, reqBody: trunc(reqBody),
            status: res.status, statusText: res.statusText,
            respHeaders, respBody: '[SSE stream]',
            ms: Math.round(performance.now() - t0)
          });
        } else {
          const clone = res.clone();
          clone.text().then(txt => rec({
            kind: 'fetch', method, url, reqHeaders, reqBody: trunc(reqBody),
            status: res.status, statusText: res.statusText,
            respHeaders, respBody: trunc(txt),
            ms: Math.round(performance.now() - t0)
          })).catch(() => {});
        }
      }
      return res;
    } catch (e) {
      rec({ kind: 'fetch', method, url, reqHeaders, reqBody: trunc(reqBody), error: String(e), ms: Math.round(performance.now() - t0) });
      throw e;
    }
  };

  // XHR (axios default)
  const XO = window.XMLHttpRequest;
  const origOpen = XO.prototype.open;
  const origSend = XO.prototype.send;
  const origSetHeader = XO.prototype.setRequestHeader;
  XO.prototype.open = function(method, url, ...rest) {
    this.__req = { method: String(method || 'GET').toUpperCase(), url: String(url), headers: {} };
    return origOpen.call(this, method, url, ...rest);
  };
  XO.prototype.setRequestHeader = function(k, v) {
    if (this.__req) this.__req.headers[k] = v;
    return origSetHeader.call(this, k, v);
  };
  XO.prototype.send = function(body) {
    const req = this.__req || { method: 'GET', url: '', headers: {} };
    const t0 = performance.now();
    const xhr = this;
    let sent = body;
    if (body instanceof FormData) {
      const fd = {}; body.forEach((v, k) => fd[k] = (v && v.name) ? `[File ${v.name} ${v.size}b]` : String(v));
      sent = JSON.stringify(fd);
    } else if (body instanceof URLSearchParams) {
      sent = body.toString();
    }
    xhr.addEventListener('loadend', () => {
      if (shouldSkip(req.url)) return;
      let respBody = null;
      try {
        if (xhr.responseType === '' || xhr.responseType === 'text') respBody = xhr.responseText;
        else if (xhr.responseType === 'json') respBody = JSON.stringify(xhr.response);
        else respBody = `[${xhr.responseType}]`;
      } catch (e) { respBody = null; }
      let respHeaders = {};
      try {
        xhr.getAllResponseHeaders().trim().split(/[\r\n]+/).forEach(line => {
          const i = line.indexOf(':');
          if (i > 0) respHeaders[line.slice(0, i).trim().toLowerCase()] = line.slice(i + 1).trim();
        });
      } catch (e) {}
      rec({
        kind: 'xhr', method: req.method, url: req.url, reqHeaders: req.headers,
        reqBody: trunc(sent), status: xhr.status, statusText: xhr.statusText,
        respHeaders, respBody: trunc(respBody), ms: Math.round(performance.now() - t0)
      });
    });
    return origSend.call(this, body);
  };

  // WebSocket
  const WS = window.WebSocket;
  window.WebSocket = function(url, protocols) {
    const ws = protocols === undefined ? new WS(url) : new WS(url, protocols);
    rec({ kind: 'ws-open', url: String(url) });
    ws.addEventListener('message', ev => {
      rec({ kind: 'ws-in', url: String(url), respBody: trunc(typeof ev.data === 'string' ? ev.data : '[binary]') });
    });
    const origSendWs = ws.send;
    ws.send = function(data) {
      rec({ kind: 'ws-out', url: String(url), reqBody: trunc(typeof data === 'string' ? data : '[binary]') });
      return origSendWs.call(ws, data);
    };
    ws.addEventListener('close', () => rec({ kind: 'ws-close', url: String(url) }));
    return ws;
  };
  window.WebSocket.prototype = WS.prototype;
  Object.assign(window.WebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });

  // navigation events for context
  window.__pageMark = (label) => { rec({ kind: 'mark', url: location.href, label }); };
})();
"""

# ------------------------------------------------------------------- cookies
def load_firefox_cookies():
    if not FIREFOX_COOKIE_DB.exists():
        sys.exit(f"FATAL: Firefox cookie DB not found: {FIREFOX_COOKIE_DB}")
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir) / "cookies.sqlite"
        shutil.copy2(FIREFOX_COOKIE_DB, tmp)
        con = sqlite3.connect(tmp)
        rows = con.execute(
            "select host,name,value,path,expiry,isSecure,isHttpOnly,sameSite "
            "from moz_cookies where host like '%youit%'"
        ).fetchall()
        con.close()
    cookies = []
    for host, name, value, path, expiry, secure, http_only, same_site in rows:
        cookies.append({
            "name": name, "value": value, "domain": host.lstrip("."),
            "path": path, "expiry": expiry // 1000 if expiry else None,
            "secure": bool(secure), "httpOnly": bool(http_only),
            "sameSite": {0: "None", 1: "Lax", 2: "Strict"}.get(same_site, "Lax"),
        })
    if not cookies:
        sys.exit("FATAL: no youit-edu.ru cookies in Firefox profile")
    return cookies


# ------------------------------------------------------------------- helpers
def build_driver():
    o = Options()
    o.binary_location = "/snap/bin/chromium"
    o.add_argument("--headless=new")
    o.add_argument("--no-sandbox")
    o.add_argument("--disable-dev-shm-usage")
    o.add_argument(f"--user-data-dir={PROFILE_DIR}")
    o.add_argument("--window-size=1440,1200")
    o.add_argument("--disable-blink-features=AutomationControlled")
    o.add_argument("--lang=ru-RU")
    o.add_experimental_option("excludeSwitches", ["enable-automation"])
    d = webdriver.Chrome(options=o)
    d.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": CAPTURE_JS})
    d.execute_cdp_cmd("Network.enable", {})
    return d


def inject_cookies(driver, cookies):
    for c in cookies:
        params = {
            "name": c["name"], "value": c["value"], "domain": c["domain"],
            "path": c["path"], "secure": c["secure"], "httpOnly": c["httpOnly"],
            "sameSite": c["sameSite"],
        }
        if c.get("expiry"):
            params["expires"] = c["expiry"]
        try:
            r = driver.execute_cdp_cmd("Network.setCookie", params)
            if not r.get("success"):
                print("  cookie set failed:", c["name"], r)
        except Exception as e:
            print("  cookie set error:", c["name"], e)


def get_log(driver):
    try:
        return driver.execute_script("return window.__apilog || []") or []
    except Exception:
        return []


def wait_stable(driver, prev_len, quiet=1.6, timeout=25.0, min_time=0.0):
    """Wait until API log stops growing and page is not visibly loading."""
    start = time.time()
    last = prev_len
    last_change = time.time()
    while time.time() - start < timeout:
        time.sleep(0.4)
        cur = len(get_log(driver))
        if cur != last:
            last = cur
            last_change = time.time()
        elif time.time() - last_change >= quiet and time.time() - start >= min_time:
            break
    time.sleep(0.4)


def page_snapshot(driver):
    snap = {"url": driver.current_url, "title": driver.title}
    try:
        snap["text"] = driver.find_element(By.TAG_NAME, "body").text[:6000]
    except Exception:
        snap["text"] = ""
    try:
        snap["headings"] = driver.execute_script(
            "return [...document.querySelectorAll('h1,h2,h3')].map(e=>e.innerText.trim()).filter(Boolean).slice(0,60)"
        )
    except Exception:
        snap["headings"] = []
    try:
        snap["storage"] = driver.execute_script(
            "const o={}; for (const s of [localStorage,sessionStorage]) { const n=s===localStorage?'local':'session'; o[n]={}; for(let i=0;i<s.length;i++){const k=s.key(i);o[n][k]=String(s.getItem(k)).slice(0,2000);} } return o;"
        )
    except Exception:
        snap["storage"] = {}
    return snap


def list_clickables(driver):
    try:
        return driver.execute_script(r"""
        const out=[];
        const sel='button,[role=tab],[role=button],a[href],[aria-expanded],summary,[data-testid]';
        document.querySelectorAll(sel).forEach((el,i)=>{
          const r=el.getBoundingClientRect();
          if (r.width<2||r.height<2) return;
          const st=getComputedStyle(el);
          if (st.visibility==='hidden'||st.display==='none') return;
          const txt=(el.innerText||el.getAttribute('aria-label')||el.getAttribute('title')||'').trim().replace(/\s+/g,' ').slice(0,80);
          let zone='main';
          if (el.closest('[class*="notification"],[aria-label*="ведомлен"],[aria-label*="notification"]')) zone='notifications';
          else if (el.closest('[role=dialog],[aria-modal="true"]')) zone='dialog';
          else if (el.closest('.MuiPopover-root,.MuiMenu-root,.MuiDrawer-root')) zone='popover';
          out.push({idx:i, tag:el.tagName.toLowerCase(), text:txt, href:el.getAttribute('href')||'', role:el.getAttribute('role')||'', zone});
        });
        return out;
        """) or []
    except Exception:
        return []


DANGER = re.compile(
    r"удал|оплат|выйти|выход|сохран|отправ|создат|добав|подтверд|отмен|заверш|"
    r"присоед|запис|куп|подпис|сброс|восстанов|загруз|загрузить|архив|"
    r"delete|remove|pay|logout|submit|save|create|send|cancel|confirm|upload",
    re.I,
)
NAV_SAFE = re.compile(r"^(tab|button|a)$")


def click_pass(driver, before_len, max_clicks=25):
    """Click non-destructive buttons/tabs/links one by one, record calls."""
    clicks = []
    extra_calls = []
    elems = list_clickables(driver)
    seen = set()
    n = 0
    cursor = before_len
    for el in elems:
        if n >= max_clicks:
            break
        txt = el["text"]
        key = (el["tag"], txt, el["href"])
        if key in seen:
            continue
        seen.add(key)
        if DANGER.search(txt):
            continue
        if el.get("zone") in ("notifications", "dialog", "popover"):
            continue
        if el["tag"] == "a" and el["href"] and not el["href"].startswith("#"):
            continue  # links change document; separate route crawl covers them
        if not txt and not el["role"]:
            continue
        try:
            url_before = driver.current_url
            els = driver.find_elements(By.CSS_SELECTOR,
                "button,[role=tab],[role=button],a[href],[aria-expanded],summary,[data-testid]")
            if el["idx"] >= len(els):
                continue
            target = els[el["idx"]]
            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", target)
            time.sleep(0.2)
            target.click()
            n += 1
            wait_stable(driver, cursor, quiet=1.2, timeout=12)
            navigated = driver.current_url != url_before
            new_calls = [] if navigated else api_calls(get_log(driver)[cursor:])
            if not navigated:
                cursor = len(get_log(driver))
            extra_calls.extend(simplify_call(e) for e in new_calls)
            if navigated:
                try:
                    driver.back()
                    wait_stable(driver, 0, quiet=1.2, timeout=12)
                except Exception:
                    pass
            clicks.append({"element": el, "calls": len(new_calls),
                           "navigated": navigated, "url_after": driver.current_url})
            if navigated:
                break  # new document => old log indices invalid
        except Exception as e:
            clicks.append({"element": el, "error": str(e)[:200]})
    return clicks, extra_calls


# ---------------------------------------------------------------- URL filter
JWT_RX = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
EMAIL_RX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RX = re.compile(r"\+7[\s\-]?\d{3}[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}")


def sanitize_record(obj):
    """Redact JWTs and obvious PII before writing crawl JSONs to disk."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("centrifugo_connection_token", "centrifugo_subscription_token", "token") and isinstance(v, str):
                out[k] = "<REDACTED_JWT>"
            elif k in ("email", "email2") and v is not None:
                out[k] = "student@example.com"
            elif k in ("phone", "phone2", "parent_phone") and v is not None:
                out[k] = "+70000000000"
            elif k == "ip_address" and v is not None:
                out[k] = "0.0.0.0"
            else:
                out[k] = sanitize_record(v)
        return out
    if isinstance(obj, list):
        return [sanitize_record(x) for x in obj]
    if isinstance(obj, str):
        st = obj.strip()
        if (st.startswith("{") and st.endswith("}")) or (st.startswith("[") and st.endswith("]")):
            try:
                return json.dumps(sanitize_record(json.loads(obj)), ensure_ascii=False)
            except Exception:
                pass
        s = JWT_RX.sub("<REDACTED_JWT>", obj)
        s = EMAIL_RX.sub("student@example.com", s)
        s = PHONE_RX.sub("+70000000000", s)
        return s
    return obj


def api_calls(log):
    out = []
    for e in log:
        u = e.get("url", "")
        if e.get("kind") not in ("xhr", "fetch", "fetch-sse", "ws-open", "ws-in", "ws-out"):
            continue
        if e.get("kind", "").startswith("ws"):
            out.append(e)
            continue
        if not re.search(r"(/api/|/notifications-api|/chat-api)", u):
            continue
        out.append(e)
    return out


def simplify_call(e):
    u = e.get("url", "")
    # strip origin
    u = re.sub(r"^https?://[^/]+", "", u)
    return {
        "kind": e.get("kind"), "method": e.get("method", ""), "url": u,
        "status": e.get("status"), "ms": e.get("ms"),
        "reqHeaders": e.get("reqHeaders"), "reqBody": e.get("reqBody"),
        "respHeaders": e.get("respHeaders"), "respBody": e.get("respBody"),
        "error": e.get("error"),
    }


# ------------------------------------------------------------- CONTR writer
def load_pages():
    items = []
    for f in sorted(PAGES.glob("*.json")):
        try:
            items.append(json.loads(f.read_text()))
        except Exception:
            pass
    return items


def write_contr(driver_info=None):
    """Delegate CONTR.md generation to generate_contr.py so all crawlers stay consistent."""
    try:
        import generate_contr
        generate_contr.main()
    except Exception as e:
        print("write_contr failed:", e)
    return len(load_pages())


# --------------------------------------------------------------------- main
def slug(path):
    s = re.sub(r"[^a-zA-Z0-9]+", "_", path).strip("_")
    return s or "root"


def crawl_route(driver, route, name=None, skip_get=False):
    url = BASE + route
    print(f"\n=== {route}", flush=True)
    if not skip_get:
        driver.get(url)
    before = 0  # log is per-document; new navigation resets it
    wait_stable(driver, before, quiet=2.0, timeout=40, min_time=6.0)
    # Capture initial route snapshot/screenshot BEFORE interactive clicks may navigate away
    snap = page_snapshot(driver)
    final_before_clicks = driver.current_url
    try:
        driver.save_screenshot(str(SHOTS / f"{slug(route)}.png"))
    except Exception:
        pass
    calls = [simplify_call(e) for e in api_calls(get_log(driver)[before:])]
    clicks = []
    if route not in ("/login", "/register", "/forgot-password"):
        try:
            clicks, extra = click_pass(driver, before)
            seen = {(c["method"], c["url"]) for c in calls}
            for c in extra:
                if (c["method"], c["url"]) not in seen:
                    calls.append(c)
        except Exception as e:
            print("  click pass failed:", e)
    rec = sanitize_record({
        "path": route, "final_url": final_before_clicks, "title": snap.get("title"),
        "text": snap.get("text", ""), "headings": snap.get("headings", []),
        "storage": snap.get("storage", {}), "role": "student",
        "calls": calls, "clicks": clicks,
        "crawled_at": datetime.now(timezone.utc).isoformat(),
    })
    out = PAGES / f"{slug(route)}.json"
    out.write_text(json.dumps(rec, ensure_ascii=False, indent=1))
    n = write_contr()
    print(f"  saved {out.name}: {len(calls)} calls, {len(clicks)} clicks; CONTR.md pages={n}")
    return rec


def main():
    cookies = load_firefox_cookies()
    print("cookies:", [(c["name"], c["domain"]) for c in cookies])
    if os.environ.get("KEEP_PROFILE") != "1":
        shutil.rmtree(PROFILE_DIR, ignore_errors=True)
    driver = build_driver()
    try:
        if os.environ.get("SKIP_COOKIES") == "1":
            driver.delete_all_cookies()
            driver.execute_cdp_cmd("Network.clearBrowserCookies", {})
        else:
            driver.get(BASE + "/login")
            inject_cookies(driver, cookies)
        driver.get(BASE + "/")
        wait_stable(driver, 0, quiet=2.5, timeout=45, min_time=6.0)
        print("after auth:", driver.current_url, "|", driver.title, flush=True)
        if "/login" in driver.current_url:
            print("WARNING: still on /login — session cookie rejected")
        routes_file = os.environ.get("ROUTES_FILE", "routes_student.json")
        routes = json.loads((ART / routes_file).read_text())
        only = sys.argv[1:] or None
        first = True
        for r in routes:
            if only and r not in only:
                continue
            try:
                crawl_route(driver, r, skip_get=(first and r == "/"))
            except Exception as e:
                print("ROUTE FAILED", r, e, flush=True)
                traceback.print_exc()
            first = False
    finally:
        driver.quit()


if __name__ == "__main__":
    main()
