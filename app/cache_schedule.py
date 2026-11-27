"""Фоновый планировщик полного обновления кеша по персональному расписанию."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging

from app.db import ProxyDatabase
from app.models import ProxySession
from app.sync_service import SyncManager

logger = logging.getLogger(__name__)


def _parse_utc_iso(dt_str: str) -> datetime:
    """Парсит ISO-строку времени в UTC datetime."""
    cleaned = dt_str.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class CacheScheduler:
    """Периодически проверяет расписание пользователей и запускает фоновую синхронизацию."""

    def __init__(
        self,
        db: ProxyDatabase,
        sync_manager: SyncManager,
        *,
        tick_interval_seconds: float = 60.0,
        max_concurrency: int = 2,
        failure_retry_delay_seconds: float = 300.0,
    ) -> None:
        self.db = db
        self.sync_manager = sync_manager
        self.tick_interval_seconds = tick_interval_seconds
        self.max_concurrency = max_concurrency
        self.failure_retry_delay_seconds = failure_retry_delay_seconds
        self._failed_at: dict[int, datetime] = {}
        self._active_tasks: dict[int, asyncio.Task[None]] = {}
        self._main_task: asyncio.Task[None] | None = None
        self._stopped = False

    def start(self) -> None:
        """Запускает фоновую задачу периодической проверки расписания."""
        if self._main_task is None or self._main_task.done():
            self._stopped = False
            self._main_task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        """Останавливает цикл планировщика и ожидает завершения всех активных задач."""
        self._stopped = True
        if self._main_task is not None and not self._main_task.done():
            self._main_task.cancel()
            try:
                await self._main_task
            except asyncio.CancelledError:
                pass

        if self._active_tasks:
            running = list(self._active_tasks.values())
            for task in running:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            self._active_tasks.clear()

    async def _run_loop(self) -> None:
        """Основной рабочий цикл с обработкой ошибок каждой итерации."""
        while not self._stopped:
            try:
                await self._tick()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Непредвиденная ошибка в цикле планировщика кеша")

            try:
                await asyncio.sleep(self.tick_interval_seconds)
            except asyncio.CancelledError:
                break

    async def _tick(self) -> None:
        """Выполняет разовую проверку пользователей, готовых к синхронизации."""
        self._active_tasks = {uid: t for uid, t in self._active_tasks.items() if not t.done()}
        if len(self._active_tasks) >= self.max_concurrency:
            return

        now = datetime.now(timezone.utc)
        candidates = self.db.get_scheduled_cache_candidates()

        for session, refresh_hours, synced_at_str in candidates:
            if self._stopped or len(self._active_tasks) >= self.max_concurrency:
                break
            if refresh_hours <= 0:
                continue

            user_id = session.user_id
            if user_id in self._active_tasks:
                continue

            failed_time = self._failed_at.get(user_id)
            if failed_time is not None:
                elapsed = (now - failed_time).total_seconds()
                if elapsed < self.failure_retry_delay_seconds:
                    continue

            status = self.sync_manager.get_status(user_id)
            if status is not None and status.running:
                continue

            is_due = False
            if not synced_at_str:
                is_due = True
            else:
                try:
                    last_sync = _parse_utc_iso(synced_at_str)
                    if now >= last_sync + timedelta(hours=refresh_hours):
                        is_due = True
                except Exception:
                    is_due = True

            if not is_due:
                continue

            fresh_session, fresh_hours = self.db.get_user_session_and_interval(user_id)
            if fresh_session is None or fresh_hours <= 0:
                continue

            fresh_status = self.sync_manager.get_status(user_id)
            if fresh_status is not None and fresh_status.running:
                continue

            task = asyncio.create_task(self._execute_sync(user_id, fresh_session))
            self._active_tasks[user_id] = task

    async def _execute_sync(self, user_id: int, session: ProxySession) -> None:
        """Запускает синхронизацию пользователя через SyncManager и отслеживает статус."""
        try:
            status = self.sync_manager.start(session)
            if status.task is not None:
                await asyncio.shield(status.task)
                if status.error:
                    self._failed_at[user_id] = datetime.now(timezone.utc)
                else:
                    self._failed_at.pop(user_id, None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка фоновой синхронизации по расписанию для user_id=%s", user_id)
            self._failed_at[user_id] = datetime.now(timezone.utc)
        finally:
            self._active_tasks.pop(user_id, None)
