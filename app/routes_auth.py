"""Маршруты аутентификации, подтверждения входа и сброса пароля."""

from __future__ import annotations

import secrets
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError

from app.config import SESSION_COOKIE_NAME
from app.models import (
    ConfirmCodeInput,
    LoginFormInput,
    PasswordResetConfirmInput,
    PasswordResetRequestInput,
    ProxySession,
)
from app.upstream import UpstreamApiError, UpstreamError

router = APIRouter()


def _render(request: Request, template: str, context: dict, status_code: int = 200) -> HTMLResponse:
    templates = request.app.state.templates
    ctx = {"request": request, **context}
    return templates.TemplateResponse(request, template, ctx, status_code=status_code)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/groups", notice: str = "") -> HTMLResponse:
    """Страница входа, визуально повторяющая youit-edu.ru."""
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if sid and request.app.state.db.get_session(sid):
        return RedirectResponse(url="/groups", status_code=303)  # type: ignore[return-value]
    return _render(
        request,
        "login.html",
        {
            "next_url": next,
            "error": "",
            "notice": notice,
            "email_value": "",
            "remember_me": True,
        },
    )


@router.post("/login", response_class=HTMLResponse)
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    remember_me: str | None = Form(None),
    next_url: str = Form("/groups"),
) -> HTMLResponse:
    """Выполняет вход на youit-edu.ru и первично заполняет кеш задач."""
    remember_flag = remember_me is not None
    try:
        payload = LoginFormInput(username=username, password=password, remember_me=remember_flag)
    except ValidationError as exc:
        msg = "; ".join(err["msg"] for err in exc.errors())
        return _render(
            request,
            "login.html",
            {
                "next_url": next_url,
                "error": msg,
                "notice": "",
                "email_value": username,
                "remember_me": remember_flag,
            },
            status_code=400,
        )

    upstream = request.app.state.upstream
    db = request.app.state.db
    try:
        result = await upstream.login(payload.username, payload.password, payload.remember_me)
    except UpstreamApiError as exc:
        return _render(
            request,
            "login.html",
            {
                "next_url": next_url,
                "error": str(exc),
                "notice": "",
                "email_value": payload.username,
                "remember_me": remember_flag,
            },
            status_code=401 if exc.status_code == 401 else 400,
        )
    except UpstreamError as exc:
        return _render(
            request,
            "login.html",
            {
                "next_url": next_url,
                "error": str(exc),
                "notice": "",
                "email_value": payload.username,
                "remember_me": remember_flag,
            },
            status_code=502,
        )

    if result["status"] == "confirm_required":
        cid = result["data"].get("challenge_id") or ""
        msg = result["data"].get("message") or "Подтвердите вход кодом"
        return RedirectResponse(  # type: ignore[return-value]
            url=f"/confirm-registration?challenge_id={quote(str(cid))}&notice={quote(str(msg))}",
            status_code=303,
        )

    user = result["user"]
    sess_meta = result["session"]
    user_id = int(user.get("id") or sess_meta.get("user_id") or 0)
    proxy_sid = secrets.token_urlsafe(32)
    proxy_session = ProxySession(
        proxy_sid=proxy_sid,
        user_id=user_id,
        active_role=str(user.get("active_role") or sess_meta.get("active_role") or "student"),
        roles=list(user.get("roles") or sess_meta.get("roles") or ["student"]),
        user=user,
        cookies=result["cookies"],
    )
    db.save_session(proxy_session)
    request.app.state.submission_poller.resume(user_id)

    target = next_url if next_url.startswith("/") and not next_url.startswith("//") else "/groups"
    if not db.has_user_cache(user_id):
        request.app.state.sync_manager.start(proxy_session)
        redirect_url = f"/sync?next={quote(target)}"
    else:
        redirect_url = target

    response = RedirectResponse(url=redirect_url, status_code=303)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=proxy_sid,
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 30 if remember_flag else None,
        path="/",
    )
    return response  # type: ignore[return-value]


@router.get("/confirm-registration", response_class=HTMLResponse)
async def confirm_registration_page(
    request: Request,
    challenge_id: str = "",
    notice: str = "",
) -> HTMLResponse:
    """Страница подтверждения кода (при 202 challenge)."""
    return _render(
        request,
        "confirm_registration.html",
        {"challenge_id": challenge_id, "notice": notice, "error": ""},
    )


