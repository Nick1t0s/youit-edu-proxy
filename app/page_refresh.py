"""Модуль координации фонового обновления страниц и дедупликации запросов."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Request

from app.models import ProxySession
from app.upstream import UpstreamAuthError, UpstreamError


def is_refresh_request(request: Request) -> bool:
    """Проверяет наличие заголовка фонового обновления."""
    return request.headers.get("X-YouIT-Refresh") == "1"


async def _run_refresh_with_dedup(
    request: Request,
    session: ProxySession,
    refresh_key: str,
    action: Callable[[], Awaitable[object]],
) -> None:
    """Дедуплицирует запросы обновления в request.app.state с поддержкой ожидания SyncManager."""
    sync_manager = getattr(request.app.state, "sync_manager", None)
    if sync_manager is not None:
        status = sync_manager.get_status(session.user_id)
        if status and status.running and status.task and not status.task.done():
            try:
                await asyncio.shield(status.task)
            except Exception:
                pass
            if status.error:
                err_str = str(status.error)
                err_lower = err_str.lower()
                if "401" in err_lower or "auth" in err_lower or "unauthorized" in err_lower:
                    raise UpstreamAuthError(err_str)
                raise UpstreamError(err_str)

    if not hasattr(request.app.state, "_refresh_tasks"):
        request.app.state._refresh_tasks = {}
    tasks: dict[tuple[int, str], asyncio.Task[None]] = request.app.state._refresh_tasks
    dedup_key = (session.user_id, refresh_key)

    existing_task = tasks.get(dedup_key)
    if existing_task is not None and not existing_task.done():
        await asyncio.shield(existing_task)
        return

    async def _wrapped() -> None:
        await action()

    task = asyncio.create_task(_wrapped())
    tasks[dedup_key] = task

    def _cleanup(t: asyncio.Task[None]) -> None:
        if tasks.get(dedup_key) is t:
            tasks.pop(dedup_key, None)
        if not t.cancelled():
            t.exception()

    task.add_done_callback(_cleanup)
    await asyncio.shield(task)


async def handle_page_refresh_if_requested(
    request: Request,
    session: ProxySession,
    refresh_key: str,
    action: Callable[[], Awaitable[object]],
) -> None:
    """Обрабатывает заголовок X-YouIT-Refresh: 1 с маппингом ошибок в 401/503 с private, no-store."""
    if not is_refresh_request(request):
        return

    try:
        await _run_refresh_with_dedup(request, session, refresh_key, action)
    except UpstreamAuthError as exc:
        raise HTTPException(
            status_code=401,
            detail="Upstream session expired",
            headers={"Cache-Control": "private, no-store"},
        ) from exc
    except UpstreamError as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
            headers={"Cache-Control": "private, no-store"},
        ) from exc
