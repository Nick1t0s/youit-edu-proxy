"""Основные маршруты прокси-интерфейса в стиле Codeforces."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError

from app.config import ALLOWED_EXTENSIONS, ALLOWED_LANGUAGES, SESSION_COOKIE_NAME
from app.formatting import (
    format_dt_local,
    format_time_range,
    format_verdict,
    render_rich_content,
)
from app.models import PendingSubmission, ProxySession, SubmitSolutionInput
from app.page_refresh import handle_page_refresh_if_requested, is_refresh_request
from app.submission_polling import submission_is_pending, submission_verdict
from app.sync_service import (
    build_contest_view_data,
    refresh_contest_cache,
    refresh_contest_dynamic_data,
    refresh_page_catalog,
    refresh_problem_cache,
)
from app.upstream import UpstreamApiError, UpstreamAuthError, UpstreamError

logger = logging.getLogger(__name__)

router = APIRouter()


class _NotAuthenticated(Exception):
    """Внутреннее исключение для редиректа неавторизованного пользователя на /login."""

    def __init__(self, next_url: str) -> None:
        self.next_url = next_url


def _require_session(request: Request) -> ProxySession:
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if not sid:
        if is_refresh_request(request):
            raise HTTPException(
                status_code=401,
                detail="Unauthorized",
                headers={"Cache-Control": "private, no-store"},
            )
        raise _NotAuthenticated(str(request.url.path))
    sess = request.app.state.db.get_session(sid)
    if sess is None:
        if is_refresh_request(request):
            raise HTTPException(
                status_code=401,
                detail="Unauthorized",
                headers={"Cache-Control": "private, no-store"},
            )
        raise _NotAuthenticated(str(request.url.path))
    return sess


def _common_ctx(request: Request, session: ProxySession, active_nav: str) -> dict[str, Any]:
    db = request.app.state.db
    meta = db.get_user_cache_meta(session.user_id)
    user = session.user or {}
    full_name = " ".join(
        p for p in [user.get("first_name"), user.get("last_name")] if p
    ).strip() or user.get("username") or f"User #{session.user_id}"

    synced_at_fmt = format_dt_local(meta["synced_at"]) if meta and meta.get("synced_at") else "не синхронизирован"
    hw_debt_count = sum(
        1 for h in (meta or {}).get("homeworks", []) if h.get("status") in {"pending", "debt"}
    )
    return {
        "request": request,
        "session": session,
        "user": user,
        "user_handle": full_name,
        "active_nav": active_nav,
        "cache_meta": meta,
        "synced_at_fmt": synced_at_fmt,
        "hw_open_count": hw_debt_count,
        "flash_notice": request.query_params.get("notice", ""),
        "flash_error": request.query_params.get("error", ""),
        "format_dt": format_dt_local,
        "format_range": format_time_range,
        "format_verdict": format_verdict,
        "render_rich": render_rich_content,
        "languages": ALLOWED_LANGUAGES,
    }


def _render(
    request: Request,
    template: str,
    ctx: dict[str, Any],
    status_code: int = 200,
    *,
    auto_refresh: bool = False,
) -> HTMLResponse:
    if auto_refresh:
        ctx["cache_auto_refresh"] = True
    response = request.app.state.templates.TemplateResponse(request, template, ctx, status_code=status_code)
    if is_refresh_request(request):
        response.headers["Cache-Control"] = "private, no-store"
    return response


def _find_block_by_code(blocks: list[dict[str, Any]], code: str) -> dict[str, Any] | None:
    """Находит блок контеста по короткому коду (A, B, S1), problem_id или block_id."""
    for blk in blocks:
        if blk["code"].lower() == code.lower():
            return blk
    for blk in blocks:
        if blk["problem_id"] is not None and str(blk["problem_id"]) == code:
            return blk
        if str(blk["id"]) == code:
            return blk
    return None


async def _ensure_cache_populated(request: Request, session: ProxySession) -> None:
    db = request.app.state.db
    if not db.has_user_cache(session.user_id):
        sync_manager = request.app.state.sync_manager
        status = sync_manager.start(session)
        if status.task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(status.task), timeout=1.0)
            except asyncio.TimeoutError:
                pass


def _contest_summary_stats(db: Any, user_id: int, contest: dict[str, Any]) -> dict[str, Any]:
    view = build_contest_view_data(db, user_id, contest)
    blocks = view["blocks"]
    coding_blocks = [b for b in blocks if b["type"] == "task"]
    solved_coding = sum(1 for b in coding_blocks if b["is_solved"])
    hw_blocks = [b for b in blocks if b["is_homework"]]
    hw_solved = sum(1 for b in hw_blocks if b["is_solved"])
    return {
        "total_blocks": len(blocks),
        "total_tasks": len(coding_blocks),
        "solved_tasks": solved_coding,
        "hw_total": len(hw_blocks),
        "hw_solved": hw_solved,
    }


@router.get("/", response_class=HTMLResponse)
async def root_redirect(request: Request) -> RedirectResponse:
    """Перенаправляет с корня на список групп или страницу входа."""
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if sid and request.app.state.db.get_session(sid):
        return RedirectResponse(url="/groups", status_code=303)
    return RedirectResponse(url="/login", status_code=303)


def _safe_referer_path(request: Request, fallback: str) -> str:
    """Извлекает безопасный локальный путь из заголовка Referer или возвращает fallback."""
    referer = request.headers.get("referer") or fallback
    base_str = str(request.base_url)
    if referer.startswith(base_str):
        referer = "/" + referer[len(base_str) :]
    path = referer.split("?")[0]
    if path.startswith("/") and not path.startswith("//") and path != "/sync":
        return path
    return fallback


@router.get("/sync", response_class=HTMLResponse)
async def sync_progress_page(request: Request, next: str = "/groups") -> HTMLResponse:
    """Страница статуса фоновой синхронизации кеша."""
    session = _require_session(request)
    next_url = next if next.startswith("/") and not next.startswith("//") else "/groups"
    sync_manager = request.app.state.sync_manager
    status = sync_manager.get_status(session.user_id)
    if status is None:
        if request.app.state.db.has_user_cache(session.user_id):
            return RedirectResponse(url=next_url, status_code=303)  # type: ignore[return-value]
        status = sync_manager.start(session)

    if status.running and status.task is not None:
        try:
            await asyncio.wait_for(asyncio.shield(status.task), timeout=0.6)
        except asyncio.TimeoutError:
            pass

    if status.finished and not status.running:
        s = status.summary
        if s.get("mode") == "group":
            msg = (
                f"Группа «{s.get('group_name', '')}» обновлена: "
                f"контестов {s.get('contests_count', 0)}, задач {s.get('problems_count', 0)}."
            )
        else:
            msg = (
                f"Весь кеш обновлён: контестов {s.get('contests_count', 0)}, "
                f"задач {s.get('problems_count', 0)}, ДЗ {s.get('homeworks_count', 0)}."
            )
        sep = "&" if "?" in next_url else "?"
        return RedirectResponse(url=f"{next_url}{sep}notice={quote(msg)}", status_code=303)  # type: ignore[return-value]

    ctx = _common_ctx(request, session, "groups")
    ctx["sync_status"] = status
    ctx["next_url"] = next_url
    return _render(request, "sync.html", ctx)


@router.post("/cache/refresh")
async def refresh_all_cache(request: Request) -> RedirectResponse:
    """Запускает фоновое полное обновление всего локального кеша с youit-edu.ru."""
    session = _require_session(request)
    target_path = _safe_referer_path(request, "/groups")
    request.app.state.sync_manager.start(session)
    return RedirectResponse(url=f"/sync?next={quote(target_path)}", status_code=303)


@router.post("/groups/{track_type}/{track_id}/refresh")
async def refresh_group_cache_route(request: Request, track_type: str, track_id: int) -> RedirectResponse:
    """Запускает фоновое локальное обновление только выбранной группы."""
    session = _require_session(request)
    target_path = _safe_referer_path(request, f"/groups/{track_type}/{track_id}")
    request.app.state.sync_manager.start(session, track=(track_type, track_id))
    return RedirectResponse(url=f"/sync?next={quote(target_path)}", status_code=303)


@router.get("/groups", response_class=HTMLResponse)
async def groups_page(request: Request) -> HTMLResponse:
    """Список учебных групп и индивидуальных треков пользователя (в стиле CF Groups)."""
    session = _require_session(request)
    db = request.app.state.db
    upstream = request.app.state.upstream
    await handle_page_refresh_if_requested(
        request,
        session,
        "groups",
        lambda: refresh_page_catalog(db, upstream, session, "groups"),
    )
    await _ensure_cache_populated(request, session)
    ctx = _common_ctx(request, session, "groups")
    meta = ctx["cache_meta"] or {}
    tracks = meta.get("tracks") or []
    all_contests = db.list_contests(session.user_id)

    enriched_tracks: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int]] = set()

    for t in tracks:
        ttype = str(t.get("type") or "group")
        tid = int(t.get("id") or 0)
        seen_keys.add((ttype, tid))
        t_contests = [c for c in all_contests if c["track_type"] == ttype and c["track_id"] == tid]
        total_tasks = 0
        solved_tasks = 0
        for c in t_contests:
            st = _contest_summary_stats(db, session.user_id, c)
            total_tasks += st["total_tasks"]
            solved_tasks += st["solved_tasks"]
        teacher = t.get("teacher") or {}
        teacher_name = " ".join(
            p for p in [teacher.get("first_name"), teacher.get("last_name")] if p
        ).strip() or teacher.get("display_name") or "—"
        subjects = ", ".join(s.get("name", "") for s in (t.get("subjects") or []) if s.get("name")) or "—"
        enriched_tracks.append(
            {
                "type": ttype,
                "id": tid,
                "name": t.get("name") or f"Трек #{tid}",
                "teacher_name": teacher_name,
                "subjects": subjects,
                "status": t.get("track_status") or "active",
                "contests_count": len(t_contests),
                "total_tasks": total_tasks,
                "solved_tasks": solved_tasks,
            }
        )

    # Если есть контесты без трека в overview — добавим виртуальную группу
    for c in all_contests:
        key = (c["track_type"], c["track_id"])
        if c["track_id"] > 0 and key not in seen_keys:
            seen_keys.add(key)
            t_contests = [x for x in all_contests if (x["track_type"], x["track_id"]) == key]
            enriched_tracks.append(
                {
                    "type": c["track_type"] or "group",
                    "id": c["track_id"],
                    "name": c["track_name"] or f"Группа #{c['track_id']}",
                    "teacher_name": "—",
                    "subjects": "—",
                    "status": "active",
                    "contests_count": len(t_contests),
                    "total_tasks": sum(_contest_summary_stats(db, session.user_id, x)["total_tasks"] for x in t_contests),
                    "solved_tasks": sum(_contest_summary_stats(db, session.user_id, x)["solved_tasks"] for x in t_contests),
                }
            )

    ctx["tracks"] = enriched_tracks
    ctx["courses"] = meta.get("courses") or []
    ctx["recent_contests"] = all_contests[:5]
    return _render(request, "groups.html", ctx, auto_refresh=True)


@router.get("/groups/{track_type}/{track_id}", response_class=HTMLResponse)
async def group_contests_page(request: Request, track_type: str, track_id: int) -> HTMLResponse:
    """Список занятий (контестов) выбранной группы."""
    session = _require_session(request)
    db = request.app.state.db
    upstream = request.app.state.upstream
    await handle_page_refresh_if_requested(
        request,
        session,
        f"group:{track_type}:{track_id}",
        lambda: refresh_page_catalog(
            db, upstream, session, "contests", track=(track_type, track_id)
        ),
    )
    await _ensure_cache_populated(request, session)
    ctx = _common_ctx(request, session, "groups")
    meta = ctx["cache_meta"] or {}
    track = next(
        (t for t in (meta.get("tracks") or []) if str(t.get("type")) == track_type and int(t.get("id") or 0) == track_id),
        None,
    )
    contests = db.list_contests(session.user_id, track_type=track_type, track_id=track_id)
    contest_rows = [
        {"contest": c, "stats": _contest_summary_stats(db, session.user_id, c)}
        for c in contests
    ]
    ctx["track"] = track or {"type": track_type, "id": track_id, "name": f"Группа #{track_id}"}
    ctx["contest_rows"] = contest_rows
    ctx["all_tracks"] = meta.get("tracks") or []
    return _render(request, "contests.html", ctx, auto_refresh=True)


@router.get("/contests", response_class=HTMLResponse)
async def all_contests_page(request: Request, q: str = "") -> HTMLResponse:
    """Общий список всех занятий-контестов пользователя из кеша."""
    session = _require_session(request)
    db = request.app.state.db
    upstream = request.app.state.upstream
    await handle_page_refresh_if_requested(
        request,
        session,
        "contests",
        lambda: refresh_page_catalog(db, upstream, session, "contests"),
    )
    await _ensure_cache_populated(request, session)
    ctx = _common_ctx(request, session, "contests")
    contests = db.list_contests(session.user_id)
    if q.strip():
        needle = q.strip().lower()
        contests = [
            c
            for c in contests
            if needle in c["title"].lower() or needle in c["track_name"].lower()
        ]
    ctx["track"] = None
    ctx["search_query"] = q
    ctx["contest_rows"] = [
        {"contest": c, "stats": _contest_summary_stats(db, session.user_id, c)}
        for c in contests
    ]
    ctx["all_tracks"] = (ctx["cache_meta"] or {}).get("tracks") or []
    return _render(request, "contests.html", ctx, auto_refresh=True)


@router.get("/homeworks", response_class=HTMLResponse)
async def homeworks_page(request: Request, status: str = "all") -> HTMLResponse:
    """Список всех домашних заданий из кеша с прямыми ссылками на задачи-URL."""
    session = _require_session(request)
    db = request.app.state.db
    upstream = request.app.state.upstream
    await handle_page_refresh_if_requested(
        request,
        session,
        "homeworks",
        lambda: refresh_page_catalog(db, upstream, session, "homeworks"),
    )
    await _ensure_cache_populated(request, session)
    ctx = _common_ctx(request, session, "homeworks")
    meta = ctx["cache_meta"] or {}
    homeworks = meta.get("homeworks") or []

    # Собираем map (session_id, problem_id/block_id) -> (code, is_solved) для прямой ссылки /contest/{sid}/problem/{code}
    contests_by_sid = {c["session_id"]: c for c in db.list_contests(session.user_id)}
    code_by_key: dict[tuple[int, int], str] = {}
    solved_by_key: dict[tuple[int, int], bool] = {}
    for sid, c in contests_by_sid.items():
        view = build_contest_view_data(db, session.user_id, c)
        for blk in view["blocks"]:
            if blk["problem_id"] is not None:
                code_by_key[(sid, int(blk["problem_id"]))] = blk["code"]
                solved_by_key[(sid, int(blk["problem_id"]))] = blk["is_solved"]
            code_by_key[(sid, int(blk["id"]))] = blk["code"]
            solved_by_key[(sid, int(blk["id"]))] = blk["is_solved"]

    rows: list[dict[str, Any]] = []
    for hw in homeworks:
        sid = int(hw.get("sessionId") or 0)
        pid = hw.get("problemId")
        bid = hw.get("lessonBlockId")
        is_locally_solved = bool(
            (pid is not None and solved_by_key.get((sid, int(pid))))
            or (bid is not None and solved_by_key.get((sid, int(bid))))
        )
        hw_st = "completed" if is_locally_solved else (hw.get("status") or "pending")
        if status != "all" and hw_st != status:
            continue
        code = None
        if pid is not None:
            code = code_by_key.get((sid, int(pid)))
        if code is None and bid is not None:
            code = code_by_key.get((sid, int(bid)))
        if code is None:
            code = hw.get("shortname") or (str(pid) if pid else str(bid or 1))
        rows.append(
            {
                **hw,
                "status": hw_st,
                "problem_url": f"/contest/{sid}/problem/{code}" if sid > 0 else "#",
                "contest_url": f"/contest/{sid}" if sid > 0 else "#",
            }
        )

    ctx["status_filter"] = status
    ctx["homeworks"] = rows
    ctx["hw_stats"] = meta.get("homeworks_stats") or {}
    return _render(request, "homeworks.html", ctx, auto_refresh=True)


@router.get("/schedule", response_class=HTMLResponse)
async def schedule_page(request: Request) -> HTMLResponse:
    """Расписание занятий из локального кеша."""
    session = _require_session(request)
    db = request.app.state.db
    upstream = request.app.state.upstream
    await handle_page_refresh_if_requested(
        request,
        session,
        "schedule",
        lambda: refresh_page_catalog(db, upstream, session, "schedule"),
    )
    await _ensure_cache_populated(request, session)
    ctx = _common_ctx(request, session, "schedule")
    meta = ctx["cache_meta"] or {}
    days = sorted(
        meta.get("calendar") or [],
        key=lambda d: d.get("date") or "",
        reverse=True,
    )
    ctx["calendar_days"] = days
    return _render(request, "schedule.html", ctx, auto_refresh=True)


@router.get("/contest/{session_id}", response_class=HTMLResponse)
async def contest_problems_page(request: Request, session_id: int, filter: str = "all") -> HTMLResponse:
    """Меню выбора задач занятия (в стиле Codeforces Contest Problems)."""
    session = _require_session(request)
    db = request.app.state.db
    upstream = request.app.state.upstream
    await handle_page_refresh_if_requested(
        request,
        session,
        f"contest:{session_id}",
        lambda: refresh_contest_dynamic_data(
            db, upstream, session, session_id, strict=True
        ),
    )
    await _ensure_cache_populated(request, session)
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return _render(
            request,
            "error.html",
            {**_common_ctx(request, session, "contests"), "error_title": "Занятие не найдено", "error_message": f"Занятие #{session_id} отсутствует в кеше. Попробуйте нажать «Обновить кеш»."},
            status_code=404,
        )
    view = build_contest_view_data(db, session.user_id, contest)
    blocks = view["blocks"]
    if filter == "homework":
        filtered = [b for b in blocks if b["is_homework"]]
    elif filter == "lesson":
        filtered = [b for b in blocks if not b["is_homework"]]
    else:
        filtered = blocks

    ctx = _common_ctx(request, session, "contests")
    ctx.update(
        {
            "contest": contest,
            "view": view,
            "blocks": filtered,
            "all_blocks": blocks,
            "contest_tab": "problems",
            "block_filter": filter,
            "hw_count": sum(1 for b in blocks if b["is_homework"]),
            "lesson_count": sum(1 for b in blocks if not b["is_homework"]),
        }
    )
    return _render(request, "contest_problems.html", ctx, auto_refresh=True)


@router.post("/contest/{session_id}/refresh")
async def contest_refresh_cache_route(request: Request, session_id: int) -> RedirectResponse:
    """Локально обновляет весь кеш выбранного контеста (задачи, примеры, медиа, посылки и результаты)."""
    session = _require_session(request)
    target = _safe_referer_path(request, f"/contest/{session_id}")
    try:
        res = await refresh_contest_cache(
            request.app.state.db, request.app.state.upstream, session, session_id
        )
        msg = f"Кеш контеста обновлён (задач: {res.get('problems_count', 0)})."
        return RedirectResponse(url=f"{target}?notice={quote(msg)}", status_code=303)
    except UpstreamAuthError:
        raise _NotAuthenticated(target)
    except UpstreamError as exc:
        return RedirectResponse(url=f"{target}?error={quote(str(exc))}", status_code=303)


@router.post("/contest/{session_id}/refresh-dynamic")
async def contest_refresh_dynamic(request: Request, session_id: int) -> RedirectResponse:
    """Обновляет только посылки, результаты и статистику контеста."""
    session = _require_session(request)
    target = _safe_referer_path(request, f"/contest/{session_id}")
    try:
        await refresh_contest_dynamic_data(request.app.state.db, request.app.state.upstream, session, session_id)
        return RedirectResponse(url=f"{target}?notice={quote('Посылки и результаты обновлены')}", status_code=303)
    except UpstreamAuthError:
        raise _NotAuthenticated(target)
    except UpstreamError as exc:
        return RedirectResponse(url=f"{target}?error={quote(str(exc))}", status_code=303)


@router.get("/contest/{session_id}/problem/{code}", response_class=HTMLResponse)
async def problem_page(request: Request, session_id: int, code: str) -> HTMLResponse:
    """Страница конкретной задачи/слайда (1 задача = 1 URL, чтение строго из кеша)."""
    session = _require_session(request)
    await _ensure_cache_populated(request, session)
    db = request.app.state.db
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return _render(
            request,
            "error.html",
            {**_common_ctx(request, session, "contests"), "error_title": "Занятие не найдено", "error_message": f"Занятие #{session_id} отсутствует в кеше."},
            status_code=404,
        )
    view = build_contest_view_data(db, session.user_id, contest)
    blocks = view["blocks"]
    blk = _find_block_by_code(blocks, code)
    if blk is None:
        return _render(
            request,
            "error.html",
            {**_common_ctx(request, session, "contests"), "error_title": "Задача не найдена", "error_message": f"Задача {code} в занятии #{session_id} не найдена."},
            status_code=404,
        )

    # Канонический URL 1 задача = 1 URL
    if blk["code"] != code:
        return RedirectResponse(url=f"/contest/{session_id}/problem/{blk['code']}", status_code=302)  # type: ignore[return-value]

    target_code = blk["code"]
    target_id = blk["id"]

    if is_refresh_request(request):
        async def _refresh_problem_target() -> None:
            if blk["problem_id"] is not None:
                await refresh_problem_cache(
                    db, request.app.state.upstream, session, session_id, target_code, strict=True
                )
            elif blk["type"] == "test":
                await refresh_contest_dynamic_data(
                    db, request.app.state.upstream, session, session_id, strict=True
                )
                qs = None
                if blk["block"].get("status") != "completed" and (blk["block"].get("test_total_questions") or 0) > 0:
                    attempts = await request.app.state.upstream.get_my_test_attempts(
                        session,
                        view["lesson_id"],
                        blk["id"],
                        params=_lesson_query_params(view),
                    )
                    ordered_attempts = sorted(attempts or [], key=lambda a: int(a.get("id") or 0), reverse=True)
                    target_attempt = next((a for a in ordered_attempts if not a.get("completed_at")), None) or (
                        ordered_attempts[0] if ordered_attempts else None
                    )
                    if target_attempt:
                        qs = await request.app.state.upstream.get_test_state(
                            session,
                            view["lesson_id"],
                            int(target_attempt["id"]),
                            blk["id"],
                            params=_lesson_query_params(view),
                        )
                db.save_quiz_state(session.user_id, session_id, blk["id"], qs)
            elif blk["type"] == "theory":
                await refresh_contest_dynamic_data(
                    db, request.app.state.upstream, session, session_id, strict=True
                )

        await handle_page_refresh_if_requested(
            request, session, f"problem:{session_id}:{target_code}", _refresh_problem_target
        )
        contest = db.get_contest(session.user_id, session_id) or contest
        view = build_contest_view_data(db, session.user_id, contest)
        blocks = view["blocks"]
        blk = _find_block_by_code(blocks, target_code) or next(
            (b for b in blocks if str(b["id"]) == str(target_id)), None
        )
        if blk is None:
            return _render(
                request,
                "error.html",
                {
                    **_common_ctx(request, session, "contests"),
                    "contest": contest,
                    "view": view,
                    "all_blocks": blocks,
                    "error_title": "Блок не найден",
                    "error_message": f"Блок {target_code} в занятии #{session_id} не найден.",
                },
                status_code=404,
            )

    idx = blocks.index(blk)
    prev_block = blocks[idx - 1] if idx > 0 else None
    next_block = blocks[idx + 1] if idx + 1 < len(blocks) else None

    ctx = _common_ctx(request, session, "contests")
    ctx.update(
        {
            "contest": contest,
            "view": view,
            "blk": blk,
            "all_blocks": blocks,
            "prev_block": prev_block,
            "next_block": next_block,
            "contest_tab": "problems",
        }
    )

    btype = blk["type"]
    if btype == "theory":
        return _render(request, "theory.html", ctx, auto_refresh=True)

    if btype == "test":
        quiz_state = db.get_quiz_state(session.user_id, session_id, blk["id"])
        quiz_error = ""
        ctx["quiz_state"] = quiz_state
        ctx["quiz_error"] = quiz_error
        return _render(request, "quiz.html", ctx, auto_refresh=True)

    # task / manual_task / notebook
    prob = blk.get("problem") or {}
    header = prob.get("taskHeaderData") or {}
    pid = blk["problem_id"]
    my_subs_payload = (
        db.get_problem_submissions(session.user_id, view["lesson_id"], int(pid))
        if pid is not None
        else None
    )
    my_subs = list((my_subs_payload or {}).get("items") or [])
    submitted_id = request.query_params.get("submitted", "")
    polling_submissions: set[str] = set()
    if blk["contest_id"]:
        contest_id = int(blk["contest_id"])
        known_ids = {str(sub.get("id")) for sub in my_subs}
        if submitted_id and submitted_id not in known_ids:
            tracked = db.get_submission_detail(session.user_id, contest_id, submitted_id)
            if tracked is not None and (tracked[0].get("task") or {}).get("id") == pid:
                my_subs.insert(0, tracked[0])
        for index, sub in enumerate(my_subs):
            sub_id = str(sub.get("id") or "")
            if not sub_id or not submission_is_pending(sub):
                continue
            tracked_submission = PendingSubmission(session.user_id, session_id, contest_id, sub_id)
            latest = db.get_submission_detail(*tracked_submission.key)
            if latest is not None:
                sub = {**sub, **latest[0]}
                my_subs[index] = sub
            if submission_is_pending(sub):
                request.app.state.submission_poller.track(tracked_submission, sub)
                polling_submissions.add(sub_id)
    selected_lang = request.cookies.get("youit_proxy_lang") or "cpp"
    if selected_lang not in {"cpp", "python3"}:
        selected_lang = "cpp"

    ctx.update(
        {
            "prob": prob,
            "header": header,
            "examples": prob.get("examples") or [],
            "note": prob.get("note"),
            "files": [
                f
                for f in (prob.get("files") or [])
                if f.get("url") == f"problem-editor/publications/{pid}/attachments/{f.get('id')}"
            ],
            "my_subs": my_subs,
            "submitted_id": submitted_id,
            "polling_submissions": polling_submissions,
            "submission_verdict": submission_verdict,
            "selected_lang": selected_lang,
            "downloads_disabled": bool(
                (view["lesson"].get("downloads_disabled"))
                or (view["lesson"].get("lesson_downloads_disabled"))
            ),
        }
    )
    return _render(request, "problem.html", ctx, auto_refresh=True)


def _lesson_query_params(view: dict[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if view.get("scope"):
        params["scope"] = view["scope"]
    if view.get("lesson_assignment_id"):
        params["lesson_assignment_id"] = view["lesson_assignment_id"]
    sess_obj = (view.get("session_ctx") or {}).get("session") or {}
    if sess_obj.get("id"):
        params["session_id"] = sess_obj["id"]
    return params


@router.post("/contest/{session_id}/problem/{code}/submit")
async def submit_problem_solution(
    request: Request,
    session_id: int,
    code: str,
    langid: str = Form("cpp"),
    code_text: str = Form(""),
    solution_file: UploadFile | None = File(None),
) -> RedirectResponse:
    """Отправляет решение задачи (из файла или вставленного внизу текста) на youit-edu.ru."""
    session = _require_session(request)
    db = request.app.state.db
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return RedirectResponse(url="/contests?error=" + quote("Занятие не найдено"), status_code=303)

    view = build_contest_view_data(db, session.user_id, contest)
    blk = _find_block_by_code(view["blocks"], code)
    if blk is None or blk["problem_id"] is None:
        return RedirectResponse(url=f"/contest/{session_id}?error=" + quote("Задача не найдена"), status_code=303)

    target_url = f"/contest/{session_id}/problem/{blk['code']}"
    try:
        form_data = SubmitSolutionInput(langid=langid, code_text=code_text)  # type: ignore[arg-type]
    except ValidationError as exc:
        return RedirectResponse(url=f"{target_url}?error={quote(str(exc))}", status_code=303)

    prob = blk.get("problem") or {}
    header = prob.get("taskHeaderData") or {}
    contest_id = header.get("contestId")
    short_title = header.get("shortTitle") or blk["short_title"]
    if not contest_id:
        return RedirectResponse(url=f"{target_url}?error={quote('У задачи отсутствует contestId')}", status_code=303)

    file_bytes = b""
    filename = ""
    chosen_lang = form_data.langid

    if solution_file and solution_file.filename:
        ext = Path(solution_file.filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            return RedirectResponse(
                url=f"{target_url}?error={quote('Неподдерживаемый формат файла решения')}",
                status_code=303,
            )
        file_bytes = await solution_file.read()
        if file_bytes:
            filename = Path(solution_file.filename).name
            if ext == ".py":
                chosen_lang = "python3"
            elif ext in {".cpp", ".cc", ".cxx", ".hpp", ".h"}:
                chosen_lang = "cpp"

    if not file_bytes:
        if not form_data.code_text.strip():
            return RedirectResponse(
                url=f"{target_url}?error={quote('Выберите файл или вставьте исходный код в поле ниже')}",
                status_code=303,
            )
        ext = "py" if chosen_lang == "python3" else "cpp"
        filename = f"solution.{ext}"
        file_bytes = form_data.code_text.encode("utf-8")

    try:
        submit_resp = await request.app.state.upstream.submit_contest(
            session,
            int(contest_id),
            problem_shortname=str(short_title),
            langid=chosen_lang,
            filename=filename,
            content_bytes=file_bytes,
            lesson_id=view["lesson_id"] or None,
            lesson_assignment_id=view.get("lesson_assignment_id"),
            scope=view.get("scope") or None,
        )
        sub_id = str(submit_resp.get("id") or "")
        if sub_id:
            problem_id = int(blk["problem_id"])
            summary = {
                "id": sub_id,
                "when": datetime.now(timezone.utc).isoformat(),
                "language": dict(ALLOWED_LANGUAGES).get(chosen_lang, chosen_lang),
                "status": {"type": "pending"},
                "verdict": {"code": "pending"},
                "result": "pending",
                "task": {"id": problem_id, "shortName": str(short_title), "name": blk["title"]},
            }
            request.app.state.submission_poller.track(
                PendingSubmission(session.user_id, session_id, int(contest_id), sub_id), summary
            )
            history = db.get_problem_submissions(session.user_id, view["lesson_id"], problem_id) or {}
            items = list(history.get("items") or [])
            if not any(str(item.get("id")) == sub_id for item in items):
                items.insert(0, summary)
                db.upsert_problem_submissions(
                    session.user_id, view["lesson_id"], problem_id, {**history, "items": items}
                )
    except UpstreamAuthError:
        raise _NotAuthenticated(target_url)
    except UpstreamError as exc:
        return RedirectResponse(url=f"{target_url}?error={quote(str(exc))}", status_code=303)

    response = RedirectResponse(
        url=f"{target_url}?submitted={quote(sub_id)}&notice={quote('Решение отправлено на проверку')}",
        status_code=303,
    )
    response.set_cookie("youit_proxy_lang", chosen_lang, max_age=60 * 60 * 24 * 180, path="/", samesite="lax")
    return response


@router.post("/contest/{session_id}/problem/{code}/refresh")
async def refresh_problem_cache_route(request: Request, session_id: int, code: str) -> RedirectResponse:
    """Локально обновляет кеш одной задачи (условие, примеры, медиа и личные посылки)."""
    session = _require_session(request)
    target = f"/contest/{session_id}/problem/{code}"
    try:
        updated = await refresh_problem_cache(
            request.app.state.db, request.app.state.upstream, session, session_id, code
        )
        if updated is None:
            return RedirectResponse(url=f"/contest/{session_id}", status_code=303)
        final_target = f"/contest/{session_id}/problem/{updated['code']}"
        return RedirectResponse(
            url=f"{final_target}?notice={quote('Задача ' + updated['code'] + ' обновлена в кеше')}",
            status_code=303,
        )
    except UpstreamAuthError:
        raise _NotAuthenticated(target)
    except UpstreamError as exc:
        return RedirectResponse(url=f"{target}?error={quote(str(exc))}", status_code=303)


@router.post("/contest/{session_id}/problem/{code}/refresh-subs")
async def refresh_problem_subs(request: Request, session_id: int, code: str) -> RedirectResponse:
    """Точечно обновляет посылки для выбранной задачи."""
    session = _require_session(request)
    db = request.app.state.db
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return RedirectResponse(url="/contests", status_code=303)
    view = build_contest_view_data(db, session.user_id, contest)
    blk = _find_block_by_code(view["blocks"], code)
    if blk is None:
        return RedirectResponse(url=f"/contest/{session_id}", status_code=303)
    try:
        await refresh_contest_dynamic_data(
            db,
            request.app.state.upstream,
            session,
            session_id,
            problem_id=blk["problem_id"],
        )
        return RedirectResponse(
            url=f"/contest/{session_id}/problem/{blk['code']}?notice={quote('Посылки обновлены')}",
            status_code=303,
        )
    except UpstreamAuthError:
        raise _NotAuthenticated(f"/contest/{session_id}/problem/{blk['code']}")
    except UpstreamError as exc:
        return RedirectResponse(
            url=f"/contest/{session_id}/problem/{blk['code']}?error={quote(str(exc))}",
            status_code=303,
        )


@router.post("/contest/{session_id}/problem/{code}/mark-viewed")
async def mark_theory_viewed(request: Request, session_id: int, code: str) -> RedirectResponse:
    """Отмечает теоретический слайд просмотренным на youit-edu.ru."""
    session = _require_session(request)
    db = request.app.state.db
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return RedirectResponse(url="/contests", status_code=303)
    view = build_contest_view_data(db, session.user_id, contest)
    blk = _find_block_by_code(view["blocks"], code)
    if blk is None:
        return RedirectResponse(url=f"/contest/{session_id}", status_code=303)
    target = f"/contest/{session_id}/problem/{blk['code']}"
    try:
        await request.app.state.upstream.mark_theory_viewed(
            session, view["lesson_id"], blk["id"], params=_lesson_query_params(view)
        )
        await refresh_contest_dynamic_data(db, request.app.state.upstream, session, session_id)
        return RedirectResponse(url=f"{target}?notice={quote('Теория отмечена изученной')}", status_code=303)
    except UpstreamAuthError:
        raise _NotAuthenticated(target)
    except UpstreamError as exc:
        return RedirectResponse(url=f"{target}?error={quote(str(exc))}", status_code=303)


@router.post("/contest/{session_id}/problem/{code}/test/start")
async def quiz_start(request: Request, session_id: int, code: str) -> RedirectResponse:
    """Запускает попытку прохождения слайда-теста."""
    session = _require_session(request)
    db = request.app.state.db
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return RedirectResponse(url="/contests", status_code=303)
    view = build_contest_view_data(db, session.user_id, contest)
    blk = _find_block_by_code(view["blocks"], code)
    if blk is None:
        return RedirectResponse(url=f"/contest/{session_id}", status_code=303)
    target = f"/contest/{session_id}/problem/{blk['code']}"
    try:
        start_res = await request.app.state.upstream.start_test(
            session, view["lesson_id"], blk["id"], params=_lesson_query_params(view)
        )
        attempt_id = int((start_res or {}).get("attempt_id") or 0)
        if attempt_id:
            try:
                qs = await request.app.state.upstream.get_test_state(
                    session, view["lesson_id"], attempt_id, blk["id"], params=_lesson_query_params(view)
                )
                db.save_quiz_state(session.user_id, session_id, blk["id"], qs)
            except Exception:
                logger.warning("Не удалось предзагрузить состояние теста после start", exc_info=True)
        return RedirectResponse(url=target, status_code=303)
    except UpstreamAuthError:
        raise _NotAuthenticated(target)
    except UpstreamError as exc:
        return RedirectResponse(url=f"{target}?error={quote(str(exc))}", status_code=303)


@router.post("/contest/{session_id}/problem/{code}/test/answer")
async def quiz_answer(request: Request, session_id: int, code: str) -> RedirectResponse:
    """Отправляет ответ на текущий вопрос слайда-теста."""
    session = _require_session(request)
    db = request.app.state.db
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return RedirectResponse(url="/contests", status_code=303)
    view = build_contest_view_data(db, session.user_id, contest)
    blk = _find_block_by_code(view["blocks"], code)
    if blk is None:
        return RedirectResponse(url=f"/contest/{session_id}", status_code=303)
    target = f"/contest/{session_id}/problem/{blk['code']}"
    form = await request.form()
    attempt_id = int(str(form.get("attempt_id") or 0))
    question_id = int(str(form.get("question_id") or 0))
    qtype = str(form.get("question_type") or "single")
    selected_ids = [int(v) for v in form.getlist("selected_option_ids") if str(v).isdigit()]
    text_answer = str(form.get("text_answer") or "").strip() or None

    pairs: list[dict[str, str]] = []
    if qtype == "association":
        left_items = form.getlist("left_text")
        right_choices = form.getlist("right_text")
        for lt, rt in zip(left_items, right_choices):
            pairs.append({"left_text": str(lt), "right_text": str(rt)})

    blank_answers = [str(v) for v in form.getlist("blank_answers")] if qtype == "fill_blanks" else []
    payload = {
        "question_id": question_id,
        "selected_option_ids": selected_ids,
        "text_answer": text_answer,
        "pairs": pairs,
        "blank_answers": blank_answers,
    }
    try:
        res = await request.app.state.upstream.submit_test_answer(
            session,
            view["lesson_id"],
            attempt_id,
            blk["id"],
            payload,
            params=_lesson_query_params(view),
        )
        try:
            if res.get("current_question") is None:
                db.save_quiz_state(session.user_id, session_id, blk["id"], res)
                await refresh_contest_dynamic_data(
                    db, request.app.state.upstream, session, session_id, strict=False
                )
            else:
                qs = await request.app.state.upstream.get_test_state(
                    session,
                    view["lesson_id"],
                    attempt_id,
                    blk["id"],
                    params=_lesson_query_params(view),
                )
                db.save_quiz_state(session.user_id, session_id, blk["id"], qs or res)
        except Exception:
            logger.warning("Не удалось обновить кэш теста после answer", exc_info=True)
            db.save_quiz_state(session.user_id, session_id, blk["id"], res)
        return RedirectResponse(url=target, status_code=303)
    except UpstreamAuthError:
        raise _NotAuthenticated(target)
    except UpstreamError as exc:
        return RedirectResponse(url=f"{target}?error={quote(str(exc))}", status_code=303)


@router.get("/contest/{session_id}/status", response_class=HTMLResponse)
async def contest_status_page(
    request: Request,
    session_id: int,
    only_my: int = 0,
    problem: str = "",
) -> HTMLResponse:
    """Страница всех посылок по занятию (CF Status)."""
    session = _require_session(request)
    db = request.app.state.db
    upstream = request.app.state.upstream
    await handle_page_refresh_if_requested(
        request,
        session,
        f"contest_status:{session_id}",
        lambda: refresh_contest_dynamic_data(db, upstream, session, session_id, strict=True),
    )
    await _ensure_cache_populated(request, session)
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return _render(
            request,
            "error.html",
            {**_common_ctx(request, session, "contests"), "error_title": "Занятие не найдено", "error_message": "Занятие отсутствует в кеше."},
            status_code=404,
        )
    view = build_contest_view_data(db, session.user_id, contest)
    subs_payload = contest.get("submissions") or {}
    items = subs_payload.get("items") or []

    code_by_problem = {b["problem_id"]: b["code"] for b in view["blocks"] if b["problem_id"] is not None}
    filtered: list[dict[str, Any]] = []
    for item in items:
        student_id = (item.get("student") or {}).get("id") or item.get("teamId")
        if only_my and str(student_id) != str(session.user_id):
            continue
        pid = item.get("problem_id") or (item.get("task") or {}).get("id")
        pcode = code_by_problem.get(int(pid)) if pid is not None else (item.get("task") or {}).get("shortName")
        if problem and (pcode or "").lower() != problem.lower():
            continue
        filtered.append({**item, "problem_code": pcode or "", "problem_id": pid})

    ctx = _common_ctx(request, session, "contests")
    ctx.update(
        {
            "contest": contest,
            "view": view,
            "all_blocks": view["blocks"],
            "contest_tab": "status",
            "submissions": filtered,
            "only_my": bool(only_my),
            "problem_filter": problem,
        }
    )
    return _render(request, "contest_status.html", ctx, auto_refresh=True)


@router.get("/contest/{session_id}/standings", response_class=HTMLResponse)
async def contest_standings_page(request: Request, session_id: int) -> HTMLResponse:
    """Таблица результатов занятия (CF Standings)."""
    session = _require_session(request)
    db = request.app.state.db
    upstream = request.app.state.upstream
    await handle_page_refresh_if_requested(
        request,
        session,
        f"contest_standings:{session_id}",
        lambda: refresh_contest_dynamic_data(db, upstream, session, session_id, strict=True),
    )
    await _ensure_cache_populated(request, session)
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return _render(
            request,
            "error.html",
            {**_common_ctx(request, session, "contests"), "error_title": "Занятие не найдено", "error_message": "Занятие отсутствует в кеше."},
            status_code=404,
        )
    view = build_contest_view_data(db, session.user_id, contest)
    results = contest.get("results") or {}
    students = sorted(
        results.get("students") or [],
        key=lambda s: (-int(s.get("solvedTasks") or 0), int(s.get("penalty") or 0)),
    )
    code_by_block = {b["id"]: b["code"] for b in view["blocks"]}
    tasks_list = results.get("tasksList") or []
    for t in tasks_list:
        t["proxy_code"] = code_by_block.get(t.get("blockId"), t.get("taskId") or "")

    ctx = _common_ctx(request, session, "contests")
    ctx.update(
        {
            "contest": contest,
            "view": view,
            "all_blocks": view["blocks"],
            "contest_tab": "standings",
            "tasks_list": tasks_list,
            "students": students,
        }
    )
    return _render(request, "contest_standings.html", ctx, auto_refresh=True)


@router.get("/contest/{session_id}/statistics", response_class=HTMLResponse)
async def contest_statistics_page(request: Request, session_id: int) -> HTMLResponse:
    """Сводная статистика решения задач по занятию."""
    session = _require_session(request)
    db = request.app.state.db
    upstream = request.app.state.upstream
    await handle_page_refresh_if_requested(
        request,
        session,
        f"contest_statistics:{session_id}",
        lambda: refresh_contest_dynamic_data(db, upstream, session, session_id, strict=True),
    )
    await _ensure_cache_populated(request, session)
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return _render(
            request,
            "error.html",
            {**_common_ctx(request, session, "contests"), "error_title": "Занятие не найдено", "error_message": "Занятие отсутствует в кеше."},
            status_code=404,
        )
    view = build_contest_view_data(db, session.user_id, contest)
    stats = contest.get("statistics") or {}
    code_by_block = {b["id"]: b["code"] for b in view["blocks"]}
    for t in stats.get("tasks") or []:
        t["proxy_code"] = code_by_block.get(t.get("block_id"), t.get("problem_shortname") or "")

    ctx = _common_ctx(request, session, "contests")
    ctx.update(
        {
            "contest": contest,
            "view": view,
            "all_blocks": view["blocks"],
            "contest_tab": "statistics",
            "stats": stats,
        }
    )
    return _render(request, "contest_statistics.html", ctx, auto_refresh=True)


def _find_contest_id_for_submission(
    db: Any,
    user_id: int,
    contest_data: dict[str, Any],
    submission_id: str,
) -> int | None:
    view = build_contest_view_data(db, user_id, contest_data)
    for item in (contest_data.get("submissions") or {}).get("items") or []:
        if str(item.get("id")) == str(submission_id) and item.get("contest_id"):
            return int(item["contest_id"])
    for b in view["blocks"]:
        if b["problem_id"] is not None:
            psubs = db.get_problem_submissions(user_id, view["lesson_id"], int(b["problem_id"])) or {}
            for item in psubs.get("items") or []:
                if str(item.get("id")) == str(submission_id):
                    if b.get("contest_id"):
                        return int(b["contest_id"])
    for b in view["blocks"]:
        if b.get("contest_id"):
            return int(b["contest_id"])
    return None


@router.get("/contest/{session_id}/submission/{submission_id}", response_class=HTMLResponse)
async def submission_detail_page(
    request: Request,
    session_id: int,
    submission_id: str,
    contest_id: int | None = None,
) -> HTMLResponse:
    """Детальный просмотр исходного кода и протокола тестирования посылки."""
    session = _require_session(request)
    await _ensure_cache_populated(request, session)
    db = request.app.state.db
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return _render(
            request,
            "error.html",
            {**_common_ctx(request, session, "contests"), "error_title": "Занятие не найдено", "error_message": "Занятие отсутствует в кеше."},
            status_code=404,
        )
    view = build_contest_view_data(db, session.user_id, contest)
    cid = contest_id or _find_contest_id_for_submission(db, session.user_id, contest, submission_id)
    if not cid:
        return _render(
            request,
            "error.html",
            {**_common_ctx(request, session, "contests"), "error_title": "Посылка не найдена", "error_message": "Не удалось определить contestId для этой посылки."},
            status_code=404,
        )

    cached = db.get_submission_detail(session.user_id, cid, submission_id)
    summary: dict[str, Any] = {}
    details: dict[str, Any] = {}
    fetch_error = ""
    tracked = PendingSubmission(session.user_id, session_id, cid, submission_id)

    if cached is None:
        try:
            summary = await request.app.state.upstream.get_submission(session, cid, submission_id)
            if summary and not submission_is_pending(summary):
                details = await request.app.state.upstream.get_submission_details(session, cid, submission_id)
                db.upsert_submission_detail(*tracked.key, summary, details)
        except UpstreamAuthError:
            raise _NotAuthenticated(f"/contest/{session_id}/submission/{submission_id}")
        except UpstreamError as exc:
            fetch_error = str(exc)
    else:
        summary, details = cached
    is_pending = bool(summary) and submission_is_pending(summary)
    if is_pending:
        request.app.state.submission_poller.track(tracked, summary)

    task_id = (summary.get("task") or {}).get("id")
    problem_code = next(
        (b["code"] for b in view["blocks"] if b["problem_id"] == task_id),
        (summary.get("task") or {}).get("shortName") or "",
    )
    verdict_code = (details.get("submission") or {}).get("result") or submission_verdict(summary)
    if is_pending and verdict_code is None:
        verdict_code = "pending"

    ctx = _common_ctx(request, session, "contests")
    ctx.update(
        {
            "contest": contest,
            "view": view,
            "all_blocks": view["blocks"],
            "contest_tab": "status",
            "submission_id": submission_id,
            "contest_id": cid,
            "summary": summary,
            "details": details,
            "verdict_code": verdict_code,
            "problem_code": problem_code,
            "is_pending": is_pending,
            "fetch_error": fetch_error,
        }
    )
    return _render(request, "submission_detail.html", ctx)


@router.get("/contest/{session_id}/submission/{submission_id}/status.json")
async def submission_status_json(
    request: Request,
    session_id: int,
    submission_id: str,
    contest_id: int | None = None,
) -> JSONResponse:
    """Возвращает сохранённый статус посылки для обновления страницы."""
    session = _require_session(request)
    db = request.app.state.db
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return JSONResponse({"error": "contest not found"}, status_code=404)
    cid = contest_id or _find_contest_id_for_submission(db, session.user_id, contest, submission_id)
    if not cid:
        return JSONResponse({"error": "contest_id not found"}, status_code=404)

    cached = db.get_submission_detail(session.user_id, cid, submission_id)
    headers = {"Cache-Control": "private, no-store"}
    if cached is None:
        return JSONResponse({"error": "submission not cached"}, status_code=404, headers=headers)
    summary, details = cached
    is_pending = submission_is_pending(summary)
    verdict_code = submission_verdict(summary)
    if is_pending and verdict_code is None:
        verdict_code = "pending"
    if not is_pending:
        verdict_code = (details.get("submission") or {}).get("result") or verdict_code
    label, css_class = format_verdict(verdict_code)
    return JSONResponse(
        {
            "pending": is_pending,
            "verdict_code": verdict_code,
            "verdict_label": label,
            "verdict_class": css_class,
            "tests_passed": summary.get("testsPassed"),
            "tests_total": summary.get("testsTotal"),
            "time": summary.get("time"),
        },
        headers=headers,
    )


async def _upstream_raw_safe(
    request: Request,
    session: ProxySession,
    path: str,
    *,
    timeout: float | None = None,
) -> Any:
    """Выполняет raw-запрос к upstream и превращает неавторизационные сбои сети в 502."""
    try:
        if timeout is None:
            return await request.app.state.upstream.request_raw(session, "GET", path)
        return await request.app.state.upstream.request_raw(session, "GET", path, timeout=timeout)
    except UpstreamAuthError:
        raise
    except UpstreamError:
        return None


# ------------------------------------------------------------------ Медиа и файлы
@router.get("/media/{kind}/{owner_id}/{media_id}")
async def proxy_media(request: Request, kind: str, owner_id: int, media_id: str) -> Response:
    """Отдаёт встроенные изображения из кеша (или подгружает и кеширует при отсутствии)."""
    session = _require_session(request)
    if kind not in {"lesson", "problem"}:
        return Response(status_code=404)
    db = request.app.state.db
    cache_key = f"{kind}:{owner_id}:{media_id}"
    cached = db.get_media(cache_key)
    if cached is not None:
        ctype, data = cached
        return Response(content=data, media_type=ctype)

    path = (
        f"/api/lessons/{owner_id}/inline-media/{media_id}"
        if kind == "lesson"
        else f"/api/problems/{owner_id}/statement-media/{media_id}"
    )
    resp = await _upstream_raw_safe(request, session, path)
    if resp is None:
        return Response(status_code=502)
    if resp.status_code >= 400:
        return Response(status_code=resp.status_code)
    ctype = resp.headers.get("content-type", "application/octet-stream")
    db.save_media(cache_key, ctype, resp.content)
    return Response(content=resp.content, media_type=ctype)


async def _proxy_attachment_response(
    request: Request,
    session: ProxySession,
    path: str,
    *,
    default_media_type: str,
    timeout: float | None = None,
) -> Response:
    """Проксирует скачивание файла/архива с upstream с сохранением Content-Disposition."""
    resp = await _upstream_raw_safe(request, session, path, timeout=timeout)
    if resp is None:
        return Response(status_code=502)
    if resp.status_code >= 400:
        return Response(status_code=resp.status_code)
    headers = {}
    if "content-disposition" in resp.headers:
        headers["Content-Disposition"] = resp.headers["content-disposition"]
    return Response(
        content=resp.content,
        media_type=resp.headers.get("content-type", default_media_type),
        headers=headers,
    )


@router.get("/problem/{problem_id}/statement.pdf")
async def proxy_statement_pdf(request: Request, problem_id: int) -> Response:
    """Скачивает PDF условия задачи."""
    session = _require_session(request)
    return await _proxy_attachment_response(
        request, session, f"/api/problems/{problem_id}/statement.pdf", default_media_type="application/pdf"
    )


@router.get("/problem/{problem_id}/attachment/{attachment_id}")
async def proxy_problem_attachment(request: Request, problem_id: int, attachment_id: str) -> Response:
    """Скачивает прикреплённый файл задачи."""
    session = _require_session(request)
    return await _proxy_attachment_response(
        request,
        session,
        f"/api/problem-editor/publications/{problem_id}/attachments/{attachment_id}",
        default_media_type="application/octet-stream",
    )


@router.get("/lesson/{lesson_id}/materials.zip")
async def proxy_lesson_materials(request: Request, lesson_id: int) -> Response:
    """Скачивает архив материалов занятия."""
    session = _require_session(request)
    return await _proxy_attachment_response(
        request,
        session,
        f"/api/lessons/{lesson_id}/materials.zip",
        default_media_type="application/zip",
        timeout=120.0,
    )


@router.get("/lesson/{lesson_id}/task-statements.zip")
async def proxy_lesson_statements(request: Request, lesson_id: int) -> Response:
    """Скачивает архив условий задач занятия."""
    session = _require_session(request)
    return await _proxy_attachment_response(
        request,
        session,
        f"/api/lessons/{lesson_id}/task-statements.zip",
        default_media_type="application/zip",
        timeout=120.0,
    )
