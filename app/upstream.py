"""Асинхронный HTTP-клиент к youit-edu.ru с connection pooling и single-flight обновлением токена."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

import httpx

from app.config import DEFAULT_TIMEZONE, REQUEST_TIMEOUT_SECONDS, YOUIT_BASE_URL
from app.db import ProxyDatabase
from app.models import ProxySession

_NO_REFRESH_PATHS = {
    "/api/auth/login",
    "/api/auth/refresh_token",
    "/api/auth/logout",
    "/api/auth/password-reset/request",
    "/api/auth/password-reset/confirm",
}


class UpstreamError(Exception):
    """Базовая ошибка взаимодействия с сервером youit-edu.ru."""


class UpstreamAuthError(UpstreamError):
    """Сессия истекла или учётные данные недействительны."""


class UpstreamApiError(UpstreamError):
    """Сервер youit-edu.ru вернул ошибку уровня HTTP."""

    def __init__(self, status_code: int, message: str, error_code: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class UpstreamNetworkError(UpstreamError):
    """Сетевой сбой или таймаут при обращении к youit-edu.ru."""


def _extract_error_detail(resp: httpx.Response) -> tuple[str, str]:
    """Извлекает читаемое сообщение и код ошибки из ответа upstream."""
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            msg = str(payload.get("message") or payload.get("detail") or f"HTTP {resp.status_code}")
            code = str(payload.get("error_code") or "")
            return msg, code
    except ValueError:
        pass
    return f"HTTP {resp.status_code}", ""


def _extract_cookies(resp: httpx.Response, existing: dict[str, str] | None = None) -> dict[str, str]:
    """Собирает обновлённые cookies из response.cookies."""
    merged = dict(existing or {})
    for k, v in resp.cookies.items():
        if v:
            merged[k] = v
    return merged


def _format_cookie_header(cookies: dict[str, str]) -> str:
    """Формирует заголовок Cookie без сохранения состояния в общем клиенте httpx."""
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if v)


class UpstreamClient:
    """Клиент для выполнения запросов к API youit-edu.ru от имени сохранённой сессии."""

    def __init__(
        self,
        db: ProxyDatabase,
        base_url: str = YOUIT_BASE_URL,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.db = db
        self.base_url = base_url.rstrip("/")
        self.http_transport = http_transport
        self._refresh_locks: dict[str, asyncio.Lock] = {}
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        """Возвращает общий пул соединений httpx.AsyncClient (без авто-cookies)."""
        if self._client is None or self._client.is_closed:
            kwargs: dict[str, Any] = {
                "base_url": self.base_url,
                "timeout": REQUEST_TIMEOUT_SECONDS,
                "follow_redirects": True,
                "limits": httpx.Limits(max_connections=20, max_keepalive_connections=12),
            }
            if self.http_transport is not None:
                kwargs["transport"] = self.http_transport
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def aclose(self) -> None:
        """Закрывает пул HTTP-соединений при завершении приложения."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    def _get_lock(self, proxy_sid: str) -> asyncio.Lock:
        lock = self._refresh_locks.get(proxy_sid)
        if lock is None:
            lock = asyncio.Lock()
            self._refresh_locks[proxy_sid] = lock
        return lock

    # --------------------------------------------------------- Публичный вход
    async def login(
        self,
        username: str,
        password: str,
        remember_me: bool,
    ) -> dict[str, Any]:
        """Выполняет POST /api/auth/login; возвращает статус 200 или 202 challenge."""
        form_data = {
            "username": username,
            "password": password,
            "remember_me": "true" if remember_me else "false",
        }
        client = self._get_client()
        try:
            resp = await client.post(
                "/api/auth/login",
                data=form_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        except httpx.HTTPError as exc:
            raise UpstreamNetworkError("Не удалось подключиться к youit-edu.ru") from exc

        if resp.status_code == 202:
            data = resp.json()
            return {"status": "confirm_required", "data": data, "cookies": {}}

        if resp.status_code >= 400:
            msg, code = _extract_error_detail(resp)
            raise UpstreamApiError(resp.status_code, msg, code)

        data = resp.json()
        cookies = _extract_cookies(resp)

        if data.get("role_selection_required"):
            roles = data.get("roles") or []
            target_role = "student" if "student" in roles else (roles[0] if roles else "student")
            switch_resp = await client.post(
                "/api/auth/switch-role",
                json={"role": target_role},
                headers={"Cookie": _format_cookie_header(cookies)},
            )
            if switch_resp.status_code < 400:
                cookies = _extract_cookies(switch_resp, cookies)
                data = switch_resp.json()

        try:
            me_resp = await client.get(
                "/api/users/me",
                headers={"Cookie": _format_cookie_header(cookies)},
            )
        except httpx.HTTPError as exc:
            raise UpstreamNetworkError("Не удалось загрузить профиль пользователя") from exc

        if me_resp.status_code >= 400:
            msg, code = _extract_error_detail(me_resp)
            raise UpstreamApiError(me_resp.status_code, msg, code)
        cookies = _extract_cookies(me_resp, cookies)
        me_data = me_resp.json()
        return {"status": "authenticated", "session": data, "user": me_data, "cookies": cookies}

    async def register_confirm(self, challenge_id: str, code: str) -> dict[str, Any]:
        """Подтверждает регистрацию/вход 6-значным кодом."""
        client = self._get_client()
        try:
            resp = await client.post(
                "/api/users/register/confirm",
                json={"challenge_id": challenge_id, "code": code},
            )
        except httpx.HTTPError as exc:
            raise UpstreamNetworkError("Сбой соединения с youit-edu.ru") from exc
        if resp.status_code >= 400:
            msg, err_code = _extract_error_detail(resp)
            raise UpstreamApiError(resp.status_code, msg, err_code)
        return resp.json()

    async def register_resend(self, challenge_id: str) -> dict[str, Any]:
        """Повторно запрашивает код подтверждения."""
        client = self._get_client()
        try:
            resp = await client.post(
                "/api/users/register/resend",
                json={"challenge_id": challenge_id},
            )
        except httpx.HTTPError as exc:
            raise UpstreamNetworkError("Сбой соединения с youit-edu.ru") from exc
        if resp.status_code >= 400:
            msg, err_code = _extract_error_detail(resp)
            raise UpstreamApiError(resp.status_code, msg, err_code)
        return resp.json()

    async def password_reset_request(self, email: str) -> dict[str, Any]:
        """Запрашивает код сброса пароля."""
        client = self._get_client()
        try:
            resp = await client.post("/api/auth/password-reset/request", json={"email": email})
        except httpx.HTTPError as exc:
            raise UpstreamNetworkError("Сбой соединения с youit-edu.ru") from exc
        if resp.status_code >= 400:
            msg, err_code = _extract_error_detail(resp)
            raise UpstreamApiError(resp.status_code, msg, err_code)
        return resp.json() if resp.content else {}

    async def password_reset_confirm(self, email: str, code: str, new_password: str) -> None:
        """Подтверждает новый пароль кодом сброса."""
        client = self._get_client()
        try:
            resp = await client.post(
                "/api/auth/password-reset/confirm",
                json={"email": email, "code": code, "new_password": new_password},
            )
        except httpx.HTTPError as exc:
            raise UpstreamNetworkError("Сбой соединения с youit-edu.ru") from exc
        if resp.status_code >= 400:
            msg, err_code = _extract_error_detail(resp)
            raise UpstreamApiError(resp.status_code, msg, err_code)

    async def logout(self, session: ProxySession) -> None:
        """Инвалидирует серверную сессию на youit-edu.ru."""
        client = self._get_client()
        try:
            await client.post(
                "/api/auth/logout",
                headers={"Cookie": _format_cookie_header(session.cookies)},
            )
        except httpx.HTTPError:
            pass

    # ---------------------------------------------------- Запросы от имени сессии
    async def _refresh_tokens(self, session: ProxySession) -> bool:
        """Обновляет access_token через refresh_token в single-flight блокировке."""
        lock = self._get_lock(session.proxy_sid)
        async with lock:
            latest = self.db.get_session(session.proxy_sid)
            if latest is None:
                return False
            if latest.cookies.get("access_token") != session.cookies.get("access_token"):
                session.cookies = dict(latest.cookies)
                return True

            client = self._get_client()
            try:
                resp = await client.post(
                    "/api/auth/refresh_token",
                    headers={"Cookie": _format_cookie_header(latest.cookies)},
                )
            except httpx.HTTPError as exc:
                raise UpstreamNetworkError("Ошибка соединения при обновлении токена") from exc
            if resp.status_code >= 400:
                return False
            new_cookies = _extract_cookies(resp, latest.cookies)
            latest.cookies = new_cookies
            self.db.update_session(latest)
            session.cookies = dict(new_cookies)
            return True

    async def request_raw(
        self,
        session: ProxySession,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        data: Mapping[str, Any] | None = None,
        files: Any = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> httpx.Response:
        """Выполняет запрос к upstream с автоматическим single-flight рефрешем при 401."""
        clean_params: list[tuple[str, str]] = []
        if params:
            for k, v in params.items():
                if v is None:
                    continue
                if isinstance(v, (list, tuple)):
                    for item in v:
                        clean_params.append((k, str(item)))
                else:
                    clean_params.append((k, str(v)))

        client = self._get_client()
        for attempt in range(2):
            cookie_header = _format_cookie_header(session.cookies)
            headers = {"Cookie": cookie_header} if cookie_header else {}
            try:
                resp = await client.request(
                    method,
                    path,
                    params=clean_params or None,
                    json=json_body,
                    data=data,
                    files=files,
                    headers=headers,
                    timeout=timeout,
                )
            except httpx.HTTPError as exc:
                raise UpstreamNetworkError(f"Ошибка сети при запросе {path}") from exc

            if resp.cookies:
                new_cookies = _extract_cookies(resp, session.cookies)
                if new_cookies != session.cookies:
                    session.cookies = new_cookies
                    self.db.update_session(session)

            if resp.status_code == 401 and attempt == 0 and path.split("?")[0] not in _NO_REFRESH_PATHS:
                refreshed = await self._refresh_tokens(session)
                if refreshed:
                    continue
                raise UpstreamAuthError("Сессия истекла, требуется повторный вход")
            if resp.status_code == 401:
                raise UpstreamAuthError("Сессия истекла, требуется повторный вход")
            return resp

        raise UpstreamAuthError("Сессия истекла")

    async def request_json(
        self,
        session: ProxySession,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        data: Mapping[str, Any] | None = None,
        files: Any = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> Any:
        """Выполняет запрос и возвращает JSON, либо кидает UpstreamApiError."""
        resp = await self.request_raw(
            session,
            method,
            path,
            params=params,
            json_body=json_body,
            data=data,
            files=files,
            timeout=timeout,
        )
        if resp.status_code >= 400:
            msg, code = _extract_error_detail(resp)
            raise UpstreamApiError(resp.status_code, msg, code)
        if not resp.content:
            return None
        return resp.json()

    # ---------------------------------------------------- Доменные хелперы
    async def get_me(self, session: ProxySession) -> dict[str, Any]:
        """Возвращает профиль текущего пользователя."""
        return await self.request_json(session, "GET", "/api/users/me")

    async def get_learning_tracks(
        self,
        session: ProxySession,
        status: str,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> list[dict[str, Any]]:
        """Возвращает учебные треки пользователя."""
        return await self.request_json(
            session,
            "GET",
            f"/api/users/{session.user_id}/learning-tracks/overview",
            params={"status": status},
            timeout=timeout,
        )

    async def get_track_detail(
        self,
        session: ProxySession,
        track_type: str,
        track_id: int,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает детали учебного трека."""
        return await self.request_json(
            session,
            "GET",
            f"/api/learning-tracks/{track_type}/{track_id}",
            params={"student_id": session.user_id},
            timeout=timeout,
        )

    async def get_track_sessions(
        self,
        session: ProxySession,
        track_type: str,
        track_id: int,
        list_status: str,
        page: int = 1,
        page_size: int = 50,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает список сессий уроков учебного трека."""
        return await self.request_json(
            session,
            "GET",
            f"/api/learning-tracks/{track_type}/{track_id}/sessions",
            params={
                "student_id": session.user_id,
                "list_status": list_status,
                "page": page,
                "page_size": page_size,
            },
            timeout=timeout,
        )

    async def get_calendar_month(
        self,
        session: ProxySession,
        month_offset: int,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает календарь занятий за месяц относительно текущего."""
        return await self.request_json(
            session,
            "GET",
            f"/api/users/{session.user_id}/calendar",
            params={
                "month_offset": month_offset,
                "timezone": DEFAULT_TIMEZONE,
                "role": session.active_role,
            },
            timeout=timeout,
        )

    async def get_homeworks(
        self,
        session: ProxySession,
        status: str,
        page: int = 1,
        page_size: int = 50,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает домашние задания пользователя по статусу."""
        return await self.request_json(
            session,
            "GET",
            "/api/homeworks/",
            params={"status": status, "page": page, "page_size": page_size},
            timeout=timeout,
        )

    async def get_homeworks_statistics(
        self,
        session: ProxySession,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает сводную статистику домашних заданий."""
        return await self.request_json(session, "GET", "/api/homeworks/statistics", timeout=timeout)

    async def get_course_enrollments_my(
        self,
        session: ProxySession,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> list[dict[str, Any]]:
        """Возвращает записи пользователя на курсы самообучения."""
        return await self.request_json(session, "GET", "/api/course-enrollments/my", timeout=timeout)

    async def get_lesson_session_context(
        self,
        session: ProxySession,
        session_id: int,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает полный контекст сессии урока и список блоков."""
        return await self.request_json(session, "GET", f"/api/lesson-sessions/{session_id}", timeout=timeout)

    async def get_problem(
        self,
        session: ProxySession,
        problem_id: int,
        lesson_id: int | None = None,
        scope: str | None = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает условие, примеры и примечание задачи."""
        return await self.request_json(
            session,
            "GET",
            f"/api/problems/{problem_id}",
            params={"lesson_id": lesson_id, "scope": scope},
            timeout=timeout,
        )

    async def get_lesson_tasks(
        self,
        session: ProxySession,
        lesson_id: int,
        lesson_assignment_id: int | None = None,
        session_id: int | None = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> list[dict[str, Any]]:
        """Возвращает сводку задач урока."""
        return await self.request_json(
            session,
            "GET",
            f"/api/lessons/{lesson_id}/tasks",
            params={"lesson_assignment_id": lesson_assignment_id, "session_id": session_id},
            timeout=timeout,
        )

    async def get_lesson_results(
        self,
        session: ProxySession,
        lesson_id: int,
        lesson_assignment_id: int | None = None,
        session_id: int | None = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает таблицу результатов по уроку."""
        return await self.request_json(
            session,
            "GET",
            f"/api/lessons/{lesson_id}/results",
            params={"lesson_assignment_id": lesson_assignment_id, "session_id": session_id},
            timeout=timeout,
        )

    async def get_lesson_submissions(
        self,
        session: ProxySession,
        lesson_id: int,
        lesson_assignment_id: int | None = None,
        session_id: int | None = None,
        page: int = 1,
        page_size: int = 50,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает общую ленту посылок по уроку."""
        return await self.request_json(
            session,
            "GET",
            f"/api/lessons/{lesson_id}/submissions",
            params={
                "page": page,
                "page_size": page_size,
                "lesson_assignment_id": lesson_assignment_id,
                "session_id": session_id,
            },
            timeout=timeout,
        )

    async def get_problem_submissions(
        self,
        session: ProxySession,
        lesson_id: int,
        problem_id: int,
        lesson_assignment_id: int | None = None,
        session_id: int | None = None,
        page: int = 1,
        page_size: int = 20,
        only_my: bool = True,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает посылки пользователя по конкретной задаче урока."""
        return await self.request_json(
            session,
            "GET",
            f"/api/lessons/{lesson_id}/tasks/{problem_id}/submissions",
            params={
                "lesson_assignment_id": lesson_assignment_id,
                "session_id": session_id,
                "page": page,
                "page_size": page_size,
                "test_submit": "false",
                "only_my": "true" if only_my else "false",
            },
            timeout=timeout,
        )

    async def get_lesson_statistics(
        self,
        session: ProxySession,
        lesson_id: int,
        lesson_assignment_id: int | None = None,
        session_id: int | None = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Возвращает статистику по уроку."""
        return await self.request_json(
            session,
            "GET",
            f"/api/lessons/{lesson_id}/statistics",
            params={"lesson_assignment_id": lesson_assignment_id, "session_id": session_id},
            timeout=timeout,
        )

    async def submit_contest(
        self,
        session: ProxySession,
        contest_id: int,
        *,
        problem_shortname: str,
        langid: str,
        filename: str,
        content_bytes: bytes,
        lesson_id: int | None = None,
        lesson_assignment_id: int | None = None,
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Отправляет решение задачи на проверку через POST /api/contests/{contest_id}/submit."""
        form_data: dict[str, str] = {
            "problem_shortname": problem_shortname,
            "langid": langid,
            "test_submit": "false",
        }
        if lesson_id is not None:
            form_data["lesson_id"] = str(lesson_id)
        if lesson_assignment_id is not None:
            form_data["lesson_assignment_id"] = str(lesson_assignment_id)
        if scope and ":" in scope:
            scope_type, scope_val = scope.split(":", 1)
            if scope_val.isdigit() and int(scope_val) > 0:
                if scope_type == "group":
                    form_data["group_id"] = scope_val
                elif scope_type == "individual":
                    form_data["student_id"] = scope_val

        return await self.request_json(
            session,
            "POST",
            f"/api/contests/{contest_id}/submit",
            params={"scope": scope} if scope else None,
            data=form_data,
            files={"solution": (filename, content_bytes, "text/plain")},
        )

    async def get_submission(self, session: ProxySession, contest_id: int, submission_id: str) -> dict[str, Any]:
        """Возвращает статус посылки по contest_id и submission_id."""
        return await self.request_json(session, "GET", f"/api/contests/{contest_id}/submissions/{submission_id}")

    async def get_submission_details(
        self,
        session: ProxySession,
        contest_id: int,
        submission_id: str,
    ) -> dict[str, Any]:
        """Возвращает исходный код и протокол тестирования посылки."""
        return await self.request_json(
            session,
            "GET",
            f"/api/contests/{contest_id}/submissions/{submission_id}/details",
        )

    async def mark_theory_viewed(
        self,
        session: ProxySession,
        lesson_id: int,
        block_id: int,
        params: dict[str, Any] | None = None,
    ) -> None:
        """Отмечает блок теории просмотренным."""
        await self.request_raw(
            session,
            "POST",
            f"/api/lessons/{lesson_id}/blocks/{block_id}/view",
            params=params,
        )

    async def get_my_test_attempts(
        self,
        session: ProxySession,
        lesson_id: int,
        block_id: int,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает попытки пользователя по тестовому слайду."""
        return await self.request_json(
            session,
            "GET",
            f"/api/lessons/{lesson_id}/blocks/{block_id}/attempts/my",
            params=params,
        )

    async def start_test(
        self,
        session: ProxySession,
        lesson_id: int,
        block_id: int,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Начинает новую попытку теста."""
        return await self.request_json(
            session,
            "POST",
            f"/api/lessons/{lesson_id}/blocks/{block_id}/test/start",
            params=params,
        )

    async def get_test_state(
        self,
        session: ProxySession,
        lesson_id: int,
        attempt_id: int,
        block_id: int,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Получает состояние текущей попытки теста."""
        merged = dict(params or {})
        merged["block_id"] = block_id
        return await self.request_json(
            session,
            "GET",
            f"/api/lessons/{lesson_id}/attempts/{attempt_id}/test/state",
            params=merged,
        )

    async def submit_test_answer(
        self,
        session: ProxySession,
        lesson_id: int,
        attempt_id: int,
        block_id: int,
        answer_payload: dict[str, Any],
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Отправляет ответ на текущий вопрос теста."""
        merged = dict(params or {})
        merged["block_id"] = block_id
        return await self.request_json(
            session,
            "POST",
            f"/api/lessons/{lesson_id}/attempts/{attempt_id}/test/answer",
            params=merged,
            json_body=answer_payload,
        )

    async def submit_test_finish(
        self,
        session: ProxySession,
        lesson_id: int,
        attempt_id: int,
        block_id: int,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Завершает попытку теста."""
        merged = dict(params or {})
        merged["block_id"] = block_id
        return await self.request_json(
            session,
            "POST",
            f"/api/lessons/{lesson_id}/attempts/{attempt_id}/submit",
            params=merged,
            json_body={},
        )
