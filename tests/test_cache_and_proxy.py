"""Интеграционные тесты прокси-интерфейса с имитацией API youit-edu.ru."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import os
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

import app.submission_polling as submission_polling
from app.db import ProxyDatabase
from app.formatting import render_rich_content
from app.main import create_app
from app.models import PendingSubmission, ProxySession


class MockYouITBackend:
    """Мок-обработчик HTTP-запросов youit-edu.ru для проверки всех контрактов."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.require_refresh_once = False
        self.access_token = "tok_initial"
        self.refresh_count = 0
        self.submissions: list[dict[str, Any]] = [
            {
                "id": "37952",
                "submissionNumber": "1",
                "when": "2026-10-01T16:09:25Z",
                "time": "0.019 s",
                "language": "C++",
                "verdict": {"code": "correct"},
                "status": {"type": "accepted"},
                "result": "correct",
                "student": {"id": 103, "name": "Иван Учеников", "teamId": "103"},
                "task": {"id": 7319, "shortName": "A", "name": "Цветная гирлянда"},
                "problem_id": 7319,
                "contest_id": 672,
                "testsPassed": 88,
                "testsTotal": 88,
            }
        ]
        self.submission_details: dict[str, dict[str, Any]] = {
            "37952": {
                "submission": {"id": 37952, "result": "correct", "language_id": "cpp"},
                "source_code": "#include <iostream>\nint main(){return 0;}",
                "compile_output": "",
                "runs": [
                    {
                        "runid": 1,
                        "testcase_rank": 1,
                        "group_title": "Основные",
                        "run_result": "correct",
                        "runtime": "0.004 s",
                        "testcase_input": "aaabbac\naabbccac\n",
                        "testcase_output": "6\n",
                    }
                ],
            }
        }
        self.quiz_started = False
        self.quiz_answered = False

    def reset_call_log(self) -> None:
        """Сбрасывает счётчик запросов к сайту."""
        self.calls.clear()

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Эмулирует API youit-edu.ru в соответствии с CONTR.md."""
        path = request.url.path
        self.calls.append((request.method, path))

        # Auth endpoints
        if request.method == "POST" and path == "/api/auth/login":
            body = request.content.decode("utf-8")
            if "username=need2fa%40example.com" in body:
                return httpx.Response(202, json={"challenge_id": "ch_123", "message": "Введите код"})
            if "password=wrongpass" in body:
                return httpx.Response(401, json={"error_code": "UNAUTHORIZED", "message": "Неверный пароль"})
            return httpx.Response(
                200,
                json={
                    "message": "ok",
                    "user_id": 103,
                    "roles": ["student"],
                    "active_role": "student",
                    "role_selection_required": False,
                },
                headers=[
                    ("set-cookie", f"access_token={self.access_token}; Path=/; HttpOnly"),
                    ("set-cookie", "refresh_token=ref_initial; Path=/; HttpOnly"),
                ],
            )

        if request.method == "POST" and path == "/api/auth/refresh_token":
            self.refresh_count += 1
            self.access_token = f"tok_refreshed_{self.refresh_count}"
            return httpx.Response(
                200,
                json={"message": "refreshed"},
                headers=[("set-cookie", f"access_token={self.access_token}; Path=/; HttpOnly")],
            )

        if request.method == "POST" and path == "/api/users/register/confirm":
            data = json.loads(request.content.decode("utf-8"))
            if data.get("code") == "123456":
                return httpx.Response(200, json={"message": "confirmed"})
            return httpx.Response(400, json={"message": "Неверный код"})

        if request.method == "POST" and path == "/api/auth/logout":
            return httpx.Response(200, json={"message": "ok"})

        # Авторизованные эндпоинты
        cookie_hdr = request.headers.get("cookie", "")
        if self.require_refresh_once and f"access_token={self.access_token}" in cookie_hdr and self.refresh_count == 0:
            return httpx.Response(401, json={"error_code": "UNAUTHORIZED", "message": "Token expired"})

        if path == "/api/users/me":
            return httpx.Response(
                200,
                json={
                    "id": 103,
                    "first_name": "Иван",
                    "last_name": "Учебный",
                    "username": "user_103",
                    "active_role": "student",
                    "roles": ["student"],
                    "groups": [{"id": 76, "name": "ОлПрактика lvl 4 v1 A"}],
                },
            )

        if path == "/api/users/103/learning-tracks/overview":
            status = request.url.params.get("status")
            if status == "active":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "type": "group",
                            "id": 76,
                            "name": "ОлПрактика lvl 4 v1 A",
                            "subjects": [{"id": 1, "name": "Программирование"}],
                            "teacher": {"id": 1, "first_name": "Пётр", "last_name": "Преподаватель"},
                        }
                    ],
                )
            return httpx.Response(200, json=[])

        if path == "/api/learning-tracks/group/76":
            return httpx.Response(200, json={"id": 76, "name": "ОлПрактика lvl 4 v1 A"})

        if path == "/api/learning-tracks/group/76/sessions":
            if request.url.params.get("list_status") == "active" and request.url.params.get("page") == "1":
                return httpx.Response(
                    200,
                    json={
                        "total": 1,
                        "items": [
                            {
                                "id": 768,
                                "lesson_id": 906,
                                "lesson_title": "3. Частоты и множества",
                                "start_time": "2026-10-01T15:45:00Z",
                                "end_time": "2026-10-01T17:15:00Z",
                                "status": "completed",
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"total": 0, "items": []})

        if path == "/api/users/103/calendar":
            return httpx.Response(
                200,
                json={
                    "lessons": [
                        {
                            "date": "2026-10-01",
                            "lessons": [
                                {
                                    "id": 906,
                                    "session_id": 768,
                                    "name": "3. Частоты и множества",
                                    "topic_name": "3. Частоты и множества",
                                    "status": "completed",
                                    "has_homework": True,
                                    "start_time": "2026-10-01T15:45:00Z",
                                    "end_time": "2026-10-01T17:15:00Z",
                                    "context": {"track_type": "group", "track_id": 76, "group_name": "ОлПрактика lvl 4 v1 A"},
                                }
                            ],
                        }
                    ],
                    "pagination": {"has_prev": False, "has_next": False},
                },
            )

        if path == "/api/homeworks/":
            if request.url.params.get("status") == "debt":
                return httpx.Response(
                    200,
                    json={
                        "total": 1,
                        "items": [
                            {
                                "id": 809286,
                                "lessonBlockId": 9031,
                                "sessionId": 768,
                                "lessonId": 906,
                                "groupId": 76,
                                "trackType": "group",
                                "title": "Дежурство по кругу",
                                "lessonTitle": "3. Частоты и множества",
                                "deadline": "2026-10-04T15:45:00Z",
                                "status": "debt",
                                "problemId": 7326,
                                "shortname": "H",
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"total": 0, "items": []})

        if path == "/api/homeworks/statistics":
            return httpx.Response(200, json={"completionPercentage": 50.0, "debtTasks": 1})

        if path == "/api/course-enrollments/my":
            return httpx.Response(200, json=[])

        if path == "/api/lesson-sessions/768":
            return httpx.Response(
                200,
                json={
                    "assignment": {"id": 947, "owner_type": "group", "owner_id": 76, "lesson_id": 906},
                    "session": {"id": 768, "lesson_assignment_id": 947, "lesson_id": 906, "group_id": 76, "start_time": "2026-10-01T15:45:00Z", "end_time": "2026-10-01T17:15:00Z", "status": "completed"},
                    "lesson": {
                        "id": 906,
                        "title": "3. Частоты и множества",
                        "downloads_disabled": False,
                        "blocks": [
                            {"id": 9024, "order": 1, "type": "task", "title": "Цветная гирлянда", "problem_id": 7319, "is_homework": False, "status": "completed"},
                            {"id": 9031, "order": 2, "type": "task", "title": "Дежурство по кругу", "problem_id": 7326, "is_homework": True, "status": "not_started"},
                            {
                                "id": 9090,
                                "order": 3,
                                "type": "theory",
                                "title": "Конспект по множествам",
                                "problem_id": None,
                                "is_homework": False,
                                "status": "not_started",
                                "theory_contents": [{"id": 1, "type": "text", "content": "Множество $S$ размера $n_1 \\le n_2$."}],
                            },
                            {
                                "id": 9091,
                                "order": 4,
                                "type": "test",
                                "title": "Квиз по теме",
                                "problem_id": None,
                                "is_homework": False,
                                "status": "not_started",
                                "test_total_questions": 1,
                            },
                        ],
                    },
                },
            )

        if path == "/api/problems/7319":
            return httpx.Response(
                200,
                json={
                    "id": 7319,
                    "taskHeaderData": {
                        "title": "Цветная гирлянда",
                        "shortTitle": "A",
                        "contestId": 672,
                        "statement": "Имеются $n_1$ и $n_2$ листов. ![img](/api/problems/7319/statement-media/fig.png)",
                        "input_format": "Две строки длины от $1$ до $1000$.",
                        "output_format": "Одно число.",
                        "testTime": "1 с",
                    },
                    "examples": [{"id": 1, "inputData": "aaabbac\naabbccac", "outputData": "6"}],
                    "note": {"title": "Примечание", "text": "Пояснение $a_i$."},
                    "files": [],
                },
            )

        if path == "/api/problems/7326":
            return httpx.Response(
                200,
                json={
                    "id": 7326,
                    "taskHeaderData": {
                        "title": "Дежурство по кругу",
                        "shortTitle": "H",
                        "contestId": 672,
                        "statement": "Домашняя задача с $k \\le n$.",
                        "input_format": "Числа $n, k$.",
                        "output_format": "Ответ.",
                    },
                    "examples": [{"id": 2, "inputData": "4 2\n1 2 3 4", "outputData": "1"}],
                    "note": None,
                    "files": [],
                },
            )

        if path == "/api/problems/7319/statement-media/fig.png":
            return httpx.Response(200, content=b"PNGDATA", headers={"content-type": "image/png"})

        if path == "/api/lessons/906/tasks":
            return httpx.Response(
                200,
                json=[
                    {"taskId": 7319, "slideNumber": 1, "title": "Цветная гирлянда", "hasHomework": False, "solvedCount": 4, "totalCount": 5, "status": "completed"},
                    {"taskId": 7326, "slideNumber": 2, "title": "Дежурство по кругу", "hasHomework": True, "solvedCount": 2, "totalCount": 5, "status": "not_started"},
                ],
            )

        if path == "/api/lessons/906/results":
            return httpx.Response(
                200,
                json={
                    "tasksList": [
                        {"blockId": 9024, "problemId": 7319, "taskId": "A", "taskName": "Цветная гирлянда", "resolvesCount": 4, "attemptedCount": 5},
                        {"blockId": 9031, "problemId": 7326, "taskId": "H", "taskName": "Дежурство по кругу", "resolvesCount": 2, "attemptedCount": 5},
                    ],
                    "students": [
                        {
                            "id": "103",
                            "name": "Иван Учебный",
                            "solvedTasks": 1,
                            "penalty": 0,
                            "tasks": [
                                {"isSolved": True, "wrongAttempts": 0},
                                {"isSolved": False, "wrongAttempts": 1},
                            ],
                        }
                    ],
                },
            )

        if path == "/api/lessons/906/submissions":
            return httpx.Response(200, json={"total": len(self.submissions), "items": self.submissions})

        if path == "/api/lessons/906/tasks/7319/submissions":
            items = [s for s in self.submissions if s.get("problem_id") == 7319]
            return httpx.Response(200, json={"total": len(items), "items": items})

        if path == "/api/lessons/906/tasks/7326/submissions":
            items = [s for s in self.submissions if s.get("problem_id") == 7326]
            return httpx.Response(200, json={"total": len(items), "items": items})

        if path == "/api/lessons/906/statistics":
            return httpx.Response(
                200,
                json={
                    "solved_tasks": {"student_count": 5, "total_tasks": 2, "average_solved": 1.2},
                    "tasks": [
                        {"block_id": 9024, "problem_id": 7319, "problem_shortname": "A", "problem_name": "Цветная гирлянда", "attempted_count": 5, "solved_count": 4}
                    ],
                    "languages": {"total_solutions": 1, "per_language": {"cpp": 1}},
                },
            )

        if request.method == "POST" and path == "/api/contests/672/submit":
            body_text = request.content.decode("utf-8", errors="ignore")
            new_id = str(90000 + len(self.submissions))
            lang = "Python" if 'name="langid"\r\n\r\npython3' in body_text else "C++"
            prob_id = 7326 if 'name="problem_shortname"\r\n\r\nH' in body_text else 7319
            short = "H" if prob_id == 7326 else "A"
            self.submissions.insert(
                0,
                {
                    "id": new_id,
                    "when": "2026-11-27T09:00:00Z",
                    "time": "0.011 s",
                    "language": lang,
                    "verdict": {"code": "correct"},
                    "status": {"type": "accepted"},
                    "result": "correct",
                    "student": {"id": 103, "name": "Иван Учебный"},
                    "task": {"id": prob_id, "shortName": short, "name": "Задача"},
                    "problem_id": prob_id,
                    "contest_id": 672,
                    "testsPassed": 10,
                    "testsTotal": 10,
                },
            )
            self.submission_details[new_id] = {
                "submission": {"id": int(new_id), "result": "correct", "language_id": "python3" if lang == "Python" else "cpp"},
                "source_code": body_text,
                "compile_output": "",
                "runs": [],
            }
            return httpx.Response(200, json={"id": int(new_id)})

        if path.startswith("/api/contests/672/submissions/"):
            parts = path.strip("/").split("/")
            sub_id = parts[4]
            if len(parts) == 6 and parts[5] == "details":
                return httpx.Response(200, json=self.submission_details.get(sub_id, {}))
            found = next((s for s in self.submissions if str(s["id"]) == sub_id), {})
            return httpx.Response(200, json=found)

        if path == "/api/lessons/906/blocks/9091/attempts/my":
            if not self.quiz_started:
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[{"id": 501, "completed_at": "2026-11-27T09:00:00Z" if self.quiz_answered else None}])

        if request.method == "POST" and path == "/api/lessons/906/blocks/9091/test/start":
            self.quiz_started = True
            self.quiz_answered = False
            return httpx.Response(200, json={"attempt_id": 501})

        if path == "/api/lessons/906/attempts/501/test/state":
            if self.quiz_answered:
                return httpx.Response(200, json={"attempt_id": 501, "score": 1, "total_questions": 1, "completed_at": "2026-11-27T09:05:00Z", "current_question": None})
            return httpx.Response(
                200,
                json={
                    "attempt_id": 501,
                    "answered_count": 0,
                    "total_questions": 1,
                    "current_question": {
                        "id": 77,
                        "question_type": "single",
                        "text": "Сколько будет $2+2$?",
                        "options": [{"id": 1, "text": "4"}, {"id": 2, "text": "5"}],
                    },
                },
            )

        if request.method == "POST" and path == "/api/lessons/906/attempts/501/test/answer":
            self.quiz_answered = True
            return httpx.Response(200, json={"attempt_id": 501, "score": 1, "total_questions": 1, "current_question": None})

        return httpx.Response(404, json={"message": f"Unhandled mock path: {path}"})


def _make_client(tmp_path: Path, backend: MockYouITBackend) -> TestClient:
    transport = httpx.MockTransport(backend.handler)
    app = create_app(db_path=tmp_path / "test.db", base_url="https://youit-edu.ru", http_transport=transport)
    return TestClient(app)


def test_login_cache_and_zero_upstream_navigation(tmp_path: Path) -> None:
    """После входа каталог и все задачи читаются из кеша без повторных запросов на сайт."""
    backend = MockYouITBackend()
    client = _make_client(tmp_path, backend)

    # Страница входа повторяет оригинал YouIT
    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert "Авторизация" in login_page.text
    assert "/static/img/login-background.webp" in login_page.text
    assert "/static/img/login-graduate.webp" in login_page.text

    # Логин и фоновая первичная синхронизация кеша через /sync
    resp = client.post(
        "/login",
        data={"username": "student@example.com", "password": "secret123", "remember_me": "on", "next_url": "/groups"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/sync?next=")
    sync_resp = client.get(resp.headers["location"], follow_redirects=False)
    assert sync_resp.status_code == 303
    assert sync_resp.headers["location"].startswith("/groups")
    assert len(backend.calls) > 0

    # Обнуляем счётчик запросов к upstream и ходим по всему сайту
    backend.reset_call_log()

    for url in [
        "/groups",
        "/groups/group/76",
        "/contests",
        "/homeworks",
        "/schedule",
        "/contest/768",
        "/contest/768/problem/A",
        "/contest/768/problem/H",
        "/contest/768/problem/T3",
        "/contest/768/status",
        "/contest/768/standings",
        "/contest/768/statistics",
        "/media/problem/7319/fig.png",
    ]:
        page = client.get(url)
        assert page.status_code == 200, f"Failed {url}: {page.status_code}"

    # Критично: ни одного запроса к youit-edu.ru при навигации!
    assert backend.calls == [], f"Unexpected upstream calls during navigation: {backend.calls}"

    # Проверка 1 задача = 1 URL, наличия ДЗ-пометки, поля вставки кода и отсутствия чата/отладки/тест-раннера
    prob_a = client.get("/contest/768/problem/A").text
    assert "Цветная гирлянда" in prob_a
    assert "solution_file" in prob_a
    assert 'name="code_text"' in prob_a
    assert "/media/problem/7319/fig.png" in prob_a
    assert "Отладка" not in prob_a
    assert "Быстрая сдача" not in prob_a

    prob_h = client.get("/contest/768/problem/H").text
    assert "Дежурство по кругу" in prob_h
    assert "ДЗ" in prob_h

    # Явное обновление кеша должно снова обратиться к API
    refresh_resp = client.post("/cache/refresh", follow_redirects=True)
    assert refresh_resp.status_code == 200
    assert len(backend.calls) > 0


def test_submit_by_pasted_text_and_by_file(tmp_path: Path) -> None:
    """Отправка решения работает и через вставленный внизу текст, и через файл."""
    backend = MockYouITBackend()
    client = _make_client(tmp_path, backend)
    client.post("/login", data={"username": "student@example.com", "password": "secret123"})

    # 1. Отправка вставленным текстом (C++)
    r1 = client.post(
        "/contest/768/problem/H/submit",
        data={"langid": "cpp", "code_text": "#include <iostream>\nint main(){return 0;}"},
        follow_redirects=False,
    )
    assert r1.status_code == 303
    assert "/contest/768/problem/H?submitted=90001" in r1.headers["location"]

    # 2. Отправка файлом (.py)
    r2 = client.post(
        "/contest/768/problem/A/submit",
        data={"langid": "cpp", "code_text": ""},
        files={"solution_file": ("solve.py", b"print(6)\n", "text/x-python")},
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert "/contest/768/problem/A?submitted=90002" in r2.headers["location"]

    # Страница посылки показывает исходный код и вердикт
    sub_page = client.get("/contest/768/submission/37952?contest_id=672")
    assert sub_page.status_code == 200
    assert "Полное решение" in sub_page.text
    assert "#include &lt;iostream&gt;" in sub_page.text


def _wait_for(predicate: Callable[[], bool]) -> None:
    """Ждёт, пока фоновая задача сохранит ожидаемое состояние."""
    deadline = monotonic() + 3
    while not predicate():
        assert monotonic() < deadline, "Фоновый опрос не сохранил ожидаемый результат"
        sleep(0.01)


def test_submission_polling_reads_cache_and_finishes_without_a_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Опрос сохраняет прогресс, объединяет вкладки и завершается без браузера."""
    monkeypatch.setattr(submission_polling, "_POLL_INTERVAL", 0.02)
    backend = MockYouITBackend()
    release_final = Event()
    upstream_path = "/api/contests/672/submissions/90001"
    status_url = "/contest/768/submission/90001/status.json?contest_id=672"

    async def upstream(request: httpx.Request) -> httpx.Response:
        """Удерживает второй ответ YouIT, пока клиент проверяет сохранённый статус."""
        response = backend.handler(request)
        if request.url.path != upstream_path:
            return response
        if backend.calls.count(("GET", upstream_path)) == 1:
            return httpx.Response(200, json={
                **response.json(), "status": {"type": "pending"}, "verdict": {"code": "pending"},
                "result": "pending", "testsPassed": 3, "testsTotal": 10,
            })
        while not release_final.is_set():
            await asyncio.sleep(0.01)
        return response

    app = create_app(db_path=tmp_path / "poll.db", http_transport=httpx.MockTransport(upstream))
    db: ProxyDatabase = app.state.db

    def cached_progress_is(expected: int) -> bool:
        """Проверяет число пройденных тестов в сохранённой сводке."""
        cached = db.get_submission_detail(103, 672, "90001")
        return cached is not None and cached[0].get("testsPassed") == expected

    with TestClient(app) as client:
        client.post("/login", data={"username": "student@example.com", "password": "secret123"})
        response = client.post(
            "/contest/768/problem/A/submit", data={"code_text": "int main() {}"}, follow_redirects=False,
        )
        assert response.status_code == 303
        _wait_for(lambda: cached_progress_is(3))
        _wait_for(lambda: backend.calls.count(("GET", upstream_path)) == 2)
        for _ in range(3):
            assert "data-pending-status-url" in client.get(response.headers["location"]).text
            status = client.get(status_url).json()
            assert status["pending"] and status["tests_passed"] == 3
        assert backend.calls.count(("GET", upstream_path)) == 2

        release_final.set()
        _wait_for(lambda: cached_progress_is(10) and not db.list_pending_submissions())
        assert client.get(status_url).json()["verdict_code"] == "correct"
        assert backend.calls.count(("GET", upstream_path)) == 2
        assert backend.calls.count(("GET", upstream_path + "/details")) == 1