@router.post("/confirm-registration", response_class=HTMLResponse)
async def confirm_registration_submit(
    request: Request,
    challenge_id: str = Form(""),
    code: str = Form(""),
) -> HTMLResponse:
    """Проверяет 6-значный код подтверждения."""
    try:
        payload = ConfirmCodeInput(challenge_id=challenge_id, code=code)
    except ValidationError as exc:
        msg = "; ".join(err["msg"] for err in exc.errors())
        return _render(
            request,
            "confirm_registration.html",
            {"challenge_id": challenge_id, "notice": "", "error": msg},
            status_code=400,
        )

    upstream = request.app.state.upstream
    try:
        await upstream.register_confirm(payload.challenge_id, payload.code)
    except UpstreamError as exc:
        return _render(
            request,
            "confirm_registration.html",
            {"challenge_id": challenge_id, "notice": "", "error": str(exc)},
            status_code=400,
        )

    return RedirectResponse(  # type: ignore[return-value]
        url="/login?notice=" + quote("Подтверждение выполнено. Войдите в аккаунт."),
        status_code=303,
    )


@router.post("/confirm-registration/resend", response_class=HTMLResponse)
async def confirm_registration_resend(
    request: Request,
    challenge_id: str = Form(""),
) -> HTMLResponse:
    """Повторно отправляет 6-значный код подтверждения."""
    try:
        data = await request.app.state.upstream.register_resend(challenge_id)
        new_cid = data.get("challenge_id") or challenge_id
        msg = data.get("message") or "Код отправлен повторно"
        return _render(
            request,
            "confirm_registration.html",
            {"challenge_id": new_cid, "notice": msg, "error": ""},
        )
    except UpstreamError as exc:
        return _render(
            request,
            "confirm_registration.html",
            {"challenge_id": challenge_id, "notice": "", "error": str(exc)},
            status_code=400,
        )


@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(request: Request, email: str = "", step: str = "request") -> HTMLResponse:
    """Страница восстановления пароля."""
    return _render(
        request,
        "forgot_password.html",
        {"email": email, "step": step, "notice": "", "error": ""},
    )


@router.post("/forgot-password", response_class=HTMLResponse)
async def forgot_password_submit(
    request: Request,
    action: str = Form("request"),
    email: str = Form(""),
    code: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
) -> HTMLResponse:
    """Обрабатывает запрос кода и подтверждение нового пароля."""
    upstream = request.app.state.upstream
    if action == "request":
        try:
            req_data = PasswordResetRequestInput(email=email)
            await upstream.password_reset_request(req_data.email)
            return _render(
                request,
                "forgot_password.html",
                {
                    "email": req_data.email,
                    "step": "confirm",
                    "notice": "Если email найден, код восстановления отправлен.",
                    "error": "",
                },
            )
        except (ValidationError, UpstreamError) as exc:
            return _render(
                request,
                "forgot_password.html",
                {"email": email, "step": "request", "notice": "", "error": str(exc)},
                status_code=400,
            )

    try:
        conf_data = PasswordResetConfirmInput(
            email=email,
            code=code,
            new_password=new_password,
            confirm_password=confirm_password,
        )
        await upstream.password_reset_confirm(conf_data.email, conf_data.code, conf_data.new_password)
        return RedirectResponse(  # type: ignore[return-value]
            url="/login?notice=" + quote("Пароль обновлён. Выполните вход."),
            status_code=303,
        )
    except (ValidationError, UpstreamError) as exc:
        return _render(
            request,
            "forgot_password.html",
            {"email": email, "step": "confirm", "notice": "", "error": str(exc)},
            status_code=400,
        )


@router.post("/logout")
async def logout(request: Request) -> RedirectResponse:
    """Завершает сессию пользователя в прокси и на youit-edu.ru."""
    sid = request.cookies.get(SESSION_COOKIE_NAME)
    if sid:
        db = request.app.state.db
        sess = db.get_session(sid)
        if sess:
            await request.app.state.upstream.logout(sess)
            db.delete_session(sid)
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return response
