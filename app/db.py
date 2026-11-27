"""Локальное хранилище (PostgreSQL или SQLite) для сессий, кеша каталога, задач и медиа."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.config import DATABASE_URL, DB_PATH
from app.models import PendingSubmission, ProxySession

DEFAULT_CACHE_REFRESH_HOURS: int = 6


def _utc_now_iso() -> str:
    """Возвращает текущее UTC-время в формате ISO-8601."""
    return datetime.now(timezone.utc).isoformat()


def _sanitize_json_str(raw: str) -> str:
    """Удаляет нулевые байты, несовместимые с PostgreSQL TEXT/JSONB."""
    return raw.replace("\x00", "")


def _decode_json(value: Any) -> Any:
    """Преобразует сохранённое JSON/JSONB значение в объект Python."""
    if isinstance(value, str):
        return json.loads(value)
    return value


class ProxyDatabase:
    """Обёртка над PostgreSQL (пул psycopg) или SQLite для хранения сессий и кеша youit-edu.ru."""

    def __init__(self, dsn: str | Path | None = None, db_path: Path | None = None) -> None:
        if isinstance(dsn, Path):
            db_path = dsn
            dsn = None
        effective_dsn = (dsn if dsn is not None else ("" if db_path is not None else DATABASE_URL)).strip()
        self._is_postgres = effective_dsn.startswith(("postgres://", "postgresql://"))
        self._dsn = effective_dsn
        self._pool: ConnectionPool[psycopg.Connection[Any]] | None = None
        self.db_path = db_path or DB_PATH

        if self._is_postgres:
            self._pool = ConnectionPool(
                conninfo=self._dsn,
                min_size=1,
                max_size=20,
                kwargs={"row_factory": dict_row},
                open=True,
            )
        else:
            if effective_dsn.startswith("sqlite:///"):
                self.db_path = Path(effective_dsn[len("sqlite:///") :])
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def close(self) -> None:
        """Закрывает пул соединений с PostgreSQL при остановке приложения."""
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    def _sql(self, query: str) -> str:
        """Приводит плейсхолдеры %s к виду драйвера (%s для PostgreSQL, ? для SQLite)."""
        return query if self._is_postgres else query.replace("%s", "?")

    def _json_param(self, value: Any) -> Any:
        """Готовит JSON/JSONB параметр без нулевых байтов для выбранной БД."""
        cleaned_str = _sanitize_json_str(json.dumps(value, ensure_ascii=False))
        if self._is_postgres:
            return Jsonb(json.loads(cleaned_str))
        return cleaned_str

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        """Открывает соединение в транзакции (из пула PostgreSQL или SQLite с закрытием)."""
        if self._pool is not None:
            with self._pool.connection() as conn:
                yield conn
            return

        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        json_type = "JSONB" if self._is_postgres else "TEXT"
        blob_type = "BYTEA" if self._is_postgres else "BLOB"
        schema_sql = f"""
        CREATE TABLE IF NOT EXISTS sessions (
            proxy_sid TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            active_role TEXT NOT NULL DEFAULT 'student',
            roles_json {json_type} NOT NULL DEFAULT '[]',
            user_json {json_type} NOT NULL DEFAULT '{{}}',
            cookies_json {json_type} NOT NULL DEFAULT '{{}}',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_cache_meta (
            user_id BIGINT PRIMARY KEY,
            synced_at TEXT NOT NULL,
            tracks_json {json_type} NOT NULL DEFAULT '[]',
            homeworks_json {json_type} NOT NULL DEFAULT '[]',
            homeworks_stats_json {json_type} NOT NULL DEFAULT '{{}}',
            courses_json {json_type} NOT NULL DEFAULT '[]',
            calendar_json {json_type} NOT NULL DEFAULT '[]',
            sync_summary_json {json_type} NOT NULL DEFAULT '{{}}'
        );

        CREATE TABLE IF NOT EXISTS contests_cache (
            user_id BIGINT NOT NULL,
            session_id BIGINT NOT NULL,
            track_type TEXT NOT NULL DEFAULT '',
            track_id BIGINT NOT NULL DEFAULT 0,
            track_name TEXT NOT NULL DEFAULT '',
            lesson_id BIGINT NOT NULL DEFAULT 0,
            lesson_assignment_id BIGINT,
            title TEXT NOT NULL DEFAULT '',
            start_time TEXT,
            end_time TEXT,
            status TEXT NOT NULL DEFAULT '',
            session_json {json_type} NOT NULL,
            tasks_json {json_type} NOT NULL DEFAULT '[]',
            results_json {json_type} NOT NULL DEFAULT '{{}}',
            submissions_json {json_type} NOT NULL DEFAULT '{{}}',
            statistics_json {json_type} NOT NULL DEFAULT '{{}}',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, session_id)
        );

        CREATE TABLE IF NOT EXISTS problems_cache (
            user_id BIGINT NOT NULL,
            problem_id BIGINT NOT NULL,
            lesson_id BIGINT NOT NULL DEFAULT 0,
            scope TEXT NOT NULL DEFAULT '',
            problem_json {json_type} NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, problem_id, lesson_id, scope)
        );

        CREATE TABLE IF NOT EXISTS problem_submissions_cache (
            user_id BIGINT NOT NULL,
            lesson_id BIGINT NOT NULL,
            problem_id BIGINT NOT NULL,
            payload_json {json_type} NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, lesson_id, problem_id)
        );

        CREATE TABLE IF NOT EXISTS submission_details_cache (
            user_id BIGINT NOT NULL,
            contest_id BIGINT NOT NULL,
            submission_id TEXT NOT NULL,
            summary_json {json_type} NOT NULL DEFAULT '{{}}',
            details_json {json_type} NOT NULL DEFAULT '{{}}',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, contest_id, submission_id)
        );

        CREATE TABLE IF NOT EXISTS pending_submissions (
            user_id BIGINT NOT NULL,
            contest_id BIGINT NOT NULL,
            submission_id TEXT NOT NULL,
            session_id BIGINT NOT NULL,
            PRIMARY KEY (user_id, contest_id, submission_id)
        );

        CREATE TABLE IF NOT EXISTS media_cache (
            cache_key TEXT PRIMARY KEY,
            content_type TEXT NOT NULL,
            data {blob_type} NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_profile_settings (
            user_id BIGINT PRIMARY KEY,
            cache_refresh_hours INTEGER NOT NULL DEFAULT 6,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS quiz_states (
            user_id BIGINT NOT NULL,
            session_id BIGINT NOT NULL,
            block_id BIGINT NOT NULL,
            state_json {json_type} NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, session_id, block_id)
        );
        """
        with self._connect() as conn:
            if self._is_postgres:
                conn.execute(schema_sql)
            else:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.executescript(schema_sql)

    # ------------------------------------------------------------------ Сессии
    def save_session(self, session: ProxySession) -> None:
        """Сохраняет или обновляет сессию прокси."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._sql(
                    """
                    INSERT INTO sessions (
                        proxy_sid, user_id, active_role, roles_json,
                        user_json, cookies_json, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(proxy_sid) DO UPDATE SET
                        user_id = excluded.user_id,
                        active_role = excluded.active_role,
                        roles_json = excluded.roles_json,
                        user_json = excluded.user_json,
                        cookies_json = excluded.cookies_json,
                        updated_at = excluded.updated_at
                    """
                ),
                (
                    session.proxy_sid,
                    session.user_id,
                    session.active_role,
                    self._json_param(session.roles),
                    self._json_param(session.user),
                    self._json_param(session.cookies),
                    now,
                ),
            )

    def get_session(self, proxy_sid: str) -> ProxySession | None:
        """Возвращает сессию по идентификатору cookie или None."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql("SELECT * FROM sessions WHERE proxy_sid = %s"),
                (proxy_sid,),
            ).fetchone()
        if row is None:
            return None
        return ProxySession(
            proxy_sid=row["proxy_sid"],
            user_id=int(row["user_id"]),
            active_role=row["active_role"],
            roles=_decode_json(row["roles_json"]),
            user=_decode_json(row["user_json"]),
            cookies=_decode_json(row["cookies_json"]),
            updated_at=row["updated_at"],
        )

    def delete_session(self, proxy_sid: str) -> None:
        """Удаляет локальную сессию при выходе пользователя."""
        with self._connect() as conn:
            conn.execute(self._sql("DELETE FROM sessions WHERE proxy_sid = %s"), (proxy_sid,))

    def update_session(self, session: ProxySession) -> None:
        """Обновляет существующую сессию пользователя без восстановления удалённых записей."""
        now = _utc_now_iso()
        session.updated_at = now
        with self._connect() as conn:
            conn.execute(
                self._sql(
                    """
                    UPDATE sessions
                    SET user_id = %s,
                        active_role = %s,
                        roles_json = %s,
                        user_json = %s,
                        cookies_json = %s,
                        updated_at = %s
                    WHERE proxy_sid = %s
                    """
                ),
                (
                    session.user_id,
                    session.active_role,
                    self._json_param(session.roles),
                    self._json_param(session.user),
                    self._json_param(session.cookies),
                    now,
                    session.proxy_sid,
                ),
            )

    # ------------------------------------------------------------ Мета-кеш
    def has_user_cache(self, user_id: int) -> bool:
        """Проверяет, есть ли уже сохранённый кеш для пользователя."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql("SELECT 1 AS ok FROM user_cache_meta WHERE user_id = %s"),
                (user_id,),
            ).fetchone()
        return row is not None

    def get_user_cache_meta(self, user_id: int) -> dict[str, Any] | None:
        """Возвращает сохранённые треки, ДЗ, курсы и дату синхронизации."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql("SELECT * FROM user_cache_meta WHERE user_id = %s"),
                (user_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "user_id": int(row["user_id"]),
            "synced_at": row["synced_at"],
            "tracks": _decode_json(row["tracks_json"]),
            "homeworks": _decode_json(row["homeworks_json"]),
            "homeworks_stats": _decode_json(row["homeworks_stats_json"]),
            "courses": _decode_json(row["courses_json"]),
            "calendar": _decode_json(row["calendar_json"]),
            "sync_summary": _decode_json(row["sync_summary_json"]),
        }

    def save_user_cache_meta(
        self,
        user_id: int,
        tracks: list[dict[str, Any]],
        homeworks: list[dict[str, Any]],
        homeworks_stats: dict[str, Any],
        courses: list[dict[str, Any]],
        calendar: list[dict[str, Any]],
        sync_summary: dict[str, Any],
    ) -> str:
        """Сохраняет верхнеуровневый каталог пользователя в кеш."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._sql(
                    """
                    INSERT INTO user_cache_meta (
                        user_id, synced_at, tracks_json, homeworks_json,
                        homeworks_stats_json, courses_json, calendar_json, sync_summary_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(user_id) DO UPDATE SET
                        synced_at = excluded.synced_at,
                        tracks_json = excluded.tracks_json,
                        homeworks_json = excluded.homeworks_json,
                        homeworks_stats_json = excluded.homeworks_stats_json,
                        courses_json = excluded.courses_json,
                        calendar_json = excluded.calendar_json,
                        sync_summary_json = excluded.sync_summary_json
                    """
                ),
                (
                    user_id,
                    now,
                    self._json_param(tracks),
                    self._json_param(homeworks),
                    self._json_param(homeworks_stats),
                    self._json_param(courses),
                    self._json_param(calendar),
                    self._json_param(sync_summary),
                ),
            )
        return now

    def update_user_cache_counts(
        self,
        user_id: int,
        *,
        updated_track: dict[str, Any] | None = None,
    ) -> None:
        """Обновляет счётчики кеша и (опционально) одну группу без сброса остального каталога."""
        meta = self.get_user_cache_meta(user_id)
        if meta is None and updated_track is None:
            return
        tracks: list[dict[str, Any]] = list((meta or {}).get("tracks") or [])
        if updated_track is not None:
            ttype = str(updated_track.get("type") or "group")
            tid = int(updated_track.get("id") or 0)
            replaced = False
            for idx, existing in enumerate(tracks):
                if str(existing.get("type") or "group") == ttype and int(existing.get("id") or 0) == tid:
                    merged = dict(existing)
                    merged.update(updated_track)
                    tracks[idx] = merged
                    replaced = True
                    break
            if not replaced:
                tracks.append(updated_track)

        with self._connect() as conn:
            contests_row = conn.execute(
                self._sql("SELECT COUNT(*) AS cnt FROM contests_cache WHERE user_id = %s"),
                (user_id,),
            ).fetchone()
            problems_row = conn.execute(
                self._sql("SELECT COUNT(DISTINCT problem_id) AS cnt FROM problems_cache WHERE user_id = %s"),
                (user_id,),
            ).fetchone()
            summary = dict((meta or {}).get("sync_summary") or {})
            summary["tracks_count"] = len(tracks)
            summary["contests_count"] = int(contests_row["cnt"]) if contests_row else 0
            summary["problems_count"] = int(problems_row["cnt"]) if problems_row else 0

            if meta is None:
                now = _utc_now_iso()
                conn.execute(
                    self._sql(
                        """
                        INSERT INTO user_cache_meta (
                            user_id, synced_at, tracks_json, homeworks_json,
                            homeworks_stats_json, courses_json, calendar_json, sync_summary_json
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """
                    ),
                    (
                        user_id,
                        now,
                        self._json_param(tracks),
                        self._json_param([]),
                        self._json_param({}),
                        self._json_param([]),
                        self._json_param([]),
                        self._json_param(summary),
                    ),
                )
            else:
                conn.execute(
                    self._sql(
                        """
                        UPDATE user_cache_meta
                        SET tracks_json = %s, sync_summary_json = %s
                        WHERE user_id = %s
                        """
                    ),
                    (
                        self._json_param(tracks),
                        self._json_param(summary),
                        user_id,
                    ),
                )

    def update_cache_catalog(
        self,
        user_id: int,
        *,
        tracks: list[dict[str, object]] | None = None,
        homeworks: list[dict[str, object]] | None = None,
        homeworks_stats: dict[str, object] | None = None,
        calendar: list[dict[str, object]] | None = None,
    ) -> None:
        """Атомарно обновляет переданные поля существующего каталога без изменения даты synced_at."""
        if tracks is None and homeworks is None and homeworks_stats is None and calendar is None:
            return

        with self._connect() as conn:
            lock_sql = (
                "SELECT sync_summary_json FROM user_cache_meta WHERE user_id = %s FOR UPDATE"
                if self._is_postgres
                else "SELECT sync_summary_json FROM user_cache_meta WHERE user_id = %s"
            )
            row = conn.execute(self._sql(lock_sql), (user_id,)).fetchone()
            if row is None:
                return

            clauses: list[str] = []
            params: list[object] = []

            if tracks is not None:
                clauses.append("tracks_json = %s")
                params.append(self._json_param(tracks))
                raw_summary = _decode_json(row["sync_summary_json"]) if row["sync_summary_json"] else {}
                summary = dict(raw_summary) if isinstance(raw_summary, dict) else {}
                summary["tracks_count"] = len(tracks)
                clauses.append("sync_summary_json = %s")
                params.append(self._json_param(summary))

            if homeworks is not None:
                clauses.append("homeworks_json = %s")
                params.append(self._json_param(homeworks))

            if homeworks_stats is not None:
                clauses.append("homeworks_stats_json = %s")
                params.append(self._json_param(homeworks_stats))

            if calendar is not None:
                clauses.append("calendar_json = %s")
                params.append(self._json_param(calendar))

            params.append(user_id)
            query = f"UPDATE user_cache_meta SET {', '.join(clauses)} WHERE user_id = %s"
            conn.execute(self._sql(query), tuple(params))

    # ------------------------------------------------------------ Занятия
    def upsert_contest(
        self,
        user_id: int,
        session_id: int,
        track_type: str,
        track_id: int,
        track_name: str,
        lesson_id: int,
        lesson_assignment_id: int | None,
        title: str,
        start_time: str | None,
        end_time: str | None,
        status: str,
        session_data: dict[str, Any],
        tasks_data: list[dict[str, Any]] | None = None,
        results_data: dict[str, Any] | None = None,
        submissions_data: dict[str, Any] | None = None,
        statistics_data: dict[str, Any] | None = None,
    ) -> None:
        """Сохраняет данные занятия-контеста в кеш."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._sql(
                    """
                    INSERT INTO contests_cache (
                        user_id, session_id, track_type, track_id, track_name,
                        lesson_id, lesson_assignment_id, title, start_time, end_time,
                        status, session_json, tasks_json, results_json,
                        submissions_json, statistics_json, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT(user_id, session_id) DO UPDATE SET
                        track_type = COALESCE(NULLIF(excluded.track_type, ''), contests_cache.track_type),
                        track_id = CASE WHEN excluded.track_id != 0 THEN excluded.track_id ELSE contests_cache.track_id END,
                        track_name = COALESCE(NULLIF(excluded.track_name, ''), contests_cache.track_name),
                        lesson_id = excluded.lesson_id,
                        lesson_assignment_id = excluded.lesson_assignment_id,
                        title = excluded.title,
                        start_time = excluded.start_time,
                        end_time = excluded.end_time,
                        status = excluded.status,
                        session_json = excluded.session_json,
                        tasks_json = excluded.tasks_json,
                        results_json = excluded.results_json,
                        submissions_json = excluded.submissions_json,
                        statistics_json = excluded.statistics_json,
                        updated_at = excluded.updated_at
                    """
                ),
                (
                    user_id,
                    session_id,
                    track_type,
                    track_id,
                    track_name,
                    lesson_id,
                    lesson_assignment_id,
                    title,
                    start_time,
                    end_time,
                    status,
                    self._json_param(session_data),
                    self._json_param(tasks_data if tasks_data is not None else []),
                    self._json_param(results_data if results_data is not None else {}),
                    self._json_param(submissions_data if submissions_data is not None else {}),
                    self._json_param(statistics_data if statistics_data is not None else {}),
                    now,
                ),
            )

    def update_contest_dynamic(
        self,
        user_id: int,
        session_id: int,
        *,
        session_data: dict[str, Any] | None = None,
        tasks_data: list[dict[str, Any]] | None = None,
        results_data: dict[str, Any] | None = None,
        submissions_data: dict[str, Any] | None = None,
        statistics_data: dict[str, Any] | None = None,
    ) -> None:
        """Обновляет посылки, результаты, статистику или статусы блоков конкретного занятия."""
        now = _utc_now_iso()
        updates: list[str] = ["updated_at = %s"]
        params: list[Any] = [now]
        if session_data is not None:
            updates.append("session_json = %s")
            params.append(self._json_param(session_data))
        if tasks_data is not None:
            updates.append("tasks_json = %s")
            params.append(self._json_param(tasks_data))
        if results_data is not None:
            updates.append("results_json = %s")
            params.append(self._json_param(results_data))
        if submissions_data is not None:
            updates.append("submissions_json = %s")
            params.append(self._json_param(submissions_data))
        if statistics_data is not None:
            updates.append("statistics_json = %s")
            params.append(self._json_param(statistics_data))
        params.extend([user_id, session_id])
        with self._connect() as conn:
            conn.execute(
                self._sql(f"UPDATE contests_cache SET {', '.join(updates)} WHERE user_id = %s AND session_id = %s"),
                params,
            )

    def _contest_from_row(self, row: Any) -> dict[str, Any]:
        return {
            "session_id": int(row["session_id"]),
            "track_type": row["track_type"],
            "track_id": int(row["track_id"]),
            "track_name": row["track_name"],
            "lesson_id": int(row["lesson_id"]),
            "lesson_assignment_id": int(row["lesson_assignment_id"]) if row["lesson_assignment_id"] is not None else None,
            "title": row["title"],
            "start_time": row["start_time"],
            "end_time": row["end_time"],
            "status": row["status"],
            "session": _decode_json(row["session_json"]),
            "tasks": _decode_json(row["tasks_json"]),
            "results": _decode_json(row["results_json"]),
            "submissions": _decode_json(row["submissions_json"]),
            "statistics": _decode_json(row["statistics_json"]),
            "updated_at": row["updated_at"],
        }

    def list_contests(
        self,
        user_id: int,
        track_type: str | None = None,
        track_id: int | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает список кешированных занятий (контестов) пользователя."""
        query = "SELECT * FROM contests_cache WHERE user_id = %s"
        params: list[Any] = [user_id]
        if track_type is not None and track_id is not None:
            query += " AND track_type = %s AND track_id = %s"
            params.extend([track_type, track_id])
        query += " ORDER BY COALESCE(start_time, '') DESC, session_id DESC"
        with self._connect() as conn:
            rows = conn.execute(self._sql(query), params).fetchall()
        return [self._contest_from_row(r) for r in rows]

    def get_contest(self, user_id: int, session_id: int) -> dict[str, Any] | None:
        """Возвращает кешированное занятие по session_id."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql("SELECT * FROM contests_cache WHERE user_id = %s AND session_id = %s"),
                (user_id, session_id),
            ).fetchone()
        if row is None:
            return None
        return self._contest_from_row(row)

    def clear_user_contests_and_problems(self, user_id: int) -> None:
        """Очищает устаревшие контесты и задачи пользователя перед полной пересинхронизацией."""
        with self._connect() as conn:
            conn.execute(self._sql("DELETE FROM contests_cache WHERE user_id = %s"), (user_id,))
            conn.execute(self._sql("DELETE FROM problems_cache WHERE user_id = %s"), (user_id,))
            conn.execute(self._sql("DELETE FROM problem_submissions_cache WHERE user_id = %s"), (user_id,))

    # ------------------------------------------------------------ Задачи
    def upsert_problem(
        self,
        user_id: int,
        problem_id: int,
        lesson_id: int,
        scope: str,
        problem_data: dict[str, Any],
    ) -> None:
        """Сохраняет условие и примеры задачи в кеш."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._sql(
                    """
                    INSERT INTO problems_cache (user_id, problem_id, lesson_id, scope, problem_json, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT(user_id, problem_id, lesson_id, scope) DO UPDATE SET
                        problem_json = excluded.problem_json,
                        updated_at = excluded.updated_at
                    """
                ),
                (user_id, problem_id, lesson_id, scope, self._json_param(problem_data), now),
            )

    def get_problem(
        self,
        user_id: int,
        problem_id: int,
        lesson_id: int = 0,
        scope: str = "",
    ) -> dict[str, Any] | None:
        """Возвращает кешированную задачу (сперва точный ключ, затем fallback по problem_id)."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql(
                    """
                    SELECT problem_json FROM problems_cache
                    WHERE user_id = %s AND problem_id = %s AND lesson_id = %s AND scope = %s
                    """
                ),
                (user_id, problem_id, lesson_id, scope),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    self._sql(
                        """
                        SELECT problem_json FROM problems_cache
                        WHERE user_id = %s AND problem_id = %s
                        ORDER BY updated_at DESC LIMIT 1
                        """
                    ),
                    (user_id, problem_id),
                ).fetchone()
        if row is None:
            return None
        return _decode_json(row["problem_json"])

    # ------------------------------------------------------------ Посылки
    def upsert_problem_submissions(
        self,
        user_id: int,
        lesson_id: int,
        problem_id: int,
        payload: dict[str, Any],
    ) -> None:
        """Сохраняет список посылок пользователя по конкретной задаче."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._sql(
                    """
                    INSERT INTO problem_submissions_cache (user_id, lesson_id, problem_id, payload_json, updated_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT(user_id, lesson_id, problem_id) DO UPDATE SET
                        payload_json = excluded.payload_json,
                        updated_at = excluded.updated_at
                    """
                ),
                (user_id, lesson_id, problem_id, self._json_param(payload), now),
            )

    def get_problem_submissions(
        self,
        user_id: int,
        lesson_id: int,
        problem_id: int,
    ) -> dict[str, Any] | None:
        """Возвращает кешированные посылки по задаче."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql(
                    """
                    SELECT payload_json FROM problem_submissions_cache
                    WHERE user_id = %s AND lesson_id = %s AND problem_id = %s
                    """
                ),
                (user_id, lesson_id, problem_id),
            ).fetchone()
        if row is None:
            return None
        return _decode_json(row["payload_json"])

    def upsert_submission_detail(
        self,
        user_id: int,
        contest_id: int,
        submission_id: str,
        summary: dict[str, Any],
        details: dict[str, Any],
    ) -> None:
        """Сохраняет протокол и исходный код посылки."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._sql(
                    """
                    INSERT INTO submission_details_cache (
                        user_id, contest_id, submission_id, summary_json, details_json, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT(user_id, contest_id, submission_id) DO UPDATE SET
                        summary_json = excluded.summary_json,
                        details_json = excluded.details_json,
                        updated_at = excluded.updated_at
                    """
                ),
                (
                    user_id,
                    contest_id,
                    str(submission_id),
                    self._json_param(summary),
                    self._json_param(details),
                    now,
                ),
            )

    def get_submission_detail(
        self,
        user_id: int,
        contest_id: int,
        submission_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """Возвращает кешированные данные и протокол посылки."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql(
                    """
                    SELECT summary_json, details_json FROM submission_details_cache
                    WHERE user_id = %s AND contest_id = %s AND submission_id = %s
                    """
                ),
                (user_id, contest_id, str(submission_id)),
            ).fetchone()
        if row is None:
            return None
        return _decode_json(row["summary_json"]), _decode_json(row["details_json"])

    def enqueue_submission(self, submission: PendingSubmission) -> None:
        """Регистрирует посылку для опроса и восстановления после перезапуска."""
        with self._connect() as conn:
            conn.execute(self._sql("""
                INSERT INTO pending_submissions (user_id, contest_id, submission_id, session_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT(user_id, contest_id, submission_id) DO NOTHING
            """), (*submission.key, submission.session_id))

    def list_pending_submissions(self, user_id: int | None = None) -> list[PendingSubmission]:
        """Возвращает незавершённые посылки одного или всех пользователей."""
        query = "SELECT user_id, session_id, contest_id, submission_id FROM pending_submissions"
        params: tuple[int, ...] = ()
        if user_id is not None:
            query += " WHERE user_id = %s"
            params = (user_id,)
        with self._connect() as conn:
            rows = conn.execute(self._sql(query), params).fetchall()
        return [
            PendingSubmission(int(row["user_id"]), int(row["session_id"]), int(row["contest_id"]), row["submission_id"])
            for row in rows
        ]

    def finish_submission(self, submission: PendingSubmission) -> None:
        """Снимает посылку с опроса после сохранения результата."""
        with self._connect() as conn:
            conn.execute(self._sql("""
                DELETE FROM pending_submissions WHERE user_id = %s AND contest_id = %s AND submission_id = %s
            """), submission.key)

    # ------------------------------------------------------------ Медиа
    def save_media(self, cache_key: str, content_type: str, data: bytes) -> None:
        """Сохраняет бинарное медиа (картинку/вложение) в кеш."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._sql(
                    """
                    INSERT INTO media_cache (cache_key, content_type, data, updated_at)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        content_type = excluded.content_type,
                        data = excluded.data,
                        updated_at = excluded.updated_at
                    """
                ),
                (cache_key, content_type, data, now),
            )

    def get_media(self, cache_key: str) -> tuple[str, bytes] | None:
        """Возвращает кешированное медиа или None."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql("SELECT content_type, data FROM media_cache WHERE cache_key = %s"),
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        return row["content_type"], bytes(row["data"])

    # ------------------------------------------------------------ Профиль и настройки
    def get_user_cache_refresh_hours(self, user_id: int) -> int:
        """Возвращает персональный интервал автообновления кеша в часах."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql("SELECT cache_refresh_hours FROM user_profile_settings WHERE user_id = %s"),
                (user_id,),
            ).fetchone()
        if row is None:
            return DEFAULT_CACHE_REFRESH_HOURS
        return int(row["cache_refresh_hours"])

    def save_user_cache_refresh_hours(self, user_id: int, hours: int) -> None:
        """Сохраняет персональный интервал автообновления кеша."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._sql(
                    """
                    INSERT INTO user_profile_settings (user_id, cache_refresh_hours, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT(user_id) DO UPDATE SET
                        cache_refresh_hours = excluded.cache_refresh_hours,
                        updated_at = excluded.updated_at
                    """
                ),
                (user_id, hours, now),
            )

    def get_user_session_and_interval(self, user_id: int) -> tuple[ProxySession | None, int]:
        """Возвращает последнюю сессию пользователя и актуальный интервал обновления кеша."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql(
                    """
                    SELECT s.proxy_sid, s.user_id, s.active_role, s.roles_json, s.user_json,
                           s.cookies_json, s.updated_at,
                           COALESCE(p.cache_refresh_hours, %s) AS cache_refresh_hours
                    FROM sessions s
                    LEFT JOIN user_profile_settings p ON p.user_id = s.user_id
                    WHERE s.user_id = %s
                    ORDER BY s.updated_at DESC
                    LIMIT 1
                    """
                ),
                (DEFAULT_CACHE_REFRESH_HOURS, user_id),
            ).fetchone()
        if row is None:
            return None, self.get_user_cache_refresh_hours(user_id)
        sess = ProxySession(
            proxy_sid=row["proxy_sid"],
            user_id=user_id,
            active_role=row["active_role"],
            roles=_decode_json(row["roles_json"]),
            user=_decode_json(row["user_json"]),
            cookies=_decode_json(row["cookies_json"]),
            updated_at=row["updated_at"],
        )
        return sess, int(row["cache_refresh_hours"])

    def get_scheduled_cache_candidates(self) -> list[tuple[ProxySession, int, str | None]]:
        """Возвращает свежие активные сессии пользователей с настройкой интервала и временем последней синхронизации."""
        with self._connect() as conn:
            rows = conn.execute(
                self._sql(
                    """
                    SELECT s.proxy_sid, s.user_id, s.active_role, s.roles_json, s.user_json,
                           s.cookies_json, s.updated_at,
                           COALESCE(p.cache_refresh_hours, %s) AS cache_refresh_hours,
                           m.synced_at
                    FROM sessions s
                    LEFT JOIN user_profile_settings p ON p.user_id = s.user_id
                    LEFT JOIN user_cache_meta m ON m.user_id = s.user_id
                    ORDER BY s.user_id, s.updated_at DESC
                    """
                ),
                (DEFAULT_CACHE_REFRESH_HOURS,),
            ).fetchall()

        seen_users: set[int] = set()
        candidates: list[tuple[ProxySession, int, str | None]] = []
        for row in rows:
            uid = int(row["user_id"])
            if uid in seen_users:
                continue
            seen_users.add(uid)
            sess = ProxySession(
                proxy_sid=row["proxy_sid"],
                user_id=uid,
                active_role=row["active_role"],
                roles=_decode_json(row["roles_json"]),
                user=_decode_json(row["user_json"]),
                cookies=_decode_json(row["cookies_json"]),
                updated_at=row["updated_at"],
            )
            refresh_hours = int(row["cache_refresh_hours"])
            synced_at = str(row["synced_at"]) if row["synced_at"] else None
            candidates.append((sess, refresh_hours, synced_at))
        return candidates

    # ------------------------------------------------------------ Квизы
    def get_quiz_state(self, user_id: int, session_id: int, block_id: int) -> dict[str, object] | None:
        """Возвращает сохранённое состояние квиза по пользователю, занятию и блоку."""
        with self._connect() as conn:
            row = conn.execute(
                self._sql(
                    """
                    SELECT state_json FROM quiz_states
                    WHERE user_id = %s AND session_id = %s AND block_id = %s
                    """
                ),
                (user_id, session_id, block_id),
            ).fetchone()
        if row is None:
            return None
        data = _decode_json(row["state_json"])
        return data if isinstance(data, dict) else None

    def save_quiz_state(
        self,
        user_id: int,
        session_id: int,
        block_id: int,
        state: dict[str, object] | None,
    ) -> None:
        """Сохраняет состояние квиза или удаляет его, если передан None."""
        with self._connect() as conn:
            if state is None:
                conn.execute(
                    self._sql(
                        """
                        DELETE FROM quiz_states
                        WHERE user_id = %s AND session_id = %s AND block_id = %s
                        """
                    ),
                    (user_id, session_id, block_id),
                )
            else:
                now = _utc_now_iso()
                conn.execute(
                    self._sql(
                        """
                        INSERT INTO quiz_states (user_id, session_id, block_id, state_json, updated_at)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT(user_id, session_id, block_id) DO UPDATE SET
                            state_json = excluded.state_json,
                            updated_at = excluded.updated_at
                        """
                    ),
                    (user_id, session_id, block_id, self._json_param(state), now),
                )
