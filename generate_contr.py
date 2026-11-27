#!/usr/bin/env python3
"""Build authoritative CONTR.md API specification for youit-edu.ru.

Combines:
  - 423 clean static contracts from artifacts/verified_endpoints.json
  - Sanitized live HTTP/WS payloads from artifacts/crawl/pages/*.json
    matched strictly by structural URL template (no prefix/substring misattribution)
  - Verified auth, interceptor, Centrifugo v5 WS, and SSE stream protocols from SPA bundles
"""
import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ART = ROOT / "artifacts"
PAGES_DIR = ART / "crawl" / "pages"
SHOTS_DIR = ART / "crawl" / "shots"
CONTR_FILE = ROOT / "CONTR.md"

JWT_RX = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")


def sanitize_text(s: str) -> str:
    return JWT_RX.sub("<REDACTED_JWT>", s)


def shape_of(obj, depth: int = 0):
    if depth > 3:
        return "..."
    if isinstance(obj, dict):
        return {k: shape_of(v, depth + 1) for k, v in list(obj.items())[:35]}
    if isinstance(obj, list):
        return [shape_of(obj[0], depth + 1)] if obj else []
    return type(obj).__name__


def format_json_sample(obj, max_lines: int = 40) -> str:
    s = sanitize_text(json.dumps(obj, ensure_ascii=False, indent=2))
    lines = s.splitlines()
    if len(lines) > max_lines:
        return "\n".join(lines[:max_lines]) + "\n  // ... [truncated]"
    return s


def struct_norm(path: str) -> str:
    """Normalize `{...}` placeholders to `{_}` while preserving trailing slash."""
    return re.sub(r"\{[^}]+\}", "{_}", path)


def compile_template_regex(full_url: str) -> re.Pattern:
    """Compile exact path-segment regex for a full endpoint URL template."""
    # Escape everything except `{...}` placeholders
    parts = re.split(r"(\{[^}]+\})", full_url)
    rx_parts = []
    for part in parts:
        if part.startswith("{") and part.endswith("}"):
            rx_parts.append(r"[^/]+")
        else:
            rx_parts.append(re.escape(part))
    return re.compile("^" + "".join(rx_parts) + "$")


def pick_best_live_call(calls: list[dict]) -> dict | None:
    """Prefer 2xx response with richest non-empty payload (non-empty list/items)."""
    if not calls:
        return None

    def score(c: dict) -> tuple:
        st = c.get("status") or 0
        is_2xx = 1 if 200 <= st < 300 else 0
        rb = c.get("respBody") or ""
        non_empty = 0
        try:
            obj = json.loads(rb)
            if isinstance(obj, list):
                non_empty = 2 if len(obj) > 0 else 0
            elif isinstance(obj, dict):
                items = obj.get("items")
                if isinstance(items, list):
                    non_empty = 2 if len(items) > 0 else 0
                elif obj:
                    non_empty = 1
        except Exception:
            non_empty = 1 if rb else 0
        has_q = 1 if c.get("query") else 0
        return (is_2xx, non_empty, has_q, len(rb))

    return max(calls, key=score)


