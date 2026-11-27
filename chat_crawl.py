#!/usr/bin/env python3
"""Crawl quick-chat drawer interactions safely and capture chat API/WS traffic."""
import json
import sys
import time
import shutil
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from crawler import (
    BASE,
    PAGES,
    PROFILE_DIR,
    SHOTS,
    api_calls,
    build_driver,
    get_log,
    inject_cookies,
    load_firefox_cookies,
    page_snapshot,
    sanitize_record,
    simplify_call,
    wait_stable,
    write_contr,
)


def main():
    allow_write = "--allow-write" in sys.argv
    shutil.rmtree(PROFILE_DIR, ignore_errors=True)
    d = build_driver()
    try:
        d.get(BASE + "/login")
        inject_cookies(d, load_firefox_cookies())
        d.get(BASE + "/")
        wait_stable(d, 0, quiet=2.5, timeout=40)
        print("boot", d.current_url, flush=True)

        if not allow_write:
            # Intercept POST .../read in dry-run mode to avoid marking unread threads read.
            d.execute_script("""
              const origOpen = XMLHttpRequest.prototype.open;
              const origSend = XMLHttpRequest.prototype.send;
              XMLHttpRequest.prototype.open = function(m, u, ...r) {
                this.__url = String(u); this.__meth = String(m).toUpperCase();
                return origOpen.call(this, m, u, ...r);
              };
              XMLHttpRequest.prototype.send = function(b) {
                if (this.__meth === 'POST' && this.__url.includes('/read')) {
                  Object.defineProperty(this, 'status', { value: 200 });
                  Object.defineProperty(this, 'responseText', { value: '{}' });
                  this.dispatchEvent(new Event('loadend'));
                  return;
                }
                return origSend.call(this, b);
              };
            """)

        def click_conv(title):
            return d.execute_script("""
              const t=arguments[0];
              const e=[...document.querySelectorAll('*')].find(e=>e.children.length===0 && e.textContent.trim()===t);
              if(!e) return 'leaf not found';
              let p=e;
              while(p && !(p.className && String(p.className).includes('css-1fjtzvx'))) p=p.parentElement;
              if(!p) p=e.parentElement;
              p.click(); return 'clicked '+String(p.className).slice(0,60);
            """, title)

        d.execute_script("""const b=[...document.querySelectorAll('button')].find(e=>(e.getAttribute('aria-label')||'').includes('Открыть быстрый чат')); if(b)b.click();""")
        time.sleep(2)
        wait_stable(d, 0, quiet=1.5, timeout=15)

        for title in ["Поддержка ЮАЙТИ", "ОлПрактика lvl 4 v1 A", "4 Сезона 2026. Параллель 6"]:
            print(title, "->", click_conv(title), flush=True)
            time.sleep(2.5)
            wait_stable(d, 0, quiet=1.5, timeout=15)

        snap = page_snapshot(d)
        try:
            d.save_screenshot(str(SHOTS / "chat_widget.png"))
        except Exception:
            pass
        calls = [simplify_call(e) for e in api_calls(get_log(d))]
        rec = sanitize_record({
            "path": "/__chat__",
            "final_url": d.current_url,
            "title": snap.get("title"),
            "text": snap.get("text", ""),
            "headings": snap.get("headings", []),
            "storage": snap.get("storage", {}),
            "role": "student",
            "calls": calls,
            "clicks": [],
            "crawled_at": datetime.now(timezone.utc).isoformat(),
        })
        (PAGES / "chat_widget.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1))
        print("saved chat_widget.json calls", len(calls), flush=True)
        write_contr()
    finally:
        d.quit()


if __name__ == "__main__":
    main()
