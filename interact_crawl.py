#!/usr/bin/env python3
"""Interactive crawler for youit-edu.ru: clicks tabs, modals, problem accordions,
captures XHR/fetch/WS calls, and writes page JSONs into artifacts/crawl/pages/.
"""
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from selenium.webdriver.common.by import By

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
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
    slug,
    wait_stable,
    write_contr,
)


def safe_click_by_text(driver, texts, tag_selector="button, [role=tab], a"):
    """Find visible element matching text and click via JS."""
    if isinstance(texts, str):
        texts = [texts]
    elems = driver.find_elements(By.CSS_SELECTOR, tag_selector)
    for el in elems:
        try:
            if not el.is_displayed():
                continue
            txt = (el.text or el.get_attribute("innerText") or el.get_attribute("aria-label") or "").strip()
            for t in texts:
                if t.lower() in txt.lower():
                    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
                    time.sleep(0.2)
                    driver.execute_script("arguments[0].click();", el)
                    return txt
        except Exception:
            pass
    return None


def run_interactive_step(driver, route, step_name, actions):
    """Navigate to route (or stay), execute actions, record new calls."""
    print(f"\n--- Step: {step_name} (route: {route}) ---", flush=True)
    if route:
        driver.get(BASE + route)
        wait_stable(driver, 0, quiet=2.0, timeout=30, min_time=4.0)

    for action_desc, action_fn in actions:
        before = len(get_log(driver))
        print(f"  Action: {action_desc} ...", end=" ", flush=True)
        res = action_fn(driver)
        wait_stable(driver, before, quiet=1.5, timeout=20, min_time=2.0)
        new_calls = [simplify_call(e) for e in api_calls(get_log(driver)[before:])]
        print(f"clicked: {res} -> {len(new_calls)} calls", flush=True)

    snap = page_snapshot(driver)
    all_calls = [simplify_call(e) for e in api_calls(get_log(driver))]
    # Deduplicate by (method, url, status)
    seen = set()
    deduped = []
    for c in all_calls:
        key = (c["method"], c["url"], c.get("status"))
        if key not in seen:
            seen.add(key)
            deduped.append(c)

    rec = sanitize_record({
        "path": route or driver.current_url.replace(BASE, ""),
        "final_url": driver.current_url,
        "title": snap.get("title"),
        "text": snap.get("text", "")[:4000],
        "headings": snap.get("headings", []),
        "storage": snap.get("storage", {}),
        "role": "student",
        "calls": deduped,
        "clicks": [{"step": step_name}],
        "crawled_at": datetime.now(timezone.utc).isoformat(),
    })
    out_file = PAGES / f"{slug(step_name)}.json"
    out_file.write_text(json.dumps(rec, ensure_ascii=False, indent=1))
    try:
        driver.save_screenshot(str(SHOTS / f"{slug(step_name)}.png"))
    except Exception:
        pass
    print(f"  Saved {out_file.name} with {len(deduped)} calls", flush=True)
    return deduped