# Concise descriptions and known request/query notes verified in JS bundles
CONTRACT_NOTES: dict[tuple[str, str], str] = {
    ("POST", "/api/auth/login"): "Вход. `Content-Type: application/x-www-form-urlencoded` (`username`, `password`, `remember_me`). Возвращает `200` (сессия) или `202` (`{challenge_id, message}` при необходимости подтверждения).",
    ("POST", "/api/auth/logout"): "Выход (`allowDuringAuthTransition: true`), инвалидирует серверные cookie.",
    ("POST", "/api/auth/refresh_token"): "Single-flight обновление `access_token` через httpOnly cookie `refresh_token` (`allowDuringAuthTransition: true`).",
    ("GET", "/api/auth/session"): "Текущая сессия и активная роль (`{user_id, roles, active_role, role_selection_required, message}`).",
    ("GET", "/api/auth/sessions"): "Список активных сессий пользователя (устройство, браузер, ОС, IP, `is_current`).",
    ("DELETE", "/api/auth/sessions/{_}"): "Принудительное завершение сессии по ID.",
    ("POST", "/api/auth/switch-role"): "Переключение активной роли (`{role}`).",
    ("POST", "/api/auth/password-reset/request"): "Запрос кода сброса пароля (`{email}`).",
    ("POST", "/api/auth/password-reset/confirm"): "Подтверждение сброса пароля (`{email, code, new_password}`).",
    ("POST", "/api/auth/users/{_}/password-reset"): "Сброс пароля пользователя менеджером (`{new_password}`).",
    ("POST", "/api/users/register"): "Регистрация (`first_name`, `last_name`, `patronymic`, `email`, `phone`, `role`, `password`, `register_as_parent`). Может вернуть `202` с `challenge_id`.",
    ("POST", "/api/users/register/confirm"): "Подтверждение email при регистрации.",
    ("POST", "/api/users/register/resend"): "Повторная отправка кода регистрации (`{challenge_id}`).",
    ("GET", "/api/users/me"): "Профиль текущего пользователя.",
    ("PUT", "/api/users/me"): "Полное обновление профиля текущего пользователя.",
    ("PATCH", "/api/users/me"): "Частичное обновление профиля текущего пользователя.",
    ("POST", "/api/users/me/password"): "Смена пароля текущего пользователя.",
    ("GET", "/api/users/{_}/calendar"): "Расписание/календарь пользователя. Query: `month_offset`, `weekOffset`, `lesson_type`, `timezone`, `role`.",
    ("GET", "/api/users/{_}/debts"): "Сводка задолженностей пользователя. Query: `debt_types[]=homework&debt_types[]=gradebook`.",
    ("GET", "/api/users/{_}/educations"): "Образовательные учреждения пользователя.",
    ("GET", "/api/users/{_}/learning-tracks/overview"): "Обзор учебных треков (`?status=active`).",
    ("GET", "/api/lesson-sessions/{_}"): "Полный контекст сессии урока: `assignment`, `session`, метаданные урока, блоки/слайды.",
    ("GET", "/api/lessons/{_}"): "Детали урока (`?include_hints=true`). Для роли `student` возвращает `403 FORBIDDEN`; ученик использует `/api/lesson-sessions/{id}`.",
    ("GET", "/api/lessons/{_}/tasks"): "Список задач урока. Query: `lesson_assignment_id`, `session_id`.",
    ("GET", "/api/lessons/{_}/results"): "Таблица результатов группы/ученика по уроку. Query: `lesson_assignment_id`, `session_id`.",
    ("GET", "/api/lessons/{_}/submissions"): "Лента посылок по уроку. Query: `page`, `page_size`, `lesson_assignment_id`, `session_id`.",
    ("GET", "/api/lessons/{_}/statistics"): "Сводная статистика решения задач по уроку. Query: `lesson_assignment_id`, `session_id`.",
    ("GET", "/api/lessons/{_}/tasks/{_}/submissions"): "Посылки по конкретной задаче. Query: `lesson_assignment_id`, `session_id`, `page`, `page_size`, `test_submit`, `only_my`.",
    ("POST", "/api/lessons/blocks/{_}/runs"): "Запуск кода в песочнице/раннере (`?scope=...`, `timeout: 38000` мс).",
    ("GET", "/api/problems"): "Каталог задач (`page`, `page_size`, `search`, `load_related`).",
    ("GET", "/api/problems/{_}"): "Условие задачи, примеры, ограничения, статистика. Query: `lesson_id`, `scope`.",
    ("GET", "/api/problems/{_}/statement.pdf"): "PDF условия задачи (`responseType: blob`).",
    ("POST", "/api/contests/{_}/submit"): "Отправка решения задачи контеста (`multipart/form-data`: `problem_shortname`, `langid`, `solution`, `test_submit`, `lesson_id`, `lesson_assignment_id`, `group_id`/`student_id`, query `?scope=...`).",
    ("GET", "/api/contests/{_}/submissions/stream"): "SSE-стрим статуса проверки посылки (`?submission_id=...`, событие `submission_status_updated`).",
    ("GET", "/api/contests/submissions/queue"): "Очередь тестирования посылок.",
    ("GET", "/api/homeworks/"): "Список ДЗ (`status=pending|debt|completed`, `page`, `page_size`).",
    ("GET", "/api/homeworks/statistics"): "Статистика выполнения ДЗ.",
    ("POST", "/api/homeworks/{_}/submit"): "Отправка ДЗ (`multipart/form-data`: `langid`, `solution`[], `test_submit`).",
    ("GET", "/api/goals"): "Список целей (`month`, `year`, `source=student|parent|staff`).",
    ("POST", "/api/goals/"): "Создание цели.",
    ("PUT", "/api/goals/{_}"): "Обновление цели по ID.",
    ("DELETE", "/api/goals/{_}"): "Удаление цели по ID.",
    ("GET", "/api/goals/olympiads"): "Олимпиадные цели (`month`, `year`).",
    ("GET", "/api/courses/"): "Каталог курсов (`page`, `page_size`, `is_archived`, `status`, `search`, `subject_id`, `subject_ids`).",
    ("GET", "/api/course-enrollments/my"): "Мои записи на курсы самообучения.",
    ("POST", "/api/course-enrollments/access-codes/redeem"): "Активация кода доступа к курсу.",
    ("GET", "/api/chat-api/chat/realtime/session"): "Получение WS URL, канала `chat:user:{id}` и токенов подключения/подписки Centrifugo.",
    ("GET", "/api/chat-api/chat/unread-summary"): "Счётчики непрочитанных сообщений (`unread_count`, `thread_unread_count`).",
    ("GET", "/api/chat-api/chat/conversations"): "Список диалогов (`limit`, `offset`).",
    ("GET", "/api/chat-api/chat/conversations/lookup"): "Поиск диалога по контексту (`group_id` и др.).",
    ("GET", "/api/chat-api/chat/conversations/{_}/messages"): "История сообщений диалога или треда (`limit`, `thread_root_id`, `before_id`).",
    ("POST", "/api/chat-api/chat/conversations/{_}/messages"): "Отправка текстового сообщения (JSON).",
    ("POST", "/api/chat-api/chat/conversations/{_}/messages/media"): "Отправка сообщения с файлами/голосовым (`multipart/form-data`: `body`, `files`[], `voice`, `voice_duration_ms`, `reply_to_message_id`, `thread_root_id`, `client_msg_id`, `kind`, `lesson_session_id`, `task_id`).",
    ("POST", "/api/chat-api/chat/conversations/{_}/read"): "Отметка сообщений прочитанными (`{last_read_message_id}`).",
    ("PUT", "/api/chat-api/chat/conversations/{_}/messages/{_}/reactions/{_}"): "Поставить реакцию эмодзи.",
    ("DELETE", "/api/chat-api/chat/conversations/{_}/messages/{_}/reactions/{_}"): "Снять реакцию эмодзи.",
    ("GET", "/api/chat-api/chat/lesson-sessions/{_}/thread"): "Корневой тред обсуждения сессии урока.",
    ("GET", "/api/chat-api/chat/lesson-sessions/{_}/reviews"): "Ревью преподавателя по сессии урока.",
    ("GET", "/notifications-api/notifications/unread_count"): "Количество непрочитанных системных уведомлений.",
    ("GET", "/notifications-api/notifications"): "Список уведомлений (`page`, `page_size`, `read`, `category`, `type`, `group_id`, `order`, `camp_id`, `teacher_id`, `individual_track_id`).",
    ("GET", "/notifications-api/notifications/stream"): "SSE-стрим обновлений уведомлений (`event: unread_count_updated`, `{unread_count}`).",
    ("POST", "/notifications-api/notifications/{_}/read"): "Отметить конкретное уведомление прочитанным.",
    ("POST", "/notifications-api/notifications/read_all"): "Отметить все уведомления прочитанными.",
    ("GET", "/api/faq/categories"): "Дерево категорий и подразделов FAQ.",
    ("GET", "/api/faq/pages/{_}"): "Статья FAQ (TipTap/ProseMirror JSON + `plain_text`).",
    ("GET", "/api/reports/"): "Список отчётов (`statuses`, `include_completed`, `page`, `page_size`).",
    ("POST", "/api/payments/my/{_}/checkout"): "Инициация оплаты счёта (передаётся заголовок `Idempotency-Key`).",
    ("POST", "/api/client-errors"): "Отправка клиентских ошибок/crash-логов через `navigator.sendBeacon` или `fetch`.",
    ("WS", "wss://youit-edu.ru/connection/websocket"): "Двусторонний JSON-протокол Centrifugo v5.4.9.",
    ("POST", "<presigned.url>"): "Прямая загрузка файлов на S3/object storage по presigned полям (`FormData`).",
}