def test_submission_polling_resumes_from_database(tmp_path: Path) -> None:
    """Восстанавливает незавершённую посылку при запуске приложения."""
    db_path = tmp_path / "restart.db"
    pending = PendingSubmission(103, 768, 672, "37952")
    db = ProxyDatabase(db_path=db_path)
    db.save_session(ProxySession(proxy_sid="restart", user_id=103, cookies={"access_token": "test-token"}))
    db.upsert_submission_detail(*pending.key, {"status": {"type": "pending"}}, {})
    db.enqueue_submission(pending)
    db.close()

    backend = MockYouITBackend()
    with TestClient(create_app(db_path=db_path, http_transport=httpx.MockTransport(backend.handler))) as client:
        reopened_db: ProxyDatabase = client.app.state.db
        _wait_for(lambda: not reopened_db.list_pending_submissions())
        cached = reopened_db.get_submission_detail(*pending.key)
        assert cached is not None and cached[1]["runs"]
        assert backend.calls.count(("GET", "/api/contests/672/submissions/37952")) == 1


def test_2fa_login_and_single_flight_refresh(tmp_path: Path) -> None:
    """Проверяет 202 confirmation challenge и single-flight обновление 401 токена."""
    backend = MockYouITBackend()
    client = _make_client(tmp_path, backend)

    r_202 = client.post(
        "/login",
        data={"username": "need2fa@example.com", "password": "secret123"},
        follow_redirects=False,
    )
    assert r_202.status_code == 303
    assert "/confirm-registration?challenge_id=ch_123" in r_202.headers["location"]

    r_conf = client.post(
        "/confirm-registration",
        data={"challenge_id": "ch_123", "code": "123456"},
        follow_redirects=False,
    )
    assert r_conf.status_code == 303
    assert "/login?" in r_conf.headers["location"]

    # Логин и параллельный single-flight рефреш при 401
    client.post("/login", data={"username": "student@example.com", "password": "secret123"})
    backend.require_refresh_once = True
    app = client.app
    session = next(
        s
        for s in [app.state.db.get_session(client.cookies["youit_proxy_sid"])]
        if s is not None
    )

    async def _run_concurrent() -> tuple[dict, dict]:
        return await asyncio.gather(
            app.state.upstream.get_me(session),
            app.state.upstream.get_homeworks_statistics(session),
        )

    me, hw_stats = asyncio.run(_run_concurrent())
    assert me["id"] == 103
    assert hw_stats["debtTasks"] == 1
    assert backend.refresh_count == 1


