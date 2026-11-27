"""Сервис полной синхронизации кеша, фонового прогресса и представлений интерфейса."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from typing import Any, Literal

from app.config import SYNC_CONCURRENCY, SYNC_REQUEST_TIMEOUT_SECONDS
from app.db import ProxyDatabase
from app.formatting import extract_media_refs
from app.models import ProxySession
from app.upstream import (
    UpstreamApiError,
    UpstreamAuthError,
    UpstreamClient,
    UpstreamError,
    UpstreamNetworkError,
)

logger = logging.getLogger(__name__)


@dataclass
class SyncStatus:
    """Состояние фоновой синхронизации кеша для конкретного пользователя."""

    user_id: int
    running: bool = False
    finished: bool = False
    phase: str = "Подготовка синхронизации..."
    done: int = 0
    total: int = 0
    error: str = ""
    summary: dict[str, Any] = field(default_factory=dict)
    task: asyncio.Task[dict[str, Any]] | None = None


class SyncManager:
    """Управляет фоновыми задачами синхронизации кеша без блокировки /login."""

    def __init__(self, db: ProxyDatabase, upstream: UpstreamClient) -> None:
        self.db = db
        self.upstream = upstream
        self._jobs: dict[int, SyncStatus] = {}

    def get_status(self, user_id: int) -> SyncStatus | None:
        """Возвращает текущее состояние синхронизации пользователя."""
        return self._jobs.get(user_id)

    def start(
        self,
        session: ProxySession,
        *,
        track: tuple[str, int] | None = None,
    ) -> SyncStatus:
        """Запускает фоновую синхронизацию (всего кеша или выбранной группы)."""
        existing = self._jobs.get(session.user_id)
        if existing and existing.running and existing.task and not existing.task.done():
            return existing

        initial_phase = (
            f"Обновление группы #{track[1]}..." if track is not None else "Загрузка треков и занятий..."
        )
        status = SyncStatus(user_id=session.user_id, running=True, phase=initial_phase)
        self._jobs[session.user_id] = status

        async def _runner() -> dict[str, Any]:
            try:
                if track is not None:
                    summary = await sync_group_cache(
                        self.db,
                        self.upstream,
                        session,
                        track[0],
                        track[1],
                        progress=status,
                    )
                else:
                    summary = await sync_all_cache(self.db, self.upstream, session, progress=status)
                status.summary = summary
                status.finished = True
                status.running = False
                status.phase = "Готово"
                return summary
            except UpstreamAuthError as exc:
                status.error = str(exc)
                status.running = False
                status.finished = False
                return {}
            except (UpstreamNetworkError, UpstreamApiError) as exc:
                status.error = str(exc)
                status.running = False
                status.finished = False
                return {}
            except Exception as exc:  # noqa: BLE001
                logger.exception("Сбой фоновой синхронизации кеша для user_id=%s", session.user_id)
                status.error = str(exc) or "Не удалось обновить кеш"
                status.running = False
                status.finished = False
                return {}

        status.task = asyncio.create_task(_runner())
        return status

    async def aclose(self) -> None:
        """Отменяет активные фоновые задачи синхронизации и ожидает их завершения."""
        tasks = [s.task for s in self._jobs.values() if s.task and not s.task.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _gather_safe(*coros_or_futures: Any) -> list[Any]:
    """Выполняет задачи параллельно; при исключении отменяет и дожидается остальные."""
    tasks = [
        t if isinstance(t, asyncio.Task) else asyncio.create_task(t)
        for t in coros_or_futures
    ]
    if not tasks:
        return []
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _is_fatal_upstream_error(exc: Exception) -> bool:
    """Проверяет, является ли ошибка сетевым сбоем, HTTP 429 или 5xx."""
    if isinstance(exc, UpstreamNetworkError):
        return True
    if isinstance(exc, UpstreamApiError):
        return exc.status_code == 429 or exc.status_code >= 500
    return False


def _derive_scope(session_ctx: dict[str, Any]) -> str | None:
    """Определяет query-параметр scope (group:<id> или individual:<id>) для урока."""
    assignment = session_ctx.get("assignment") or {}
    session = session_ctx.get("session") or {}
    owner_type = assignment.get("owner_type")
    owner_id = assignment.get("owner_id")
    if owner_type in {"group", "individual"} and owner_id:
        return f"{owner_type}:{owner_id}"
    if session.get("group_id"):
        return f"group:{session['group_id']}"
    if session.get("individual_track_id") or session.get("student_id"):
        target_id = session.get("student_id") or session.get("individual_track_id")
        return f"individual:{target_id}"
    return None


def _resolve_block_codes(
    blocks: list[dict[str, Any]],
    problems_by_id: dict[int, dict[str, Any]],
    results_data: dict[str, Any] | None,
) -> list[str]:
    """Присваивает каждому блоку урока уникальный URL-код (A, B, C... или S1, S2...)."""
    results_short: dict[int, str] = {}
    for row in (results_data or {}).get("tasksList") or []:
        bid = row.get("blockId")
        pid = row.get("problemId")
        tid = row.get("taskId")
        if tid:
            if bid is not None:
                results_short[int(bid)] = str(tid)
            if pid is not None:
                results_short[int(pid)] = str(tid)

    used: set[str] = set()
    codes: list[str] = []
    for idx, block in enumerate(blocks, start=1):
        btype = block.get("type") or "task"
        bid = block.get("id")
        pid = block.get("problem_id")
        candidate = ""
        if pid is not None:
            prob = problems_by_id.get(int(pid)) or {}
            short = (prob.get("taskHeaderData") or {}).get("shortTitle")
            if short:
                candidate = str(short).strip()
            elif int(pid) in results_short:
                candidate = results_short[int(pid)]
        if not candidate and bid is not None and int(bid) in results_short:
            candidate = results_short[int(bid)]
        if not candidate:
            prefix = "T" if btype == "theory" else ("Q" if btype == "test" else "S")
            candidate = f"{prefix}{block.get('order') or idx}"

        base = "".join(ch for ch in candidate if ch.isalnum() or ch in {"-", "_"}) or f"S{idx}"
        code = base
        suffix = 2
        while code in used:
            code = f"{base}_{suffix}"
            suffix += 1
        used.add(code)
        codes.append(code)
    return codes


def build_contest_view_data(
    db: ProxyDatabase,
    user_id: int,
    contest: dict[str, Any],
) -> dict[str, Any]:
    """Собирает обогащённый список блоков/задач контеста строго из локального кеша."""
    session_ctx = contest.get("session") or {}
    lesson = session_ctx.get("lesson") or {}
    blocks: list[dict[str, Any]] = lesson.get("blocks") or []
    lesson_id = int(lesson.get("id") or contest.get("lesson_id") or 0)
    scope = _derive_scope(session_ctx) or ""

    problems_by_id: dict[int, dict[str, Any]] = {}
    for blk in blocks:
        pid = blk.get("problem_id")
        if pid is not None:
            prob = db.get_problem(user_id, int(pid), lesson_id, scope)
            if prob is not None:
                problems_by_id[int(pid)] = prob

    results_data = contest.get("results") or {}
    tasks_summary = contest.get("tasks") or []
    tasks_by_id: dict[int, dict[str, Any]] = {
        int(t["taskId"]): t for t in tasks_summary if t.get("taskId") is not None
    }
    stats_tasks = (contest.get("statistics") or {}).get("tasks") or []
    stats_by_block: dict[int, dict[str, Any]] = {
        int(t["block_id"]): t for t in stats_tasks if t.get("block_id") is not None
    }

    my_result_by_block: dict[int, dict[str, Any]] = {}
    tasks_list = results_data.get("tasksList") or []
    students_rows = results_data.get("students") or []
    my_row = next((s for s in students_rows if str(s.get("id")) == str(user_id)), None)
    if my_row and isinstance(my_row.get("tasks"), list):
        for t_meta, t_cell in zip(tasks_list, my_row["tasks"]):
            bid = t_meta.get("blockId")
            if bid is not None:
                my_result_by_block[int(bid)] = t_cell

    results_meta_by_block: dict[int, dict[str, Any]] = {
        int(t["blockId"]): t for t in tasks_list if t.get("blockId") is not None
    }

    codes = _resolve_block_codes(blocks, problems_by_id, results_data)
    enriched_blocks: list[dict[str, Any]] = []
    for idx, (blk, code) in enumerate(zip(blocks, codes), start=1):
        bid = int(blk.get("id") or idx)
        pid = blk.get("problem_id")
        prob = problems_by_id.get(int(pid)) if pid is not None else None
        header = (prob or {}).get("taskHeaderData") or {}
        t_sum = tasks_by_id.get(int(pid)) if pid is not None else None
        r_meta = results_meta_by_block.get(bid)
        s_meta = stats_by_block.get(bid)
        my_cell = my_result_by_block.get(bid)

        solved_count = (
            (r_meta or {}).get("resolvesCount")
            if r_meta is not None
            else (t_sum or {}).get("solvedCount")
            if t_sum is not None
            else (s_meta or {}).get("solved_count")
            if s_meta is not None
            else (header.get("statistics") or {}).get("solvedCount")
        )
        total_count = (
            (r_meta or {}).get("attemptedCount")
            if r_meta is not None
            else (t_sum or {}).get("totalCount")
            if t_sum is not None
            else (s_meta or {}).get("attempted_count")
            if s_meta is not None
            else (header.get("statistics") or {}).get("totalCount")
        )

        raw_status = blk.get("status") or (t_sum or {}).get("status") or "not_started"
        is_solved = bool((my_cell and my_cell.get("isSolved")) or raw_status == "completed")
        wrong_attempts = (my_cell or {}).get("wrongAttempts")
        is_attempted = bool(
            (wrong_attempts is not None and wrong_attempts > 0)
            or raw_status in {"in_progress", "failed"}
        )

        if not is_solved and pid is not None:
            psubs = db.get_problem_submissions(user_id, lesson_id, int(pid)) or {}
            items = psubs.get("items") or []
            if any((it.get("status") or {}).get("type") == "accepted" for it in items):
                is_solved = True
            elif items:
                is_attempted = True

        enriched_blocks.append(
            {
                "index": idx,
                "order": blk.get("order") or idx,
                "code": code,
                "id": bid,
                "type": blk.get("type") or "task",
                "title": header.get("title") or blk.get("title") or f"Слайд {idx}",
                "short_title": header.get("shortTitle") or code,
                "problem_id": int(pid) if pid is not None else None,
                "contest_id": header.get("contestId"),
                "is_homework": bool(blk.get("is_homework") or blk.get("type") == "manual_task"),
                "status": raw_status,
                "is_solved": is_solved,
                "is_attempted": is_attempted,
                "wrong_attempts": wrong_attempts,
                "solved_count": solved_count,
                "total_count": total_count,
                "test_time": header.get("testTime"),
                "difficulty": header.get("difficulty"),
                "block": blk,
                "problem": prob,
            }
        )

    return {
        "contest": contest,
        "session_ctx": session_ctx,
        "lesson": lesson,
        "lesson_id": lesson_id,
        "lesson_assignment_id": contest.get("lesson_assignment_id") or (session_ctx.get("assignment") or {}).get("id"),
        "scope": scope,
        "blocks": enriched_blocks,
    }


async def _fetch_all_track_sessions(
    upstream: UpstreamClient,
    session: ProxySession,
    track_type: str,
    track_id: int,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Забирает все сессии трека по вкладкам list_status с пагинацией."""
    discovered: dict[int, dict[str, Any]] = {}
    for list_status in ("active", "archive", "debts"):
        page = 1
        while page <= 20:
            try:
                resp = await upstream.get_track_sessions(
                    session,
                    track_type,
                    track_id,
                    list_status=list_status,
                    page=page,
                    page_size=50,
                    timeout=SYNC_REQUEST_TIMEOUT_SECONDS,
                )
            except UpstreamAuthError:
                raise
            except UpstreamError as exc:
                if strict and _is_fatal_upstream_error(exc):
                    raise
                break
            items = resp.get("items") if isinstance(resp, dict) else (resp if isinstance(resp, list) else [])
            if not items:
                break
            for item in items:
                sid = item.get("id") or item.get("session_id")
                if sid is not None:
                    discovered[int(sid)] = item
            total = resp.get("total", 0) if isinstance(resp, dict) else len(items)
            if page * 50 >= total or len(items) < 50:
                break
            page += 1
    return list(discovered.values())