DOMAIN_GROUPS = [
    ("2.1 Авторизация и сессии (`auth`)", lambda ep: ep["path"].startswith("/auth")),
    ("2.2 Пользователи, профиль и рекомендации (`users`)", lambda ep: ep["path"].startswith("/users") and "/absences" not in ep["path"]),
    ("2.3 Отсутствия и отпуска (`users/*/absences`)", lambda ep: "/absences" in ep["path"]),
    ("2.4 Учебные занятия и сессии (`lessons`, `lesson-sessions`, `lesson-copies`)", lambda ep: ep["path"].startswith(("/lessons", "/lesson-sessions", "/lesson-copies"))),
    ("2.5 Задачи и редактор задач (`problems`, `problem-editor`)", lambda ep: ep["path"].startswith(("/problems", "/problem-editor"))),
    ("2.6 Контесты и тестирование (`contests`, `programming-languages`)", lambda ep: ep["path"].startswith(("/contests", "/programming-languages"))),
    ("2.7 Домашние задания (`homeworks`)", lambda ep: ep["path"].startswith("/homeworks")),
    ("2.8 Цели и олимпиады (`goals`)", lambda ep: ep["path"].startswith("/goals")),
    ("2.9 Курсы и самообучение (`courses`, `course-enrollments`, `course-avatar-templates`)", lambda ep: ep["path"].startswith(("/courses", "/course-enrollments", "/course-avatar-templates"))),
    ("2.10 Треки обучения (`learning-tracks`)", lambda ep: ep["path"].startswith("/learning-tracks")),
    ("2.11 Расписание и календарь (`schedule`, `calendar`)", lambda ep: ep["path"].startswith(("/schedule", "/calendar"))),
    ("2.12 Журналы и посещаемость (`gradebooks`)", lambda ep: ep["path"].startswith("/gradebooks")),
    ("2.13 Группы, индивидуальные треки и лагеря (`groups`, `individual`, `camps`)", lambda ep: ep["path"].startswith(("/groups", "/individual", "/camps"))),
    ("2.14 Финансы и биллинг (`finance`, `payments`, `lesson-credits`)", lambda ep: ep["path"].startswith(("/finance", "/payments", "/lesson-credits"))),
    ("2.15 Чат, треды уроков и тикеты поддержки (`chat-api`, `WebSocket`)", lambda ep: ep["service"] in ("Chat", "Realtime WS")),
    ("2.16 Уведомления (`notifications-api`)", lambda ep: ep["service"] == "Notifications"),
    ("2.17 Отчёты, справочники, FAQ и телеметрия (`reports`, `subjects`, `education`, `faq`, `client-errors`, `S3`)", lambda ep: ep["path"].startswith(("/reports", "/subjects", "/education", "/faq", "/client-errors")) or ep["service"] == "External S3"),
]