def test_quiz_flow_and_math_xss_formatting(tmp_path: Path) -> None:
    """Проверяет прохождение слайда-теста и защиту формул/XSS в рендерере."""
    backend = MockYouITBackend()
    client = _make_client(tmp_path, backend)
    client.post("/login", data={"username": "student@example.com", "password": "secret123"})

    q_page = client.get("/contest/768/problem/Q4")
    assert q_page.status_code == 200
    assert "Начать тест" in q_page.text

    client.post("/contest/768/problem/Q4/test/start", follow_redirects=False)
    q_active = client.get("/contest/768/problem/Q4")
    assert "Сколько будет" in q_active.text

    client.post(
        "/contest/768/problem/Q4/test/answer",
        data={"attempt_id": "501", "question_id": "77", "question_type": "single", "selected_option_ids": "1"},
        follow_redirects=False,
    )
    q_done = client.get("/contest/768/problem/Q4")
    assert "Попытка завершена" in q_done.text

    # Формулы с _ не превращаются в <em>, а HTML-теги экранируются
    rendered = render_rich_content("Даны $a_i$ и $a_j$. <img src=x onerror=alert(1)>")
    assert "<em>" not in rendered
    assert "$a_i$" in rendered
    assert "$a_j$" in rendered
    assert "<img" not in rendered
    assert "&lt;img" in rendered