async def _fetch_calendar_sessions(
    upstream: UpstreamClient,
    session: ProxySession,
    *,
    strict: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Забирает доступные месяцы календаря для обнаружения всех сессий уроков."""
    calendar_days: list[dict[str, Any]] = []
    sessions_found: dict[int, dict[str, Any]] = {}

    async def _scan_direction(start_offset: int, step: int, limit: int) -> None:
        offset = start_offset
        empty_streak = 0
        for _ in range(limit):
            try:
                data = await upstream.get_calendar_month(
                    session, offset, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                )
            except UpstreamAuthError:
                raise
            except UpstreamError as exc:
                if strict and _is_fatal_upstream_error(exc):
                    raise
                break
            days = data.get("lessons") or []
            if days:
                empty_streak = 0
                calendar_days.extend(days)
                for day in days:
                    for les in day.get("lessons") or []:
                        sid = les.get("session_id")
                        if sid is not None:
                            sessions_found[int(sid)] = les
            else:
                empty_streak += 1
                if empty_streak >= 2:
                    break
            pag = data.get("pagination") or {}
            has_more = pag.get("has_prev") if step < 0 else pag.get("has_next")
            if not has_more:
                break
            offset += step

    await _scan_direction(0, -1, 10)
    await _scan_direction(1, 1, 2)
    return calendar_days, list(sessions_found.values())


async def _safe_call(coro: Any, default: Any, *, strict: bool = False) -> Any:
    """Выполняет запрос к upstream и подменяет некритичную ошибку на значение по умолчанию."""
    try:
        return await coro
    except UpstreamAuthError:
        raise
    except UpstreamError as exc:
        if strict and _is_fatal_upstream_error(exc):
            raise
        if isinstance(exc, UpstreamApiError) and exc.status_code in (403, 404):
            return default
        if strict:
            raise
        return default


def _collect_block_media_refs(block: dict[str, Any]) -> set[tuple[str, int, str]]:
    """Извлекает ссылки на встроенные изображения из одного блока урока."""
    refs: set[tuple[str, int, str]] = set()
    for item in (block.get("theory_contents") or []) + (block.get("manual_task_contents") or []):
        refs.update(extract_media_refs(item.get("content")))
    for q in block.get("questions") or []:
        refs.update(extract_media_refs(q))
    return refs


def _collect_problem_media_refs(prob: dict[str, Any]) -> set[tuple[str, int, str]]:
    """Извлекает ссылки на изображения из условия, форматов ввода/вывода и примечания задачи."""
    refs: set[tuple[str, int, str]] = set()
    header = prob.get("taskHeaderData") or {}
    for field_val in (
        header.get("statement"),
        header.get("input_format"),
        header.get("output_format"),
        (prob.get("note") or {}).get("text"),
    ):
        refs.update(extract_media_refs(field_val))
    return refs


async def _sync_one_media(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    kind: str,
    owner_id: int,
    media_id: str,
    *,
    sem: asyncio.Semaphore,
    force: bool = False,
    progress: SyncStatus | None = None,
) -> None:
    """Скачивает и кеширует одно встроенное изображение (или пропускает, если уже в кеше)."""
    cache_key = f"{kind}:{owner_id}:{media_id}"
    if not force and db.get_media(cache_key) is not None:
        if progress:
            progress.done += 1
        return
    async with sem:
        path = (
            f"/api/lessons/{owner_id}/inline-media/{media_id}"
            if kind == "lesson"
            else f"/api/problems/{owner_id}/statement-media/{media_id}"
        )
        try:
            resp = await upstream.request_raw(
                session, "GET", path, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
            )
            if resp.status_code < 400 and resp.content:
                ctype = resp.headers.get("content-type", "application/octet-stream")
                db.save_media(cache_key, ctype, resp.content)
        except UpstreamAuthError:
            raise
        except UpstreamError:
            pass
        finally:
            if progress:
                progress.done += 1


async def _sync_one_problem(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    problem_id: int,
    lesson_id: int,
    scope: str,
    *,
    sem: asyncio.Semaphore,
    progress: SyncStatus | None = None,
    strict: bool = False,
) -> tuple[int, set[tuple[str, int, str]]]:
    """Скачивает и кеширует условие одной задачи и возвращает ссылки на её медиа."""
    async with sem:
        try:
            prob = await upstream.get_problem(
                session,
                problem_id,
                lesson_id=lesson_id if lesson_id > 0 else None,
                scope=scope or None,
                timeout=SYNC_REQUEST_TIMEOUT_SECONDS,
            )
        except UpstreamAuthError:
            raise
        except UpstreamError as exc:
            if strict and _is_fatal_upstream_error(exc):
                raise
            if isinstance(exc, UpstreamApiError) and exc.status_code in (403, 404):
                logger.warning("Пропущена задача %s (код %s): %s", problem_id, exc.status_code, exc)
            elif strict:
                raise
            else:
                logger.warning("Пропущена задача %s: %s", problem_id, exc)
            if progress:
                progress.done += 1
            return 0, set()
        db.upsert_problem(session.user_id, problem_id, lesson_id, scope, prob)
        media_refs = _collect_problem_media_refs(prob)
        if progress:
            progress.done += 1
        return 1, media_refs


async def _sync_one_problem_subs(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    lesson_id: int,
    problem_id: int,
    assignment_id: int | None,
    session_id: int,
    *,
    sem: asyncio.Semaphore,
    progress: SyncStatus | None = None,
    strict: bool = False,
) -> None:
    """Скачивает и кеширует личные посылки пользователя по одной задаче."""
    async with sem:
        try:
            payload = await upstream.get_problem_submissions(
                session,
                lesson_id,
                problem_id,
                assignment_id,
                session_id,
                page=1,
                page_size=20,
                only_my=True,
                timeout=SYNC_REQUEST_TIMEOUT_SECONDS,
            )
            db.upsert_problem_submissions(session.user_id, lesson_id, problem_id, payload)
        except UpstreamAuthError:
            raise
        except UpstreamError as exc:
            if strict and _is_fatal_upstream_error(exc):
                raise
            if not (isinstance(exc, UpstreamApiError) and exc.status_code in (403, 404)) and strict:
                raise
        finally:
            if progress:
                progress.done += 1


async def _sync_one_session(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    sid: int,
    meta: dict[str, Any],
    *,
    tracks_by_key: dict[tuple[str, int], dict[str, Any]],
    sem: asyncio.Semaphore,
    progress: SyncStatus | None = None,
    raise_on_error: bool = False,
) -> tuple[
    int,
    dict[tuple[int, int, str], tuple[int, int, str]],
    set[tuple[int, int, int | None, int]],
    set[tuple[str, int, str]],
]:
    """Загружает одно занятие-контест в кеш и возвращает списки задач, посылок и медиа для докачки."""
    async with sem:
        try:
            ctx = await upstream.get_lesson_session_context(
                session, sid, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
            )
        except UpstreamAuthError:
            raise
        except UpstreamError as exc:
            if raise_on_error:
                raise
            logger.warning("Пропущена сессия %s: %s", sid, exc)
            if progress:
                progress.done += 1
            return 0, {}, set(), set()

        lesson = ctx.get("lesson") or {}
        assignment = ctx.get("assignment") or {}
        sess_obj = ctx.get("session") or {}
        lesson_id = int(lesson.get("id") or sess_obj.get("lesson_id") or 0)
        assignment_id = assignment.get("id") or sess_obj.get("lesson_assignment_id")
        scope = _derive_scope(ctx) or ""

        track_type = meta.get("track_type") or assignment.get("owner_type") or ""
        track_id = int(meta.get("track_id") or assignment.get("owner_id") or sess_obj.get("group_id") or 0)
        track_name = meta.get("track_name") or (tracks_by_key.get((track_type, track_id)) or {}).get("name") or ""
        title = lesson.get("title") or meta.get("title") or f"Занятие #{sid}"
        start_time = sess_obj.get("start_time") or meta.get("start_time")
        end_time = sess_obj.get("end_time") or meta.get("end_time")
        status = sess_obj.get("status") or meta.get("status") or ""

        tasks_data: list[dict[str, Any]] = []
        results_data: dict[str, Any] = {}
        submissions_data: dict[str, Any] = {}
        statistics_data: dict[str, Any] = {}

        if lesson_id > 0:
            tasks_data, results_data, submissions_data, statistics_data = await _gather_safe(
                _safe_call(
                    upstream.get_lesson_tasks(
                        session, lesson_id, assignment_id, sid, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                    ),
                    [],
                ),
                _safe_call(
                    upstream.get_lesson_results(
                        session, lesson_id, assignment_id, sid, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                    ),
                    {},
                ),
                _safe_call(
                    upstream.get_lesson_submissions(
                        session, lesson_id, assignment_id, sid, page=1, page_size=50, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                    ),
                    {},
                ),
                _safe_call(
                    upstream.get_lesson_statistics(
                        session, lesson_id, assignment_id, sid, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                    ),
                    {},
                ),
            )

        existing_contest = db.get_contest(session.user_id, sid)
        if existing_contest:
            if not tasks_data and existing_contest.get("tasks"):
                tasks_data = existing_contest["tasks"]
            if not results_data and existing_contest.get("results"):
                results_data = existing_contest["results"]
            if not submissions_data and existing_contest.get("submissions"):
                submissions_data = existing_contest["submissions"]
            if not statistics_data and existing_contest.get("statistics"):
                statistics_data = existing_contest["statistics"]

        db.upsert_contest(
            user_id=session.user_id,
            session_id=sid,
            track_type=track_type,
            track_id=track_id,
            track_name=track_name,
            lesson_id=lesson_id,
            lesson_assignment_id=assignment_id,
            title=title,
            start_time=start_time,
            end_time=end_time,
            status=status,
            session_data=ctx,
            tasks_data=tasks_data or [],
            results_data=results_data or {},
            submissions_data=submissions_data or {},
            statistics_data=statistics_data or {},
        )

        problem_jobs: dict[tuple[int, int, str], tuple[int, int, str]] = {}
        sub_jobs: set[tuple[int, int, int | None, int]] = set()
        media_jobs: set[tuple[str, int, str]] = set()
        for blk in lesson.get("blocks") or []:
            media_jobs.update(_collect_block_media_refs(blk))
            pid = blk.get("problem_id")
            if pid is not None:
                p_int = int(pid)
                problem_jobs[(p_int, lesson_id, scope)] = (p_int, lesson_id, scope)
                if lesson_id > 0 and (blk.get("type") or "task") == "task":
                    sub_jobs.add((lesson_id, p_int, assignment_id, sid))

        if progress:
            progress.done += 1
        return 1, problem_jobs, sub_jobs, media_jobs


async def _sync_sessions_and_assets(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    session_meta: dict[int, dict[str, Any]],
    *,
    tracks_by_key: dict[tuple[str, int], dict[str, Any]],
    progress: SyncStatus | None = None,
    force_media: bool = False,
    raise_on_session_error: bool = False,
) -> tuple[int, int, int]:
    """Синхронизирует набор занятий-контестов и связанные с ними задачи, посылки и медиа."""
    sem = asyncio.Semaphore(SYNC_CONCURRENCY)
    if progress:
        progress.phase = "Загрузка занятий (контестов)..."
        progress.done = 0
        progress.total = len(session_meta)

    session_results = await _gather_safe(
        *(
            _sync_one_session(
                db,
                upstream,
                session,
                sid,
                meta,
                tracks_by_key=tracks_by_key,
                sem=sem,
                progress=progress,
                raise_on_error=raise_on_session_error,
            )
            for sid, meta in session_meta.items()
        )
    )

    contests_count = 0
    problem_jobs: dict[tuple[int, int, str], tuple[int, int, str]] = {}
    sub_jobs: set[tuple[int, int, int | None, int]] = set()
    media_jobs: set[tuple[str, int, str]] = set()
    for cnt, p_jobs, s_jobs, m_jobs in session_results:
        contests_count += cnt
        problem_jobs.update(p_jobs)
        sub_jobs.update(s_jobs)
        media_jobs.update(m_jobs)

    if progress:
        progress.phase = "Загрузка условий и примеров задач..."
        progress.done = 0
        progress.total = len(problem_jobs)

    problem_results = await _gather_safe(
        *(
            _sync_one_problem(
                db,
                upstream,
                session,
                pid,
                lid,
                scope,
                sem=sem,
                progress=progress,
            )
            for pid, lid, scope in problem_jobs.values()
        )
    )

    problems_count = 0
    for p_cnt, p_media in problem_results:
        problems_count += p_cnt
        media_jobs.update(p_media)

    if progress:
        progress.phase = "Загрузка истории личных посылок и медиа..."
        progress.done = 0
        progress.total = len(sub_jobs) + len(media_jobs)

    await _gather_safe(
        *(
            _sync_one_problem_subs(
                db,
                upstream,
                session,
                lid,
                pid,
                aid,
                sid,
                sem=sem,
                progress=progress,
            )
            for lid, pid, aid, sid in sub_jobs
        ),
        *(
            _sync_one_media(
                db,
                upstream,
                session,
                kind,
                oid,
                mid,
                sem=sem,
                force=force_media,
                progress=progress,
            )
            for kind, oid, mid in media_jobs
        ),
    )
    return contests_count, problems_count, len(media_jobs)


async def sync_all_cache(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    *,
    progress: SyncStatus | None = None,
) -> dict[str, Any]:
    """Выполняет полную синхронизацию треков, контестов, ДЗ, условий задач и медиа в БД."""
    if progress:
        progress.phase = "Загрузка профиля и списка групп..."

    try:
        me = await upstream.get_me(session)
        if isinstance(me, dict):
            session.user = me
            db.update_session(session)
    except UpstreamAuthError:
        raise
    except UpstreamError as exc:
        logger.warning("Не удалось обновить профиль при синхронизации: %s", exc)
        if _is_fatal_upstream_error(exc):
            raise

    existing_meta = db.get_user_cache_meta(session.user_id) or {}
    existing_tracks = list(existing_meta.get("tracks") or [])
    existing_details = {
        (str(t.get("type") or "group"), int(t.get("id") or 0)): t.get("detail")
        for t in existing_tracks
        if t.get("detail")
    }

    tracks_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    had_tracks_success = False
    for status in ("active", "archived"):
        try:
            items = await upstream.get_learning_tracks(
                session, status, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
            )
            had_tracks_success = True
        except UpstreamAuthError:
            raise
        except UpstreamError as exc:
            if _is_fatal_upstream_error(exc):
                raise
            continue
        track_list = items if isinstance(items, list) else ((items or {}).get("items") or [])
        for item in track_list:
            ttype = str(item.get("type") or "group")
            tid = int(item.get("id") or 0)
            if tid <= 0:
                continue
            item_copy = dict(item)
            item_copy["track_status"] = status
            prev_detail = existing_details.get((ttype, tid))
            if prev_detail and not item_copy.get("detail"):
                item_copy["detail"] = prev_detail
            tracks_by_key[(ttype, tid)] = item_copy

    for grp in (session.user.get("groups") or []):
        gid = int(grp.get("id") or 0)
        if gid > 0 and ("group", gid) not in tracks_by_key:
            prev_detail = existing_details.get(("group", gid))
            tracks_by_key[("group", gid)] = {
                "type": "group",
                "id": gid,
                "name": grp.get("name") or f"Группа #{gid}",
                "subjects": [],
                "track_status": "active",
                **({"detail": prev_detail} if prev_detail else {}),
            }

    if not had_tracks_success and existing_tracks:
        for t in existing_tracks:
            ttype = str(t.get("type") or "group")
            tid = int(t.get("id") or 0)
            if (ttype, tid) not in tracks_by_key:
                tracks_by_key[(ttype, tid)] = dict(t)

    tracks: list[dict[str, Any]] = []
    session_meta: dict[int, dict[str, Any]] = {}

    for (ttype, tid), track in tracks_by_key.items():
        enriched_track = dict(track)
        try:
            detail = await upstream.get_track_detail(
                session, ttype, tid, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
            )
            enriched_track["detail"] = detail
        except UpstreamAuthError:
            raise
        except UpstreamError:
            pass
        tracks.append(enriched_track)

        for item in await _fetch_all_track_sessions(upstream, session, ttype, tid, strict=True):
            sid = int(item.get("id") or item.get("session_id") or 0)
            if sid > 0:
                session_meta[sid] = {
                    "track_type": ttype,
                    "track_id": tid,
                    "track_name": track.get("name") or f"{ttype}:{tid}",
                    "title": item.get("lesson_title") or item.get("custom_title") or "",
                    "start_time": item.get("start_time"),
                    "end_time": item.get("end_time"),
                    "status": item.get("status") or "",
                }

    if progress:
        progress.phase = "Загрузка календаря и домашних заданий..."

    calendar_days, calendar_lessons = await _fetch_calendar_sessions(upstream, session, strict=True)
    for les in calendar_lessons:
        sid = int(les.get("session_id") or 0)
        if sid <= 0:
            continue
        ctx = les.get("context") or {}
        ttype = str(ctx.get("track_type") or les.get("type") or "")
        tid = int(ctx.get("track_id") or ctx.get("group_id") or 0)
        tname = ctx.get("group_name") or (tracks_by_key.get((ttype, tid)) or {}).get("name") or ""
        if sid not in session_meta:
            session_meta[sid] = {
                "track_type": ttype,
                "track_id": tid,
                "track_name": tname,
                "title": les.get("name") or les.get("topic_name") or "",
                "start_time": les.get("start_time"),
                "end_time": les.get("end_time"),
                "status": les.get("status") or "",
            }

    all_homeworks: list[dict[str, Any]] = []
    seen_hw_ids: set[int] = set()
    had_hw_success = False
    for hw_status in ("pending", "debt", "completed"):
        page = 1
        while page <= 10:
            try:
                hw_resp = await upstream.get_homeworks(
                    session, hw_status, page=page, page_size=50, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                )
                had_hw_success = True
            except UpstreamAuthError:
                raise
            except UpstreamError as exc:
                if _is_fatal_upstream_error(exc):
                    raise
                break
            items = hw_resp.get("items") or []
            for hw in items:
                hid = int(hw.get("id") or 0)
                if hid not in seen_hw_ids:
                    seen_hw_ids.add(hid)
                    all_homeworks.append(hw)
                sid = int(hw.get("sessionId") or 0)
                if sid > 0 and sid not in session_meta:
                    ttype = str(hw.get("trackType") or "group")
                    tid = int(hw.get("groupId") or hw.get("studentId") or 0)
                    session_meta[sid] = {
                        "track_type": ttype,
                        "track_id": tid,
                        "track_name": (tracks_by_key.get((ttype, tid)) or {}).get("name") or "",
                        "title": hw.get("lessonTitle") or "",
                        "start_time": hw.get("startTime"),
                        "end_time": None,
                        "status": "",
                    }
            total = int(hw_resp.get("total") or 0)
            if page * 50 >= total or len(items) < 50:
                break
            page += 1

    if not had_hw_success and existing_meta.get("homeworks"):
        all_homeworks = existing_meta["homeworks"]

    try:
        hw_stats = await upstream.get_homeworks_statistics(session, timeout=SYNC_REQUEST_TIMEOUT_SECONDS)
    except UpstreamAuthError:
        raise
    except UpstreamError as exc:
        if isinstance(exc, UpstreamApiError) and exc.status_code in (403, 404):
            hw_stats = existing_meta.get("homeworks_stats") or {}
        elif _is_fatal_upstream_error(exc):
            raise
        else:
            hw_stats = existing_meta.get("homeworks_stats") or {}

    try:
        courses = await upstream.get_course_enrollments_my(session, timeout=SYNC_REQUEST_TIMEOUT_SECONDS)
    except UpstreamAuthError:
        raise
    except UpstreamError as exc:
        if isinstance(exc, UpstreamApiError) and exc.status_code in (403, 404):
            courses = existing_meta.get("courses") or []
        elif _is_fatal_upstream_error(exc):
            raise
        else:
            courses = existing_meta.get("courses") or []

    contests_count, problems_count, media_count = await _sync_sessions_and_assets(
        db,
        upstream,
        session,
        session_meta,
        tracks_by_key=tracks_by_key,
        progress=progress,
    )

    summary = {
        "mode": "all",
        "tracks_count": len(tracks),
        "contests_count": contests_count,
        "problems_count": problems_count,
        "homeworks_count": len(all_homeworks),
        "media_count": media_count,
    }
    synced_at = db.save_user_cache_meta(
        user_id=session.user_id,
        tracks=tracks,
        homeworks=all_homeworks,
        homeworks_stats=hw_stats,
        courses=courses or [],
        calendar=calendar_days,
        sync_summary=summary,
    )
    summary["synced_at"] = synced_at
    logger.info("Синхронизация завершена для user_id=%s: %s", session.user_id, summary)
    return summary


async def sync_group_cache(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    track_type: str,
    track_id: int,
    *,
    progress: SyncStatus | None = None,
) -> dict[str, Any]:
    """Локально обновляет кеш только одной группы (трека): её занятия, задачи, посылки и медиа."""
    if progress:
        progress.phase = f"Загрузка занятий группы #{track_id}..."

    meta_cache = db.get_user_cache_meta(session.user_id) or {}
    existing_track = next(
        (
            t
            for t in (meta_cache.get("tracks") or [])
            if str(t.get("type") or "group") == track_type and int(t.get("id") or 0) == track_id
        ),
        None,
    )
    track_name = (existing_track or {}).get("name") or f"Группа #{track_id}"
    updated_track: dict[str, Any] = dict(
        existing_track or {"type": track_type, "id": track_id, "name": track_name, "subjects": [], "track_status": "active"}
    )
    try:
        detail = await upstream.get_track_detail(
            session, track_type, track_id, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
        )
        updated_track["detail"] = detail
        if isinstance(detail, dict) and detail.get("name"):
            track_name = str(detail["name"])
            updated_track["name"] = track_name
    except UpstreamAuthError:
        raise
    except UpstreamError:
        pass

    tracks_by_key = {(track_type, track_id): updated_track}
    session_meta: dict[int, dict[str, Any]] = {}
    for item in await _fetch_all_track_sessions(upstream, session, track_type, track_id, strict=True):
        sid = int(item.get("id") or item.get("session_id") or 0)
        if sid > 0:
            session_meta[sid] = {
                "track_type": track_type,
                "track_id": track_id,
                "track_name": track_name,
                "title": item.get("lesson_title") or item.get("custom_title") or "",
                "start_time": item.get("start_time"),
                "end_time": item.get("end_time"),
                "status": item.get("status") or "",
            }

    contests_count, problems_count, media_count = await _sync_sessions_and_assets(
        db,
        upstream,
        session,
        session_meta,
        tracks_by_key=tracks_by_key,
        progress=progress,
    )
    db.update_user_cache_counts(session.user_id, updated_track=updated_track)
    summary = {
        "mode": "group",
        "group_name": track_name,
        "contests_count": contests_count,
        "problems_count": problems_count,
        "media_count": media_count,
    }
    logger.info("Локальная синхронизация группы %s:%s завершена: %s", track_type, track_id, summary)
    return summary


async def refresh_contest_cache(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    session_id: int,
) -> dict[str, Any]:
    """Локально обновляет весь кеш одного контеста: задачи, примеры, посылки, результаты и медиа."""
    existing = db.get_contest(session.user_id, session_id)
    meta = {
        "track_type": (existing or {}).get("track_type") or "",
        "track_id": (existing or {}).get("track_id") or 0,
        "track_name": (existing or {}).get("track_name") or "",
        "title": (existing or {}).get("title") or "",
        "start_time": (existing or {}).get("start_time"),
        "end_time": (existing or {}).get("end_time"),
        "status": (existing or {}).get("status") or "",
    }
    contests_count, problems_count, media_count = await _sync_sessions_and_assets(
        db,
        upstream,
        session,
        {session_id: meta},
        tracks_by_key={},
        force_media=True,
        raise_on_session_error=True,
    )
    db.update_user_cache_counts(session.user_id)
    return {
        "session_id": session_id,
        "contests_count": contests_count,
        "problems_count": problems_count,
        "media_count": media_count,
    }


async def refresh_problem_cache(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    session_id: int,
    code: str,
    *,
    strict: bool = False,
) -> dict[str, Any] | None:
    """Локально обновляет кеш одной задачи/слайда контеста без перекачивания других задач и групп."""
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return None

    try:
        session_ctx = await upstream.get_lesson_session_context(
            session, session_id, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
        )
    except UpstreamAuthError:
        raise
    except UpstreamError as exc:
        if strict and _is_fatal_upstream_error(exc):
            raise
        if strict and not (isinstance(exc, UpstreamApiError) and exc.status_code in (403, 404)):
            raise
        session_ctx = contest.get("session") or {}

    lesson = session_ctx.get("lesson") or {}
    assignment = session_ctx.get("assignment") or {}
    sess_obj = session_ctx.get("session") or {}
    lesson_id = int(lesson.get("id") or sess_obj.get("lesson_id") or contest.get("lesson_id") or 0)
    assignment_id = assignment.get("id") or sess_obj.get("lesson_assignment_id") or contest.get("lesson_assignment_id")
    scope = _derive_scope(session_ctx) or ""

    tasks_data: list[dict[str, Any]] | None = None
    results_data: dict[str, Any] | None = None
    if lesson_id > 0:
        tasks_data, results_data = await _gather_safe(
            _safe_call(
                upstream.get_lesson_tasks(
                    session, lesson_id, assignment_id, session_id, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                ),
                None,
                strict=strict,
            ),
            _safe_call(
                upstream.get_lesson_results(
                    session, lesson_id, assignment_id, session_id, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                ),
                None,
                strict=strict,
            ),
        )

    db.update_contest_dynamic(
        session.user_id,
        session_id,
        session_data=session_ctx,
        tasks_data=tasks_data,
        results_data=results_data,
    )

    updated_contest = db.get_contest(session.user_id, session_id) or contest
    view = build_contest_view_data(db, session.user_id, updated_contest)
    blocks = view["blocks"]
    target_blk = next((b for b in blocks if b["code"].lower() == code.lower()), None)
    if target_blk is None:
        target_blk = next(
            (
                b
                for b in blocks
                if (b["problem_id"] is not None and str(b["problem_id"]) == code) or str(b["id"]) == code
            ),
            None,
        )
    if target_blk is None:
        return None

    sem = asyncio.Semaphore(SYNC_CONCURRENCY)
    media_jobs = _collect_block_media_refs(target_blk["block"])
    pid = target_blk["problem_id"]
    if pid is not None:
        _, prob_media = await _sync_one_problem(
            db,
            upstream,
            session,
            int(pid),
            lesson_id,
            scope,
            sem=sem,
            strict=strict,
        )
        media_jobs.update(prob_media)
        if lesson_id > 0 and target_blk["type"] == "task":
            await _sync_one_problem_subs(
                db,
                upstream,
                session,
                lesson_id,
                int(pid),
                assignment_id,
                session_id,
                sem=sem,
                strict=strict,
            )

    if media_jobs:
        force_media = False if strict else True
        await _gather_safe(
            *(
                _sync_one_media(
                    db,
                    upstream,
                    session,
                    kind,
                    oid,
                    mid,
                    sem=sem,
                    force=force_media,
                )
                for kind, oid, mid in media_jobs
            )
        )
    db.update_user_cache_counts(session.user_id)
    return {"code": target_blk["code"], "title": target_blk["title"]}


async def refresh_contest_dynamic_data(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    session_id: int,
    *,
    problem_id: int | None = None,
    strict: bool = False,
) -> dict[str, Any] | None:
    """Точечно обновляет посылки, результаты и статистику контеста с поддержкой строгого режима."""
    contest = db.get_contest(session.user_id, session_id)
    if contest is None:
        return None
    lesson_id = int(contest.get("lesson_id") or 0)
    assignment_id = contest.get("lesson_assignment_id")

    async def _fetch_field(coro: Any) -> Any:
        try:
            return await coro
        except UpstreamAuthError:
            raise
        except UpstreamError as exc:
            if strict and _is_fatal_upstream_error(exc):
                raise
            if isinstance(exc, UpstreamApiError) and exc.status_code in (403, 404):
                return None
            if strict:
                raise
            return None

    session_ctx = await _fetch_field(
        upstream.get_lesson_session_context(session, session_id, timeout=SYNC_REQUEST_TIMEOUT_SECONDS)
    )
    if session_ctx:
        lesson = session_ctx.get("lesson") or {}
        assignment = session_ctx.get("assignment") or {}
        sess_obj = session_ctx.get("session") or {}
        lesson_id = int(lesson.get("id") or sess_obj.get("lesson_id") or lesson_id)
        assignment_id = assignment.get("id") or sess_obj.get("lesson_assignment_id") or assignment_id

    tasks_data = None
    results_data = None
    submissions_data = None
    statistics_data = None

    if lesson_id > 0:
        tasks_data, results_data, submissions_data, statistics_data = await _gather_safe(
            _fetch_field(
                upstream.get_lesson_tasks(
                    session, lesson_id, assignment_id, session_id, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                )
            ),
            _fetch_field(
                upstream.get_lesson_results(
                    session, lesson_id, assignment_id, session_id, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                )
            ),
            _fetch_field(
                upstream.get_lesson_submissions(
                    session, lesson_id, assignment_id, session_id, page=1, page_size=50, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                )
            ),
            _fetch_field(
                upstream.get_lesson_statistics(
                    session, lesson_id, assignment_id, session_id, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                )
            ),
        )

        if problem_id is not None:
            psubs = await _fetch_field(
                upstream.get_problem_submissions(
                    session,
                    lesson_id,
                    problem_id,
                    assignment_id,
                    session_id,
                    page=1,
                    page_size=20,
                    only_my=True,
                    timeout=SYNC_REQUEST_TIMEOUT_SECONDS,
                )
            )
            if psubs is not None:
                db.upsert_problem_submissions(session.user_id, lesson_id, problem_id, psubs)

    db.update_contest_dynamic(
        session.user_id,
        session_id,
        session_data=session_ctx,
        tasks_data=tasks_data,
        results_data=results_data,
        submissions_data=submissions_data,
        statistics_data=statistics_data,
    )
    return db.get_contest(session.user_id, session_id)


async def refresh_page_catalog(
    db: ProxyDatabase,
    upstream: UpstreamClient,
    session: ProxySession,
    section: Literal["groups", "homeworks", "schedule", "contests"],
    *,
    track: tuple[str, int] | None = None,
) -> None:
    """Точечно обновляет выбранную секцию каталога без изменения даты синхронизации."""
    if section == "groups":
        meta = db.get_user_cache_meta(session.user_id) or {}
        existing_tracks = list(meta.get("tracks") or [])
        existing_details = {
            (str(t.get("type") or "group"), int(t.get("id") or 0)): t.get("detail")
            for t in existing_tracks
            if t.get("detail")
        }

        active_tracks, archived_tracks = await _gather_safe(
            upstream.get_learning_tracks(session, "active", timeout=SYNC_REQUEST_TIMEOUT_SECONDS),
            upstream.get_learning_tracks(session, "archived", timeout=SYNC_REQUEST_TIMEOUT_SECONDS),
        )

        tracks_by_key: dict[tuple[str, int], dict[str, Any]] = {}
        for status_name, items in [("active", active_tracks), ("archived", archived_tracks)]:
            track_list = items if isinstance(items, list) else ((items or {}).get("items") or [])
            for item in track_list:
                ttype = str(item.get("type") or "group")
                tid = int(item.get("id") or 0)
                if tid <= 0:
                    continue
                item_copy = dict(item)
                item_copy["track_status"] = status_name
                prev_detail = existing_details.get((ttype, tid))
                if prev_detail and not item_copy.get("detail"):
                    item_copy["detail"] = prev_detail
                tracks_by_key[(ttype, tid)] = item_copy

        for grp in (session.user.get("groups") or []):
            gid = int(grp.get("id") or 0)
            if gid > 0 and ("group", gid) not in tracks_by_key:
                prev_detail = existing_details.get(("group", gid))
                tracks_by_key[("group", gid)] = {
                    "type": "group",
                    "id": gid,
                    "name": grp.get("name") or f"Группа #{gid}",
                    "subjects": [],
                    "track_status": "active",
                    **({"detail": prev_detail} if prev_detail else {}),
                }

        sem = asyncio.Semaphore(SYNC_CONCURRENCY)

        async def _fetch_detail(tt: str, ti: int, tr: dict[str, Any]) -> None:
            async with sem:
                try:
                    det = await upstream.get_track_detail(
                        session, tt, ti, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                    )
                    tr["detail"] = det
                except UpstreamAuthError:
                    raise
                except UpstreamError:
                    pass

        await _gather_safe(
            *(
                _fetch_detail(ttype, tid, tr)
                for (ttype, tid), tr in tracks_by_key.items()
            )
        )

        tracks_list = list(tracks_by_key.values())
        db.update_cache_catalog(session.user_id, tracks=tracks_list)
        return

    if section == "homeworks":
        meta = db.get_user_cache_meta(session.user_id) or {}
        all_homeworks: list[dict[str, Any]] = []
        seen_hw_ids: set[int] = set()
        for hw_status in ("pending", "debt", "completed"):
            page = 1
            while page <= 10:
                hw_resp = await upstream.get_homeworks(
                    session, hw_status, page=page, page_size=50, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                )
                items = hw_resp.get("items") or []
                for hw in items:
                    hid = int(hw.get("id") or 0)
                    if hid not in seen_hw_ids:
                        seen_hw_ids.add(hid)
                        all_homeworks.append(hw)
                total = int(hw_resp.get("total") or 0)
                if page * 50 >= total or len(items) < 50:
                    break
                page += 1

        try:
            hw_stats = await upstream.get_homeworks_statistics(session, timeout=SYNC_REQUEST_TIMEOUT_SECONDS)
        except UpstreamAuthError:
            raise
        except UpstreamError as exc:
            if isinstance(exc, UpstreamApiError) and exc.status_code in (403, 404):
                hw_stats = meta.get("homeworks_stats") or {}
            else:
                raise

        db.update_cache_catalog(
            session.user_id,
            homeworks=all_homeworks,
            homeworks_stats=hw_stats,
        )
        return

    if section == "schedule":
        calendar_days, _ = await _fetch_calendar_sessions(upstream, session, strict=True)
        db.update_cache_catalog(
            session.user_id,
            calendar=calendar_days,
        )
        return

    if section == "contests":
        meta = db.get_user_cache_meta(session.user_id) or {}
        tracks_to_check: list[tuple[str, int, str]] = []
        known_tracks = meta.get("tracks") or []
        tracks_by_key = {
            (str(t.get("type") or "group"), int(t.get("id") or 0)): t.get("name") or ""
            for t in known_tracks
        }

        if track is not None:
            tname = tracks_by_key.get(track) or f"{track[0]}:{track[1]}"
            tracks_to_check.append((track[0], track[1], tname))
        else:
            for t in known_tracks:
                ttype = str(t.get("type") or "group")
                tid = int(t.get("id") or 0)
                if tid > 0:
                    tracks_to_check.append((ttype, tid, t.get("name") or f"{ttype}:{tid}"))

        sem = asyncio.Semaphore(SYNC_CONCURRENCY)

        async def _sync_track_contests(ttype: str, tid: int, tname: str) -> None:
            sessions_list = await _fetch_all_track_sessions(upstream, session, ttype, tid, strict=True)
            for item in sessions_list:
                sid = int(item.get("id") or item.get("session_id") or 0)
                if sid <= 0:
                    continue
                existing_contest = db.get_contest(session.user_id, sid)
                if existing_contest is not None:
                    title = item.get("lesson_title") or item.get("custom_title") or existing_contest.get("title") or ""
                    start_time = item.get("start_time") or existing_contest.get("start_time")
                    end_time = item.get("end_time") or existing_contest.get("end_time")
                    status = item.get("status") or existing_contest.get("status") or ""
                    db.upsert_contest(
                        user_id=session.user_id,
                        session_id=sid,
                        track_type=ttype,
                        track_id=tid,
                        track_name=tname,
                        lesson_id=int(item.get("lesson_id") or existing_contest.get("lesson_id") or 0),
                        lesson_assignment_id=item.get("lesson_assignment_id") or existing_contest.get("lesson_assignment_id"),
                        title=title,
                        start_time=start_time,
                        end_time=end_time,
                        status=status,
                        session_data=existing_contest.get("session") or {},
                        tasks_data=existing_contest.get("tasks") or [],
                        results_data=existing_contest.get("results") or {},
                        submissions_data=existing_contest.get("submissions") or {},
                        statistics_data=existing_contest.get("statistics") or {},
                    )
                else:
                    async with sem:
                        try:
                            ctx = await upstream.get_lesson_session_context(
                                session, sid, timeout=SYNC_REQUEST_TIMEOUT_SECONDS
                            )
                        except UpstreamAuthError:
                            raise
                        except UpstreamError as exc:
                            if _is_fatal_upstream_error(exc):
                                raise
                            continue
                        lesson = ctx.get("lesson") or {}
                        assignment = ctx.get("assignment") or {}
                        sess_obj = ctx.get("session") or {}
                        lesson_id = int(lesson.get("id") or sess_obj.get("lesson_id") or item.get("lesson_id") or 0)
                        assignment_id = assignment.get("id") or sess_obj.get("lesson_assignment_id") or item.get("lesson_assignment_id")
                        title = lesson.get("title") or item.get("lesson_title") or item.get("custom_title") or f"Занятие #{sid}"
                        start_time = sess_obj.get("start_time") or item.get("start_time")
                        end_time = sess_obj.get("end_time") or item.get("end_time")
                        status = sess_obj.get("status") or item.get("status") or ""
                        db.upsert_contest(
                            user_id=session.user_id,
                            session_id=sid,
                            track_type=ttype,
                            track_id=tid,
                            track_name=tname,
                            lesson_id=lesson_id,
                            lesson_assignment_id=assignment_id,
                            title=title,
                            start_time=start_time,
                            end_time=end_time,
                            status=status,
                            session_data=ctx,
                            tasks_data=[],
                            results_data={},
                            submissions_data={},
                            statistics_data={},
                        )

        await _gather_safe(
            *(
                _sync_track_contests(ttype, tid, tname)
                for ttype, tid, tname in tracks_to_check
            )
        )
        db.update_user_cache_counts(session.user_id)
        return