def main() -> None:
    # 1. Load live crawled pages (already sanitized; also run sanitize_text as defense-in-depth)
    all_pages = []
    live_records: list[dict] = []
    for p in sorted(PAGES_DIR.glob("*.json")):
        d = json.loads(p.read_text())
        all_pages.append((p.name, d))
        for c in d.get("calls", []):
            if str(c.get("kind", "")).startswith("ws"):
                continue
            u = c.get("url", "")
            path, _, q = u.partition("?")
            live_records.append({**c, "path": path, "query": q, "page": d.get("path"), "file": p.name})

    # 2. Load clean static catalog from verify_endpoints.py output
    verified_endpoints = json.loads((ART / "verified_endpoints.json").read_text())

    # Match each live call ONLY to its most specific endpoint(s):
    # exact literal path beats `{param}` templates (prevents `/users/me` matching `/users/{e}`).
    compiled = [(ep, compile_template_regex(ep["full_url"]), "{" not in ep["full_url"]) for ep in verified_endpoints]
    endpoint_live_map: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    unmatched_live = []
    for c in live_records:
        meth = c.get("method")
        path = c["path"]
        exact_hits = [ep for ep, rx, is_lit in compiled if is_lit and ep["method"] == meth and rx.match(path)]
        hits = exact_hits if exact_hits else [ep for ep, rx, is_lit in compiled if not is_lit and ep["method"] == meth and rx.match(path)]
        if not hits:
            unmatched_live.append((meth, path, c["file"]))
        for ep in hits:
            endpoint_live_map[(ep["service"], ep["method"], ep["full_url"])].append(c)

    if unmatched_live:
        print("WARNING: unmatched live calls:", sorted(set(unmatched_live)))

    L: list[str] = []
    L.append("# Полная спецификация API-контрактов `youit-edu.ru`")
    L.append("")
    L.append(f"> **Дата актуализации:** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}  ")
    L.append("> **Стенд:** `https://youit-edu.ru`  ")
    L.append("> **Источники:** Статический разбор всех JS-бандлов (`index.pretty.js`, 202 файла `assets_all/`, 74 файла `chunks/`) + санитизированные логи динамического краулинга Chromium/Selenium (42 прогона под ролью `student`).  ")
    L.append("> **Безопасность:** Все JWT, cookies и персональные данные удалены/маскированы.\n")

    # ------------------------------------------------------------------ Sec 1
    L.append("---")
    L.append("## 1. Архитектура и сетевой стек\n")
    L.append("### 1.1 Клиенты и базовые URL")
    L.append("| Клиент JS | Сервис | Базовый URL | Таймаут | `withCredentials` | Интерцепторы |")
    L.append("|---|---|---|---|---|---|")
    L.append("| `ae` (`cc`, `fu`) | **Main API** | `/api` (`https://youit-edu.ru/api`) | 30 000 мс | `true` | `X2` (epoch abort) + `401` single-flight refresh |")
    L.append("| `s` (`money-S5Br3qkU.js` ← `jie`/`f5`) | **Billing / Payments** | `zM ?? /api` (сейчас `/api`) | 30 000 мс | `true` | `X2` (без `401` refresh) |")
    L.append("| `dt` | **Chat API** | `UM ?? /api/chat-api` (`/api/chat-api`) | 30 000 мс | `true` | `X2` (без `401` refresh) |")
    L.append("| `nu` | **Notifications API** | `/notifications-api` | 30 000 мс | `true` | `X2` (без `401` refresh) |")
    L.append("| `fetch` (SSE) | **Streams** | `/notifications-api/notifications/stream`, `/api/contests/{id}/submissions/stream` | — | `credentials: \"include\"` | Ручной `ReadableStream` + `TextDecoder`, реконнект |")
    L.append("| `navigator.sendBeacon` / `fetch` | **Client Telemetry** | `/api/client-errors` | — | `credentials: \"same-origin\"` | Keepalive POST JSON |")
    L.append("| `Centrifuge` (`Jh`) | **Realtime WS** | `wss://youit-edu.ru/connection/websocket` | ping 25 с | Token JWT из `realtime/session` | Авто-реконнект и refresh токенов WS |")
    L.append("| `fetch` (presigned) | **External S3** | `<presigned.url>` | — | — | `POST` `FormData(fields + file)` без credentials |")
    L.append("")

    L.append("### 1.2 Аутентификация, cookies и интерцепторы")
    L.append("- **Cookies сессии:** `access_token` и `refresh_token` (JWT HS256, `httpOnly: true`, `secure: true`; в Firefox `moz_cookies` зафиксирован `sameSite=0`, то есть `None`, `path=/`, `domain=youit-edu.ru`).")
    L.append("- **JWT payload приложения:** `sub`, `role`, `rv`, `iat`, `sid`, `jti`, `exp`.")
    L.append("- **Логин (`POST /api/auth/login`):** передаёт `application/x-www-form-urlencoded` поля `username`, `password`, `remember_me`. Может вернуть `200` (объект сессии `{user_id, roles, active_role, role_selection_required}`) или `202` (`{challenge_id, message}`).")
    L.append("- **Разделение интерцепторов (критично для прокси):**")
    L.append("  1. **`X2` (`index.pretty.js:19614–19639`):** Применяется ко всем 4 клиентам Axios (`ae`, `s/jie`, `dt`, `nu`). Отслеживает `authContextEpoch` (`ch`) и глобальный `AbortController` (`Dg`). Если `Z2 === true` (переход состояния авторизации) и у конфига запроса **не** задано внутреннее свойство Axios `allowDuringAuthTransition: true` (`V0`), запрос прерывается локально до отправки (это **не** HTTP-заголовок).")
    L.append("  2. **`401` Single-Flight Refresh (`index.pretty.js:19664–19683`):** Навешен **только** на клиент `ae` (Main API). Перехватывает `401`, если не выставлен `skipAuthRefresh`, нет `_retry` и URL не входит в исключения `GM` (`/auth/login`, `/auth/refresh_token`, `/auth/logout`, `/auth/password-reset/*`). Ставит параллельные запросы в очередь `Wc`, вызывает `POST /api/auth/refresh_token` (`allowDuringAuthTransition: true`) и повторяет запросы. На `dt`, `nu` и `money` (`s`) авто-рефреш отсутствует.")
    L.append("  3. **Сетевая ошибка на `GET /api/users/me` (`!e.response`):** Инициирует сброс сессии (`Pg()`).")
    L.append("")

    L.append("### 1.3 Realtime WebSocket протокол (Centrifugo v5.4.9)")
    L.append("1. **Инициализация:** `GET /api/chat-api/chat/realtime/session` → `{transport_mode, centrifugo_ws_url, centrifugo_channel: \"chat:user:{id}\", centrifugo_connection_token, centrifugo_subscription_token, token_expires_at, features}`.")
    L.append("2. **Handshake:** `{\"connect\":{\"token\":\"<JWT>\",\"name\":\"js\"},\"id\":1}` → `{\"id\":1,\"connect\":{\"client\":\"<UUID>\",\"version\":\"5.4.9\",\"expires\":true,\"ttl\":3600,\"ping\":25,\"pong\":true}}`.")
    L.append("3. **Подписка:** `{\"subscribe\":{\"channel\":\"chat:user:<id>\",\"token\":\"<JWT>\",\"flag\":1},\"id\":2}` → `{\"id\":2,\"subscribe\":{\"expires\":true,\"ttl\":3600}}`.")
    L.append("4. **Heartbeat:** клиент и сервер обмениваются пустыми кадрами `{}` каждые 25 с.")
    L.append("5. **Поддерживаемые события в `Wse` (`index.pretty.js:63116–63170`):**")
    L.append("   - `message_created` (`t.message`, опционально `t.conversation`)")
    L.append("   - `message_updated` (`t.message`, опционально `t.conversation`)")
    L.append("   - `message_deleted` (`t.message`, опционально `t.conversation`)")
    L.append("   - `conversation_updated` (`t.conversation`)")
    L.append("   - `read_updated` (`conversation_id`, `user_id`, `last_read_message_id`; подтверждено Live)")
    L.append("   - `thread_updated` (`conversation_id`, `root_message_id`, `thread`)")
    L.append("   - `thread_read_updated` (`conversation_id`, `root_message_id`, `unread_count`, `conversation_thread_unread_count`)")
    L.append("   - `reactions_updated` (`conversation_id`, `message_id`, `reactions`, `actor_user_id`)")
    L.append("")

    L.append("### 1.4 Server-Sent Events (SSE)")
    L.append("- **`GET /notifications-api/notifications/stream`:** `fetch` с `credentials: \"include\"`, событие `event: unread_count_updated`, payload `{\"unread_count\": <int>}`, реконнект 3000 мс.")
    L.append("- **`GET /api/contests/{contestId}/submissions/stream?submission_id={id}`:** `fetch` с `credentials: \"include\"`, событие `event: submission_status_updated`, payload `{\"submission_id\": ..., \"submission\": ...}`.")
    L.append("")

    # ------------------------------------------------------------------ Sec 2
    L.append("---")
    L.append("## 2. Контракты API по доменам (все 423 эндпоинта)\n")

    assigned: set[tuple[str, str, str]] = set()
    for group_title, pred in DOMAIN_GROUPS:
        group_eps = [ep for ep in verified_endpoints if pred(ep) and (ep["service"], ep["method"], ep["full_url"]) not in assigned]
        for ep in group_eps:
            assigned.add((ep["service"], ep["method"], ep["full_url"]))

        L.append(f"### {group_title} ({len(group_eps)})\n")
        for ep in group_eps:
            key = (ep["service"], ep["method"], ep["full_url"])
            live_list = endpoint_live_map.get(key, [])
            best = pick_best_live_call(live_list)
            statuses = sorted({str(c.get("status")) for c in live_list if c.get("status") is not None})
            badge = f" [Проверено Live: {', '.join(statuses)}]" if statuses else " [Статический контракт]"

            L.append(f"#### `{ep['method']}` `{ep['full_url']}`{badge}")

            meta_bits = [f"**Сервис:** `{ep['service']}` (`{ep['transport']}`)"]
            if ep["wrappers"]:
                meta_bits.append(f"**JS:** `{', '.join(ep['wrappers'])}`")
            if ep.get("content_type") and ep["content_type"] != "application/json":
                meta_bits.append(f"**Content-Type:** `{ep['content_type']}`")
            if ep.get("response_type") and ep["response_type"] != "json":
                meta_bits.append(f"**Response:** `{ep['response_type']}`")
            if ep.get("timeout_ms") and ep["timeout_ms"] != 30000:
                meta_bits.append(f"**Timeout:** `{ep['timeout_ms']} ms`")
            if ep.get("special_headers"):
                meta_bits.append(f"**Headers:** `{', '.join(ep['special_headers'])}`")
            L.append(" · ".join(meta_bits) + "  ")

            note = CONTRACT_NOTES.get((ep["method"], struct_norm(ep["full_url"])))
            if note:
                L.append(f"{note}  ")
            if ep.get("arg2") or ep.get("arg3"):
                args_str = " ".join(", ".join(x for x in (ep.get("arg2"), ep.get("arg3")) if x).split())
                L.append(f"**Сигнатура в бандле:** `{args_str.replace('`', '')}`  ")

            if best:
                if best.get("query"):
                    L.append(f"**Query (пример Live):** `{best['query']}`  ")
                if best.get("reqBody"):
                    L.append("**Request Body (Live):**\n```json")
                    try:
                        L.append(format_json_sample(json.loads(best["reqBody"]), max_lines=25))
                    except Exception:
                        L.append(sanitize_text(str(best["reqBody"])[:600]))
                    L.append("```")
                if best.get("respBody"):
                    try:
                        body_obj = json.loads(best["respBody"])
                        L.append(f"<details><summary><b>Live ответ ({best.get('status')}) — схема и пример (из {best.get('file')})</b></summary>\n")
                        L.append("**Структура:**\n```json")
                        L.append(format_json_sample(shape_of(body_obj), max_lines=25))
                        L.append("```")
                        L.append("**Образец (санитизирован):**\n```json")
                        L.append(format_json_sample(body_obj, max_lines=40))
                        L.append("```")
                        L.append("</details>")
                    except Exception:
                        L.append(f"**Ответ:** `{sanitize_text(str(best['respBody'])[:200])}`")
            L.append("")

    # Sanity check: all endpoints covered in Section 2
    uncovered = [ep for ep in verified_endpoints if (ep["service"], ep["method"], ep["full_url"]) not in assigned]
    if uncovered:
        print("WARNING: uncovered endpoints in Section 2:", uncovered)

    # ------------------------------------------------------------------ Sec 3
    L.append("---")
    L.append("## 3. Маппинг экранов UI на подтверждённые вызовы API\n")
    page_flow_map = [
        ("Профиль / Главная (`/?profile_tab=personal`)", [
            ("GET", "/api/auth/session", "Проверка сессии и активной роли"),
            ("GET", "/api/users/me", "Загрузка профиля текущего пользователя"),
            ("GET", "/notifications-api/notifications/unread_count", "Счётчик непрочитанных уведомлений"),
            ("GET", "/notifications-api/notifications?page=1&page_size=10", "Начальный список уведомлений"),
            ("GET", "/notifications-api/notifications/stream", "SSE-подписка на счётчик уведомлений"),
            ("GET", "/api/chat-api/chat/unread-summary", "Счётчик непрочитанных чатов и тредов"),
            ("GET", "/api/chat-api/chat/realtime/session", "Инициализация WebSocket Centrifugo"),
            ("GET", "/api/users/{id}/educations", "Вкладка «Образование»"),
            ("GET", "/api/auth/sessions", "Вкладка «Безопасность»"),
        ]),
        ("Расписание (`/schedule`)", [
            ("GET", "/api/users/{id}/calendar?month_offset=0&lesson_type=Все&timezone=Europe/Moscow", "Календарь занятий (месяц/неделя)"),
            ("GET", "/api/users/{id}/debts?debt_types[]=homework&debt_types[]=gradebook", "Бейджи задолженностей"),
        ]),
        ("Мои занятия (`/lessons`, `/students/{id}/learning-tracks/group/{groupId}`)", [
            ("GET", "/api/users/{id}/learning-tracks/overview?status=active", "Список активных учебных треков"),
            ("GET", "/api/chat-api/chat/conversations/lookup?group_id={groupId}", "Поиск группового чата трека"),
            ("GET", "/api/learning-tracks/{trackType}/{trackId}", "Детали трека (для страницы трека)"),
            ("GET", "/api/learning-tracks/{trackType}/{trackId}/sessions", "Сессии уроков в треке"),
        ]),
        ("Сессия урока (`/lesson-sessions/{sessionId}`)", [
            ("GET", "/api/lesson-sessions/{sessionId}", "Контекст сессии, `assignment`, `lesson_id`, блоки/слайды"),
            ("GET", "/api/chat-api/chat/lesson-sessions/{sessionId}/thread", "Корневой тред обсуждения урока"),
            ("GET", "/api/chat-api/chat/lesson-sessions/{sessionId}/reviews", "Ревью преподавателя"),
            ("GET", "/api/problems/{problemId}?lesson_id={lessonId}&scope=group:{groupId}", "Условие и примеры задачи"),
            ("GET", "/api/lessons/{lessonId}/tasks/{taskId}/submissions?lesson_assignment_id={aid}&session_id={sid}&page=1&page_size=10&test_submit=false&only_my=true", "Мои посылки по задаче"),
            ("POST", "/api/contests/{contestId}/submit", "Отправка решения задачи (`FormData`, `?scope=...`)"),
            ("GET", "/api/contests/{contestId}/submissions/stream?submission_id={subId}", "SSE-обновления статуса проверки посылки"),
            ("POST", "/api/lessons/blocks/{blockId}/runs", "Запуск кода в локальном/серверном раннере"),
            ("GET", "/api/lessons/{lessonId}/tasks?lesson_assignment_id={aid}&session_id={sid}", "Вкладка «Задачи урока»"),
            ("GET", "/api/lessons/{lessonId}/results?lesson_assignment_id={aid}&session_id={sid}", "Вкладка «Результаты»"),
            ("GET", "/api/lessons/{lessonId}/submissions?page=1&page_size=50&lesson_assignment_id={aid}&session_id={sid}", "Вкладка «Посылки»"),
            ("GET", "/api/lessons/{lessonId}/statistics?lesson_assignment_id={aid}&session_id={sid}", "Вкладка «Статистика»"),
            ("GET", "/api/chat-api/chat/conversations/{convId}/messages?limit=30&thread_root_id={rootId}", "Вкладка «Обсуждение» (сообщения треда)"),
        ]),
        ("Самообучение (`/courses`)", [
            ("GET", "/api/course-enrollments/my", "Мои активные курсы"),
            ("POST", "/api/course-enrollments/access-codes/redeem", "Модалка «Ввести код» (активация доступа)"),
        ]),
        ("Домашние задания (`/homeworks`)", [
            ("GET", "/api/homeworks/?status=pending&page=1&page_size=12", "Вкладка «Активные»"),
            ("GET", "/api/homeworks/?status=debt&page=1&page_size=12", "Вкладка «Долги»"),
            ("GET", "/api/homeworks/?status=completed&page=1&page_size=12", "Вкладка «Архив»"),
            ("GET", "/api/homeworks/statistics", "Сводная статистика ДЗ"),
            ("GET", "/api/users/{id}/debts?debt_types[]=homework", "Счётчик долгов по ДЗ"),
            ("POST", "/api/homeworks/{homeworkId}/submit", "Отправка решения ДЗ (`FormData`)"),
        ]),
        ("Цели (`/goals`)", [
            ("GET", "/api/goals?month=11&year=2026&source=student|parent|staff", "Цели по источнику"),
            ("GET", "/api/goals/olympiads", "Олимпиадные цели"),
            ("POST", "/api/goals/", "Создание новой цели"),
            ("PUT", "/api/goals/{id}", "Редактирование цели"),
        ]),
        ("Отчёты (`/reports`), FAQ (`/faq`), Быстрый чат (`/__chat__`)", [
            ("GET", "/api/reports/?statuses=checking&statuses=editing&include_completed=false", "Актуальные отчёты"),
            ("GET", "/api/faq/categories", "Категории базы знаний"),
            ("GET", "/api/faq/pages/{id}", "Статья FAQ"),
            ("GET", "/api/chat-api/chat/conversations?limit=12&offset=0", "Список диалогов"),
            ("GET", "/api/chat-api/chat/conversations/{id}/messages?limit=30", "История сообщений"),
            ("POST", "/api/chat-api/chat/conversations/{id}/read", "Отметка прочтения"),
        ]),
    ]
    for screen, items in page_flow_map:
        L.append(f"#### {screen}")
        L.append("| Метод | Endpoint | Назначение |")
        L.append("|---|---|---|")
        for m, ep, desc in items:
            L.append(f"| `{m}` | `{ep}` | {desc} |")
        L.append("")

    # ------------------------------------------------------------------ Sec 4
    L.append("---")
    L.append(f"## 4. Полный каталог всех эндпоинтов из JS-бандлов ({len(verified_endpoints)} шт.)\n")
    L.append("| # | Метод | Сервис | Транспорт | Полный путь | JS-обёртки | Content / Response | Источник |")
    L.append("|---|---|---|---|---|---|---|---|")
    for idx, ep in enumerate(verified_endpoints, 1):
        wraps = ", ".join(ep["wrappers"]) or "—"
        ct_rt = f"{ep['content_type'] or '—'} / {ep['response_type']}"
        srcs = ", ".join(ep["source_files"])
        L.append(
            f"| {idx} | `{ep['method']}` | {ep['service']} | `{ep['transport']}` | "
            f"`{ep['full_url']}` | `{wraps}` | `{ct_rt}` | `{srcs}` |"
        )
    L.append("")

    # ------------------------------------------------------------------ Sec 5
    L.append("---")
    L.append(f"## 5. Протоколы прогонов краулинга ({len(all_pages)} файлов в `artifacts/crawl/pages/`)\n")
    L.append("| Файл прогона | Маршрут | Итоговый URL | Вызовов | Кликов | Скриншот |")
    L.append("|---|---|---|---|---|---|")
    for fname, p in all_pages:
        stem = fname[:-5]
        shot_candidate = SHOTS_DIR / f"{stem}.png"
        shot_str = f"`artifacts/crawl/shots/{stem}.png`" if shot_candidate.exists() else "—"
        L.append(
            f"| `{fname}` | `{p.get('path')}` | `{p.get('final_url')}` | "
            f"{len(p.get('calls', []))} | {len(p.get('clicks', []))} | {shot_str} |"
        )
    L.append("")

    CONTR_FILE.write_text("\n".join(L))
    print(f"CONTR.md written: {CONTR_FILE.stat().st_size} bytes, {len(verified_endpoints)} endpoints, {len(all_pages)} crawl files.")


if __name__ == "__main__":
    main()