def test_db_does_not_leak_file_descriptors(tmp_path: Path) -> None:
    """Проверяет, что массовые операции с SQLite закрывают соединения и не текут FD."""
    db = ProxyDatabase(tmp_path / "fd_check.db")
    fd_dir = Path("/proc/self/fd")
    assert fd_dir.exists()

    sess = ProxySession(
        proxy_sid="sid_fd_test",
        user_id=103,
        active_role="student",
        roles=["student"],
        user={"id": 103},
        cookies={"access_token": "tok"},
    )
    db.save_session(sess)
    # Прогреваем WAL-файлы перед замером числа дескрипторов
    db.save_media("warmup:1:a", "image/png", b"png")
    db.get_media("warmup:1:a")

    before_fds = len(os.listdir(fd_dir))
    for i in range(600):
        db.save_session(sess)
        assert db.get_session("sid_fd_test") is not None
        db.save_media(f"lesson:{i}:img.png", "image/png", b"1234")
        assert db.get_media(f"lesson:{i}:img.png") is not None
    after_fds = len(os.listdir(fd_dir))

    assert after_fds - before_fds <= 4, f"FD leak detected: before={before_fds}, after={after_fds}"


def test_null_sample_fields_and_forbidden_media_handled(tmp_path: Path) -> None:
    """Проверяет устойчивость шаблона задачи к null в примерах и 403 при проксировании медиа."""
    backend = MockYouITBackend()
    orig_handler = backend.handler

    def _custom_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/problems/7319":
            resp = orig_handler(request)
            data = json.loads(resp.content)
            data["examples"] = [{"id": 1, "inputData": None, "outputData": None, "number": 1}]
            return httpx.Response(200, json=data)
        if request.url.path == "/api/lessons/906/inline-media/denied.webp":
            return httpx.Response(403, json={"message": "Forbidden"})
        return orig_handler(request)

    app = create_app(
        db_path=tmp_path / "null_test.db",
        base_url="https://youit-edu.ru",
        http_transport=httpx.MockTransport(_custom_handler),
    )
    client = TestClient(app)

    login_resp = client.post(
        "/login",
        data={"username": "student@example.com", "password": "secret123", "next_url": "/groups"},
        follow_redirects=False,
    )
    sync_resp = client.get(login_resp.headers["location"], follow_redirects=False)
    assert sync_resp.status_code == 303

    prob_page = client.get("/contest/768/problem/A")
    assert prob_page.status_code == 200
    assert "Цветная гирлянда" in prob_page.text

    media_resp = client.get("/media/lesson/906/denied.webp", follow_redirects=False)
    assert media_resp.status_code == 403