def main():
    cookies = load_firefox_cookies()
    if os.environ.get("KEEP_PROFILE") != "1":
        shutil.rmtree(PROFILE_DIR, ignore_errors=True)
    driver = build_driver()

    try:
        driver.get(BASE + "/login")
        inject_cookies(driver, cookies)
        driver.get(BASE + "/")
        wait_stable(driver, 0, quiet=2.5, timeout=30, min_time=4.0)
        print("Logged in, root title:", driver.title)

        # 1. Profile Tabs (Personal, Education, Security)
        run_interactive_step(
            driver,
            "/?profile_tab=personal",
            "profile_interactive",
            [
                ("Tab Образование", lambda d: safe_click_by_text(d, ["Образование"])),
                ("Tab Безопасность", lambda d: safe_click_by_text(d, ["Безопасность"])),
                ("Tab Личные", lambda d: safe_click_by_text(d, ["Личные"])),
            ],
        )

        # 2. Homeworks Tabs (Active, Debts, Archive)
        run_interactive_step(
            driver,
            "/homeworks?homeworks_tab=active",
            "homeworks_interactive",
            [
                ("Tab Долги", lambda d: safe_click_by_text(d, ["Долги"])),
                ("Tab Архив", lambda d: safe_click_by_text(d, ["Архив"])),
                ("Tab Активные", lambda d: safe_click_by_text(d, ["Активные"])),
            ],
        )

        # 3. Goals Tabs and Modal
        def open_and_close_goal_modal(d):
            c = safe_click_by_text(d, ["Создать новую цель"])
            time.sleep(1.5)
            # Find and click cancel / close
            safe_click_by_text(d, ["Отмена", "Закрыть"])
            return c

        run_interactive_step(
            driver,
            "/goals?goal_source=student",
            "goals_interactive",
            [
                ("Tab От родителей", lambda d: safe_click_by_text(d, ["От родителей"])),
                ("Tab От ученика", lambda d: safe_click_by_text(d, ["От ученика"])),
                ("Tab От педагога", lambda d: safe_click_by_text(d, ["От педагога"])),
                ("Modal Создать новую цель", open_and_close_goal_modal),
            ],
        )

        # 4. Courses Modal
        def open_and_close_code_modal(d):
            c = safe_click_by_text(d, ["Ввести код"])
            time.sleep(1.5)
            safe_click_by_text(d, ["Отмена", "Закрыть"])
            return c

        run_interactive_step(
            driver,
            "/courses",
            "courses_interactive",
            [
                ("Modal Ввести код", open_and_close_code_modal),
            ],
        )

        # 5. FAQ Page Detail
        run_interactive_step(
            driver,
            "/faq/pages/1",
            "faq_page_1",
            [],
        )

        # 6. Schedule Month Navigation
        def click_next_prev_month(d):
            # Target calendar period navigation buttons specifically
            btns = d.find_elements(
                By.CSS_SELECTOR,
                "button[aria-label*='Предыдущ'], button[aria-label*='Следующ'], "
                "button[aria-label*='месяц'], button[aria-label*='недел'], "
                "button[aria-label*='след'], button[aria-label*='пред'], .fc-next-button, .fc-prev-button",
            )
            clicked = []
            for btn in btns[:4]:
                try:
                    if not btn.is_displayed():
                        continue
                    d.execute_script("arguments[0].click();", btn)
                    time.sleep(1.0)
                    clicked.append(btn.get_attribute("aria-label") or "arrow")
                except Exception:
                    pass
            return ",".join(clicked) or "none"

        run_interactive_step(
            driver,
            "/schedule",
            "schedule_interactive",
            [
                ("Month Navigation", click_next_prev_month),
            ],
        )

        # 7. Lesson Session 768 (Tabs: Задачи урока, Результаты, Посылки, Статистика, Обсуждение, ДЗ)
        run_interactive_step(
            driver,
            "/lesson-sessions/768",
            "lesson_session_768_interactive",
            [
                ("Tab Задачи урока", lambda d: safe_click_by_text(d, ["Задачи урока"])),
                ("Task 01", lambda d: safe_click_by_text(d, ["01 Задача"])),
                ("Task 02", lambda d: safe_click_by_text(d, ["02 Задача"])),
                ("Tab Результаты", lambda d: safe_click_by_text(d, ["Результаты"])),
                ("Tab Посылки", lambda d: safe_click_by_text(d, ["Посылки"])),
                ("Tab Статистика", lambda d: safe_click_by_text(d, ["Статистика"])),
                ("Tab Обсуждение", lambda d: safe_click_by_text(d, ["Обсуждение"])),
                ("Tab ДЗ", lambda d: safe_click_by_text(d, ["ДЗ"])),
                ("Tab Урок", lambda d: safe_click_by_text(d, ["Урок"])),
            ],
        )

        # 8. Notifications Popover -> Full Page (/notifications)
        def open_notifications(d):
            btns = d.find_elements(By.CSS_SELECTOR, "button[aria-label*='ведомлен'], button[aria-label*='notification'], header button")
            for b in btns:
                txt = (b.get_attribute("aria-label") or b.text or "").lower()
                has_badge = bool(b.find_elements(By.CSS_SELECTOR, ".MuiBadge-badge"))
                if "ведомлен" in txt or "notification" in txt or has_badge:
                    d.execute_script("arguments[0].click();", b)
                    time.sleep(1.0)
                    return "opened_bell"
            return "not_found"

        run_interactive_step(
            driver,
            "/",
            "notifications_interactive",
            [
                ("Open Notifications", open_notifications),
                ("Go to Notifications", lambda d: safe_click_by_text(d, ["Перейти в уведомления"])),
                ("Tab Непрочитанные", lambda d: safe_click_by_text(d, ["Непрочитанные"])),
                ("Tab Все", lambda d: safe_click_by_text(d, ["Все"])),
            ],
        )

        print("\nAll interactive steps complete! Updating CONTR.md...", flush=True)
        write_contr()
        print("CONTR.md successfully updated!", flush=True)

    finally:
        driver.quit()


if __name__ == "__main__":
    main()
