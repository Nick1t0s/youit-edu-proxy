"""Маршруты профиля пользователя и настроек автообновления кеша."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from app.db import DEFAULT_CACHE_REFRESH_HOURS
from app.routes_proxy import _common_ctx, _render, _require_session

router = APIRouter()


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request) -> HTMLResponse:
    """Отображает страницу настроек профиля пользователя."""
    session = _require_session(request)
    db = request.app.state.db
    hours = db.get_user_cache_refresh_hours(session.user_id)
    ctx = _common_ctx(request, session, active_nav="profile")
    ctx["cache_refresh_hours"] = hours
    ctx["default_cache_refresh_hours"] = DEFAULT_CACHE_REFRESH_HOURS
    return _render(request, "profile.html", ctx)


@router.post("/profile", response_model=None)
async def profile_save(
    request: Request,
    cache_refresh_hours: str = Form(""),
) -> Response:
    """Валидирует и сохраняет интервал автообновления кеша пользователя."""
    session = _require_session(request)
    db = request.app.state.db

    error_msg = ""
    try:
        val = int(cache_refresh_hours.strip())
        if not (0 <= val <= 168):
            error_msg = "Интервал обновления должен быть целым числом от 0 до 168 часов"
    except ValueError:
        error_msg = "Интервал обновления должен быть целым числом от 0 до 168 часов"

    if error_msg:
        ctx = _common_ctx(request, session, active_nav="profile")
        ctx["flash_error"] = error_msg
        ctx["cache_refresh_hours"] = cache_refresh_hours
        ctx["default_cache_refresh_hours"] = DEFAULT_CACHE_REFRESH_HOURS
        return _render(request, "profile.html", ctx, status_code=422)

    db.save_user_cache_refresh_hours(session.user_id, val)
    return RedirectResponse(
        url=f"/profile?notice={quote('Настройки сохранены')}",
        status_code=303,
    )