def test_scoped_cache_refresh_problem_contest_group(tmp_path: Path) -> None:
    """Проверяет локальное обновление кеша: отдельно для задачи, контеста и группы."""
    backend = MockYouITBackend()
    orig_handler = backend.handler
    prob_a_statement = "Первая версия условия A"
    prob_h_statement = "Первая версия условия H"

    def _custom_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/problems/7319":
            resp = orig_handler(request)
            data = json.loads(resp.content)
            data["taskHeaderData"]["statement"] = prob_a_statement
            return httpx.Response(200, json=data)
        if request.url.path == "/api/problems/7326":
            resp = orig_handler(request)
            data = json.loads(resp.content)
            data["taskHeaderData"]["statement"] = prob_h_statement
            return httpx.Response(200, json=data)
        return orig_handler(request)

    app = create_app(
        db_path=tmp_path / "scoped.db",
        base_url="https://youit-edu.ru",
        http_transport=httpx.MockTransport(_custom_handler),
    )
    client = TestClient(app)

    login_resp = client.post(
        "/login",
        data={"username": "student@example.com", "password": "secret123", "next_url": "/groups"},
        follow_redirects=False,
    )
    client.get(login_resp.headers["location"], follow_redirects=False)

    # 1. Локальное обновление ОДНОЙ задачи (A): обновляет 7319, не трогает 7326, группы, ДЗ и календарь
    prob_a_statement = "НОВОЕ_УСЛОВИЕ_ЗАДАЧИ_A"
    prob_h_statement = "НОВОЕ_УСЛОВИЕ_ЗАДАЧИ_H"
    backend.reset_call_log()

    r_prob = client.post("/contest/768/problem/A/refresh", follow_redirects=True)
    assert r_prob.status_code == 200
    assert "НОВОЕ_УСЛОВИЕ_ЗАДАЧИ_A" in r_prob.text
    assert "НОВОЕ_УСЛОВИЕ_ЗАДАЧИ_H" not in client.get("/contest/768/problem/H").text

    called_paths = {p for _, p in backend.calls}
    assert "/api/problems/7319" in called_paths
    assert "/api/problems/7326" not in called_paths
    assert "/api/users/103/learning-tracks/overview" not in called_paths
    assert "/api/homeworks" not in called_paths
    assert "/api/users/103/calendar" not in called_paths

    # 2. Локальное обновление ОДНОГО контеста (768): подтягивает задачу H, не трогает группы/ДЗ/календарь
    backend.reset_call_log()
    r_contest = client.post("/contest/768/refresh", follow_redirects=True)
    assert r_contest.status_code == 200
    assert "НОВОЕ_УСЛОВИЕ_ЗАДАЧИ_H" in client.get("/contest/768/problem/H").text

    called_paths = {p for _, p in backend.calls}
    assert "/api/lesson-sessions/768" in called_paths
    assert "/api/problems/7326" in called_paths
    assert "/api/users/103/learning-tracks/overview" not in called_paths
    assert "/api/homeworks" not in called_paths
    assert "/api/users/103/calendar" not in called_paths

    # 3. Локальное обновление ОДНОЙ группы (group/76): обновляет группу 76, не лезет в общие ДЗ/календарь
    prob_a_statement = "ОБНОВЛЕНО_ЧЕРЕЗ_ГРУППУ_76"
    backend.reset_call_log()
    r_group = client.post("/groups/group/76/refresh", follow_redirects=True)
    assert r_group.status_code == 200
    assert "ОБНОВЛЕНО_ЧЕРЕЗ_ГРУППУ_76" in client.get("/contest/768/problem/A").text

    called_paths = {p for _, p in backend.calls}
    assert "/api/learning-tracks/group/76" in called_paths
    assert "/api/learning-tracks/group/76/sessions" in called_paths
    assert "/api/users/103/learning-tracks/overview" not in called_paths
    assert "/api/homeworks" not in called_paths
    assert "/api/users/103/calendar" not in called_paths
