"""Серверный опрос YouIT до завершения проверки посылки."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping

from app.db import ProxyDatabase
from app.models import PendingSubmission, ProxySession
from app.sync_service import refresh_contest_dynamic_data
from app.upstream import UpstreamApiError, UpstreamAuthError, UpstreamClient, UpstreamError

logger = logging.getLogger(__name__)

_POLL_INTERVAL = 2.5
_MAX_RETRY_INTERVAL = 30.0
_PENDING_STATUSES = {
    "pending", "queue", "queued", "judging", "compiling", "running", "executing", "in-progress", "in progress",
}


def submission_verdict(summary: Mapping[str, object]) -> str | None:
    """Извлекает код вердикта из сводки YouIT."""
    verdict = summary.get("verdict")
    value = (verdict.get("code") if isinstance(verdict, dict) else None) or summary.get("result")
    code = value.strip().lower() if isinstance(value, str) and value.strip() else None
    status = summary.get("status")
    kind = status.get("type") if isinstance(status, dict) else None
    if isinstance(kind, str) and kind.lower() in _PENDING_STATUSES and code not in _PENDING_STATUSES:
        return kind.lower()
    return code


def submission_is_pending(summary: Mapping[str, object]) -> bool:
    """Проверяет, завершена ли проверка посылки."""
    code = submission_verdict(summary)
    return code is None or code in _PENDING_STATUSES


class SubmissionPoller:
    """Обновляет сохранённый статус посылки вне браузерного запроса."""

    def __init__(self, db: ProxyDatabase, upstream: UpstreamClient) -> None:
        self.db = db
        self.upstream = upstream
        self._tasks: dict[tuple[int, int, str], asyncio.Task[None]] = {}
        self._requests = asyncio.Semaphore(8)

    def track(self, submission: PendingSubmission, summary: dict[str, object]) -> None:
        """Сохраняет первую сводку и ставит посылку на опрос."""
        if submission.key in self._tasks:
            return
        cached = self.db.get_submission_detail(*submission.key)
        if cached is not None and not submission_is_pending(cached[0]):
            return
        self.db.enqueue_submission(submission)
        if cached is None:
            self.db.upsert_submission_detail(*submission.key, summary, {})
        self._start(submission)

    def resume(self, user_id: int | None = None) -> None:
        """Восстанавливает опрос сохранённых посылок."""
        for submission in self.db.list_pending_submissions(user_id):
            self._start(submission)

    def _start(self, submission: PendingSubmission) -> None:
        """Запускает одну задачу опроса для каждого ключа."""
        if submission.key not in self._tasks:
            self._tasks[submission.key] = asyncio.create_task(self._run(submission))

    async def aclose(self) -> None:
        """Завершает текущие задачи опроса перед закрытием БД."""
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _run(self, submission: PendingSubmission) -> None:
        """Повторяет запросы до результата или окончания сессии."""
        retry_delay = _POLL_INTERVAL
        try:
            while True:
                session, _ = self.db.get_user_session_and_interval(submission.user_id)
                if session is None:
                    return
                try:
                    async with self._requests:
                        if await self._poll(submission, session):
                            return
                    retry_delay = _POLL_INTERVAL
                except UpstreamAuthError:
                    return
                except UpstreamError:
                    retry_delay = min(retry_delay * 2, _MAX_RETRY_INTERVAL)
                await asyncio.sleep(retry_delay)
        except Exception:
            logger.exception("Сбой опроса посылки %s", submission.submission_id)
        finally:
            self._tasks.pop(submission.key, None)

    async def _poll(self, submission: PendingSubmission, session: ProxySession) -> bool:
        """Сохраняет ход проверки и завершает опрос после сохранения протокола."""
        cached = self.db.get_submission_detail(*submission.key)
        previous_summary, details = cached if cached is not None else ({}, {})
        if previous_summary and not submission_is_pending(previous_summary):
            self.db.finish_submission(submission)
            return True
        status = await self.upstream.get_submission(session, submission.contest_id, submission.submission_id)
        summary = {**previous_summary, **status}
        if submission_is_pending(status):
            if summary != previous_summary:
                self.db.upsert_submission_detail(*submission.key, summary, details)
            return False

        if "status" not in status:
            summary.pop("status", None)
        if not status.get("verdict"):
            summary["verdict"] = {"code": submission_verdict(status)}
        try:
            details = await self.upstream.get_submission_details(session, submission.contest_id, submission.submission_id)
        except UpstreamApiError as exc:
            if exc.status_code not in {403, 404}:
                raise
        self.db.upsert_submission_detail(*submission.key, summary, details)

        task = summary.get("task")
        problem_id = task.get("id") if isinstance(task, dict) else None
        try:
            await refresh_contest_dynamic_data(
                self.db,
                self.upstream,
                session,
                submission.session_id,
                problem_id=problem_id if type(problem_id) is int else None,
            )
        except UpstreamError:
            logger.warning("Не удалось обновить список посылок после проверки %s", submission.submission_id)
        self.db.finish_submission(submission)
        return True
